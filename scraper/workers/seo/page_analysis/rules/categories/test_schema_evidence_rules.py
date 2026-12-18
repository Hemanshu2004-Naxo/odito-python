"""Organization / Article / logo rule regression tests (stdlib unittest, no network).

Covers the defects found when auditing schema generation:
  * an existing entity typed ["Hospital", "Organization"] (or a bare subtype) was not
    recognised as an Organization, so a duplicate was recommended;
  * a third-party organization on the page counted as the site's own;
  * every "generic" page whose text contained a word like "post" or "guide" was told to add
    Article schema;
  * `logo_url_returns_200` was registered in the Node resolver registry but emitted by no
    rule, so a dead logo could never be reported.

Run from python_workers/:
    python -m unittest scraper.workers.seo.page_analysis.rules.categories.test_schema_evidence_rules -v
"""

import unittest

from scraper.shared.schema import flatten_schema
from scraper.workers.seo.page_analysis.logo_verification import (
    org_logo_urls,
    own_organization,
    prepare_logo_verification,
)
from scraper.workers.seo.page_analysis.rules.categories.schema_rules import (
    ArticleSchemaRule,
    LogoUrlReturns200Rule,
    OrganizationSchemaRule,
)
from scraper.workers.seo.page_analysis.rules.seo_rule_engine import get_seo_engine

JOB = "64b7f3a2c9e77a0012345678"
PROJECT = "64b7f3a2c9e77a0012345679"
HOME = "https://clinic.example/"
LOGO = "https://clinic.example/wp-content/uploads/2019/05/clinic-logo.png"


def org(types=("Hospital", "Organization"), **kw):
    node = {
        "@type": list(types) if len(types) > 1 else types[0],
        "@id": "https://clinic.example/#organization",
        "name": "Clinic",
        "url": "https://clinic.example/",
        "logo": {"@type": "ImageObject", "@id": "https://clinic.example/#logo", "url": LOGO},
        "sameAs": ["https://facebook.com/clinic"],
        "address": {"@type": "PostalAddress", "streetAddress": "1 Road"},
    }
    node.update(kw)
    return node


def page(url=HOME, page_type="homepage", structured_data=None, **kw):
    base = {"url": url, "page_type": page_type, "structured_data": structured_data or [], "content": "", "headings": [],
            "meta_tags": {}, "og_tags": {}, "word_count": 0}
    base.update(kw)
    return base


def missing_org(issues):
    return [i for i in issues if "Missing Organization" in i["issue_message"]]


class OrganizationRecognition(unittest.TestCase):
    def run_rule(self, structured_data, url=HOME):
        return OrganizationSchemaRule().evaluate(page(url, structured_data=structured_data), JOB, PROJECT, url)

    def test_array_type_hospital_organization_is_recognised(self):
        self.assertEqual(missing_org(self.run_rule([org()])), [])

    def test_bare_subtype_is_an_organization(self):
        for t in ("Hospital", "MedicalClinic", "Optician", "Dentist", "LocalBusiness", "Corporation"):
            self.assertEqual(missing_org(self.run_rule([org(types=(t,))])), [], t)

    def test_organization_inside_graph_is_recognised(self):
        flat = flatten_schema({"@context": "https://schema.org", "@graph": [{"@type": "WebSite"}, org()]})
        self.assertEqual(missing_org(self.run_rule(flat)), [])

    def test_a_present_entity_is_not_treated_as_proof_every_property_is_right(self):
        issues = self.run_rule([org(logo=None, address=None)])
        self.assertEqual(missing_org(issues), [])
        self.assertTrue(any("missing recommended fields" in i["issue_message"] for i in issues))

    def test_a_third_party_organization_is_not_the_sites_entity(self):
        partner = org(types=("Organization",), url="https://partner.example/", **{"@id": "https://partner.example/#org"})
        self.assertEqual(len(missing_org(self.run_rule([partner]))), 1)

    def test_unrelated_types_do_not_count(self):
        self.assertEqual(len(missing_org(self.run_rule([{"@type": "Person", "name": "A"}, {"@type": "WebSite"}]))), 1)


class ArticleApplicability(unittest.TestCase):
    def run_rule(self, **kw):
        url = kw.pop("url", "https://clinic.example/blog/five-eye-care-tips")
        p = page(url, **kw)
        return ArticleSchemaRule().evaluate(p, JOB, PROJECT, url)

    POST_BODY = " ".join(["eyes"] * 400)

    def test_generic_page_with_blog_like_words_is_not_an_article(self):
        issues = self.run_rule(url="https://clinic.example/landing-offer", page_type="generic",
                               content="Read our guide and latest post about the product", headings=[{"tag": "h1", "text": "Offer"}], word_count=500)
        self.assertEqual(issues, [])

    def test_contact_and_service_pages_are_skipped(self):
        for pt in ("contact", "service", "product", "about", "homepage"):
            self.assertEqual(self.run_rule(url="https://clinic.example/x/y", page_type=pt, word_count=900), [], pt)

    def test_blog_index_without_article_signals_is_not_an_article(self):
        self.assertEqual(self.run_rule(url="https://clinic.example/blog/", page_type="blog", word_count=900,
                                       headings=[{"tag": "h1", "text": "Blog"}]), [])

    def test_blog_post_without_schema_is_flagged(self):
        issues = self.run_rule(page_type="blog", word_count=650, headings=[{"tag": "h1", "text": "Five tips"}])
        self.assertEqual(len(issues), 1)
        self.assertIn("Article schema missing", issues[0]["issue_message"])

    def test_og_type_article_makes_a_generic_page_a_candidate(self):
        issues = self.run_rule(url="https://clinic.example/story", page_type="generic", og_tags={"type": "article"})
        self.assertEqual(len(issues), 1)

    def test_published_time_meta_makes_a_page_a_candidate(self):
        issues = self.run_rule(url="https://clinic.example/story", page_type="generic",
                               meta_tags={"article:published_time": ["2026-01-02T03:04:05+05:30"]})
        self.assertEqual(len(issues), 1)

    # Rules 2026-12-14.1: Rank Math prints og:type "article" on ordinary WordPress Pages (naxonify.com
    # /landing, /shop, /team, /services were all flagged). WordPress body classes decide first.
    RANK_MATH_PAGE = dict(url="https://naxonify.com/landing", page_type="generic", og_tags={"type": "article"},
                          meta_tags={"article:published_time": ["2026-01-02T03:04:05+00:00"]}, word_count=900,
                          headings=[{"tag": "h1", "text": "Landing"}])

    def test_wordpress_page_with_rank_math_og_type_article_is_not_an_article(self):
        for classes in (["wp-singular", "page-template-default", "page", "page-id-10"], ["page-id-108", "nx-t-landing"]):
            issues = self.run_rule(page_structure_signals={"version": 2, "body_classes": classes}, **self.RANK_MATH_PAGE)
            self.assertEqual(issues, [], classes)

    def test_wordpress_body_class_from_raw_html_when_signals_are_missing(self):
        issues = self.run_rule(raw_html='<html><body class="page page-id-29 wp-embed-responsive"><h1>Services</h1></body></html>', **self.RANK_MATH_PAGE)
        self.assertEqual(issues, [])

    def test_wordpress_single_post_without_schema_is_still_flagged(self):
        issues = self.run_rule(url="https://naxonify.com/technical-seo", page_type="generic",
                               page_structure_signals={"version": 2, "body_classes": ["single", "single-post", "postid-335"]})
        self.assertEqual(len(issues), 1)
        self.assertIn("Article schema missing", issues[0]["issue_message"])

    def test_complete_existing_article_in_any_subtype_form_is_accepted(self):
        for t in ("Article", "BlogPosting", ["NewsArticle", "Article"], "TechArticle"):
            art = {"@type": t, "headline": "H", "datePublished": "2026-01-02", "dateModified": "2026-01-03"}
            self.assertEqual(self.run_rule(structured_data=[art], page_type="blog", word_count=650,
                                           headings=[{"tag": "h1", "text": "H"}]), [], t)

    def test_existing_article_missing_dates_is_reported(self):
        issues = self.run_rule(structured_data=[{"@type": "BlogPosting", "headline": "H"}], page_type="blog")
        self.assertEqual(len(issues), 1)
        self.assertIn("missing required fields", issues[0]["issue_message"])


class LogoHelpers(unittest.TestCase):
    def test_logo_string_imageobject_and_id_reference(self):
        self.assertEqual(org_logo_urls([org(logo=LOGO)], HOME), [LOGO])
        self.assertEqual(org_logo_urls([org()], HOME), [LOGO])
        referenced = org(logo={"@id": "https://clinic.example/#logo"})
        node = {"@type": "ImageObject", "@id": "https://clinic.example/#logo", "url": LOGO}
        self.assertEqual(org_logo_urls([referenced, node], HOME), [LOGO])

    def test_an_identifier_is_never_used_as_an_image_url(self):
        unresolved = org(logo={"@id": "https://clinic.example/#logo"})
        self.assertEqual(org_logo_urls([unresolved], HOME), [])

    def test_relative_and_protocol_relative_logos_are_resolved(self):
        self.assertEqual(org_logo_urls([org(logo="/img/logo.svg")], "https://clinic.example/about/"), ["https://clinic.example/img/logo.svg"])
        self.assertEqual(org_logo_urls([org(logo="//cdn.example.net/l.png")], HOME), ["https://cdn.example.net/l.png"])

    def test_unsafe_logo_values_are_ignored(self):
        for bad in ("javascript:alert(1)", "data:image/png;base64,AAAA", "", "   ", "ftp://x/l.png", "http://user:pw@x.test/l.png", "has space.png"):
            self.assertEqual(org_logo_urls([org(logo=bad)], HOME), [], bad)

    def test_foreign_organization_is_not_used(self):
        foreign = org(url="https://other.example/", logo="https://other.example/l.png")
        self.assertIsNone(own_organization([foreign], HOME))
        self.assertEqual(org_logo_urls([foreign], HOME), [])


def probe(url, ok=False, conclusive=True, status="http_error", http_status=404, **kw):
    return {"url": url, "ok": ok, "conclusive": conclusive, "status": status, "http_status": http_status,
            "content_type": kw.get("content_type", "text/html"), "reason": kw.get("reason", f"HTTP {http_status}")}


class LogoRule(unittest.TestCase):
    def evaluate(self, probes, owner, structured_data=None, url=HOME):
        p = page(url, structured_data=structured_data if structured_data is not None else [org()],
                 logo_verification={"probes": probes, "owner": owner})
        return LogoUrlReturns200Rule().evaluate(p, JOB, PROJECT, url)

    def test_a_404_logo_is_reported_once_with_evidence(self):
        issues = self.evaluate({LOGO: probe(LOGO)}, {LOGO: HOME})
        self.assertEqual(len(issues), 1)
        i = issues[0]
        self.assertEqual(i["rule_id"], "logo_url_returns_200")
        self.assertEqual(i["detected_value"], LOGO)
        self.assertEqual(i["context"]["http_status"], 404)

    def test_a_200_html_page_is_a_broken_logo(self):
        issues = self.evaluate({LOGO: probe(LOGO, status="not_image", http_status=200, reason="not an image")}, {LOGO: HOME})
        self.assertEqual(len(issues), 1)

    def test_the_same_logo_on_other_pages_is_not_reported_again(self):
        about = "https://clinic.example/about-us/"
        issues = self.evaluate({LOGO: probe(LOGO)}, {LOGO: HOME}, url=about)
        self.assertEqual(issues, [])

    def test_inconclusive_results_are_never_findings(self):
        for status in ("timeout", "blocked", "dns_failed", "connection_failed", "worker_unavailable"):
            self.assertEqual(self.evaluate({LOGO: probe(LOGO, conclusive=False, status=status, http_status=None)}, {LOGO: HOME}), [], status)
        self.assertEqual(self.evaluate({LOGO: probe(LOGO, status="http_error", http_status=403, conclusive=False)}, {LOGO: HOME}), [])

    def test_a_working_logo_is_not_a_finding(self):
        self.assertEqual(self.evaluate({LOGO: probe(LOGO, ok=True, status="ok", http_status=200)}, {LOGO: HOME}), [])

    def test_no_verification_data_means_nothing_is_reported(self):
        self.assertEqual(self.evaluate({}, {}), [])
        p = page(HOME, structured_data=[org()])
        self.assertEqual(LogoUrlReturns200Rule().evaluate(p, JOB, PROJECT, HOME), [])

    def test_the_rule_runs_in_the_real_engine(self):
        """Guards against a registry entry with no live rule behind it: the production engine
        must register logo_url_returns_200 and emit it end to end."""
        engine = get_seo_engine()
        self.assertTrue(engine.registry.has_rule("logo_url_returns_200"))
        ctx = page(HOME, structured_data=[org()], title="Clinic", canonical=HOME,
                   content="x", content_text="x", logo_verification={"probes": {LOGO: probe(LOGO)}, "owner": {LOGO: HOME}})
        result = engine.analyze_page(ctx, JOB, PROJECT, HOME)
        emitted = {i.get("rule_id") for i in result["issues"] + result["recommendations"]}
        self.assertIn("logo_url_returns_200", emitted)


class PrepareLogoVerification(unittest.TestCase):
    def pages(self):
        about = "https://clinic.example/about-us/"
        return [
            {"url": about, "structured_data": [org()]},
            {"url": HOME, "structured_data": [org()]},
            {"url": "https://clinic.example/contact/", "structured_data": [org(logo="https://clinic.example/other.png")]},
        ]

    def test_homepage_owns_a_shared_logo_and_urls_are_deduplicated(self):
        seen = []

        def verifier(urls):
            seen.append(list(urls))
            return [probe(u) for u in urls]

        out = prepare_logo_verification(self.pages(), normalize_url=lambda u: u.rstrip("/"), verifier=verifier)
        self.assertEqual(out["owner"][LOGO], "https://clinic.example")
        self.assertEqual(out["owner"]["https://clinic.example/other.png"], "https://clinic.example/contact")
        self.assertEqual(len(seen), 1)
        self.assertEqual(sorted(seen[0]), sorted({LOGO, "https://clinic.example/other.png"}))

    def test_candidate_count_is_capped(self):
        pages = [{"url": f"https://clinic.example/p{i}/", "structured_data": [org(logo=f"https://clinic.example/l{i}.png")]} for i in range(20)]
        calls = []
        prepare_logo_verification(pages, verifier=lambda urls: calls.append(urls) or [])
        self.assertLessEqual(len(calls[0]), 6)

    def test_an_unavailable_verifier_leaves_everything_unverified(self):
        def boom(urls):
            raise ImportError("api module not available")

        out = prepare_logo_verification(self.pages(), verifier=boom)
        self.assertEqual(out, {"probes": {}, "owner": {}})

    def test_pages_without_an_organization_logo_cost_nothing(self):
        called = []
        out = prepare_logo_verification([{"url": HOME, "structured_data": [{"@type": "WebSite"}]}], verifier=lambda u: called.append(u) or [])
        self.assertEqual(out, {"probes": {}, "owner": {}})
        self.assertEqual(called, [])

    def test_results_for_urls_that_were_not_requested_are_ignored(self):
        out = prepare_logo_verification(self.pages(), verifier=lambda urls: [probe("http://169.254.169.254/x")] + [probe(u) for u in urls])
        self.assertNotIn("http://169.254.169.254/x", out["probes"])


if __name__ == "__main__":
    unittest.main()
