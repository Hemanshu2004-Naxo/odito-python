"""
Extraction: language / locale signals for GEO-065 (hreflang).

hreflang only matters on a site that serves more than one language or region.
GEO-065 used to FAIL on every page without hreflang tags — on the Krishna Eye
Centre snapshot that was all 161 single-language (en-US) pages; across the dev
database, 557 stored GEO-065 issues on 11 projects while not one of 1,284
projects had a page in a second language or any hreflang tag.

  build_site_locale_context(pages)  once per job, from every page: the
                                    languages the site declares (<html lang>)
                                    and whether any page carries hreflang.
  hreflang_links(raw_html, ...)     one page's <link rel="alternate" hreflang>
                                    entries with their href, so a
                                    self-reference is judged by URL (the old
                                    check compared a tag with the page's
                                    language code instead).
"""

import re
from typing import Any
from urllib.parse import urljoin

from .eligibility import normalize_page_url

_HTML_LANG = re.compile(r"<html\b[^>]*\blang\s*=\s*[\"']([A-Za-z]{2,3}(?:[-_][A-Za-z0-9]{2,8})*)[\"']", re.IGNORECASE)
_HREFLANG_ANY = re.compile(r"<link\b[^>]*\bhreflang\s*=", re.IGNORECASE)


def primary_language(tag: Any) -> str | None:
    """"en-US" -> "en"; "x-default" / empty / malformed -> None."""
    if not isinstance(tag, str):
        return None
    t = tag.strip().lower().replace("_", "-")
    if not t or t == "x-default":
        return None
    head = t.split("-")[0]
    return head if re.fullmatch(r"[a-z]{2,3}", head) else None


def page_language(page_data: dict[str, Any]) -> str | None:
    for key in ("html_lang", "lang"):
        lang = primary_language(page_data.get(key))
        if lang:
            return lang
    m = _HTML_LANG.search((page_data.get("raw_html") or "")[:5000])
    return primary_language(m.group(1)) if m else None


def hreflang_links(raw_html: str, page_url: str = "", stored: Any = None) -> list[dict]:
    """[{"hreflang", "href"}] from <link rel="alternate" hreflang="…" href="…">, else the crawler's stored list."""
    links: list[dict] = []
    if raw_html and _HREFLANG_ANY.search(raw_html):
        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(raw_html, "lxml")
            for link in soup.find_all("link", hreflang=True):
                rel = [r.lower() for r in (link.get("rel") or [])]
                if rel and "alternate" not in rel:
                    continue
                href = (link.get("href") or "").strip()
                links.append({"hreflang": link["hreflang"].strip(), "href": urljoin(page_url, href) if href else None})
        except Exception:
            pass
    if not links and isinstance(stored, list):
        for item in stored:
            if isinstance(item, dict) and item.get("hreflang"):
                links.append({"hreflang": str(item["hreflang"]).strip(), "href": item.get("href") or item.get("url")})
    return links


def build_site_locale_context(pages: list[dict[str, Any]]) -> dict[str, Any]:
    """Languages declared across the site and whether any page uses hreflang."""
    languages: dict[str, int] = {}
    pages_with_hreflang = 0
    for p in pages or []:
        lang = page_language(p)
        if lang:
            languages[lang] = languages.get(lang, 0) + 1
        if p.get("hreflang_present") is True or p.get("hreflangs") or _HREFLANG_ANY.search(p.get("raw_html") or ""):
            pages_with_hreflang += 1
    return {
        "languages":           dict(sorted(languages.items())),
        "pages_with_hreflang": pages_with_hreflang,
        "multi_locale":        len(languages) > 1 or pages_with_hreflang > 0,
    }


def hreflang_signals(raw_html: str, page_url: str, page_data: dict[str, Any], site_locale: dict | None) -> dict[str, Any]:
    links = hreflang_links(raw_html, page_url, page_data.get("hreflangs"))
    tags = [l["hreflang"] for l in links]
    page_norm = normalize_page_url(page_url)
    self_ref = any(l.get("href") and normalize_page_url(l["href"], page_url) == page_norm for l in links)
    site = site_locale or {}
    return {
        "present":        bool(links),
        "tags":           tags,
        "count":          len(links),
        "has_self_ref":   self_ref,
        "has_x_default":  any(t.lower() == "x-default" for t in tags),
        "page_language":  page_language(page_data),
        # None = no site context available (older callers); the rule then only judges pages that carry tags.
        "site_multi_locale": site.get("multi_locale") if site else None,
        "site_languages":    list((site.get("languages") or {}).keys()) if site else [],
    }
