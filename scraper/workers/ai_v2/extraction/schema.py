"""
Extraction: Schema.org signals.

Parses the structured_data list from seo_page_data / seo_ai_visibility
and extracts the schema types V2 rules need.

All output stored under ai_pages["schema"].

LocalBusiness ("clinic entity") extraction
------------------------------------------
- A node is a clinic entity when ANY of its @type values is LocalBusiness or a
  subtype per rules/schema_hierarchy.py (so ["Hospital", "Organization"]
  qualifies), or it is the "Optometric" compatibility alias carrying business
  properties (see is_clinic_node). The old
  hard-coded 13-subtype list missed both and reported every page of a hospital
  site as "LocalBusiness Schema Missing".
- @graph containers are flattened (recursively) and same-document @id
  references are resolved, so Organization.location -> {"@id": "#place"} ->
  Place.geo yields that entity's coordinates.
- Every clinic entity is summarised separately in `local_businesses` (values
  stay attached to the entity they came from). `local_business` keeps its
  original contract and is the most complete entity (document order breaks
  ties).
- Hours come from openingHoursSpecification or openingHours (string form).
"""

from typing import Any

from ..rules.schema_hierarchy import satisfies_type


# ── JSON-LD normalisation helpers (also used by extractor.py's raw-HTML fallback) ──

def flatten_jsonld(items: Any) -> list[dict]:
    """Return every node in `items` as a flat list, expanding @graph containers.

    A container ({"@context": ..., "@graph": [...]}) contributes its graph
    nodes; it is itself kept only when it also carries an @type. Nested lists
    are expanded. Non-dict values are dropped. Idempotent.
    """
    out: list[dict] = []

    def walk(node: Any) -> None:
        if isinstance(node, list):
            for n in node:
                walk(n)
            return
        if not isinstance(node, dict):
            return
        graph = node.get("@graph")
        if graph is not None:
            if node.get("@type"):
                out.append({k: v for k, v in node.items() if k != "@graph"})
            walk(graph)
            return
        out.append(node)

    walk(items)
    return out


def _types_of(node: Any) -> list[str]:
    if not isinstance(node, dict):
        return []
    t = node.get("@type")
    if isinstance(t, list):
        return [x for x in t if isinstance(x, str) and x]
    return [t] if isinstance(t, str) and t else []


def _index_by_id(nodes: list[dict]) -> dict[str, dict]:
    """@id -> node. When the same @id appears twice, the first node wins and later copies only fill missing keys."""
    index: dict[str, dict] = {}
    for node in nodes:
        nid = node.get("@id")
        if not isinstance(nid, str) or not nid.strip():
            continue
        if nid in index:
            merged = index[nid]
            for k, v in node.items():
                merged.setdefault(k, v)
        else:
            index[nid] = dict(node)
    return index


def _deref(value: Any, index: dict[str, dict]) -> Any:
    """Resolve a bare {"@id": ...} reference to the node it names (same document only)."""
    if isinstance(value, dict):
        nid = value.get("@id")
        if isinstance(nid, str) and nid in index and len([k for k in value if k not in ("@id", "@type")]) == 0:
            return index[nid]
    return value


def _as_list(value: Any) -> list:
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _parse_coord(value: Any, limit: float) -> float | None:
    try:
        f = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if f != f or abs(f) > limit:  # NaN / out of range
        return None
    return f


def _geo_of(node: dict, index: dict[str, dict]) -> dict:
    """Coordinates from node.geo, else from node.location -> Place.geo (references resolved)."""
    candidates: list[tuple[Any, str]] = [(g, "geo") for g in _as_list(node.get("geo"))]
    for loc in _as_list(node.get("location")):
        loc = _deref(loc, index)
        if isinstance(loc, dict):
            candidates += [(g, "location.geo") for g in _as_list(loc.get("geo"))]
    for raw, source in candidates:
        g = _deref(raw, index)
        if not isinstance(g, dict):
            continue
        lat = _parse_coord(g.get("latitude"), 90)
        lng = _parse_coord(g.get("longitude"), 180)
        if lat is not None and lng is not None and not (lat == 0 and lng == 0):
            return {"present": True, "latitude": lat, "longitude": lng, "source": source}
    return {"present": False, "latitude": None, "longitude": None, "source": None}


def _address_of(node: dict, index: dict[str, dict]) -> dict:
    """PostalAddress from node.address, else from node.location -> Place.address."""
    raw_candidates = list(_as_list(node.get("address")))
    for loc in _as_list(node.get("location")):
        loc = _deref(loc, index)
        if isinstance(loc, dict):
            raw_candidates += _as_list(loc.get("address"))
    for raw in raw_candidates:
        a = _deref(raw, index)
        if isinstance(a, dict):
            return a
    return {}


def _hours_of(node: dict, index: dict[str, dict]) -> dict:
    """Opening hours from openingHoursSpecification (preferred) or the openingHours string form."""
    sources = [node] + [
        loc for loc in (_deref(x, index) for x in _as_list(node.get("location"))) if isinstance(loc, dict)
    ]
    for src in sources:
        specs = [s for s in (_deref(x, index) for x in _as_list(src.get("openingHoursSpecification"))) if isinstance(s, dict)]
        specs = [s for s in specs if s.get("dayOfWeek") or s.get("opens") or s.get("closes") or s.get("validFrom")]
        if specs:
            return {"present": True, "count": len(specs), "entries": specs[:7], "source": "openingHoursSpecification"}
    for src in sources:
        strings = [s.strip() for s in _as_list(src.get("openingHours")) if isinstance(s, str) and s.strip()]
        if strings:
            return {"present": True, "count": len(strings), "entries": strings[:7], "source": "openingHours"}
    return {"present": False, "count": 0, "entries": [], "source": None}


def _contact_points(node: dict, index: dict[str, dict]) -> list[dict]:
    out = []
    for cp in (_deref(x, index) for x in _as_list(node.get("contactPoint"))):
        if isinstance(cp, dict) and cp.get("telephone"):
            out.append({"telephone": str(cp.get("telephone")), "contact_type": cp.get("contactType") or None})
    return out


def _has_map_of(node: dict, index: dict[str, dict]) -> list[str]:
    urls = [u for u in _as_list(node.get("hasMap")) if isinstance(u, str)]
    for loc in _as_list(node.get("location")):
        loc = _deref(loc, index)
        if isinstance(loc, dict):
            urls += [u for u in _as_list(loc.get("hasMap")) if isinstance(u, str)]
    return urls


def _summarise_entity(node: dict, index: dict[str, dict], position: int) -> dict:
    addr = _address_of(node, index)
    same_as = _as_list(node.get("sameAs"))
    telephone = node.get("telephone")
    return {
        "present":    True,
        "id":         node.get("@id") or None,
        "type":       node.get("@type"),
        "types":      _types_of(node),
        "name":       node.get("name"),
        "telephone":  str(telephone) if telephone not in (None, "") else None,
        "url":        node.get("url"),
        "address": {
            "street":   addr.get("streetAddress"),
            "city":     addr.get("addressLocality"),
            "region":   addr.get("addressRegion"),
            "postal":   addr.get("postalCode"),
            "country":  addr.get("addressCountry") if not isinstance(addr.get("addressCountry"), dict) else addr["addressCountry"].get("name"),
            "complete": bool(addr.get("streetAddress") and addr.get("addressLocality")),
        },
        "geo":           _geo_of(node, index),
        "opening_hours": _hours_of(node, index),
        "same_as":       [s for s in same_as if isinstance(s, str) and s],
        "contact_points": _contact_points(node, index),
        "has_map":       _has_map_of(node, index),
        "position":      position,
    }


def _completeness(e: dict) -> int:
    return sum([
        bool(e["name"]), bool(e["telephone"]), bool(e["address"]["complete"]),
        bool(e["geo"]["present"]), bool(e["opening_hours"]["present"]),
    ])


# Compatibility alias — GEO clinic detection ONLY (not schema_hierarchy).
#
# "Optometric" is a schema.org MedicalSpecialty enumeration member
# (https://schema.org/Optometric), not a business type, so a node typed
# {"@type": "Optometric"} is invalid markup. Some WordPress schema plugins emit
# exactly that for an eye clinic, WITH full LocalBusiness properties (name,
# telephone, PostalAddress, GeoCoordinates, openingHoursSpecification) — the
# stored Krishna Eye Centre crawl does. For the GEO local rules we read such a
# node as a clinic so its real NAP/coordinates/hours are evaluated instead of
# reported missing, but only when it carries a business property.
#
# Deliberately NOT added to schema_hierarchy._PARENT: the on-page Organization
# rules (seo/page_analysis/site_entities.py) treat a bare Optometric node as
# "not an entity" and assert satisfies_type(["Optometric"], "Organization") is
# False (test_organization_scope.py). Organization detection here keeps that
# meaning too (Optometric does not satisfy Organization).
_COMPAT_CLINIC_TYPES = frozenset({"optometric"})
_BUSINESS_PROPERTIES = ("address", "telephone", "geo", "openingHoursSpecification", "openingHours")


def is_clinic_node(node: dict) -> bool:
    types = _types_of(node)
    if satisfies_type(types, "LocalBusiness"):
        return True
    return any(t.lower() in _COMPAT_CLINIC_TYPES for t in types) and any(node.get(p) for p in _BUSINESS_PROPERTIES)


def extract_local_businesses(nodes: list[dict]) -> list[dict]:
    """Every clinic node (LocalBusiness or subtype, or the compat alias), summarised, in document order (one per @id)."""
    index = _index_by_id(nodes)
    seen_ids: set[str] = set()
    out: list[dict] = []
    for pos, node in enumerate(nodes):
        if not is_clinic_node(index.get(node.get("@id"), node) if isinstance(node.get("@id"), str) and node.get("@id") else node):
            continue
        nid = node.get("@id")
        if isinstance(nid, str) and nid.strip():
            if nid in seen_ids:
                continue
            seen_ids.add(nid)
            node = index.get(nid, node)
        out.append(_summarise_entity(node, index, pos))
    return out


def _find_types(structured_data: list, *types: str) -> list[dict]:
    """Return all schema items whose @type matches any of the requested types (case-insensitive).
    Non-dict items in structured_data are silently skipped."""
    needle = {t.lower() for t in types}
    result = []
    for item in structured_data:
        if not isinstance(item, dict):
            continue
        raw_type = item.get("@type", "")
        variants = raw_type if isinstance(raw_type, list) else [raw_type]
        if any(isinstance(v, str) and v.lower() in needle for v in variants):
            result.append(item)
    return result


def _first(structured_data: list, *types: str) -> dict | None:
    hits = _find_types(structured_data, *types)
    return hits[0] if hits else None


def extract_schema(page_data: dict[str, Any]) -> dict[str, Any]:
    """
    Extract schema signals from the page's structured data.

    Args:
        page_data: document from seo_page_data or seo_ai_visibility.

    Returns:
        Schema sub-document for ai_pages.
    """
    raw = page_data.get("structured_data", []) or []
    if isinstance(raw, str):
        import json
        try:
            raw = json.loads(raw)
        except Exception:
            raw = []
    if not isinstance(raw, (list, dict)):
        raw = []
    raw = flatten_jsonld(raw)

    types_present = []
    for item in raw:
        types_present.extend(_types_of(item))

    # ── LocalBusiness (hierarchy-aware; one summary per clinic entity) ───────
    local_businesses = extract_local_businesses(raw)
    local_business = None
    if local_businesses:
        local_business = max(local_businesses, key=lambda e: (_completeness(e), -e["position"]))

    # ── Organization ─────────────────────────────────────────────────────────
    org = _first(raw, "Organization", "Corporation", "NGO", "GovernmentOrganization")
    if org is None:
        # A site typed only with a specific subtype (["Hospital"], "MedicalClinic", "Optician", ...)
        # still declares an Organization per the schema.org hierarchy - without this AISO-A1
        # reported "Organization Schema Missing" for it and a duplicate got recommended.
        org = next(
            (i for i in raw if isinstance(i, dict) and satisfies_type(_types_of(i), "Organization")),
            None,
        )
    organization = None
    if org:
        organization = {
            "present": True,
            "name":    org.get("name"),
            "url":     org.get("url"),
            "logo":    bool(org.get("logo")),
            "same_as": org.get("sameAs"),
        }

    # ── Author / Person ───────────────────────────────────────────────────────
    author_item = _first(raw, "Person")
    article_item = _first(raw, "Article", "BlogPosting", "NewsArticle", "WebPage")
    author = None
    if author_item:
        author = {"present": True, "name": author_item.get("name"), "source": "Person schema"}
    elif article_item and article_item.get("author"):
        a = article_item["author"]
        name = a.get("name") if isinstance(a, dict) else None
        author = {"present": True, "name": name, "source": "Article.author"}

    # ── FAQ schema ────────────────────────────────────────────────────────────
    faq_items = _find_types(raw, "FAQPage")
    faq_pairs: list[dict] = []
    for faq in faq_items:
        for entry in (faq.get("mainEntity", []) or []):
            if not isinstance(entry, dict):
                continue
            q = entry.get("name", "") or ""
            a_block = entry.get("acceptedAnswer", {}) or {}
            a = (a_block.get("text") or "") if isinstance(a_block, dict) else ""
            if q:
                faq_pairs.append({"question": q.strip(), "answer": a.strip()})

    # ── HowTo schema ──────────────────────────────────────────────────────────
    howto_item = _first(raw, "HowTo")
    howto = None
    if howto_item:
        steps = howto_item.get("step", []) or []
        howto = {
            "present":     True,
            "name":        howto_item.get("name"),
            "step_count":  len(steps),
            "steps_valid": all(
                s.get("name") and s.get("text") for s in steps
                if isinstance(s, dict)
            ),
        }

    # ── Speakable schema ──────────────────────────────────────────────────────
    # Speakable can appear as:
    #   (a) a .speakable property on any WebPage / Article / NewsArticle item
    #   (b) a standalone SpeakableSpecification item in the graph
    #
    # The old code used _first() and only passed when css_selectors was present.
    # Bugs fixed:
    #   - Now iterates ALL eligible items so the first item lacking speakable
    #     does not hide it on a second item.
    #   - Accepts xpath-only implementations (valid per schema.org spec).
    #   - Detects standalone SpeakableSpecification items.
    speakable = None

    def _extract_speakable_selectors(spk_val) -> tuple[list, list]:
        spk = spk_val if isinstance(spk_val, dict) else {}
        css_raw = spk.get("cssSelector", []) if spk else []
        xp_raw  = spk.get("xpath", [])        if spk else []
        css = (css_raw if isinstance(css_raw, list) else [css_raw]) if css_raw else []
        xp  = (xp_raw  if isinstance(xp_raw,  list) else [xp_raw])  if xp_raw  else []
        return css, xp

    for candidate in _find_types(raw, "WebPage", "Article", "NewsArticle"):
        spk_val = candidate.get("speakable")
        if not spk_val:
            continue
        css, xp = _extract_speakable_selectors(spk_val)
        if css or xp:
            speakable = {"present": True, "css_selectors": css, "xpath": xp}
            break

    if not speakable:
        for spec in _find_types(raw, "SpeakableSpecification"):
            css, xp = _extract_speakable_selectors(spec)
            if css or xp:
                speakable = {"present": True, "css_selectors": css, "xpath": xp}
                break

    return {
        "types_present":    list(set(types_present)),
        "local_business":   local_business,
        "local_businesses": local_businesses,
        "organization":     organization,
        "author":           author,
        "faq_schema_pairs": faq_pairs,
        "howto":            howto,
        "speakable":        speakable,
    }
