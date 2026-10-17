"""Organization / LocalBusiness issue SCOPE and INTENT (stdlib unittest, no network).

Regression for a real crawl of a hospital website: 13 pages, 7 findings "Missing Organization or LocalBusiness
schema" on /home, /gallery, /book-an-appointment, /home-visit, /knowledge-centre, /eye-specialist-in-mumbai and
/krishna-contact - all classified "Generic" - while the full ["Hospital","Organization"] entity (address, phone, hours,
plus a Place with coordinates) sat on the homepage. The entity belongs to the SITE and lives on the homepage; the
other pages reference it. These tests pin the corrected scope and the schema intent carried by each finding.

Run from python_workers/:
    python -m unittest scraper.workers.seo.page_analysis.rules.categories.test_organization_scope -v
"""

import unittest

from scraper.workers.ai_v2.rules.schema_hierarchy import satisfies_type
from scraper.workers.seo.page_analysis.rules.categories.schema_rules import OrganizationSchemaRule
from scraper.workers.seo.page_analysis.site_entities import canonicalized_elsewhere, prepare_site_entities

JOB = "64b7f3a2c9e77a0012345678"
PROJECT = "64b7f3a2c9e77a0012345679"
ORIGIN = "https://clinic.example"

ADDRESS = {"@type": "PostalAddress", "streetAddress": "2-A Trust House", "addressLocality": "Parel", "postalCode": "400012"}
HOSPITAL = {"@type": ["Hospital", "Organization"], "@id": f"{ORIGIN}/#organization", "name": "Clinic Eye Centre", "url": f"{ORIGIN}/",
            "logo": {"@type": "ImageObject", "url": f"{ORIGIN}/logo.png"}, "address": ADDRESS, "telephone": "+910000000000"}
PLACE = {"@type": "Place", "@id": f"{ORIGIN}/#place", "address": ADDRESS, "geo": {"@type": "GeoCoordinates", "latitude": "19.0", "longitude": "72.8"}}
OPTOMETRIC_ONLY = {"@type": "Optometric", "@id": f"{ORIGIN}/#o"}   # the site's own non-standard type: not an entity
PLAIN_ORG = {"@type": "Organization", "@id": f"{ORIGIN}/#organization", "name": "Clinic", "url": f"{ORIGIN}/", "logo": f"{ORIGIN}/logo.png"}


def page(path, page_type, structured, canonical="self"):
    url = f"{ORIGIN}{path}"
    return {"url": url, "page_type": page_type, "structured_data": structured, "canonical": url if canonical == "self" else canonical}


def norm(u):
    return u if u == f"{ORIGIN}/" else u.rstrip("/")


def run(pages, with_site=True):
    """Evaluate the rule for every page the way the worker does; returns {path: [issues]}."""
    site = prepare_site_entities(pages, normalize_url=norm) if with_site else None
    out = {}
    for p in pages:
        normalized = {**p, "url": norm(p["url"]), "site_entities": site} if with_site else {**p}
        out[p["url"].replace(ORIGIN, "") or "/"] = OrganizationSchemaRule().evaluate(normalized, JOB, PROJECT, p["url"])
    return out


def krishna_like():
    return [
        page("/", "homepage", [PLACE, HOSPITAL, {"@type": "WebSite"}]),
        page("/about-us", "about", [PLACE, HOSPITAL]),
        page("/book-contact", "contact", [PLACE, HOSPITAL]),
        page("/services", "service", [OPTOMETRIC_ONLY]),
        page("/blog", "blog", [OPTOMETRIC_ONLY]),
        page("/home", "generic", [OPTOMETRIC_ONLY]),
        page("/gallery", "generic", [OPTOMETRIC_ONLY]),
        page("/krishna-contact", "generic", [OPTOMETRIC_ONLY]),
        page("/home-visit", "generic", [OPTOMETRIC_ONLY]),
        page("/knowledge-centre", "generic", [OPTOMETRIC_ONLY]),
        page("/book-an-appointment", "generic", [OPTOMETRIC_ONLY]),
        page("/eye-specialist-in-mumbai", "generic", [OPTOMETRIC_ONLY]),
    ]


def flagged(result):
    return {k: v for k, v in result.items() if v}


def missing(result):
    """Only the 'entity is missing' findings (completeness nudges on an entity that exists are a different matter)."""
    out = {k: [i for i in v if "Missing" in i["issue_message"] and "incomplete" not in i["issue_message"]] for k, v in result.items()}
    return {k: v for k, v in out.items() if v}


class SiteLevelScope(unittest.TestCase):
    def test_the_krishna_crawl_has_no_page_level_findings_when_the_homepage_carries_the_entity(self):
        self.assertEqual(flagged(run(krishna_like())), {})

    def test_each_of_the_seven_generic_pages_is_not_an_entity_page(self):
        result = run(krishna_like())
        for path in ("/home", "/gallery", "/krishna-contact", "/home-visit", "/knowledge-centre", "/book-an-appointment", "/eye-specialist-in-mumbai"):
            self.assertEqual(result[path], [], path)

    def test_a_query_string_listing_is_not_the_homepage_even_though_it_shares_the_root_path(self):
        pages = [page("/?post_type=events", "generic", [HOSPITAL | {"@id": f"{ORIGIN}/#events"}]), page("/", "homepage", [HOSPITAL])]
        site = prepare_site_entities(pages, normalize_url=norm)
        self.assertEqual(site["home_url"], f"{ORIGIN}/")
        self.assertEqual(site["primary"]["id"], f"{ORIGIN}/#organization")

    def test_a_site_with_no_entity_anywhere_gets_exactly_ONE_finding_on_the_homepage(self):
        pages = [p | {"structured_data": [OPTOMETRIC_ONLY]} for p in krishna_like()]
        result = flagged(run(pages))
        self.assertEqual(list(result), ["/"])
        self.assertEqual(len(result["/"]), 1)
        self.assertEqual(result["/"][0]["issue_message"], "Missing Organization or LocalBusiness schema")
        self.assertEqual(result["/"][0]["severity"], "high")

    def test_the_homepage_without_the_entity_is_flagged_even_if_another_page_has_it(self):
        pages = krishna_like()
        pages[0] = page("/", "homepage", [OPTOMETRIC_ONLY])
        result = flagged(run(pages))
        self.assertEqual(list(result), ["/"])
        self.assertEqual(result["/"][0]["context"]["site_entity_page"], f"{ORIGIN}/about-us")

    def test_the_pre_fix_behaviour_is_gone_service_about_blog_and_generic_pages_never_demand_an_entity(self):
        for page_type in ("generic", "about", "service", "blog", "article", "pricing", "faq", "product", "listing"):
            p = page("/x", page_type, [OPTOMETRIC_ONLY])
            self.assertEqual(run([page("/", "homepage", [HOSPITAL]), p])["/x"], [], page_type)

    def test_without_a_crawled_homepage_the_shallowest_page_stands_in_and_only_when_no_page_has_the_entity(self):
        none = [page("/a/b/c", "generic", [OPTOMETRIC_ONLY]), page("/a", "generic", [OPTOMETRIC_ONLY]), page("/a/b", "generic", [OPTOMETRIC_ONLY])]
        self.assertEqual(list(flagged(run(none))), ["/a"])
        some = [page("/a/b/c", "generic", [HOSPITAL]), page("/a", "generic", [OPTOMETRIC_ONLY])]
        self.assertEqual(flagged(run(some)), {})

    def test_a_page_canonicalised_to_another_page_is_an_alias_and_is_skipped(self):
        pages = [page("/", "homepage", [HOSPITAL]), page("/home", "homepage", [OPTOMETRIC_ONLY], canonical=f"{ORIGIN}/")]
        self.assertEqual(run(pages)["/home"], [])
        self.assertTrue(canonicalized_elsewhere(f"{ORIGIN}/home", f"{ORIGIN}/"))
        self.assertTrue(canonicalized_elsewhere(f"{ORIGIN}/home", "/"))
        self.assertFalse(canonicalized_elsewhere(f"{ORIGIN}/home", f"{ORIGIN}/home/"))
        self.assertFalse(canonicalized_elsewhere(f"{ORIGIN}/home", "https://other.example/"))
        self.assertFalse(canonicalized_elsewhere(f"{ORIGIN}/home", ""))


class Recognition(unittest.TestCase):
    def homepage_issues(self, entity):
        return run([page("/", "homepage", [entity])])["/"]

    def test_every_supported_form_of_an_existing_entity_counts_as_present(self):
        for types in ("Organization", ["Organization"], ["Hospital", "Organization"], "Hospital", "MedicalClinic", "LocalBusiness", "Dentist", ["LocalBusiness", "Dentist"], "Restaurant", "Corporation", "Optician", "Pharmacy", "Physician"):
            entity = {**HOSPITAL, "@type": types}
            self.assertFalse(any("Missing" in i["issue_message"] for i in self.homepage_issues(entity)), types)

    def test_hospital_is_a_physical_location_entity_per_schema_org(self):
        self.assertTrue(satisfies_type(["Hospital"], "LocalBusiness"))
        self.assertTrue(satisfies_type(["Hospital"], "Organization"))
        self.assertTrue(satisfies_type(["MedicalClinic"], "LocalBusiness"))
        self.assertTrue(satisfies_type(["Pharmacy"], "LocalBusiness"))
        self.assertFalse(satisfies_type(["Optometric"], "Organization"))
        self.assertFalse(satisfies_type(["Place"], "Organization"))

    def test_an_entity_inside_a_graph_is_recognised(self):
        from scraper.shared.schema import flatten_schema
        flat = flatten_schema({"@context": "https://schema.org", "@graph": [{"@type": "WebSite"}, HOSPITAL]})
        self.assertFalse(any("Missing" in i["issue_message"] for i in self.homepage_issues(flat[1])))
        self.assertEqual(run([page("/", "homepage", flat)])["/"], [])

    def test_a_partner_organization_on_another_site_is_not_the_sites_entity(self):
        partner = {**HOSPITAL, "url": "https://partner.example/", "@id": "https://partner.example/#o"}
        self.assertEqual(len(self.homepage_issues(partner)), 1)

    def test_an_existing_entity_with_missing_required_fields_is_a_completeness_finding_not_a_missing_one(self):
        issues = self.homepage_issues({"@type": "Hospital", "@id": f"{ORIGIN}/#organization", "url": f"{ORIGIN}/"})
        self.assertEqual([i["issue_message"] for i in issues if i["severity"] == "high"], ["Organization schema missing required fields: name"])
        self.assertTrue(all(i["context"]["schema_intent"] == "schema_already_present" for i in issues))


class LocationPages(unittest.TestCase):
    def test_a_physical_entity_elsewhere_covers_contact_and_location_pages(self):
        pages = [page("/", "homepage", [HOSPITAL]), page("/contact-us", "contact", [OPTOMETRIC_ONLY]), page("/locations/parel", "location", [OPTOMETRIC_ONLY])]
        self.assertEqual(flagged(run(pages)), {})

    def test_a_plain_organization_plus_published_address_evidence_asks_the_location_page_for_a_LocalBusiness(self):
        pages = [page("/", "homepage", [PLAIN_ORG, PLACE]), page("/contact-us", "contact", [OPTOMETRIC_ONLY])]
        result = missing(run(pages))
        self.assertEqual(list(result), ["/contact-us"])
        issue = result["/contact-us"][0]
        self.assertEqual(issue["issue_message"], "Missing LocalBusiness schema")
        self.assertEqual(issue["severity"], "medium")
        self.assertEqual(issue["context"]["schema_intent"], "local_business_schema")
        self.assertEqual(issue["context"]["scope"], "location_page")
        self.assertEqual(issue["context"]["site_entity_types"], ["Organization"])

    def test_a_plain_organization_with_NO_address_anywhere_is_not_assumed_to_be_local(self):
        pages = [page("/", "homepage", [PLAIN_ORG]), page("/contact-us", "contact", [OPTOMETRIC_ONLY])]
        self.assertEqual(missing(run(pages)), {})

    def test_no_entity_anywhere_the_homepage_carries_the_single_finding_not_the_contact_page(self):
        pages = [page("/", "homepage", [OPTOMETRIC_ONLY]), page("/contact-us", "contact", [OPTOMETRIC_ONLY])]
        self.assertEqual(list(flagged(run(pages))), ["/"])

    def test_multiple_branch_pages_do_not_multiply_findings_when_the_site_entity_is_physical(self):
        pages = [page("/", "homepage", [HOSPITAL])] + [page(f"/locations/branch-{i}", "location", [OPTOMETRIC_ONLY]) for i in range(5)]
        self.assertEqual(flagged(run(pages)), {})

    def test_legacy_callers_without_a_site_registry_keep_the_page_local_behaviour_for_location_pages(self):
        issues = run([page("/contact-us", "contact", [OPTOMETRIC_ONLY])], with_site=False)["/contact-us"]
        self.assertEqual([i["issue_message"] for i in issues], ["Missing LocalBusiness schema"])
        self.assertEqual(issues[0]["context"]["schema_intent"], "local_business_schema")


class IntentOnHomepageFindings(unittest.TestCase):
    def test_a_missing_homepage_entity_is_an_organization_intent_at_site_scope(self):
        issue = run([page("/", "homepage", [OPTOMETRIC_ONLY])])["/"][0]
        self.assertEqual(issue["context"]["schema_intent"], "organization_schema")
        self.assertEqual(issue["context"]["scope"], "site")
        self.assertEqual(issue["data_path"], "structured_data.organization")


class SiteRegistry(unittest.TestCase):
    def test_primary_is_the_homepage_entity_and_physical_and_address_evidence_are_reported(self):
        site = prepare_site_entities(krishna_like(), normalize_url=norm)
        self.assertEqual(site["primary"]["url"], f"{ORIGIN}/")
        self.assertTrue(site["primary"]["physical"])
        self.assertTrue(site["has_address_evidence"])
        self.assertEqual(site["home_url"], f"{ORIGIN}/")
        self.assertEqual(sorted(site["entity_pages"]), sorted([f"{ORIGIN}/", f"{ORIGIN}/about-us", f"{ORIGIN}/book-contact"]))
        self.assertEqual(site["conflicting_ids"], [])

    def test_conflicting_entity_ids_are_reported(self):
        pages = [page("/", "homepage", [HOSPITAL]), page("/about-us", "about", [{**HOSPITAL, "@id": f"{ORIGIN}/#other"}])]
        self.assertEqual(sorted(prepare_site_entities(pages, normalize_url=norm)["conflicting_ids"]), sorted([f"{ORIGIN}/#organization", f"{ORIGIN}/#other"]))

    def test_nothing_crashes_on_junk(self):
        site = prepare_site_entities([None, {}, {"url": 5}, {"url": ORIGIN + "/", "structured_data": [None, "x", {"@type": None}]}], normalize_url=norm)
        self.assertIsNone(site["primary"])


if __name__ == "__main__":
    unittest.main()
