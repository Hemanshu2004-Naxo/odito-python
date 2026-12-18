"""The shared Organization detection (scraper/shared/organization_entities.py) and the audit rule that judges from it.

Fixtures are the shapes seen on real sites: Rank Math in Person mode prints {"@type": ["Person", "Organization"],
"@id": ".../#person"} (naxonify.com, 2026-12-14), a theme / header snippet prints its own Organization, Yoast prints a graph.

    python -m unittest scraper.shared.test_organization_entities -v      (from python_workers/)
"""
import json
import unittest

from bs4 import BeautifulSoup

from scraper.shared.organization_entities import (
    assess_structured_data,
    detect_organization_entities,
)
from scraper.shared.schema import extract_structured_data
from scraper.workers.seo.page_analysis.rules.categories.schema_rules import OrganizationSchemaRule
from api.page_structure import OrganizationEntitiesRequest, collect_organization_entities

HOME = "https://site.example/"


def page(*blocks):
    """HTML with one <script> per (json, class) block."""
    scripts = "".join(
        f'<script type="application/ld+json"{f" class={cls!r}" if cls else ""}>{json.dumps(data)}</script>'
        for data, cls in blocks
    )
    return f"<html><head>{scripts}</head><body><h1>Hi</h1></body></html>"


RANK_MATH_PERSON = ({"@context": "https://schema.org", "@graph": [
    {"@type": ["Person", "Organization"], "@id": "https://site.example/#person", "name": "Site"},
    {"@type": "WebSite", "@id": "https://site.example/#website", "url": "https://site.example", "publisher": {"@id": "https://site.example/#person"}},
]}, "rank-math-schema")

RANK_MATH_COMPANY_NO_ADDRESS = ({"@context": "https://schema.org", "@graph": [
    {"@type": "Organization", "@id": "https://site.example/#organization", "name": "Site Inc", "url": "https://site.example/",
     "logo": {"@type": "ImageObject", "@id": "https://site.example/#logo", "url": "https://site.example/logo.png"}},
]}, "rank-math-schema")

THEME_ORGANIZATION = ({"@context": "https://schema.org", "@graph": [
    {"@type": "ProfessionalService", "@id": "https://site.example/#organization", "name": "Site", "url": "https://site.example/",
     "logo": "https://site.example/logo.png"},
]}, None)

GRAPH_LOCAL_BUSINESS = ({"@context": "https://schema.org", "@graph": [
    {"@type": "Dentist", "@id": "https://site.example/#organization", "name": "Smile", "url": "https://site.example/",
     "logo": "https://site.example/logo.png", "address": {"@type": "PostalAddress", "streetAddress": "1 Main St", "addressLocality": "Austin"}},
]}, None)

YOAST_COMPLETE = ({"@context": "https://schema.org", "@graph": [
    {"@type": "Organization", "@id": "https://site.example/#organization", "name": "Site Inc", "url": "https://site.example/",
     "logo": {"@type": "ImageObject", "url": "https://site.example/logo.png"},
     "address": {"@type": "PostalAddress", "streetAddress": "1 Main St", "addressLocality": "Austin", "postalCode": "78701"}},
]}, "yoast-schema-graph")


class Detection(unittest.TestCase):
    def test_rank_math_person_is_missing_never_an_organization(self):
        r = detect_organization_entities(page(RANK_MATH_PERSON))
        self.assertEqual(r["status"], "missing")
        self.assertEqual(r["organizations"], [])
        self.assertEqual(r["seo_plugin_person"], "rank_math")
        self.assertEqual(r["persons"][0]["types"], ["Person", "Organization"])

    def test_rank_math_company_without_address_is_incomplete_address(self):
        r = detect_organization_entities(page(RANK_MATH_COMPANY_NO_ADDRESS))
        self.assertEqual(r["status"], "incomplete")
        self.assertEqual(r["missing_recommended"], ["address"])
        self.assertEqual(r["primary"]["source"], "rank_math")
        self.assertEqual(r["primary"]["values"]["logo"], "https://site.example/logo.png")

    def test_theme_organization_next_to_rank_math_person_is_found_with_source_theme(self):
        # naxonify.com on 2026-12-14: Rank Math (Person) + a header snippet printing ProfessionalService #organization.
        r = detect_organization_entities(page(RANK_MATH_PERSON, THEME_ORGANIZATION))
        self.assertEqual(r["status"], "incomplete")
        self.assertEqual(len(r["organizations"]), 1)
        self.assertEqual(r["primary"]["source"], "other")
        self.assertEqual(r["primary"]["types"], ["ProfessionalService"])
        self.assertEqual(r["seo_plugin_person"], "rank_math")
        self.assertFalse(r["duplicate"])

    def test_graph_local_business_subtype_counts_as_organization(self):
        r = detect_organization_entities(page(GRAPH_LOCAL_BUSINESS))
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["primary"]["types"], ["Dentist"])
        self.assertEqual(r["primary"]["values"]["address"]["addressLocality"], "Austin")

    def test_yoast_graph_with_address_is_ok(self):
        r = detect_organization_entities(page(YOAST_COMPLETE))
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["primary"]["source"], "yoast")

    def test_two_entities_are_a_duplicate_same_id_copies_are_one(self):
        other = ({"@type": "Organization", "@id": "https://site.example/#org2", "name": "X", "url": "https://site.example/"}, None)
        self.assertTrue(detect_organization_entities(page(RANK_MATH_COMPANY_NO_ADDRESS, other))["duplicate"])
        # Same @id from two scripts = one entity (JSON-LD merges them); the address on either copy counts.
        copy = ({"@type": "Organization", "@id": "https://site.example/#organization", "address": {"streetAddress": "1 Main St"}}, None)
        merged = detect_organization_entities(page(RANK_MATH_COMPANY_NO_ADDRESS, copy))
        self.assertFalse(merged["duplicate"])
        self.assertEqual(merged["status"], "ok")
        self.assertEqual(merged["primary"]["sources"], ["other", "rank_math"])

    def test_microdata_organization_is_found(self):
        html = '<div itemscope itemtype="https://schema.org/Organization"><span itemprop="name">Acme</span><a itemprop="url" href="https://acme.example/">x</a></div>'
        r = detect_organization_entities(html)
        self.assertEqual(r["primary"]["source"], "microdata")
        self.assertEqual(r["primary"]["values"]["name"], "Acme")


class AuditAndAgentAgree(unittest.TestCase):
    """The crawler stores detect_organization_entities(soup); the live API runs the same function: same HTML, same answer."""

    def _crawler(self, html):
        soup = BeautifulSoup(html, "lxml")
        seo_data = {}
        extract_structured_data(soup, seo_data)
        return seo_data["structured_data"], detect_organization_entities(soup)

    def _api(self, html):
        import asyncio

        async def fetch(_url):
            return html
        data = asyncio.run(collect_organization_entities(OrganizationEntitiesRequest(urls=[HOME]), fetch=fetch))
        out = dict(data["pages"][0])
        for k in ("url", "ok", "fetched_url"):
            out.pop(k)
        return out

    def test_same_snapshot_same_result(self):
        for blocks in [(RANK_MATH_PERSON,), (RANK_MATH_COMPANY_NO_ADDRESS,), (RANK_MATH_PERSON, THEME_ORGANIZATION), (GRAPH_LOCAL_BUSINESS,), (YOAST_COMPLETE,)]:
            html = page(*blocks)
            _sd, stored = self._crawler(html)
            self.assertEqual(stored, self._api(html))

    def _rule(self, html):
        sd, stored = self._crawler(html)
        normalized = {"url": HOME, "page_type": "homepage", "structured_data": sd, "organization_entities": stored}
        return OrganizationSchemaRule().evaluate(normalized, "64b7f3a2c9e77a0012345678", "64b7f3a2c9e77a0012345679", HOME), stored

    def test_rule_person_says_no_organization_set_to_person(self):
        issues, stored = self._rule(page(RANK_MATH_PERSON))
        self.assertEqual(stored["status"], "missing")
        self.assertEqual(len(issues), 1)
        self.assertEqual(issues[0]["issue_message"], "No Organization schema (Rank Math is set to Person)")
        self.assertEqual(issues[0]["context"]["organization"]["status"], "missing")

    def test_rule_theme_entity_incomplete_names_its_source(self):
        issues, stored = self._rule(page(RANK_MATH_PERSON, THEME_ORGANIZATION))
        self.assertEqual(stored["status"], "incomplete")
        self.assertEqual(len(issues), 1)
        issue = issues[0]
        self.assertEqual(issue["issue_message"], "Organization schema missing recommended field: address")
        self.assertEqual(issue["severity"], "low")
        org = issue["context"]["organization"]
        self.assertEqual((org["source"], org["missing"], org["seo_plugin_person"]), ("other", ["address"], "rank_math"))
        self.assertEqual(issue["context"]["priority"], "recommended")

    def test_rule_ok_when_detection_ok(self):
        issues, stored = self._rule(page(YOAST_COMPLETE))
        self.assertEqual(stored["status"], "ok")
        self.assertEqual([i["issue_message"] for i in issues], [])

    def test_rule_rank_math_and_snippet_share_one_id_name_both(self):
        # naxonify.com after the switch to Company: Rank Math and a header snippet print the same @id = ONE entity.
        issues, stored = self._rule(page(RANK_MATH_COMPANY_NO_ADDRESS, THEME_ORGANIZATION))
        self.assertEqual((stored["status"], len(stored["organizations"]), stored["duplicate"]), ("incomplete", 1, False))
        org = issues[0]["context"]["organization"]
        self.assertEqual(sorted(org["sources"]), ["other", "rank_math"])
        self.assertIn("printed by Rank Math and the theme or a code snippet", issues[0]["detected_value"])

    def test_partial_copy_on_another_page_is_not_flagged_when_the_home_entity_has_the_address(self):
        from scraper.workers.seo.page_analysis.site_entities import prepare_site_entities
        home_with_address = ({"@context": "https://schema.org", "@graph": [{**RANK_MATH_COMPANY_NO_ADDRESS[0]["@graph"][0],
            "address": {"@type": "PostalAddress", "streetAddress": "1 Main St", "addressLocality": "Austin"}}]}, "rank-math-schema")
        home_sd, _ = self._crawler(page(home_with_address, THEME_ORGANIZATION))
        about = "https://site.example/about/"
        about_sd, about_stored = self._crawler(page(THEME_ORGANIZATION))
        site = prepare_site_entities([{"url": HOME, "structured_data": home_sd}, {"url": about, "structured_data": about_sd}])
        self.assertTrue(site["primary"]["has_address"], "the Rank Math copy carries the address; the snippet copy does not")
        normalized = {"url": about, "page_type": "about", "structured_data": about_sd, "organization_entities": about_stored, "site_entities": site}
        issues = OrganizationSchemaRule().evaluate(normalized, "64b7f3a2c9e77a0012345678", "64b7f3a2c9e77a0012345679", about)
        self.assertFalse([i for i in issues if "address" in i["issue_message"]], [i["issue_message"] for i in issues])

    def test_sameas_is_judged_on_the_merged_entity(self):
        # naxonify.com: Rank Math prints a bare Organization, a header snippet prints the same @id with sameAs.
        from scraper.workers.seo.page_analysis.rules.categories.schema_rules import SameAsArrayRule
        snippet = ({"@context": "https://schema.org", "@graph": [{**THEME_ORGANIZATION[0]["@graph"][0],
            "sameAs": ["https://www.facebook.com/site", "https://www.linkedin.com/company/site", "https://www.instagram.com/site"]}]}, None)
        run = lambda html: [i["issue_message"] for i in SameAsArrayRule().evaluate(
            {"url": HOME, "structured_data": self._crawler(html)[0]}, "64b7f3a2c9e77a0012345678", "64b7f3a2c9e77a0012345679", HOME)]
        self.assertEqual(run(page(RANK_MATH_COMPANY_NO_ADDRESS, snippet)), [])
        self.assertEqual(run(page(RANK_MATH_COMPANY_NO_ADDRESS)), ["Organization schema missing sameAs array"])
        self.assertEqual(run(page(THEME_ORGANIZATION)), ["ProfessionalService schema missing sameAs array"], "a subtype counts as an Organization")
        self.assertEqual(run(page(RANK_MATH_PERSON)), [], "a Person is never judged as an Organization")

    def test_legacy_pages_without_sources_use_the_same_rules(self):
        legacy = assess_structured_data([RANK_MATH_PERSON[0]["@graph"][0]])
        self.assertEqual(legacy["status"], "missing")
        self.assertEqual(legacy["persons"][0]["source"], "unknown")


if __name__ == "__main__":
    unittest.main()
