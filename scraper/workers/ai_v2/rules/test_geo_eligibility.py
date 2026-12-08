"""GEO Hub phase 2B: which pages the GEO rules may report on.

Regression for the GEO Hub audit (2026-11-26, Krishna Eye Centre snapshot):
  - articles typed "About" by title wording got clinic findings;
  - once the site-wide Hospital entity was detected (phase 2A), every
    "generic" article became eligible for the LocalBusiness rules (GEO-063
    then failed on ~100 posts);
  - canonical duplicates (/2022/04/04/<slug> -> /<slug>/, /contact-us ->
    /krishna-contact/, /?post_type=events -> /events/) were evaluated and
    counted next to their canonical pages;
  - nothing kept error pages or stale copies of URLs that now 404 out;
  - the real contact page /krishna-contact (typed generic) was skipped.

Stdlib unittest only; no database (the `db` module is stubbed before import).

Run from python_workers/:
    python -m unittest scraper.workers.ai_v2.rules.test_geo_eligibility -v
"""

import copy
import sys
import types
import unittest
from datetime import datetime, timedelta


def _stub_module(name, **attrs):
    module = sys.modules.get(name)
    if module is None:
        module = types.ModuleType(name)
        sys.modules[name] = module
    for key, value in attrs.items():
        if not hasattr(module, key):
            setattr(module, key, value)


_stub_module("db", ai_pages=object(), ai_issues=object(), ai_scores=object(), ai_projects=object(), seo_crawl_graph=object())

from bson import ObjectId  # noqa: E402

from scraper.workers.ai_v2.extraction.eligibility import extract_eligibility, normalize_page_url  # noqa: E402
from scraper.workers.ai_v2.extraction.extractor import build_ai_page  # noqa: E402
from scraper.workers.ai_v2.extraction.schema import extract_schema  # noqa: E402
from scraper.workers.ai_v2.rules.loader import load_all_rules  # noqa: E402
from scraper.workers.ai_v2.rules.page_type_matrix import should_skip, GEO_LOCALBUSINESS_RULES  # noqa: E402
from scraper.workers.ai_v2.rules.test_geo_local_rules import KRISHNA_STRUCTURED_DATA, KRISHNA_HOMEPAGE_HTML  # noqa: E402

SITE = "https://krishnaeyecentre.com"
CTX = {"verified_city": "Mumbai", "verified_city_source": "verified_business.city"}
LOCAL_RULES = ("GEO-059", "GEO-060", "GEO-061", "GEO-062", "GEO-063", "GEO-G1", "GEO-G2")

ARTICLE_HTML = """<html><body class="post-template-default single single-post">
<section class="row top_bar">Timing : Monday - Saturday | 8447637606</section>
<section class="row content_section"><div class="entry-content"><h1 class="wp-block-heading">Everything you need to know about Glaucoma</h1>
<p>Anatomy The eyes are connected to the brain by the optic nerve.</p></div></section>
<footer>Parel (E), Mumbai</footer></body></html>"""


def eligibility(url, structured=(), **page_fields):
    schema = extract_schema({"structured_data": copy.deepcopy(list(structured))})
    return extract_eligibility({"url": url, **page_fields}, url, schema, page_fields.get("_technical") or {})


def ai_page(url, structured, html, page_type, **fields):
    """The real extraction path (build_ai_page, nothing persisted) for one stored page."""
    page_data = {"url": url, "structured_data": copy.deepcopy(structured), "raw_html": html, "page_type": page_type,
                 "http_status_code": 200, **fields}
    return build_ai_page(page_data, {}, ObjectId(), ObjectId(), {}, CTX)


def geo_results(doc):
    res = load_all_rules().evaluate_page(doc)
    return {rid: res[rid].result for rid in LOCAL_RULES}


class LocalRole(unittest.TestCase):
    def test_homepage(self):
        e = eligibility(SITE + "/")
        self.assertEqual(e["local_role"], "homepage")
        self.assertEqual(eligibility(SITE)["local_role"], "homepage")

    def test_root_with_query_is_not_the_homepage(self):
        self.assertIsNone(eligibility(SITE + "/?post_type=events")["local_role"])

    def test_contact_pages_by_url_and_schema(self):
        for path in ("/krishna-contact/", "/contact-us", "/book-contact", "/contact"):
            with self.subTest(path=path):
                self.assertEqual(eligibility(SITE + path)["local_role"], "contact")
        self.assertEqual(eligibility(SITE + "/reach", [{"@type": "ContactPage"}])["local_role"], "contact")

    def test_contact_word_inside_another_slug_is_not_a_contact_page(self):
        self.assertIsNone(eligibility(SITE + "/contact-lens-guide")["local_role"])

    def test_about_pages_by_url_and_schema(self):
        self.assertEqual(eligibility(SITE + "/about-us/")["local_role"], "about")
        self.assertEqual(eligibility(SITE + "/who", [{"@type": "AboutPage"}])["local_role"], "about")

    def test_articles_never_get_a_local_role(self):
        e = eligibility(SITE + "/everything-you-need-to-know-about-glaucoma", [{"@type": "BlogPosting"}] + KRISHNA_STRUCTURED_DATA)
        self.assertTrue(e["is_article"])
        self.assertIsNone(e["local_role"])
        self.assertTrue(eligibility(SITE + "/2022/04/04/everything-you-need-to-know-about-glaucoma")["is_article"])

    def test_site_wide_clinic_entity_does_not_make_a_page_a_location(self):
        e = eligibility(SITE + "/service/cataract-surgery-in-mumbai", KRISHNA_STRUCTURED_DATA)
        self.assertIsNone(e["local_role"])

    def test_clinic_entity_that_belongs_to_this_page_makes_it_a_location(self):
        sd = [{"@type": "MedicalClinic", "name": "Sion branch", "url": SITE + "/sion-clinic/"}]
        e = eligibility(SITE + "/sion-clinic", sd)
        self.assertEqual((e["local_role"], e["local_role_signals"]), ("location", ["schema:clinic-entity-url-is-this-page"]))


class LiveAndCanonical(unittest.TestCase):
    def test_non_2xx_and_detected_404_are_error_pages(self):
        self.assertTrue(eligibility(SITE + "/book-contact", http_status_code=404)["is_error_page"])
        self.assertTrue(eligibility(SITE + "/book-contact", http_status_code=200, is_404_page=True)["is_error_page"])
        self.assertFalse(eligibility(SITE + "/book-contact", http_status_code=200)["is_error_page"])

    def test_later_crawl_failure_makes_the_stored_copy_stale(self):
        e = eligibility(SITE + "/book-contact", http_status_code=200,
                        crawl_failure_after_scrape={"failure_type": "NON_200_STATUS", "http_status_code": 404})
        self.assertTrue(e["is_error_page"])
        self.assertIn("HTTP 404", e["error_reason"])

    def test_canonical_to_another_url_is_a_duplicate(self):
        for url, canonical in ((SITE + "/2022/04/04/everything-you-need-to-know-about-glaucoma", SITE + "/everything-you-need-to-know-about-glaucoma/"),
                               (SITE + "/contact-us", SITE + "/krishna-contact/"),
                               (SITE + "/?post_type=events", SITE + "/events/")):
            with self.subTest(url=url):
                self.assertTrue(eligibility(url, canonical=canonical)["is_canonical_duplicate"])

    def test_self_canonical_variants_are_not_duplicates(self):
        for canonical in (SITE + "/about-us/", "http://www.krishnaeyecentre.com/about-us", "/about-us/"):
            with self.subTest(canonical=canonical):
                self.assertFalse(eligibility(SITE + "/about-us", canonical=canonical)["is_canonical_duplicate"])
        self.assertEqual(normalize_page_url("https://www.K.example/a/?x=1&amp;y=2"), "k.example/a?x=1&y=2")

    def test_redirect_to_another_url(self):
        self.assertTrue(eligibility(SITE + "/contact-us", final_url=SITE + "/")["is_redirect"])
        self.assertFalse(eligibility(SITE + "/about-us", final_url=SITE + "/about-us/")["is_redirect"])


class Gate(unittest.TestCase):
    def _page(self, **elig):
        base = {"is_error_page": False, "is_redirect": False, "is_canonical_duplicate": False, "local_role": "contact", "local_role_signals": []}
        return {"eligibility": {**base, **elig}}

    def test_local_rules_follow_local_role_not_page_type(self):
        for rid in sorted(GEO_LOCALBUSINESS_RULES):
            with self.subTest(rid=rid):
                self.assertFalse(should_skip(rid, "generic", self._page(local_role="contact"))[0])   # /krishna-contact typed generic
                self.assertTrue(should_skip(rid, "about", self._page(local_role=None))[0])          # article typed About

    def test_error_redirect_and_canonical_duplicates_skip_every_geo_page_rule(self):
        for elig in ({"is_error_page": True, "error_reason": "HTTP 404"}, {"is_redirect": True, "final_url": "x"},
                     {"is_canonical_duplicate": True, "canonical_url": "x"}):
            for rid in ("GEO-059", "GEO-063", "GEO-S2", "GEO-S5"):
                with self.subTest(elig=elig, rid=rid):
                    self.assertTrue(should_skip(rid, "homepage", self._page(**elig))[0])

    def test_other_hubs_and_domain_rules_are_unchanged(self):
        dup = self._page(is_canonical_duplicate=True, canonical_url="x")
        self.assertFalse(should_skip("AEO-048", "faq", dup)[0])
        self.assertFalse(should_skip("GEO-065", "generic", dup, scope="domain")[0])

    def test_older_docs_without_eligibility_keep_the_page_type_matrix(self):
        self.assertTrue(should_skip("GEO-059", "article", {"schema": {}})[0])
        self.assertFalse(should_skip("GEO-059", "homepage", {"schema": {}})[0])


class KrishnaPagesEndToEnd(unittest.TestCase):
    """build_ai_page + the real rule registry, in memory, on reproductions of stored pages."""

    def test_homepage_is_evaluated_and_passes(self):
        doc = ai_page(SITE, KRISHNA_STRUCTURED_DATA, KRISHNA_HOMEPAGE_HTML, "Homepage", canonical=SITE + "/")
        self.assertEqual(doc["eligibility"]["local_role"], "homepage")
        self.assertEqual(set(geo_results(doc).values()) - {"PASS"}, set())

    def test_article_typed_about_with_site_wide_entity_is_skipped(self):
        doc = ai_page(SITE + "/everything-you-need-to-know-about-glaucoma", [{"@type": "BlogPosting"}] + KRISHNA_STRUCTURED_DATA,
                      ARTICLE_HTML, "About", canonical=SITE + "/everything-you-need-to-know-about-glaucoma/")
        self.assertEqual(set(geo_results(doc).values()), {"SKIPPED"})

    def test_generic_article_with_site_wide_entity_is_skipped(self):
        doc = ai_page(SITE + "/cataract-signs-symptoms-causes-and-treatment", [{"@type": "BlogPosting"}] + KRISHNA_STRUCTURED_DATA,
                      ARTICLE_HTML, "Generic", canonical=SITE + "/cataract-signs-symptoms-causes-and-treatment/")
        self.assertEqual(set(geo_results(doc).values()), {"SKIPPED"})

    def test_dated_duplicate_is_skipped_in_favour_of_its_canonical(self):
        doc = ai_page(SITE + "/2022/04/04/everything-you-need-to-know-about-glaucoma", [{"@type": "BlogPosting"}] + KRISHNA_STRUCTURED_DATA,
                      ARTICLE_HTML, "About", canonical=SITE + "/everything-you-need-to-know-about-glaucoma/")
        res = load_all_rules().evaluate_page(doc)
        self.assertIn("Canonical URL is", res["GEO-059"].skipped_reason)
        self.assertEqual(res["GEO-S2"].result, "SKIPPED")

    def test_generic_contact_page_is_now_evaluated(self):
        doc = ai_page(SITE + "/krishna-contact", [KRISHNA_STRUCTURED_DATA[4]], KRISHNA_HOMEPAGE_HTML.replace("Best Eye Hospital in Mumbai-Krishna Eye Centre", "Contact Us"),
                      "Generic", canonical=SITE + "/krishna-contact/")
        self.assertEqual(doc["eligibility"]["local_role"], "contact")
        results = geo_results(doc)
        self.assertNotIn("SKIPPED", [results[r] for r in ("GEO-059", "GEO-060", "GEO-061", "GEO-062", "GEO-G1")])

    def test_stale_copy_of_a_url_that_now_404s_is_skipped(self):
        doc = ai_page(SITE + "/book-contact", KRISHNA_STRUCTURED_DATA, KRISHNA_HOMEPAGE_HTML, "Contact", canonical=SITE + "/book-contact/",
                      crawl_failure_after_scrape={"failure_type": "NON_200_STATUS", "http_status_code": 404})
        self.assertEqual(set(geo_results(doc).values()), {"SKIPPED"})


class LaterCrawlFailures(unittest.TestCase):
    def test_only_unresolved_failures_newer_than_the_stored_copy_mark_a_page(self):
        from api.ai_visibility import attach_later_crawl_failures
        scraped = datetime(2026, 10, 14, 12, 0)
        pages = [{"url": SITE + "/book-contact", "scraped_at": scraped}, {"url": SITE + "/about-us", "scraped_at": scraped},
                 {"url": SITE + "/blog", "scraped_at": scraped.isoformat()}]
        failures = [
            {"url": SITE + "/book-contact/", "failed_at": scraped + timedelta(days=30), "resolved": False, "failure_type": "NON_200_STATUS", "http_status_code": 404},
            {"url": SITE + "/about-us", "failed_at": scraped - timedelta(days=1), "resolved": False, "http_status_code": 500},
            {"url": SITE + "/blog", "failed_at": scraped + timedelta(days=2), "resolved": True, "http_status_code": 404},
        ]
        self.assertEqual(attach_later_crawl_failures(pages, failures), 1)
        self.assertEqual(pages[0]["crawl_failure_after_scrape"]["http_status_code"], 404)
        self.assertNotIn("crawl_failure_after_scrape", pages[1])
        self.assertNotIn("crawl_failure_after_scrape", pages[2])


if __name__ == "__main__":
    unittest.main()
