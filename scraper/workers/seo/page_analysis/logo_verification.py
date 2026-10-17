"""Job-level Organization logo verification for the page-analysis worker.

The page-analysis rules are pure functions over data that is already stored; they must not
open network connections of their own. The `logo_url_returns_200` rule therefore reads a
verification result that this module prepares ONCE per job (the same way the job already
bulk-loads headless, crawl-graph and performance data and merges them into each page's rule
context), using the SSRF-safe prober that also backs the recommendation pipeline
(api.logo_verification -> api.image_probe -> api.safe_fetch: DNS-pinned connections, per-hop
redirect validation, size cap, byte-level image detection).

Anything that prevents verification (worker module unavailable, timeout, blocked
destination) leaves the logo UNVERIFIED - it never becomes a finding. Only a conclusive result
(404/410, a successful response that is not an image, a tracking-pixel-sized image) can.
"""

import asyncio
import concurrent.futures
from urllib.parse import urljoin, urlparse

MAX_LOGO_URLS_PER_JOB = 6

try:
    from scraper.workers.ai_v2.rules.schema_hierarchy import satisfies_type
except ImportError:  # pragma: no cover - alternate import root
    from workers.ai_v2.rules.schema_hierarchy import satisfies_type


def _types_of(node) -> list:
    raw = node.get("@type") if isinstance(node, dict) else None
    items = raw if isinstance(raw, list) else [raw]
    return [t for t in items if isinstance(t, str) and t.strip()]


def _host(url) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except (ValueError, AttributeError):
        return ""
    return host[4:] if host.startswith("www.") else host


def _absolute_http(ref, base):
    if not isinstance(ref, str) or not ref.strip() or any(c.isspace() for c in ref.strip()):
        return None
    try:
        resolved = urljoin(base or "", ref.strip())
        parts = urlparse(resolved)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.netloc or parts.username or parts.password:
        return None
    return resolved.split("#", 1)[0]


def own_organization(structured_data: list, page_url: str):
    """The page's own Organization entity (any subtype, string or array @type), or None.
    An entity whose url is on another site is somebody else's and is skipped."""
    for node in structured_data or []:
        if not isinstance(node, dict) or not satisfies_type(_types_of(node), "Organization"):
            continue
        node_url = node.get("url")
        if isinstance(node_url, str) and node_url.startswith("http") and _host(node_url) not in ("", _host(page_url)):
            continue
        return node
    return None


def org_logo_urls(structured_data: list, page_url: str) -> list:
    """Logo URLs the site's own Organization markup declares - string, ImageObject, or an @id
    reference to an ImageObject node. An @id is NEVER used as a URL itself ("https://x/#logo" is
    an identifier for the homepage document, not an image)."""
    org = own_organization(structured_data, page_url)
    if not org:
        return []
    logo = org.get("logo")
    urls = []
    for item in (logo if isinstance(logo, list) else [logo]):
        ref = None
        if isinstance(item, str):
            ref = item
        elif isinstance(item, dict):
            ref = item.get("url") or item.get("contentUrl")
            if not ref and item.get("@id"):
                node = next((n for n in structured_data if isinstance(n, dict) and n.get("@id") == item["@id"]), None)
                ref = (node or {}).get("url") or (node or {}).get("contentUrl")
        absolute = _absolute_http(ref, page_url)
        if absolute and absolute not in urls:
            urls.append(absolute)
    return urls


def _verify_blocking(urls: list) -> list:
    """Run the async prober to completion from this (synchronous) worker thread, in its own
    thread so it can never collide with an event loop already running here."""
    from api.logo_verification import verify_urls  # imported lazily: only the API process has it

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(verify_urls(urls))).result(timeout=120)


def prepare_logo_verification(pages: list, *, normalize_url=lambda u: u, verifier=_verify_blocking) -> dict:
    """
    Returns {"probes": {logo_url: probe_dict}, "owner": {logo_url: normalized_page_url}}.

    `owner` names the ONE page a broken logo is reported on (the homepage when it declares the
    logo, otherwise the first page that does), so a logo shared by home/about/contact produces a
    single finding rather than one per page.
    """
    owner, order = {}, []
    for page in pages or []:
        if not isinstance(page, dict):
            continue
        page_url = page.get("url") or ""
        is_home = (urlparse(page_url).path or "/") in ("", "/")
        for logo_url in org_logo_urls(page.get("structured_data") or [], page_url):
            if logo_url not in owner:
                owner[logo_url] = normalize_url(page_url)
                order.append((0 if is_home else 1, len(order), logo_url))
            elif is_home:
                owner[logo_url] = normalize_url(page_url)
    urls = [u for _, _, u in sorted(order)][:MAX_LOGO_URLS_PER_JOB]
    if not urls:
        return {"probes": {}, "owner": {}}
    try:
        results = verifier(urls)
    except (ImportError, concurrent.futures.TimeoutError, RuntimeError, OSError) as exc:
        print(f"[LOGO_VERIFICATION] skipped - verifier unavailable: {type(exc).__name__}")
        return {"probes": {}, "owner": {}}
    probes = {}
    for probe in results or []:
        data = probe.to_dict() if hasattr(probe, "to_dict") else probe
        if isinstance(data, dict) and data.get("url") in urls:
            probes[data["url"]] = data
    return {"probes": probes, "owner": {u: owner[u] for u in urls}}
