"""
Page structure signals (version 1, 2026-12-10).

Read by the versioned EEAT / content / schema rules (see shared/seo_rules_version.py):
  - heading_outline : every heading in DOCUMENT ORDER with the page region it sits in
                      (content | header | nav | sidebar | footer), so hierarchy checks can be
                      limited to the content area. The legacy `content.headings` dict is grouped
                      by level and loses the order.
  - author_boxes    : rendered author boxes (name, photo, bio) as a visitor sees them.
  - bylines         : visible author bylines.
  - schema          : page-level schema types (nodes nobody else references + WebPage.mainEntity)
                      and the Person nodes that Article-family nodes name as author.

Pure functions over BeautifulSoup + parsed JSON-LD, except the optional gravatar existence
check, which is injected (`gravatar_checker`) so tests never touch the network.
"""

import hashlib
import json
import re
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlparse

from bs4 import BeautifulSoup, Tag

# 2 (2026-12-10.2): crawled with JSON-LD parsed before content analysis strips <script> tags, so
# author/schema/FAQ/breadcrumb signals of the same crawl see the page's real JSON-LD.
SIGNALS_VERSION = 2

HEADING_TAGS = ['h1', 'h2', 'h3', 'h4', 'h5', 'h6']
ARTICLE_TYPES = {'Article', 'BlogPosting', 'NewsArticle', 'TechArticle', 'Report',
                 'ScholarlyArticle', 'SocialMediaPosting', 'LiveBlogPosting', 'OpinionNewsArticle',
                 'AnalysisNewsArticle', 'ReportageNewsArticle', 'ReviewNewsArticle',
                 'BackgroundNewsArticle', 'AskPublicNewsArticle', 'MedicalScholarlyArticle',
                 'SatiricalArticle', 'AdvertiserContentArticle', 'DiscussionForumPosting'}
WEBPAGE_TYPES = {'WebPage', 'AboutPage', 'CheckoutPage', 'CollectionPage', 'ContactPage', 'FAQPage',
                 'ItemPage', 'MedicalWebPage', 'ProfilePage', 'QAPage', 'RealEstateListing',
                 'SearchResultsPage', 'ImageGallery', 'VideoGallery', 'MediaGallery'}

# ── region detection ────────────────────────────────────────────────────────────────────
_CONTENT_ROOT_CLASS = re.compile(
    r'(^|[\s_-])(entry-content|post-content|article-content|page-content|single-content|'
    r'et_pb_post_content|wp-block-post-content|elementor-widget-theme-post-content|prose)($|[\s_-])', re.I)
_HEADER_MARK = re.compile(r'(^|[\s_-])(site-header|main-header|top-header|masthead|et-l--header|'
                          r'elementor-location-header|header-main|global-header)($|[\s_-])', re.I)
_FOOTER_MARK = re.compile(r'(^|[\s_-])(site-footer|main-footer|footer-widgets|colophon|et-l--footer|'
                          r'elementor-location-footer|global-footer)($|[\s_-])', re.I)
_SIDEBAR_TOKENS = {'sidebar', 'widget', 'widget-area', 'widget_area', 'secondary', 'site-sidebar'}


def _is_sidebar_mark(el: Tag) -> bool:
    """Whole class/id tokens only: builder classes such as "elementor-widget-heading" are content."""
    tokens = [t.lower() for t in _attr_text(el).split()]
    return any(t in _SIDEBAR_TOKENS or t.startswith('sidebar') for t in tokens)
_NAV_MARK = re.compile(r'(^|[\s_-])(menu|navigation|nav-menu|navbar)($|[\s_-])', re.I)


def _attr_text(el: Tag) -> str:
    cls = el.get('class') or []
    if isinstance(cls, str):
        cls = [cls]
    return ' '.join(cls) + ' ' + (el.get('id') or '')


def _is_hidden(el: Tag) -> bool:
    for node in [el, *el.parents]:
        if not isinstance(node, Tag):
            continue
        if node.has_attr('hidden') or node.get('aria-hidden') == 'true':
            return True
        style = (node.get('style') or '').replace(' ', '').lower()
        if 'display:none' in style or 'visibility:hidden' in style:
            return True
        if re.search(r'(^|\s)(screen-reader-text|sr-only|visually-hidden)(\s|$)', _attr_text(node)):
            return True
    return False


def _inside_content_root(el: Tag) -> bool:
    for p in el.parents:
        if not isinstance(p, Tag):
            continue
        if p.name in ('main', 'article') or p.get('role') == 'main':
            return True
        if _CONTENT_ROOT_CLASS.search(_attr_text(p)):
            return True
    return False


# The wrapper themes print the post body (the_content) into. Narrower than the content region: comments,
# related-post lists and the theme title can sit inside <main> too, but never inside this wrapper.
_POST_BODY_CLASS = re.compile(
    r'(^|\s)(entry-content|post-content|wp-block-post-content|et_pb_post_content|'
    r'elementor-widget-theme-post-content|single-content|article-content|page-content)(\s|$)', re.I)


def in_post_body(el: Tag) -> bool:
    """True when the heading sits inside the theme's post-body wrapper (whole class token)."""
    return any(isinstance(p, Tag) and _POST_BODY_CLASS.search(' '.join(p.get('class') or [])) for p in el.parents)


def heading_region(el: Tag, page_has_content_root: bool) -> str:
    """Region of a heading: the first decisive ancestor wins, walking outwards."""
    for p in el.parents:
        if not isinstance(p, Tag) or p.name in ('html', 'body', '[document]'):
            continue
        marks = _attr_text(p)
        role = p.get('role') or ''
        if p.name in ('main', 'article') or role == 'main' or _CONTENT_ROOT_CLASS.search(marks):
            return 'content'
        if p.name == 'nav' or role == 'navigation' or (_NAV_MARK.search(marks) and p.name in ('div', 'ul', 'section')):
            return 'nav'
        if _HEADER_MARK.search(marks) or role == 'banner':
            return 'header'
        if _FOOTER_MARK.search(marks) or role == 'contentinfo':
            return 'footer'
        # <header>/<footer>/<aside> elements are template parts only OUTSIDE the main content
        # (an article's own <header class="entry-header"> holds the post title).
        if p.name == 'header' and not _inside_content_root(p):
            return 'header'
        if p.name == 'footer' and not _inside_content_root(p):
            return 'footer'
        if p.name == 'aside' or role == 'complementary':
            if not _inside_content_root(p):
                return 'sidebar'
        if _is_sidebar_mark(p) and not _inside_content_root(p):
            return 'sidebar'
    return 'content' if not page_has_content_root else 'other'


def _clean(text: Optional[str]) -> str:
    return re.sub(r'\s+', ' ', text or '').strip()


def extract_heading_outline(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    has_root = bool(soup.find(['main', 'article']) or soup.find(attrs={'role': 'main'})
                    or soup.find(class_=_CONTENT_ROOT_CLASS))
    out = []
    for i, el in enumerate(soup.find_all(HEADING_TAGS)):
        region = heading_region(el, has_root)
        if region == 'other':
            # A page with a real content root: headings outside it and outside any known
            # template part (e.g. hero banners placed directly in <body>) belong to the page.
            region = 'content'
        out.append({
            'index': i,
            'level': int(el.name[1]),
            'text': _clean(el.get_text(' '))[:300],
            'region': region,
            'in_post_content': in_post_body(el),
            'hidden': _is_hidden(el),
        })
    return out


# ── author boxes + bylines ──────────────────────────────────────────────────────────────
_AUTHOR_BOX = re.compile(
    r'(^|[\s_-])(author[-_]?(box|bio|info|card|profile|block|details|wrap|section|about)|'
    r'about[-_]?(the[-_]?)?author|saboxplugin-wrap|wp-block-post-author|odito-author-box|'
    r'post-author-box|entry-author|author-description|m-a-box)($|[\s_-])', re.I)
_NAME_SEL = ['[itemprop=name]', '.wp-block-post-author__name', '.odito-author-box__name',
             '.saboxplugin-authorname', '.author-name', '.author-title', '.vcard .fn', '.fn',
             'a[rel=author]', '.author a']
_BIO_SEL = ['[itemprop=description]', '.wp-block-post-author__bio', '.odito-author-box__bio',
            '.saboxplugin-desc', '.author-description', '.author-bio', '.author-info__bio', '.bio']
_BYLINE_SEL = ['a[rel=author]', '.byline', '.posted-by', '.post-author', '.entry-author',
               '.author.vcard', '.post-meta .author', '.wp-block-post-author-name', '[itemprop=author]']
DEFAULT_AVATAR = re.compile(r'(mystery|mysteryman|default[-_]?avatar|avatar[-_]?default|blank\.(gif|png)|'
                            r'placeholder|no[-_]?avatar|gravatar\.com/avatar/0{32}|identicon|monsterid|'
                            r'wavatar|retro|robohash|initials)', re.I)
GRAVATAR_HASH = re.compile(r'gravatar\.com/avatar/([a-f0-9]{32,64})', re.I)


def _first_text(box: Tag, selectors: List[str]) -> str:
    for sel in selectors:
        el = box.select_one(sel)
        if el:
            t = _clean(el.get_text(' '))
            if t:
                return t
    return ''


def _img_info(img: Tag, gravatar_checker: Optional[Callable[[str], Optional[bool]]]) -> Dict[str, Any]:
    src = img.get('src') or ''
    if src.startswith('data:') or not src:
        src = img.get('data-src') or img.get('data-lazy-src') or src
    srcset = img.get('srcset') or img.get('data-srcset') or ''
    info: Dict[str, Any] = {
        'src': src[:1000],
        'alt': _clean(img.get('alt')),
        'width': _int(img.get('width')),
        'height': _int(img.get('height')),
        'is_default_avatar': bool(DEFAULT_AVATAR.search(src) or DEFAULT_AVATAR.search(' '.join(img.get('class') or []))),
        'gravatar': None,
    }
    m = GRAVATAR_HASH.search(src) or GRAVATAR_HASH.search(srcset)
    if m:
        q = parse_qs(urlparse(src).query)
        forced = any(v in ('y', '1') for v in q.get('f', []) + q.get('forcedefault', []))
        exists = None if forced else (gravatar_checker(m.group(1).lower()) if gravatar_checker else None)
        info['gravatar'] = {'hash': m.group(1).lower(), 'forced_default': forced, 'exists': exists}
        if forced or exists is False:
            info['is_default_avatar'] = True
    if src.startswith('data:'):
        info['is_default_avatar'] = True
    return info


def _int(v) -> Optional[int]:
    try:
        return int(str(v).strip().rstrip('px'))
    except (TypeError, ValueError):
        return None


def extract_author_boxes(soup: BeautifulSoup, gravatar_checker=None) -> List[Dict[str, Any]]:
    candidates = [el for el in soup.find_all(True) if _AUTHOR_BOX.search(_attr_text(el))]
    # Keep the outermost box of each nested group (inner "author-bio" divs belong to the box).
    boxes = [c for c in candidates if not any(p in candidates for p in c.parents)]
    out = []
    for box in boxes[:3]:
        img = box.find('img')
        name = _first_text(box, _NAME_SEL)
        bio = _first_text(box, _BIO_SEL)
        if not bio:
            # Fallback: the box's paragraphs minus the name.
            bio = _clean(' '.join(p.get_text(' ') for p in box.find_all('p')))
            if name and bio.startswith(name):
                bio = bio[len(name):].strip()
        link = box.find('a', href=re.compile(r'/author/|/authors?/|/team/|/about', re.I))
        out.append({
            'name': name[:200],
            'bio': bio[:1000],
            'bio_length': len(bio),
            'image': _img_info(img, gravatar_checker) if img else None,
            'author_url': link.get('href') if link else None,
            'hidden': _is_hidden(box),
            'marker': _attr_text(box).strip()[:120],
        })
    return out


def extract_bylines(soup: BeautifulSoup) -> List[str]:
    names = []
    for sel in _BYLINE_SEL:
        for el in soup.select(sel):
            if _AUTHOR_BOX.search(_attr_text(el)) or any(_AUTHOR_BOX.search(_attr_text(p)) for p in el.parents if isinstance(p, Tag)):
                continue
            t = _clean(el.get_text(' '))
            t = re.sub(r'^(by|written by|posted by|author:?)\s+', '', t, flags=re.I)
            if t and len(t) <= 120 and t not in names and not _is_hidden(el):
                names.append(t)
    return names[:5]


# ── schema ──────────────────────────────────────────────────────────────────────────────
def _types(node) -> List[str]:
    raw = node.get('@type') if isinstance(node, dict) else None
    items = raw if isinstance(raw, list) else [raw]
    return [t for t in items if isinstance(t, str) and t.strip()]


def _iter_refs(value, skip_self=True):
    """All @id references inside a node's property values (not the node's own @id)."""
    if isinstance(value, dict):
        if '@id' in value and len([k for k in value if k != '@id']) <= 3 and isinstance(value['@id'], str):
            yield value['@id']
        for k, v in value.items():
            if k != '@id':
                yield from _iter_refs(v)
    elif isinstance(value, list):
        for v in value:
            yield from _iter_refs(v)


def _nested_nodes(value, out):
    """Inline (nested) typed objects inside a node, e.g. an inline author Person."""
    if isinstance(value, dict):
        if _types(value):
            out.append(value)
        for k, v in value.items():
            _nested_nodes(v, out)
    elif isinstance(value, list):
        for v in value:
            _nested_nodes(v, out)


def flatten_jsonld(json_ld_entries) -> List[dict]:
    nodes: List[dict] = []
    for entry in json_ld_entries or []:
        if not entry:
            continue
        _content, schemas, is_valid = entry
        if not is_valid:
            continue
        for s in schemas or []:
            if isinstance(s, dict) and isinstance(s.get('@graph'), list):
                nodes.extend(n for n in s['@graph'] if isinstance(n, dict))
            elif isinstance(s, dict):
                nodes.append(s)
    return nodes


def analyze_schema(nodes: List[dict]) -> Dict[str, Any]:
    by_id = {n['@id']: n for n in nodes if isinstance(n.get('@id'), str)}
    referenced = set()
    for n in nodes:
        for k, v in n.items():
            if k in ('@id', '@type', '@context'):
                continue
            # isPartOf / mainEntityOfPage point UP to the page or site; they don't nest the target.
            if k in ('isPartOf', 'mainEntityOfPage', 'potentialAction'):
                continue
            referenced.update(_iter_refs(v))

    page_level = []
    for n in nodes:
        nid = n.get('@id')
        if isinstance(nid, str) and nid in referenced:
            continue
        page_level.extend(_types(n))
    main_entity_types = []
    for n in nodes:
        if set(_types(n)) & WEBPAGE_TYPES:
            me = n.get('mainEntity')
            for m in (me if isinstance(me, list) else [me]):
                if isinstance(m, dict):
                    target = by_id.get(m.get('@id'), m)
                    main_entity_types.extend(_types(target))

    # Authors of Article-family nodes, resolved by @id when referenced.
    persons = []
    article_count = 0
    for n in nodes:
        if not set(_types(n)) & ARTICLE_TYPES:
            continue
        article_count += 1
        authors = n.get('author')
        for a in (authors if isinstance(authors, list) else [authors]):
            if not isinstance(a, dict):
                if isinstance(a, str) and a.strip():
                    persons.append({'id': None, 'types': [], 'name': a.strip(), 'inline_string': True})
                continue
            target = by_id.get(a.get('@id'), a) if a.get('@id') else a
            img = target.get('image')
            if isinstance(img, list):
                img = img[0] if img else None
            if isinstance(img, dict):
                img = (by_id.get(img.get('@id'), img) or {}).get('url') or img.get('url') or img.get('@id')
            persons.append({
                'id': target.get('@id') or a.get('@id'),
                'types': _types(target),
                'name': _clean(target.get('name') or a.get('name')),
                'image': img if isinstance(img, str) else None,
                'has_job_title': bool(target.get('jobTitle')),
                'has_description': bool(target.get('description')),
                'url': target.get('url'),
                'same_as_count': len(target.get('sameAs') or []) if isinstance(target.get('sameAs'), list) else (1 if target.get('sameAs') else 0),
            })

    site_names = sorted({_clean(n.get('name')) for n in nodes
                         if set(_types(n)) & {'Organization', 'WebSite', 'LocalBusiness', 'Corporation'} and n.get('name')})
    return {
        'page_level_types': sorted(set(page_level)),
        'main_entity_types': sorted(set(main_entity_types)),
        'article_count': article_count,
        'article_authors': persons,
        'site_names': site_names,
    }


def _schema_type_name(token: str) -> str:
    """'https://schema.org/BlogPosting' / 'schema:BlogPosting' / 'BlogPosting' -> 'BlogPosting'."""
    t = token.strip().rstrip('/')
    t = t.rsplit('/', 1)[-1].rsplit('#', 1)[-1]
    if ':' in t:
        t = t.split(':', 1)[1]
    return t if re.match(r'^[A-Z][A-Za-z]+$', t) else ''


def extract_inline_schema(soup: BeautifulSoup) -> Dict[str, Any]:
    """schema.org types declared as microdata (itemtype) or RDFa (typeof) in the HTML itself. Themes
    such as Astra, GeneratePress and Genesis mark posts up this way; a JSON-LD Article added on top
    would be a second Article for the same page."""
    micro, rdfa = set(), set()
    for el in soup.find_all(attrs={'itemtype': True}):
        for tok in str(el.get('itemtype') or '').split():
            if 'schema.org' in tok:
                name = _schema_type_name(tok)
                if name:
                    micro.add(name)
    for el in soup.find_all(attrs={'typeof': True}):
        vocab = ''
        for anc in [el, *el.parents]:
            if isinstance(anc, Tag) and anc.get('vocab'):
                vocab = str(anc.get('vocab'))
                break
        for tok in str(el.get('typeof') or '').split():
            if 'schema.org' in tok or tok.startswith('schema:') or 'schema.org' in vocab:
                name = _schema_type_name(tok)
                if name:
                    rdfa.add(name)
    return {'microdata_types': sorted(micro), 'rdfa_types': sorted(rdfa)}


def make_gravatar_checker(timeout: float = 3.0) -> Callable[[str], Optional[bool]]:
    """HEAD https://secure.gravatar.com/avatar/<hash>?d=404 — True = real image, False = none,
    None = could not tell. Cached per process; only the public hash already on the page is sent."""
    import requests  # local import: tests inject their own checker
    cache: Dict[str, Optional[bool]] = {}

    def check(h: str) -> Optional[bool]:
        if h in cache:
            return cache[h]
        try:
            r = requests.head(f'https://secure.gravatar.com/avatar/{h}?d=404&s=80', timeout=timeout,
                              allow_redirects=True)
            val = True if r.status_code == 200 else (False if r.status_code == 404 else None)
        except Exception:
            val = None
        cache[h] = val
        return val

    return check


_default_checker = None


def extract_page_structure_signals(soup: BeautifulSoup, json_ld_entries=None,
                                   gravatar_checker: Any = 'default') -> Dict[str, Any]:
    global _default_checker
    if gravatar_checker == 'default':
        if _default_checker is None:
            _default_checker = make_gravatar_checker()
        gravatar_checker = _default_checker
    try:
        if json_ld_entries is None:
            json_ld_entries = []
            for script in soup.find_all('script', type='application/ld+json'):
                try:
                    parsed = json.loads(script.string or '')
                    json_ld_entries.append(('', parsed if isinstance(parsed, list) else [parsed], True))
                except (json.JSONDecodeError, TypeError):
                    continue
        return {
            'version': SIGNALS_VERSION,
            'heading_outline': extract_heading_outline(soup),
            'author_boxes': extract_author_boxes(soup, gravatar_checker),
            'bylines': extract_bylines(soup),
            'schema': analyze_schema(flatten_jsonld(json_ld_entries)),
            'inline_schema': extract_inline_schema(soup),
            # WordPress post/page markers ("single-post", "page", "page-id-N", ...): article_page_decision reads them.
            'body_classes': [str(c) for c in ((soup.body.get('class') if soup.body else None) or [])],
        }
    except Exception as e:  # never break a crawl
        return {'version': SIGNALS_VERSION, 'error': str(e)}
