"""
GEO — Brand Corroboration card rules (3 rules).

GEO-065  Hreflang (multi-locale signal)
GEO-G1   NAP Consistency
GEO-G2   Entity Consistency (SameAs links)
(GEO-G3  AggregateRating — retired, see rules/retired.py)
"""

from typing import Any
from ...base import BaseRule, RuleResult
from .entity_authority import clinic_entities


class RuleGEO065Hreflang(BaseRule):
    RULE_ID  = "GEO-065"
    HUB, CARD, SEVERITY = "geo", "brand_corroboration", "low"
    ISSUE_TITLE       = "Hreflang Missing on Multi-Locale Site"
    ISSUE_DESCRIPTION = "Your site serves content in multiple languages or regions but this page lacks valid hreflang tags. AI systems and search engines cannot correctly attribute regional entity versions to geographic queries."
    RECOMMENDATION    = "Implement hreflang link elements for all language/region combinations. Include a self-referencing tag on every page and an x-default fallback. Use BCP-47 language codes (e.g. en-US, fr-FR)."
    EXPECTED_IMPACT   = "low"

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        """
        hreflang is only meaningful on a site that serves more than one language
        or region. A page without tags is judged only when the site is
        multi-locale (it declares 2+ languages in <html lang>, or some page uses
        hreflang); on a single-language site the rule SKIPS. A page that carries
        tags must reference itself (an alternate whose href is this URL).
        """
        hreflang  = (page.get("geo") or {}).get("hreflang") or {}
        present   = bool(hreflang.get("present", False))
        count     = int(hreflang.get("count", 0) or 0)
        self_ref  = bool(hreflang.get("has_self_ref", False))
        x_default = bool(hreflang.get("has_x_default", False))
        multi     = hreflang.get("site_multi_locale")
        languages = hreflang.get("site_languages") or []

        if not present:
            if multi is not True:
                return self._skip(
                    "Single-language site — hreflang is not needed"
                    + (f" (site language: {', '.join(languages)})" if languages else "")
                )
            return self._fail({
                "hreflang_present": False,
                "site_languages":   languages,
                "reason": (
                    f"This site serves {len(languages)} languages ({', '.join(languages)}) but this page has no hreflang tags"
                    if len(languages) > 1 else
                    "Other pages of this site use hreflang but this page has none"
                ),
            })

        if self_ref:
            return self._pass({
                "hreflang_present": True,
                "count": count,
                "self_reference": True,
                "x_default": x_default,
                "tags": hreflang.get("tags", [])[:5],
            })
        return self._fail({
            "hreflang_present": True,
            "count": count,
            "self_reference": False,
            "x_default": x_default,
            "tags": hreflang.get("tags", [])[:5],
            "reason": "hreflang tags are present but none points back to this page's own URL",
        })


class RuleGEOG1NAPConsistency(BaseRule):
    RULE_ID  = "GEO-G1"
    HUB, CARD, SEVERITY = "geo", "brand_corroboration", "high"
    ISSUE_TITLE       = "NAP Inconsistency — Schema and Visible Text Do Not Match"
    ISSUE_DESCRIPTION = "The business Name, Address, or Phone in structured schema does not match what appears as visible text on the page. Inconsistent NAP signals confuse knowledge graph entity resolution."
    RECOMMENDATION    = "Ensure the business name, address, and phone number in your LocalBusiness schema exactly match the visible NAP text on your contact or homepage."
    EXPECTED_IMPACT   = "high"

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        """
        Compares each clinic entity's own main telephone with the phone numbers
        visible on the page (equivalent formats such as "+91 84476 37606" and
        "8447637606" match; different numbers never do). Absent evidence on
        either side is not a mismatch: the rule SKIPS. contactPoint numbers
        (another contact role, e.g. customer support) are reported only.
        """
        geo = page.get("geo") or {}
        nap = geo.get("nap")
        if not isinstance(nap, dict):
            # Older ai_pages doc without per-entity NAP evidence: nothing comparable to judge.
            return self._skip("No comparable NAP evidence on this page")

        if not clinic_entities(page):
            return self._skip("No LocalBusiness entity on this page — NAP comparison is not applicable")
        status = nap.get("status")
        if status == "insufficient":
            if not nap.get("schema_phones"):
                return self._skip("The LocalBusiness schema declares no telephone to compare")
            return self._skip("No phone number is visible on this page to compare with the schema")

        comparisons = nap.get("comparisons") or []
        if status == "consistent":
            return self._pass({
                "nap_consistent": True,
                "phone_match":    True,
                "comparisons":    comparisons,
                "name_match":     nap.get("name_shown"),
            })

        schema_phones  = nap.get("schema_phones") or []
        visible_phones = nap.get("visible_phones") or []
        return self._fail({
            "nap_consistent": False,
            "reason": (
                f"Schema telephone {', '.join(schema_phones)} does not match the phone number(s) shown on the page: "
                f"{', '.join(visible_phones)}"
            ),
            "mismatches": [
                f"{c.get('entity')}: schema telephone {c.get('schema_value')} — page shows {', '.join(visible_phones)}"
                for c in comparisons
            ],
            "schema_phone":   schema_phones[0] if schema_phones else None,
            "schema_phones":  schema_phones,
            "visible_phones": visible_phones,
            "contact_points": nap.get("contact_points") or [],
            "comparisons":    comparisons,
        })


class RuleGEOG2EntityConsistency(BaseRule):
    RULE_ID  = "GEO-G2"
    HUB, CARD, SEVERITY = "geo", "brand_corroboration", "medium"
    ISSUE_TITLE       = "No SameAs Links Declared"
    ISSUE_DESCRIPTION = "LocalBusiness schema has no sameAs property linking to authoritative external profiles. Without these, knowledge graph systems cannot corroborate entity identity across platforms."
    RECOMMENDATION    = "Add a sameAs array to your LocalBusiness schema pointing to your Google Business Profile, Wikidata entry, and major directory profiles."
    EXPECTED_IMPACT   = "medium"

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        same_as = page.get("geo", {}).get("same_as_links", []) or []
        lb      = page.get("schema", {}).get("local_business") or {}

        if not lb.get("present", False):
            return self._fail({
                "same_as_count": 0,
                "reason": "No LocalBusiness schema — SameAs links absent",
            })

        if len(same_as) >= 1:
            return self._pass({"same_as_count": len(same_as), "examples": same_as[:3]})
        return self._fail({"same_as_count": 0, "same_as_links": []})


# GEO-G3 ("AggregateRating Schema Missing") is retired — see rules/retired.py.
# It is no longer registered, evaluated, scored or turned into an issue.

RULES = [
    RuleGEO065Hreflang(),
    RuleGEOG1NAPConsistency(),
    RuleGEOG2EntityConsistency(),
]
