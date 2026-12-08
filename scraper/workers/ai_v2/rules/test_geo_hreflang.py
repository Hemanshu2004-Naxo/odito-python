"""GEO-065 (hreflang) is judged only on multi-language / multi-region sites.

Regression: GEO-065 FAILed on every page without hreflang tags — all 161
single-language (en-US) pages of the Krishna Eye Centre snapshot; across the
dev database 557 stored GEO-065 issues on 11 projects while none of 1,284
projects had a second language or a single hreflang tag. Its self-reference
check also compared a tag with the page's language code instead of a URL.

Stdlib unittest only; no database (the `db` module is stubbed before import).

Run from python_workers/:
    python -m unittest scraper.workers.ai_v2.rules.test_geo_hreflang -v
"""

import sys
import types
import unittest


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

from scraper.workers.ai_v2.extraction.extractor import build_ai_page  # noqa: E402
from scraper.workers.ai_v2.extraction.locale import (  # noqa: E402
    build_site_locale_context, hreflang_links, primary_language,
)
from scraper.workers.ai_v2.rules.categories.geo.brand_corroboration import RuleGEO065Hreflang  # noqa: E402
from scraper.workers.ai_v2.rules.loader import load_all_rules  # noqa: E402

SITE = "https://clinic.example"


def html(lang="en-US", links=""):
    return f'<!doctype html><html lang="{lang}"><head>{links}</head><body><h1>Clinic</h1></body></html>'


ALTERNATES = (f'<link rel="alternate" hreflang="en" href="{SITE}/about/">'
              f'<link rel="alternate" hreflang="hi" href="{SITE}/hi/about/">'
              f'<link rel="alternate" hreflang="x-default" href="{SITE}/about/">')


def evaluate(url, page_html, site_pages, **page_fields):
    site_locale = build_site_locale_context(site_pages)
    doc = build_ai_page({"url": url, "raw_html": page_html, "http_status_code": 200, "structured_data": [], **page_fields},
                        {}, ObjectId(), ObjectId(), {}, None, site_locale)
    return RuleGEO065Hreflang().evaluate(doc), doc


class SiteLocaleContext(unittest.TestCase):
    def test_single_language_site(self):
        ctx = build_site_locale_context([{"html_lang": "en-US"}, {"html_lang": "en"}, {"raw_html": html("en-GB")}, {}])
        self.assertEqual(ctx, {"languages": {"en": 3}, "pages_with_hreflang": 0, "multi_locale": False})

    def test_two_languages_or_any_hreflang_make_a_site_multi_locale(self):
        self.assertTrue(build_site_locale_context([{"html_lang": "en"}, {"html_lang": "hi-IN"}])["multi_locale"])
        self.assertTrue(build_site_locale_context([{"html_lang": "en"}, {"hreflang_present": True}])["multi_locale"])
        self.assertTrue(build_site_locale_context([{"raw_html": html("en", ALTERNATES)}])["multi_locale"])

    def test_language_codes(self):
        self.assertEqual([primary_language(t) for t in ("en-US", "hi_IN", "x-default", "", None, "123")], ["en", "hi", None, None, None, None])

    def test_links_carry_their_href(self):
        links = hreflang_links(html("en", ALTERNATES), SITE + "/about")
        self.assertEqual([l["hreflang"] for l in links], ["en", "hi", "x-default"])
        self.assertEqual(links[1]["href"], SITE + "/hi/about/")


class Rule(unittest.TestCase):
    def test_single_language_site_without_tags_skips(self):
        site = [{"html_lang": "en-US"} for _ in range(161)]
        result, _ = evaluate(SITE + "/about", html("en-US"), site, html_lang="en-US")
        self.assertEqual(result.result, "SKIPPED")
        self.assertIn("Single-language site", result.skipped_reason)

    def test_multi_language_site_page_without_tags_fails_with_the_languages(self):
        site = [{"html_lang": "en"}, {"html_lang": "hi"}]
        result, _ = evaluate(SITE + "/about", html("en"), site, html_lang="en")
        self.assertEqual(result.result, "FAIL")
        self.assertEqual(result.evidence["site_languages"], ["en", "hi"])
        self.assertIn("2 languages", result.evidence["reason"])

    def test_tags_with_a_self_reference_pass(self):
        result, _ = evaluate(SITE + "/about", html("en", ALTERNATES), [{"html_lang": "en"}])
        self.assertEqual(result.result, "PASS")
        self.assertTrue(result.evidence["x_default"])

    def test_tags_without_a_self_reference_fail(self):
        others = f'<link rel="alternate" hreflang="hi" href="{SITE}/hi/about/">'
        result, _ = evaluate(SITE + "/about", html("en", others), [{"html_lang": "en"}])
        self.assertEqual(result.result, "FAIL")
        self.assertFalse(result.evidence["self_reference"])

    def test_language_code_equal_to_page_lang_is_not_a_self_reference(self):
        # The old check counted hreflang="en" on an "en" page as a self-reference whatever its href.
        elsewhere = f'<link rel="alternate" hreflang="en" href="{SITE}/somewhere-else/">'
        result, _ = evaluate(SITE + "/about", html("en", elsewhere), [{"html_lang": "en"}], lang="en")
        self.assertEqual(result.result, "FAIL")

    def test_without_site_context_only_pages_with_tags_are_judged(self):
        doc = build_ai_page({"url": SITE + "/about", "raw_html": html("en"), "http_status_code": 200}, {}, ObjectId(), ObjectId(), {}, None, None)
        self.assertEqual(RuleGEO065Hreflang().evaluate(doc).result, "SKIPPED")

    def test_through_the_registry_a_single_language_site_produces_no_geo_065(self):
        site = [{"html_lang": "en-US"}]
        _, doc = evaluate(SITE + "/", html("en-US"), site, html_lang="en-US", canonical=SITE + "/")
        self.assertEqual(load_all_rules().evaluate_page(doc)["GEO-065"].result, "SKIPPED")


class UrlScopedRuns(unittest.TestCase):
    def test_site_context_from_all_stored_pages_judges_a_single_verified_page(self):
        # api/ai_visibility.py passes the site-wide context on URL-scoped runs; one page alone would look single-language.
        whole_site = [{"html_lang": "en"}, {"html_lang": "hi"}]
        result, _ = evaluate(SITE + "/about", html("en"), whole_site, html_lang="en")
        self.assertEqual(result.result, "FAIL")


if __name__ == "__main__":
    unittest.main()
