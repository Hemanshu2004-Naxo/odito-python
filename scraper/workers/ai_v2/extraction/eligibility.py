"""
Extraction: page eligibility evidence.

Decides, from the stored crawl alone (no recrawl needed), whether a page can
carry content findings at all and whether it is a business-location page
for the local GEO rules. All output stored under ai_pages["eligibility"];
consumed by rules/page_type_matrix.should_skip().

  is_error_page          HTTP status outside 2xx, the crawler's own 404
                         detection, or a fetch of this URL that failed AFTER
                         the stored copy was scraped (the stored copy is stale:
                         seo_page_data keeps the last good copy of a URL that
                         now 404s).
  is_redirect            the crawl followed a redirect to another URL
                         (final_url; recorded by crawls from 2026-11 on).
  is_canonical_duplicate rel=canonical names a different URL: the page's
                         findings belong to the canonical URL, not here.
  local_role             "homepage" | "contact" | "location" | "about" | None,
                         from the URL path and page-level schema (ContactPage,
                         AboutPage, a clinic entity whose url is this page) —
                         never from title wording, and never for article pages.
                         A site-wide clinic entity in the global JSON-LD does
                         NOT make a page a location page.
"""

import re
from typing import Any
from urllib.parse import urljoin, urlparse

_ARTICLE_TYPES = {"article", "blogposting", "newsarticle", "techarticle", "scholarlyarticle", "report"}
_DATED_PERMALINK = re.compile(r"^/(?:19|20)\d{2}/\d{1,2}(?:/\d{1,2})?/[^/]+")

# Path segments (lower-case, slashes stripped) that name a business-location page.
_CONTACT_SEGMENT = re.compile(r"^(?:contact|contacts|contact-us|contactus|get-in-touch|reach-us|reach-out)$|^[\w-]+-contact(?:-us)?$|^contact-us-[\w-]+$")
_LOCATION_SEGMENT = re.compile(r"^(?:locations?|branch(?:es)?|our-clinics?|our-branches|find-us|visit-us|directions|store-locator)$")
_ABOUT_SEGMENT = re.compile(r"^(?:about|about-us|aboutus|our-story|who-we-are)$|^about-[\w-]+$")


def normalize_page_url(url: str | None, base: str | None = None) -> str:
    """Comparable form: absolute, lower-case scheme+host, no fragment, no trailing slash, &amp; decoded."""
    if not url:
        return ""
    u = str(url).strip().replace("&amp;", "&")
    if base:
        u = urljoin(base, u)
    try:
        p = urlparse(u)
    except ValueError:
        return u.rstrip("/")
    host = (p.netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = (p.path or "/").rstrip("/") or "/"
    query = f"?{p.query}" if p.query else ""
    return f"{host}{path}{query}"


def _types(schema: dict) -> set[str]:
    return {t.lower() for t in (schema.get("types_present") or []) if isinstance(t, str)}


def _segments(url: str) -> list[str]:
    try:
        path = urlparse(url).path or "/"
    except ValueError:
        return []
    return [s.lower() for s in path.split("/") if s]


def _local_role(url: str, schema: dict, is_article: bool) -> tuple[str | None, list[str]]:
    p = urlparse(url)
    segments = _segments(url)
    if not segments and not p.query:
        return "homepage", ["url:/"]
    if is_article:
        return None, ["article"]
    types = _types(schema)
    signals: list[str] = []
    last = segments[-1] if segments else ""
    if any(_CONTACT_SEGMENT.match(s) for s in segments) or "contactpage" in types:
        signals.append("url:contact" if any(_CONTACT_SEGMENT.match(s) for s in segments) else "schema:ContactPage")
        return "contact", signals
    if any(_LOCATION_SEGMENT.match(s) for s in segments):
        return "location", ["url:location"]
    page_norm = normalize_page_url(url)
    own = [e for e in (schema.get("local_businesses") or []) if normalize_page_url(e.get("url"), url) == page_norm and page_norm and segments]
    if own:
        return "location", ["schema:clinic-entity-url-is-this-page"]
    if (last and _ABOUT_SEGMENT.match(last)) or "aboutpage" in types:
        return "about", ["url:about" if last and _ABOUT_SEGMENT.match(last) else "schema:AboutPage"]
    return None, ["no-location-signal"]


def extract_eligibility(page_data: dict[str, Any], url: str, schema: dict[str, Any], technical: dict[str, Any]) -> dict[str, Any]:
    status = page_data.get("http_status_code")
    try:
        status = int(status) if status is not None else None
    except (TypeError, ValueError):
        status = None

    failure = page_data.get("crawl_failure_after_scrape") or None
    error_reason = None
    if status is not None and not 200 <= status < 300:
        error_reason = f"HTTP {status}"
    elif page_data.get("is_404_page") is True:
        error_reason = "error page (404 detected)"
    elif failure:
        code = failure.get("http_status_code")
        error_reason = f"latest fetch failed ({f'HTTP {code}' if code else failure.get('failure_type') or 'error'}) after this copy was crawled"

    final_url = page_data.get("final_url") or None
    is_redirect = bool(final_url and normalize_page_url(final_url, url) != normalize_page_url(url))

    canonical = page_data.get("canonical") or (technical or {}).get("canonical_url") or page_data.get("canonical_url") or None
    if isinstance(canonical, dict):
        canonical = canonical.get("href") or canonical.get("url")
    canonical_norm = normalize_page_url(canonical, url) if isinstance(canonical, str) and canonical.strip() else ""
    is_canonical_duplicate = bool(canonical_norm and canonical_norm != normalize_page_url(url))

    types = _types(schema)
    try:
        path = urlparse(url).path or "/"
    except ValueError:
        path = "/"
    is_article = bool(types & _ARTICLE_TYPES) or bool(_DATED_PERMALINK.match(path))
    role, role_signals = _local_role(url, schema, is_article)

    return {
        "http_status":            status,
        "is_error_page":          error_reason is not None,
        "error_reason":           error_reason,
        "final_url":              final_url,
        "is_redirect":            is_redirect,
        "canonical_url":          canonical if isinstance(canonical, str) else None,
        "is_canonical_duplicate": is_canonical_duplicate,
        "is_article":             is_article,
        "local_role":             role,
        "local_role_signals":     role_signals,
    }
