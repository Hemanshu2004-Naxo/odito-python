"""
GEO — Knowledge Graph Score card rules (2 rules).

GEO-062  Google Maps Embed / directions (advisory)
GEO-063  City Mention In H1 or Opening Content

Both read extraction evidence that does not depend on LocalBusiness
detection: Maps from the page HTML, the city from the customer-confirmed
business location (falling back to the clinic schema city).
"""

from typing import Any
from ...base import BaseRule, RuleResult


class RuleGEO062MapsEmbed(BaseRule):
    RULE_ID  = "GEO-062"
    # Advisory: an embedded map is optional when visitors can get directions another way.
    HUB, CARD, SEVERITY = "geo", "knowledge_graph_score", "low"
    ISSUE_TITLE       = "Google Maps Embed Missing"
    ISSUE_DESCRIPTION = "No Google Maps embed or directions link to the business location was found on this page. A map or directions link ties the page to the business's Maps entity and helps visitors find it."
    RECOMMENDATION    = "Optional: embed a Google Maps iframe (Google Maps > Share > Embed a map) on your contact or location page, or link to Google Maps directions for your address."
    EXPECTED_IMPACT   = "low"

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        geo  = page.get("geo") or {}
        maps = geo.get("maps") or {}
        embed = bool(maps.get("embed_present", geo.get("maps_embed_present", False)))
        if embed:
            return self._pass({"maps_embed_present": True, "embed_count": maps.get("embed_count"), "embeds": maps.get("embeds", [])})
        if maps.get("directions_present"):
            return self._pass({
                "maps_embed_present": False,
                "directions_present": True,
                "directions_links":   maps.get("directions_links", []),
                "has_map":            maps.get("has_map", []),
            })
        evidence = {"maps_embed_present": False, "directions_present": False, "advisory": True}
        if maps.get("unverified_links"):
            evidence["unverified_links"] = maps["unverified_links"]
            evidence["reason"] = "Map links were found but none could be matched to the business location"
        return self._fail(evidence)


class RuleGEO063CityMention(BaseRule):
    RULE_ID  = "GEO-063"
    HUB, CARD, SEVERITY = "geo", "knowledge_graph_score", "high"
    ISSUE_TITLE       = "City Name Missing from H1 or Opening Content"
    ISSUE_DESCRIPTION = "The business's city appears in neither the H1 nor the opening content. Geographic relevance signals are weakened for local AI queries."
    RECOMMENDATION    = "Mention the city naturally in the H1 heading or in the opening paragraph of the page. One natural mention is sufficient."
    EXPECTED_IMPACT   = "high"

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        geo  = page.get("geo") or {}
        info = geo.get("city") or {}
        city = info.get("city") if isinstance(info, dict) else None
        city = city or geo.get("target_city")
        if not city:
            return self._skip("The business city could not be determined (no confirmed location and no city in the clinic schema)")

        in_h1      = bool(geo.get("city_in_h1", False))
        in_opening = bool(geo.get("city_in_first_100", False))
        evidence = {
            "city":               city,
            "city_source":        info.get("source") if isinstance(info, dict) else None,
            "in_h1":              in_h1,
            "in_opening_content": in_opening,
        }
        if in_h1 or in_opening:
            return self._pass(evidence)
        opening = geo.get("opening") or {}
        evidence["opening_source"] = opening.get("source")
        evidence["opening_preview"] = (opening.get("preview") or "")[:200]
        evidence["reason"] = f"'{city}' appears in neither the H1 nor the opening content"
        return self._fail(evidence)


RULES = [
    RuleGEO062MapsEmbed(),
    RuleGEO063CityMention(),
]
