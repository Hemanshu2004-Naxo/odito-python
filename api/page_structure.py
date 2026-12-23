"""Page structure signals for one live page (Author & Schema Auto-Fix).

POST /api/page-structure-signals
  { "url": "https://site/post/", "bypass_cache": true, "check_urls": ["https://site/author/jane/"] }

Runs the SAME extractor the SEO auditor uses (scraper/shared/page_structure_signals.py) on the page
as a visitor sees it now, so the Node fix engine plans from - and verifies against - exactly what
the auditor checks. `bypass_cache` adds a unique query parameter so page caches serve a fresh copy.
`check_urls` (max 3, e.g. author archive pages) are fetched to report whether they load and whether
they carry a noindex robots meta tag (X-Robots-Tag headers are not visible through safe_fetch).

Every URL is untrusted: fetching goes through api.safe_fetch (DNS pinning, redirect re-validation,
size cap). Gravatar existence checks send only the public hash already printed on the page.
"""

import logging
import re
import time
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode, urlparse, urlunparse, parse_qsl

from bs4 import BeautifulSoup
from fastapi import APIRouter
from pydantic import BaseModel

from api.safe_fetch import FetchError, safe_fetch_html
from scraper.shared.json_ld import parse_json_ld_entries
from scraper.shared.page_structure_signals import extract_page_structure_signals
from scraper.shared.organization_entities import detect_organization_entities, sourced_nodes_from_soup
from shared.page_schema_type import page_schema_verdict
from shared.service_facts import service_facts

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_CHECK_URLS = 3
CACHE_BUST_PARAM = "odito_verify"


class PageStructureRequest(BaseModel):
    url: str
    bypass_cache: bool = True
    check_urls: Optional[List[str]] = None


class PageStructureResponse(BaseModel):
    success: bool
    data: Optional[Dict[str, Any]] = None
    message: Optional[str] = None
    error: Optional[str] = None


def with_cache_bust(url: str, now: Optional[float] = None) -> str:
    parts = urlparse(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != CACHE_BUST_PARAM]
    query.append((CACHE_BUST_PARAM, str(int((now or time.time()) * 1000))))
    return urlunparse(parts._replace(query=urlencode(query)))


def json_ld_entries(soup: BeautifulSoup) -> List[tuple]:
    return parse_json_ld_entries(soup)


def schema_sources(soup: BeautifulSoup) -> List[Dict[str, Any]]:
    """Who prints each schema node: rank_math | yoast | aioseo | odito | other (theme or snippet) | microdata."""
    out = []
    for node, source in sourced_nodes_from_soup(soup):
        types = node.get("@type")
        types = [t for t in (types if isinstance(types, list) else [types]) if isinstance(t, str)]
        if types:
            out.append({"id": node.get("@id") if isinstance(node.get("@id"), str) else None, "types": types, "source": source})
    return out[:200]


def analyze_html(html: str, *, gravatar_checker: Any = "default") -> Dict[str, Any]:
    soup = BeautifulSoup(html, "lxml")
    entries = json_ld_entries(soup)
    nodes: List[dict] = []
    for _raw, schemas, ok in entries:
        if ok:
            nodes.extend(s for s in schemas if isinstance(s, dict))
    meta = soup.find("meta", attrs={"name": re.compile(r"^description$", re.I)})
    robots = soup.find("meta", attrs={"name": re.compile(r"^robots$", re.I)})
    canonical = soup.find("link", rel="canonical")
    signals = extract_page_structure_signals(soup, entries, gravatar_checker=gravatar_checker)
    schema = signals.get("schema") or {}
    h1 = soup.find("h1")
    # What the page is and which of its own schema types contradict that: the SAME function the audit rule uses.
    page_type = page_schema_verdict(html, (schema.get("page_level_types") or []) + (schema.get("main_entity_types") or []))
    return {
        "signals": signals,
        "page_type": page_type,
        # a service page's own words about its service (name, description, area), for the Service schema node
        "service": service_facts(html) if page_type["type"] == "service" else None,
        "schema_sources": schema_sources(soup),
        "h1": re.sub(r"\s+", " ", h1.get_text(" ", strip=True))[:200] if h1 else None,
        "graph": nodes,
        "invalid_json_ld_blocks": sum(1 for _r, _s, ok in entries if not ok),
        "meta_description": (meta.get("content") or "").strip() if meta else None,
        "robots": (robots.get("content") or "").strip().lower() if robots else None,
        "canonical": canonical.get("href") if canonical else None,
        "title": soup.title.get_text(strip=True) if soup.title else None,
    }


async def check_url(url: str, fetch: Callable = safe_fetch_html) -> Dict[str, Any]:
    try:
        html = await fetch(url)
    except FetchError as e:
        return {"url": url, "ok": False, "indexable": None, "error": e.code, "message": e.message}
    soup = BeautifulSoup(html, "lxml")
    robots = soup.find("meta", attrs={"name": re.compile(r"^robots$", re.I)})
    content = (robots.get("content") or "").lower() if robots else ""
    return {"url": url, "ok": True, "indexable": "noindex" not in content, "robots": content or None}


async def collect(req: PageStructureRequest, fetch: Callable = safe_fetch_html, gravatar_checker: Any = "default") -> Dict[str, Any]:
    target = with_cache_bust(req.url) if req.bypass_cache else req.url
    html = await fetch(target)
    data = analyze_html(html, gravatar_checker=gravatar_checker)
    data["url"] = req.url
    data["fetched_url"] = target
    data["checks"] = [await check_url(u, fetch) for u in (req.check_urls or [])[:MAX_CHECK_URLS]
                      if isinstance(u, str) and u.strip()]
    return data


@router.post("/api/page-structure-signals", response_model=PageStructureResponse)
async def page_structure_signals(request: PageStructureRequest):
    if not request.url or not request.url.strip():
        return PageStructureResponse(success=False, error="no_url", message="A page URL is required")
    try:
        return PageStructureResponse(success=True, data=await collect(request))
    except FetchError as e:
        return PageStructureResponse(success=False, error=e.code, message=e.message)
    except Exception:
        logger.exception("[PAGE_STRUCTURE] Unexpected error")
        return PageStructureResponse(success=False, error="analysis_failed", message="The page could not be analyzed")


@router.get("/api/page-type-status")
def page_type_status():
    """The backend's startup check asks this: a worker without page types answers 404. Reads no page."""
    return {"success": True, "page_types": callable(page_schema_verdict)}


class OrganizationEntitiesRequest(BaseModel):
    urls: List[str]
    bypass_cache: bool = True


MAX_ENTITY_URLS = 6


async def collect_organization_entities(req: OrganizationEntitiesRequest, fetch: Callable = safe_fetch_html) -> Dict[str, Any]:
    """The SAME detection the crawler stores for the audit (scraper/shared/organization_entities.py), on live pages."""
    pages = []
    for url in [u for u in (req.urls or []) if isinstance(u, str) and u.strip()][:MAX_ENTITY_URLS]:
        target = with_cache_bust(url) if req.bypass_cache else url
        try:
            html = await fetch(target)
        except FetchError as e:
            pages.append({"url": url, "ok": False, "error": e.code, "message": e.message})
            continue
        pages.append({"url": url, "ok": True, "fetched_url": target, **detect_organization_entities(html)})
    return {"pages": pages}


@router.post("/api/organization-entities", response_model=PageStructureResponse)
async def organization_entities(request: OrganizationEntitiesRequest):
    if not request.urls:
        return PageStructureResponse(success=False, error="no_url", message="At least one page URL is required")
    try:
        return PageStructureResponse(success=True, data=await collect_organization_entities(request))
    except Exception:
        logger.exception("[ORGANIZATION_ENTITIES] Unexpected error")
        return PageStructureResponse(success=False, error="analysis_failed", message="The pages could not be analyzed")
