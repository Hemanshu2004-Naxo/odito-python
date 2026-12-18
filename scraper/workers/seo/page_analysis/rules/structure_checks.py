"""
Pure checks behind the versioned author / heading / schema-type rules (rules 2026-12-10.1).

They read `page_structure_signals` (scraper/shared/page_structure_signals.py) and return plain
decisions, so the same fixtures can drive these tests and the Node fix engine's tests
(shared fixtures: odito_backend/src/modules/author_schema_fix/__fixtures__/).

Rule of thumb from the approved spec: a fix is accepted only when the VISIBLE page changed.
Schema alone never passes the author checks.
"""

import re
from typing import Any, Dict, List, Optional, Tuple

BIO_MIN_CHARS = 40
BIO_MIN_WORDS = 6

PLACEHOLDER_NAMES = {
    'admin', 'administrator', 'user', 'author', 'editor', 'test', 'tester', 'guest', 'webmaster',
    'root', 'wordpress', 'wpadmin', 'site admin', 'staff', 'team', 'anonymous', 'unknown', 'demo',
    'default', 'contributor', 'writer', 'blogger', 'owner', 'superadmin', 'manager',
}
_PREFIXES = r'(dr|prof|professor|mr|mrs|ms|mx|miss|eng|sir|dame)\.?'
_SUFFIXES = {'phd', 'ph.d', 'ph.d.', 'md', 'm.d', 'm.d.', 'mba', 'msc', 'bsc', 'ma', 'ba', 'dds',
             'jr', 'jr.', 'sr', 'sr.', 'esq', 'esq.', 'cpa', 'rn', 'dmd', 'do', 'mph', 'llb', 'llm'}


def normalize_person_name(name: Optional[str]) -> str:
    """Lowercase, no "By", no honorific prefix/suffix, no ", job title" / "- job title" tail."""
    s = re.sub(r'\s+', ' ', (name or '')).strip()
    s = re.sub(r'^(by|written by|posted by|author:?)\s+', '', s, flags=re.I)
    # Tail after a comma, en/em dash, or " - " is a title/credential ("Jane Smith, SEO Manager").
    s = re.split(r'\s*,\s*|\s+[-–—|]\s+', s)[0]
    words = s.split(' ')
    while words and re.fullmatch(_PREFIXES, words[0], flags=re.I):
        words = words[1:]
    while words and words[-1].lower().strip(',') in _SUFFIXES:
        words = words[:-1]
    return ' '.join(words).lower().strip(' .')


def is_placeholder_name(name: str, site_names: List[str] = ()) -> Tuple[bool, Optional[str]]:
    """(True, reason) when the name is not a person's real name."""
    raw = (name or '').strip()
    n = normalize_person_name(raw)
    if not n:
        return True, 'empty'
    if '@' in raw and re.search(r'\S+@\S+\.\S+', raw):
        return True, 'email'
    if n in PLACEHOLDER_NAMES:
        return True, 'placeholder'
    if any(n == normalize_person_name(s) for s in site_names or []):
        return True, 'site_name'
    return False, None


def names_match(a: Optional[str], b: Optional[str]) -> bool:
    na, nb = normalize_person_name(a), normalize_person_name(b)
    return bool(na) and na == nb


def visible_author_box(signals: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    boxes = [b for b in (signals.get('author_boxes') or []) if not b.get('hidden')]
    return boxes[0] if boxes else None


# WordPress prints these on <body>: single posts get "single-post", pages "page page-id-N", the posts index
# "blog", archives "archive" / "category" / "tag" / "author" / "date", WooCommerce shop pages "woocommerce-shop".
_WP_NOT_POST_CLASSES = {'page', 'home', 'blog', 'archive', 'category', 'tag', 'author', 'date', 'search',
                        'error404', 'post-type-archive', 'woocommerce-shop', 'single-product', 'tax-product_cat'}
# Page types (shared/page_type_detector.py) that are never a single article. "blog" is the blog index.
_NOT_ARTICLE_PAGE_TYPES = {'homepage', 'service', 'product', 'collection', 'faq', 'about', 'contact', 'pricing',
                           'legal', 'listing', 'blog', 'location'}
_BODY_CLASS_RE = re.compile(r'<body\b[^>]*\bclass\s*=\s*["\']([^"\']*)["\']', re.I)


def body_classes_of(signals: Dict[str, Any], normalized: Dict[str, Any]) -> List[str]:
    """<body> class tokens: from the signals when the crawler stored them, else from the stored raw HTML."""
    found = signals.get('body_classes')
    if isinstance(found, list):
        return [str(c).lower() for c in found]
    m = _BODY_CLASS_RE.search(normalized.get('raw_html') or '')
    return m.group(1).lower().split() if m else []


def wordpress_post_decision(signals: Dict[str, Any], normalized: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """What WordPress itself says through <body> classes: {is_article, reason}, or None when the page has no
    WordPress post/page markers. Rank Math and Yoast put og:type "article" (and Article schema) on ordinary
    Pages, so on WordPress these classes outrank both. Shared by the author rules and ArticleSchemaRule."""
    classes = set(body_classes_of(signals, normalized))
    if 'single-post' in classes:
        return {'is_article': True, 'reason': 'WordPress marks it as a single post (body class "single-post")'}
    wp_not_post = sorted(classes & _WP_NOT_POST_CLASSES) or sorted(c for c in classes if c.startswith('page-id-'))
    if wp_not_post:
        return {'is_article': False, 'reason': f'WordPress marks it as not a post (body class "{wp_not_post[0]}")'}
    return None


def article_page_decision(signals: Dict[str, Any], normalized: Dict[str, Any], page_type: str = '') -> Dict[str, Any]:
    """Is this page a single article/blog post (where author checks belong)? Returns {is_article, reason}.

    1. WordPress body classes decide when present: "single-post" = a post; "page", "home", "blog",
       archives, shop = not a post. (Rank Math and Yoast add Article schema and og:type "article" to
       every page, so neither signal alone means "post" on WordPress.)
    2. Otherwise a detected page type that is never an article (service, legal, contact, homepage,
       blog index, ...) = not a post.
    3. Otherwise (no WordPress markers, generic page type): Article schema or og:type "article".
    """
    wp = wordpress_post_decision(signals, normalized)
    if wp is not None:
        return wp

    pt =str(page_type or normalized.get('page_type') or '').strip().lower()
    if pt in _NOT_ARTICLE_PAGE_TYPES:
        return {'is_article': False, 'reason': f'detected page type is {pt}, not an article'}
    if pt == 'article':
        return {'is_article': True, 'reason': 'detected page type is article'}

    if (signals.get('schema') or {}).get('article_count', 0) > 0:
        return {'is_article': True, 'reason': 'Article schema on a page with no other page type'}
    meta = normalized.get('meta_tags') or {}
    og = meta.get('og:type') or meta.get('og_type') or []
    og = og[0] if isinstance(og, list) and og else og
    if isinstance(og, str) and og.strip().lower() == 'article':
        return {'is_article': True, 'reason': 'og:type "article" on a page with no other page type'}
    return {'is_article': False, 'reason': 'no sign that this is an article'}


def is_article_page(signals: Dict[str, Any], normalized: Dict[str, Any], page_type: str = '') -> bool:
    return article_page_decision(signals, normalized, page_type)['is_article']


def schema_person_for(signals: Dict[str, Any], name: str) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    authors = (signals.get('schema') or {}).get('article_authors') or []
    for a in authors:
        if 'Person' in (a.get('types') or []) and names_match(a.get('name'), name):
            return a, authors
    return None, authors


def check_author_validation(signals: Dict[str, Any]) -> Dict[str, Any]:
    """author_name_bio. Pass = visible human author name + visible bio + a Person in the
    Article schema with the same name."""
    reasons: List[str] = []
    box = visible_author_box(signals)
    bylines = signals.get('bylines') or []
    visible_name = (box or {}).get('name') or (bylines[0] if bylines else '')
    site_names = (signals.get('schema') or {}).get('site_names') or []

    if not visible_name:
        reasons.append('Author name not visible on the page')
    else:
        bad, why = is_placeholder_name(visible_name, site_names)
        if bad and why == 'site_name':
            reasons.append(f'Author is the site or brand ({visible_name}), not a person')
        elif bad:
            reasons.append(f'Author name "{visible_name}" is a placeholder, not a real name')

    bio = (box or {}).get('bio') or ''
    if not box:
        reasons.append('No author box with a bio on the page')
    elif len(bio) < BIO_MIN_CHARS or len(bio.split()) < BIO_MIN_WORDS:
        reasons.append('Author bio is missing or too short')

    person, authors = schema_person_for(signals, visible_name) if visible_name else (None, [])
    if visible_name and not person:
        if not authors:
            reasons.append('No author in the Article schema')
        elif not any('Person' in (a.get('types') or []) for a in authors):
            reasons.append('Article schema author is not a Person')
        else:
            names = ', '.join(a.get('name') or '?' for a in authors)
            reasons.append(f'Schema author name ({names}) does not match the visible name ({visible_name})')

    return {'passed': not reasons, 'reasons': reasons, 'visible_name': visible_name or None,
            'has_author_box': bool(box), 'bio_length': len(bio), 'schema_person_id': (person or {}).get('id')}


def check_author_photo(signals: Dict[str, Any]) -> Dict[str, Any]:
    """author_photo. Pass = visible author box with a real photo whose alt is the author's name,
    and a Person in the Article schema with that name."""
    box = visible_author_box(signals)
    if not box:
        return {'passed': False, 'reason': 'No author box on the page', 'photo_verified': False}
    img = box.get('image')
    name = box.get('name') or ''
    if not img or not img.get('src'):
        return {'passed': False, 'reason': 'Author box has no photo', 'photo_verified': False}
    if img.get('is_default_avatar'):
        return {'passed': False, 'reason': 'Author photo is a default avatar, not a real photo', 'photo_verified': False}
    alt_norm = normalize_person_name(img.get('alt'))
    if not name or not alt_norm or normalize_person_name(name) not in alt_norm:
        return {'passed': False, 'reason': f'Author photo alt text ("{img.get("alt") or ""}") is not the author\'s name',
                'photo_verified': False}
    person, _ = schema_person_for(signals, name)
    if not person:
        return {'passed': False, 'reason': 'The author box is not matched by a Person in the Article schema',
                'photo_verified': False}
    g = img.get('gravatar')
    verified = not g or g.get('exists') is True
    return {'passed': True, 'reason': None, 'photo_verified': verified}


def _skips(levels: List[Tuple[int, int]], seed: int = 0) -> List[str]:
    errs, prev = [], seed
    for _idx, level in levels:
        if prev > 0 and level > prev + 1:
            errs.append(f'from H{prev} → H{level} (H{level - 1} missing)')
        prev = level
    return errs


def check_heading_hierarchy(signals: Dict[str, Any]) -> Dict[str, Any]:
    """heading_hierarchy_skipped. Content area only; template regions reported separately."""
    outline = [h for h in (signals.get('heading_outline') or []) if not h.get('hidden') and h.get('text')]
    content = [(h['index'], h['level']) for h in outline if h.get('region') == 'content']
    has_h1 = any(h['level'] == 1 for h in outline)
    seed = 1 if has_h1 and content and content[0][1] != 1 else 0
    content_errors = _skips(content, seed)

    template_errors = []
    for region in ('header', 'nav', 'sidebar', 'footer'):
        lv = [(h['index'], h['level']) for h in outline if h.get('region') == region]
        template_errors += [f'{region}: {e}' for e in _skips(lv)]

    return {
        'content_errors': content_errors,
        'template_errors': template_errors,
        'content_sequence': [lv for _i, lv in content],
        'content_outline': [{'index': h['index'], 'level': h['level'], 'text': h['text'][:120]}
                            for h in outline if h.get('region') == 'content'][:80],
    }


def check_invalid_schema_types(signals: Dict[str, Any], not_applicable, universal) -> List[str]:
    """invalid_schema_type. Only page-level types and WebPage.mainEntity are judged; nodes that
    other nodes reference (an article's author Person, a publisher Organization) are valid."""
    schema = signals.get('schema') or {}
    candidates = list(dict.fromkeys((schema.get('page_level_types') or []) + (schema.get('main_entity_types') or [])))
    return [t for t in candidates if t in not_applicable and t not in universal]
