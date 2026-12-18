"""Site-level view of the Organization / local-business entity, prepared ONCE per page-analysis job.

Why this exists: OrganizationSchemaRule judged every page in isolation. The business entity of a site normally
lives on its homepage (and a few other pages), not on every gallery / appointment / content page, so a page-local
rule reported "Missing Organization or LocalBusiness schema" once per page that did not repeat it - seven findings
for what is one site-level fact (a real crawl of a hospital site: 7 of 13 pages, every one classified "Generic",
while the full ["Hospital","Organization"] entity with address, phone and hours sat on the homepage).

The registry lets the rule ask the right question: does THIS site have the entity, where, and is it a physical-
location entity? It is computed from data the crawl already stored; no network, no database access of its own.
"""

from urllib.parse import urlparse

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
        host = urlparse(url or "").netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def _path(url) -> str:
    try:
        return (urlparse(url or "").path or "/").rstrip("/") or "/"
    except ValueError:
        return "/"


def _is_root_url(url) -> bool:
    """The homepage is the root URL itself: `/?post_type=events` shares its path but is a listing, not the homepage."""
    try:
        parsed = urlparse(url or "")
    except ValueError:
        return False
    return (parsed.path or "/").rstrip("/") == "" and not parsed.query


def is_own_entity(node: dict, page_url: str) -> bool:
    """False for an entity whose own url is on another website (a partner / reviewed business)."""
    node_url = node.get("url")
    if not isinstance(node_url, str) or not node_url.startswith("http"):
        return True
    nh, ph = _host(node_url), _host(page_url)
    return not nh or not ph or nh == ph


def has_address(node: dict) -> bool:
    addr = node.get("address")
    if isinstance(addr, str):
        return bool(addr.strip())
    return isinstance(addr, dict) and any(addr.get(k) for k in ("streetAddress", "addressLocality", "postalCode"))


def canonicalized_elsewhere(page_url: str, canonical: str) -> bool:
    """True when the page declares a canonical that is a DIFFERENT page of the same site (it is a duplicate/alias)."""
    if not canonical or not isinstance(canonical, str):
        return False
    try:
        from urllib.parse import urljoin
        target = urljoin(page_url, canonical.strip())
    except ValueError:
        return False
    if _host(target) != _host(page_url):
        return False
    return _path(target) != _path(page_url)


def prepare_site_entities(pages: list, *, normalize_url=lambda u: u) -> dict:
    """
    Returns:
      {
        "entity_pages":        {normalized_url: {"id", "types", "physical", "has_address"}},
        "primary":             {"url", "id", "types", "physical", "has_address"} | None   (homepage preferred),
        "home_url":            normalized URL of the crawled homepage, or None,
        "fallback_owner":      normalized URL that stands in for the homepage when none was crawled,
        "has_address_evidence": True when ANY page publishes an address (organization or Place node),
        "conflicting_ids":     distinct @ids used by same-site entities (more than one = conflicting identity),
      }
    """
    entity_pages = {}
    ids = []
    home_url = None
    address_evidence = False
    shortest = None

    for page in pages or []:
        if not isinstance(page, dict):
            continue
        url = page.get("url")
        if not isinstance(url, str) or not url:
            continue
        norm = normalize_url(url)
        path = _path(url)
        if _is_root_url(url) and home_url is None:
            home_url = norm
        if shortest is None or len(path) < shortest[0]:
            shortest = (len(path), norm)

        for node in page.get("structured_data") or []:
            if not isinstance(node, dict) or not is_own_entity(node, url):
                continue
            types = _types_of(node)
            if satisfies_type(types, "Organization"):
                physical = satisfies_type(types, "LocalBusiness")
                info = {
                    "id": node.get("@id") if isinstance(node.get("@id"), str) else None,
                    "types": types,
                    "physical": physical,
                    "has_address": has_address(node),
                }
                prev = entity_pages.get(norm)
                if prev is not None and info["id"] and prev["id"] == info["id"]:
                    # Copies of ONE entity (same @id, e.g. Rank Math + a header snippet): a field on any copy counts.
                    info["has_address"] = info["has_address"] or prev["has_address"]
                    info["physical"] = info["physical"] or prev["physical"]
                    info["types"] = list(dict.fromkeys([*prev["types"], *info["types"]]))
                    entity_pages[norm] = info
                elif prev is None or (info["physical"] and not prev["physical"]):
                    entity_pages[norm] = info
                if info["id"] and info["id"] not in ids:
                    ids.append(info["id"])
                if info["has_address"]:
                    address_evidence = True
            elif "Place" in types and has_address(node):
                address_evidence = True

    primary = None
    if home_url and home_url in entity_pages:
        primary = {"url": home_url, **entity_pages[home_url]}
    elif entity_pages:
        best = sorted(entity_pages.items(), key=lambda kv: (not kv[1]["physical"], len(urlparse(kv[0]).path), kv[0]))[0]
        primary = {"url": best[0], **best[1]}

    return {
        "entity_pages": entity_pages,
        "primary": primary,
        "home_url": home_url,
        "fallback_owner": shortest[1] if shortest else None,
        "has_address_evidence": address_evidence,
        "conflicting_ids": ids if len(ids) > 1 else [],
    }
