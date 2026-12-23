"""
What kind of page is this, and which schema.org page type describes it?

ONE function for both sides of "Schema type doesn't match page" (issue code invalid_schema_type):
  - the audit rule        (rules/categories/schema_rules.py, on the crawled raw HTML)
  - the fix / AI Agent    (POST /api/page-structure-signals, on the live HTML -> Node rules/pageType.js)
so the audit and the agent can never disagree about a page.

How it decides (classify_page):
  1. WordPress's own <body> classes, where they are certain: a blog post, the home page, an archive, a shop page.
  2. The page's CONTENT: its H1 / title AND what the main text says. A name alone gives medium confidence at most.
  The address and the existing schema are never used to decide: a wrong schema must not prove itself right.

Unclear pages are "generic": WebPage, needs_review=True. The audit does not report those, and the fix never changes them
unless the owner picks a type.

Page text is untrusted: it is only pattern-matched here, and only fixed wording (never page text) goes into `reason`.
"""

import os
import re
from typing import Any, Dict, Iterable, List, Optional

from bs4 import BeautifulSoup

ARTICLE_FAMILY = frozenset({
    'Article', 'BlogPosting', 'NewsArticle', 'TechArticle', 'Report', 'ScholarlyArticle', 'SocialMediaPosting',
    'LiveBlogPosting', 'OpinionNewsArticle', 'AnalysisNewsArticle', 'ReportageNewsArticle',
})
_PRODUCT = frozenset({'Product', 'ProductGroup'})

LABELS = {
    'homepage': 'Home page', 'article': 'Blog post or article', 'legal': 'Policy page', 'about': 'About page',
    'contact': 'Contact page', 'service': 'Service page', 'product': 'Product page', 'collection': 'Listing page',
    'pricing': 'Pricing page', 'faq': 'FAQ page', 'generic': 'Unclear',
}

# The page node's type first; Service / Product are nodes of their own next to it.
RECOMMENDED = {
    'homepage': ['WebPage'], 'article': ['BlogPosting'], 'legal': ['WebPage'], 'about': ['AboutPage'],
    'contact': ['ContactPage'], 'service': ['WebPage', 'Service'], 'product': ['WebPage', 'Product'],
    'collection': ['CollectionPage'], 'pricing': ['WebPage'], 'faq': ['WebPage'], 'generic': ['WebPage'],
}

# Types that say the page IS something it is not. Organization, WebSite, BreadcrumbList, FAQPage, LocalBusiness and
# other supporting nodes are never listed: they can sit on any page.
WRONG_TYPES = {
    'homepage': _PRODUCT,
    'article': frozenset({'ContactPage', 'AboutPage', 'ProductGroup'}),
    'legal': ARTICLE_FAMILY | _PRODUCT | {'ContactPage', 'AboutPage'},
    'about': ARTICLE_FAMILY | _PRODUCT | {'ContactPage'},
    'contact': ARTICLE_FAMILY | _PRODUCT | {'AboutPage'},
    'service': ARTICLE_FAMILY | _PRODUCT | {'ContactPage', 'AboutPage'},
    'product': ARTICLE_FAMILY | {'ContactPage', 'AboutPage'},
    'collection': ARTICLE_FAMILY | {'ContactPage', 'AboutPage'},
    'pricing': ARTICLE_FAMILY | {'ContactPage', 'AboutPage'},
    'faq': ARTICLE_FAMILY | _PRODUCT | {'ContactPage', 'AboutPage'},
    'generic': ARTICLE_FAMILY,
}

_CHROME = ('script', 'style', 'noscript', 'template', 'svg', 'iframe', 'header', 'footer', 'nav', 'aside')
_CHROME_CSS = '.et-l--header, .et-l--footer, #main-header, #top-header, #main-footer, .site-header, .site-footer, #masthead, #colophon, [role="navigation"], .widget-area'

_ARCHIVE_CLASSES = {'blog', 'archive', 'category', 'tag', 'date', 'author', 'post-type-archive', 'woocommerce-shop', 'tax-product_cat'}

_POLICY_NAME = re.compile(
    r"\b(privacy|cookies?|refunds?|returns?|cancell?ation|exchange|delivery|shipping|warranty|guarantee|gdpr|data protection|acceptable use|fair use|payment|billing|editorial|dmca|copyright)\b[^.|]{0,40}\b(policy|policies|notice|statement)\b"
    r"|\bterms\s*(&|and|of)\s*(conditions?|service|use|sale)\b|^terms$|^disclaimer$|^legal( notice)?$|^imprint$|\b(service level|user|licen[cs]e) agreement\b", re.I)
_POLICY_BODY = [re.compile(p, re.I) for p in (
    r'\b(this|our) (\w+ ){0,3}(policy|terms|agreement)\b', r'\byou agree\b', r'\bliab(le|ility)\b', r'\beligib(le|ility)\b',
    r'\bpersonal (data|information)\b', r'\bthird[- ]part(y|ies)\b', r'\bwe reserve the right\b', r'\b(governing|applicable) law\b',
    r'\b(non-?refundable|refunds?)\b', r'\b\d+ (business |working |calendar )?days\b', r'\bshall\b', r'\bterminat(e|ion)\b',
    r'\blast (updated|revised)\b|\beffective date\b', r'\b(warranty|cancellation) (period|covers?|request)\b')]

_CONTACT_NAME = re.compile(r"^contact\b(?!\s+lens)|\bcontact us\b|\bget in touch\b|\breach (us|out)\b", re.I)
_ABOUT_STRONG_NAME = re.compile(r"^about$|\babout us\b|\bour (story|company|mission)\b|\bwho we are\b", re.I)
_ABOUT_NAME = re.compile(r"^about\s+\S", re.I)
_ABOUT_BODY = re.compile(r"\bour (mission|vision|values|story|journey)\b|\bfounded (in|by)\b|\b(meet )?(our|the) (team|founders?)\b|\bwho we are\b|\bsince (19|20)\d\d\b|\bestablished in\b", re.I)
_FAQ_NAME = re.compile(r"\bfaqs?\b|\bfrequently asked\b", re.I)
_PRICING_NAME = re.compile(r"\bpricing\b|\bplans?\b\s*(&|and)|^(our )?(plans|prices|rates|packages)$", re.I)
_LISTING_NAME = re.compile(r"^(our )?(shop|store|products?|catalog(ue)?|collections?|portfolio|blog|news|resources|case studies|articles|projects)$", re.I)

_SERVICE_NAME = re.compile(
    r"\bservices?\b|\bsolutions?\b|\bconsult(ing|ancy|ants?)\b|\bagency\b|\bdevelopment\b|\bmanagement\b|\bmarketing\b|\badvertising\b"
    r"|\bseo\b|\brepairs?\b|\binstallation\b|\bmaintenance\b|\btreatments?\b|\btraining\b|\bautomation\b|\bdesign\b", re.I)
_SERVICE_BODY = [re.compile(p, re.I) for p in (
    r"\bour (\w+[ -]){0,4}(services?|solutions?|experts?|specialists?|developers?|consultants?|process|approach)\b", r"\bservices (include|we offer|&|and pricing)\b",
    r"\bwe (offer|provide|deliver|build|design|develop|help|create|specializ|specialis)", r"\b(get|request|free) (a |an |your )?(free )?(quote|consultation|estimate|proposal|audit)\b",
    r"\bwhy choose\b", r"\b(hire|work with) (us|our)\b", r"\b(book|schedule) (a |an |your )?(free )?(call|consultation|appointment|demo)\b",
    r"\bhelps? (\w+ ){0,3}(businesses|companies|organi[sz]ations|teams|clients|brands|patients|customers)\b", r"\bour (\w+[ -]){0,3}(work|team|engineers|therapists|doctors) (can|will|combines?|helps?|supports?|handles?)\b",
    r"\bget started\b", r"\bour clients\b|\bclient success\b", r"\byour (business|company|brand|project)\b")]

_PLAN_PRICE = re.compile(r"[$€£₹]\s?\d[\d,.]*\s*/\s*(mo|month|yr|year|week|user)\b|\b(per|a) month\b", re.I)
_TESTISH = re.compile(r"\b(test|testing|demo|sample|draft|untitled|coming soon)\b|\blorem ipsum\b", re.I)
_DATE_LINE = re.compile(r"\b(published|posted|updated) (on|by)\b|\bmin(ute)?s? read\b|^by [A-Z]", re.I | re.M)

_CONTACT_TEXT = re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}|\+\d[\d ()-]{8,}\d", re.I)
_BLOG_LIST_NAME = re.compile(r"\b(blog|news|articles)$", re.I)

THIN_WORDS = 150


def _text(el) -> str:
    return re.sub(r'\s+', ' ', el.get_text(' ', strip=True)).strip() if el else ''


def _facts_of(html: str) -> Dict[str, Any]:
    """The page's name, main text and a few structural facts, without header / menu / sidebar / footer."""
    soup = BeautifulSoup(html or '', 'lxml')
    body = soup.body
    classes = {str(c).lower() for c in ((body.get('class') if body else None) or [])}
    title = soup.title.get_text(' ', strip=True) if soup.title else ''
    h1s = [_text(h) for h in soup.find_all('h1') if _text(h)]
    root = body or soup
    for el in root.select(_CHROME_CSS):
        if not el.decomposed:
            el.decompose()
    for el in root.find_all(_CHROME):
        # a <header> inside the article/main content often holds the H1 of the page: its text was read above
        if not el.decomposed:
            el.decompose()
    text = _text(root)
    segments = [s.strip() for s in re.split(r'\s+[-–—|»:]\s+|\s*\|\s*', title) if s.strip()]
    names = [n for n in ([h1s[0]] if h1s else []) + segments[:1] if n]
    return {
        'classes': classes, 'names': names, 'text': text, 'words': len(text.split()),
        'subheads': [_text(h) for h in root.find_all(['h2', 'h3'])][:40],
        'has_contact_form': any(f.find('input', attrs={'type': 'email'}) or f.find('textarea') for f in root.find_all('form')),
        # links, or a phone number / email address printed as text
        'contact_links': len(_CONTACT_TEXT.findall(text)) + len(root.select('a[href^="tel:"], a[href^="mailto:"]')),
        'cart': bool(root.select('form.cart, [name="add-to-cart"], .single_add_to_cart_button, [itemprop="price"]')),
        'cards': max(len(root.select('article')), len(root.select('li.product, .product-card'))),
        'article_parts': bool(root.select('article time[datetime], .post-meta, .entry-meta, [rel="author"]')),
    }


def _result(kind: str, confidence: str, reason: str, *, needs_review: bool = False, manual: Optional[str] = None) -> Dict[str, Any]:
    return {
        'type': kind, 'label': LABELS[kind], 'recommended': list(RECOMMENDED[kind]), 'confidence': confidence,
        'reason': reason, 'needs_review': needs_review,
        # set when Odito cannot change this page's schema at all (it only changes single posts and pages)
        'manual_reason': manual,
    }


def _hits(patterns: Iterable, text: str) -> int:
    return sum(1 for p in patterns if p.search(text))


def classify_page(html: str) -> Dict[str, Any]:
    """{type, label, recommended[], confidence: high|medium|low, reason, needs_review, manual_reason}."""
    f = _facts_of(html)
    cls, text = f['classes'], f['text']
    named = lambda rx: any(rx.search(n) for n in f['names'])  # noqa: E731

    # 1. what WordPress itself says
    if 'home' in cls:
        if 'blog' in cls:
            return _result('homepage', 'high', 'WordPress marks it as the home page, showing the latest posts.', manual='blog_index')
        return _result('homepage', 'high', 'WordPress marks it as the home page.')
    if 'single-post' in cls:
        return _result('article', 'high', 'WordPress marks it as a blog post.')
    if 'single-product' in cls:
        return _result('product', 'high', 'WooCommerce marks it as a single product.')
    if cls & _ARCHIVE_CLASSES:
        shop = bool(cls & {'woocommerce-shop', 'tax-product_cat'})
        return _result('collection', 'high', 'WordPress marks it as a shop page that lists products.' if shop else 'WordPress marks it as a page that lists posts.',
                       manual='shop_page' if shop else 'blog_index')

    # 2. name + content
    on_wordpress_page = 'page' in cls or any(c.startswith('page-id-') for c in cls)
    policy = _hits(_POLICY_BODY, text)
    if named(_POLICY_NAME):
        if policy >= 3:
            return _result('legal', 'high', 'The heading names a policy and the text sets out rules and conditions.')
        return _result('legal', 'medium', 'The heading names a policy, but the text is short or has few policy terms.', needs_review=policy == 0)

    if named(_CONTACT_NAME):
        ways = [w for w, on in (('a contact form', f['has_contact_form']), ('phone or email details', f['contact_links'] > 0)) if on]
        if ways:
            return _result('contact', 'high', f'The heading says contact and the page has {" and ".join(ways)}.')
        return _result('contact', 'medium', 'The heading says contact, but no form, phone or email was found.')

    about_body = bool(_ABOUT_BODY.search(text))
    # "About Us" as the first section heading says it too, when the main heading is a slogan ("A Digital Marketing Company ...")
    about_led = bool(f['subheads'] and re.fullmatch(r'about( us)?', f['subheads'][0], re.I)) and about_body
    if about_led or named(_ABOUT_STRONG_NAME) or (named(_ABOUT_NAME) and about_body):
        return _result('about', 'high' if about_body else 'medium',
                       'The heading and the text describe the company itself.' if about_body else 'The heading says it is about the company.')

    if named(_FAQ_NAME):
        return _result('faq', 'medium', 'The heading says these are frequently asked questions.')

    if f['cart']:
        return _result('product', 'medium', 'The page sells one product: it has a price and an add-to-cart button.', needs_review=True)

    if f['cards'] >= 3 and (named(_LISTING_NAME) or named(_BLOG_LIST_NAME)):
        blog = named(_BLOG_LIST_NAME)
        return _result('collection', 'medium', 'The page lists blog posts that link to their own pages.' if blog else 'The page is a list of items that link to their own pages.',
                       # an ordinary WordPress page that shows posts can be changed like any other page
                       manual='blog_index' if blog and not on_wordpress_page else None)

    offers = _hits(_SERVICE_BODY, text)
    sub_service = any(re.search(r'\bservices?\b', s, re.I) for s in f['subheads']) or bool(re.search(r'\bservices (&|and) pricing\b', text, re.I))
    plans = bool(_PLAN_PRICE.search(text))
    testish = named(_TESTISH) or bool(re.search(r'lorem ipsum', text, re.I))

    service_named = named(_SERVICE_NAME) or bool(f['subheads'] and _SERVICE_NAME.search(f['subheads'][0]))
    if (service_named or sub_service) and (offers >= 1 or (sub_service and plans)):
        if testish and f['words'] < THIN_WORDS * 2:
            return _result('service', 'low', 'It offers services with prices, but it is short and looks like a test page.', needs_review=True)
        if service_named and offers >= 3 and f['words'] >= THIN_WORDS:
            return _result('service', 'high', 'The heading names a service and the text offers it to customers.')
        if f['words'] < THIN_WORDS:
            return _result('service', 'medium', 'The heading names a service and the text offers it, but the page is short.')
        return _result('service', 'medium', 'The heading names a service and the text offers it, with fewer signs than usual.')

    if named(_PRICING_NAME) and plans:
        return _result('pricing', 'medium', 'The heading says pricing and the page shows plan prices.')

    # 3. a site without WordPress markers: a dated, signed text is an article
    if not on_wordpress_page and f['words'] >= 250 and f['article_parts'] and _DATE_LINE.search(text):
        return _result('article', 'medium', 'The page is a longer text with a date and an author line.')

    if testish:
        return _result('generic', 'low', 'The page looks like a test or draft page.', needs_review=True)
    return _result('generic', 'low', 'The content does not clearly show what kind of page this is.', needs_review=True)


def wrong_types_for(classification: Dict[str, Any], page_level_types: Iterable[str]) -> List[str]:
    """The page's own page-level schema types that contradict what the page is."""
    wrong = WRONG_TYPES.get(classification.get('type'), frozenset())
    return [t for t in dict.fromkeys(page_level_types or []) if t in wrong]


def shared_rule_enabled(project_id=None, env=None) -> bool:
    """Whether the audit decides page types with this module. Off by default; the fix flow always uses it.
    SCHEMA_TYPE_SHARED_RULE_PROJECTS=<project id>,<project id> turns it on for those projects only;
    SCHEMA_TYPE_SHARED_RULE=true turns it on for everyone."""
    env = os.environ if env is None else env
    if str(env.get('SCHEMA_TYPE_SHARED_RULE', 'false')).strip().lower() == 'true':
        return True
    listed = {p.strip().lower() for p in str(env.get('SCHEMA_TYPE_SHARED_RULE_PROJECTS', '')).split(',') if p.strip()}
    return project_id is not None and str(project_id).lower() in listed


def page_schema_verdict(html: str, page_level_types: Iterable[str]) -> Dict[str, Any]:
    """classify_page plus `wrong_types` (what contradicts it) and `report` (should the audit list this page?)."""
    c = classify_page(html)
    wrong = wrong_types_for(c, page_level_types)
    return {**c, 'wrong_types': wrong, 'report': bool(wrong) and c['type'] != 'generic'}
