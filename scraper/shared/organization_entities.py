"""Which Organization entities a page publishes, who prints each one, and what they lack.

ONE function for the SEO audit (the crawler stores its result as `organization_entities` on every page; the
OrganizationSchemaRule judges from it) and for the Node fix engine (POST /api/organization-entities runs it on the live
page, cache-bypassed). So the audit and the AI agent can never disagree about the same HTML.

Rules:
  - every <script type="application/ld+json"> block, every @graph item, nested arrays; microdata itemtype as a fallback
  - Organization AND its schema.org subtypes (LocalBusiness, ProfessionalService, Hospital, Corporation, ...) count
  - a node typed Person is a PERSON, never an Organization, even when it also says Organization: Rank Math in "Person"
    mode prints {"@type": ["Person", "Organization"], "@id": ".../#person"}
  - the source of each entity comes from the script tag that printed it (class / id), never from a guess about @id:
      rank-math-schema -> rank_math, yoast-schema-graph -> yoast, aioseo-schema -> aioseo, odito-* -> odito,
      anything else -> other (theme, a header-code snippet, another plugin), microdata -> microdata
  - status: missing (no Organization entity), incomplete (an entity lacks a required or recommended field), ok
    required: name, url   recommended: logo, address   (sameAs has its own rule)
"""
import json
from typing import Any, Dict, List, Optional

from bs4 import BeautifulSoup

try:  # the schema.org hierarchy (subtypes); same table the AI-visibility rules use
    from scraper.workers.ai_v2.rules.schema_hierarchy import satisfies_type
except Exception:  # pragma: no cover - import path differs when run from inside scraper/
    from workers.ai_v2.rules.schema_hierarchy import satisfies_type  # type: ignore

REQUIRED_FIELDS = ("name", "url")
RECOMMENDED_FIELDS = ("logo", "address")
SOURCE_LABELS = {
    "rank_math": "Rank Math",
    "yoast": "Yoast SEO",
    "aioseo": "All in One SEO",
    "odito": "Odito",
    "other": "the theme or a code snippet",
    "microdata": "microdata in the page HTML",
    "unknown": "an unknown source",
}


def _types(node: Any) -> List[str]:
    raw = node.get("@type") if isinstance(node, dict) else None
    items = raw if isinstance(raw, list) else [raw]
    return [t.strip() for t in items if isinstance(t, str) and t.strip()]


def is_person(types: List[str]) -> bool:
    return any(t.lower() == "person" for t in types)


def is_organization(types: List[str]) -> bool:
    """Organization or a subtype, and NOT a Person (a Person+Organization node is a person)."""
    return bool(types) and not is_person(types) and satisfies_type(types, "Organization")


def source_of_script(script) -> str:
    cls = " ".join(script.get("class") or []) if hasattr(script, "get") else ""
    sid = (script.get("id") or "") if hasattr(script, "get") else ""
    tag = f"{cls} {sid}".lower()
    if "rank-math" in tag:
        return "rank_math"
    if "yoast" in tag:
        return "yoast"
    if "aioseo" in tag:
        return "aioseo"
    if "odito" in tag:
        return "odito"
    return "other"


def _walk(value: Any, out: List[dict], depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(value, list):
        for item in value:
            _walk(item, out, depth + 1)
    elif isinstance(value, dict):
        if value.get("@type"):
            out.append(value)
        graph = value.get("@graph")
        if graph is not None:
            _walk(graph, out, depth + 1)


def _has(node: dict, field: str) -> bool:
    v = node.get(field)
    if field == "address":
        if isinstance(v, dict):
            return bool(str(v.get("streetAddress") or "").strip() or str(v.get("addressLocality") or "").strip())
        if isinstance(v, list):
            return any(_has({"address": x}, "address") for x in v)
        return isinstance(v, str) and bool(v.strip())
    if field == "logo":
        if isinstance(v, dict):
            return bool(v.get("url") or v.get("@id") or v.get("contentUrl"))
        return bool(v)
    return bool(v) if not isinstance(v, str) else bool(v.strip())


def _logo_url(v: Any) -> Optional[str]:
    if isinstance(v, str):
        return v.strip() or None
    if isinstance(v, dict):
        for k in ("url", "contentUrl", "@id"):
            if isinstance(v.get(k), str) and v.get(k).strip():
                return v.get(k).strip()
    return None


def _address_value(v: Any) -> Optional[Dict[str, str]]:
    if isinstance(v, list):
        v = next((x for x in v if isinstance(x, dict)), None)
    if not isinstance(v, dict):
        return None
    keys = ("streetAddress", "addressLocality", "addressRegion", "postalCode", "addressCountry")
    out = {}
    for k in keys:
        x = v.get(k)
        if isinstance(x, dict):
            x = x.get("name")
        if isinstance(x, (str, int)) and str(x).strip():
            out[k] = str(x).strip()
    return out or None


def _entity(node: dict, source: str) -> Dict[str, Any]:
    types = _types(node)
    return {
        "id": node.get("@id") if isinstance(node.get("@id"), str) else None,
        "types": types,
        "source": source,
        "name": node.get("name") if isinstance(node.get("name"), str) else None,
        "missing_required": [f for f in REQUIRED_FIELDS if not _has(node, f)],
        "missing_recommended": [f for f in RECOMMENDED_FIELDS if not _has(node, f)],
        "has_telephone": _has(node, "telephone"),
        # The values the page shows (what a fix verifies against): name, url, logo URL, structured address.
        "values": {
            "name": node.get("name") if isinstance(node.get("name"), str) else None,
            "url": node.get("url") if isinstance(node.get("url"), str) else None,
            "logo": _logo_url(node.get("logo")),
            "address": _address_value(node.get("address")),
        },
    }


def assess_nodes(sourced_nodes: List[tuple]) -> Dict[str, Any]:
    """[(node, source)] -> the assessment. The crawler, the audit rule and the API all end here."""
    organizations: List[Dict[str, Any]] = []
    persons: List[Dict[str, Any]] = []
    for node, source in sourced_nodes:
        if not isinstance(node, dict):
            continue
        types = _types(node)
        if is_person(types):
            persons.append(_entity(node, source))
        elif is_organization(types):
            organizations.append(_entity(node, source))

    # Nodes with the same @id are ONE entity (JSON-LD merges them); fields present on any copy count.
    merged: Dict[str, Dict[str, Any]] = {}
    for ent in organizations:
        key = ent["id"] or f"__anon_{len(merged)}"
        if key in merged:
            m = merged[key]
            m["missing_required"] = [f for f in m["missing_required"] if f in ent["missing_required"]]
            m["missing_recommended"] = [f for f in m["missing_recommended"] if f in ent["missing_recommended"]]
            m["sources"] = sorted(set(m["sources"]) | {ent["source"]})
            m["types"] = list(dict.fromkeys(m["types"] + ent["types"]))
            m["values"] = {k: m["values"].get(k) or ent["values"].get(k) for k in m["values"]}
        else:
            merged[key] = {**ent, "sources": [ent["source"]]}
    entities = list(merged.values())

    # The primary entity: a LocalBusiness subtype first (the most specific claim), else the first one.
    primary = next((e for e in entities if satisfies_type(e["types"], "LocalBusiness")), None) or (entities[0] if entities else None)
    if primary is None:
        status = "missing"
    elif primary["missing_required"] or primary["missing_recommended"]:
        status = "incomplete"
    else:
        status = "ok"
    seo_person = next((p for p in persons if p["source"] in ("rank_math", "yoast", "aioseo")), None)
    return {
        "status": status,
        "primary": primary,
        "organizations": entities,
        "persons": persons,
        "duplicate": len(entities) > 1,
        "seo_plugin_person": seo_person["source"] if seo_person else None,
        "missing_required": primary["missing_required"] if primary else [],
        "missing_recommended": primary["missing_recommended"] if primary else [],
    }


def sourced_nodes_from_soup(soup: BeautifulSoup) -> List[tuple]:
    out: List[tuple] = []
    for script in soup.find_all("script", type="application/ld+json"):
        content = (script.string or script.get_text() or "").strip()
        if not content:
            continue
        try:
            parsed = json.loads(content)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        nodes: List[dict] = []
        _walk(parsed, nodes)
        source = source_of_script(script)
        out.extend((n, source) for n in nodes)
    # Microdata fallback (themes that mark up the footer with itemscope Organization).
    for el in soup.find_all(attrs={"itemtype": True}):
        itemtype = str(el.get("itemtype") or "")
        name = itemtype.rstrip("/").rsplit("/", 1)[-1]
        if not name:
            continue
        node: Dict[str, Any] = {"@type": name}
        for prop in ("name", "url", "logo", "address", "telephone"):
            found = el.find(attrs={"itemprop": prop})
            if found is not None:
                node[prop] = found.get("content") or found.get("href") or found.get("src") or found.get_text(" ", strip=True)
        out.append((node, "microdata"))
    return out


def detect_organization_entities(html_or_soup: Any) -> Dict[str, Any]:
    soup = html_or_soup if isinstance(html_or_soup, BeautifulSoup) else BeautifulSoup(str(html_or_soup or ""), "lxml")
    return assess_nodes(sourced_nodes_from_soup(soup))


def assess_structured_data(structured_data: List[dict], source: str = "unknown") -> Dict[str, Any]:
    """For pages crawled before sources were recorded: same rules, source 'unknown'."""
    nodes: List[dict] = []
    _walk(structured_data or [], nodes)
    return assess_nodes([(n, source) for n in nodes])


def source_label(source: Optional[str]) -> str:
    return SOURCE_LABELS.get(source or "unknown", SOURCE_LABELS["unknown"])
