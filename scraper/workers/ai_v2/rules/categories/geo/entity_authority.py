"""
GEO — Entity Authority card rules (3 rules).

GEO-059  LocalBusiness Schema
GEO-060  GeoCoordinates
GEO-061  OpeningHoursSpecification

Each rule reads its own evidence from the clinic (LocalBusiness or subtype)
entities extracted per page (ai_pages.schema.local_businesses). GEO-060 and
GEO-061 SKIP when the page has no clinic entity — a missing entity is
GEO-059's finding, not a second and third one.
"""

from typing import Any
from ...base import BaseRule, RuleResult


def clinic_entities(page: dict[str, Any]) -> list[dict]:
    """The page's clinic entities. Older ai_pages docs only carry `local_business` (one entity)."""
    schema = page.get("schema") or {}
    entities = schema.get("local_businesses")
    if isinstance(entities, list):
        return [e for e in entities if isinstance(e, dict) and e.get("present", True)]
    lb = schema.get("local_business") or {}
    return [lb] if lb.get("present") else []


def entity_label(e: dict) -> str:
    types = e.get("types") or ([e.get("type")] if isinstance(e.get("type"), str) else e.get("type") or [])
    return e.get("name") or e.get("id") or "/".join(t for t in types if isinstance(t, str)) or "LocalBusiness"


def _missing_fields(e: dict) -> list[str]:
    addr = e.get("address") or {}
    return [f for f, ok in (("name", e.get("name")), ("telephone", e.get("telephone")), ("address", addr.get("complete"))) if not ok]


class RuleGEO059LocalBusinessSchema(BaseRule):
    RULE_ID  = "GEO-059"
    HUB, CARD, SEVERITY = "geo", "entity_authority", "critical"
    ISSUE_TITLE       = "LocalBusiness Schema Missing"
    ISSUE_DESCRIPTION = "No LocalBusiness schema found. AI systems and knowledge graph engines cannot identify this business as a local entity, making geographic entity association impossible."
    RECOMMENDATION    = "Add LocalBusiness schema (or a specific subtype matching your business category) with complete name, PostalAddress, telephone, and URL in JSON-LD in the <head>."
    EXPECTED_IMPACT   = "critical"

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        entities = clinic_entities(page)
        if not entities:
            return self._fail({"schema_present": False})

        complete = [e for e in entities if not _missing_fields(e)]
        if complete:
            e = complete[0]
            return self._pass({
                "schema_present":    True,
                "type":              e.get("type"),
                "name":              e.get("name"),
                "address_complete":  True,
                "telephone_present": True,
                "entity_count":      len(entities),
            })
        best = min(entities, key=lambda e: len(_missing_fields(e)))
        return self._fail({
            "schema_present": True,
            "type":           best.get("type"),
            "entity":         entity_label(best),
            "missing_fields": _missing_fields(best),
            "entity_count":   len(entities),
        })


class RuleGEO060GeoCoordinates(BaseRule):
    RULE_ID  = "GEO-060"
    HUB, CARD, SEVERITY = "geo", "entity_authority", "high"
    ISSUE_TITLE       = "GeoCoordinates Missing from LocalBusiness Schema"
    ISSUE_DESCRIPTION = "LocalBusiness schema lacks precise coordinates. Knowledge graph systems must rely on address text parsing alone, introducing entity matching ambiguity."
    RECOMMENDATION    = "Add a GeoCoordinates object inside your LocalBusiness schema with accurate latitude and longitude decimal values."
    EXPECTED_IMPACT   = "high"

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        entities = clinic_entities(page)
        if not entities:
            return self._skip("No LocalBusiness entity on this page — coordinates are not applicable")
        per_entity = [
            {"entity": entity_label(e), "geocoords_present": bool((e.get("geo") or {}).get("present")),
             "latitude": (e.get("geo") or {}).get("latitude"), "longitude": (e.get("geo") or {}).get("longitude"),
             "source": (e.get("geo") or {}).get("source")}
            for e in entities
        ]
        missing = [p["entity"] for p in per_entity if not p["geocoords_present"]]
        if not missing:
            first = per_entity[0]
            return self._pass({"geocoords_present": True, "latitude": first["latitude"], "longitude": first["longitude"], "entities": per_entity})
        return self._fail({
            "geocoords_present": len(missing) < len(per_entity),
            "entities_missing_geocoords": missing,
            "reason": f"No GeoCoordinates on {', '.join(missing)}",
            "entities": per_entity,
        })


class RuleGEO061OpeningHours(BaseRule):
    RULE_ID  = "GEO-061"
    HUB, CARD, SEVERITY = "geo", "entity_authority", "high"
    ISSUE_TITLE       = "Business Hours Not in Structured Schema"
    ISSUE_DESCRIPTION = "AI assistants cannot answer 'is this business open?' queries because opening hours are missing from the LocalBusiness schema."
    RECOMMENDATION    = "Add OpeningHoursSpecification entries (or openingHours) to your LocalBusiness schema for every operating day, using ISO 8601 time format (HH:MM)."
    EXPECTED_IMPACT   = "high"

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        entities = clinic_entities(page)
        if not entities:
            return self._skip("No LocalBusiness entity on this page — opening hours are not applicable")
        per_entity = [
            {"entity": entity_label(e), "hours_present": bool((e.get("opening_hours") or {}).get("present")),
             "entry_count": int((e.get("opening_hours") or {}).get("count") or 0),
             "source": (e.get("opening_hours") or {}).get("source")}
            for e in entities
        ]
        missing = [p["entity"] for p in per_entity if not p["hours_present"]]
        if not missing:
            return self._pass({"hours_present": True, "entry_count": sum(p["entry_count"] for p in per_entity), "entities": per_entity})
        return self._fail({
            "hours_present": len(missing) < len(per_entity),
            "entities_missing_hours": missing,
            "reason": f"No opening hours on {', '.join(missing)}",
            "entities": per_entity,
        })


RULES = [
    RuleGEO059LocalBusinessSchema(),
    RuleGEO060GeoCoordinates(),
    RuleGEO061OpeningHours(),
]
