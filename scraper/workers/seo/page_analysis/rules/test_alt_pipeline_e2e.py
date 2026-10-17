"""End to end, with the REAL crawler code: HTML -> lxml -> extract_image_data -> ImagesMissingAltTextRule -> engine dedup -> reconciliation.

Regression for the Sapphire #130 case: the same image file is used twice (a header logo inside an unnamed link with alt="", and a footer logo
with a meaningful alt). Run from python_workers/:
    python -m unittest scraper.workers.seo.page_analysis.rules.test_alt_pipeline_e2e -v

What it proves:
  - a genuinely MISSING alt attribute is a finding;
  - an image whose rendered HTML already has meaningful alt text is NOT a finding, and a stale open finding for it is resolved ONLY because
    a successful analysis of that page no longer detects it (never because a library has alt text);
  - one use with alt does not hide another use without it (the finding stays, and says how the uses split);
  - a page that was not re-analysed never has its findings resolved.
"""

import copy
import datetime
import unittest

from bs4 import BeautifulSoup
from bson.objectid import ObjectId

from scraper.shared.seo import extract_image_data
from scraper.workers.seo.page_analysis.rules.categories.image_rules import ImagesMissingAltTextRule
from scraper.workers.seo.page_analysis.rules.issue_identity import reconcile_issue_lifecycle
from scraper.workers.seo.page_analysis.rules.issue_reclassification import exclude_reclassified_alt_findings
from scraper.workers.seo.page_analysis.rules.seo_rule_engine import SEORuleEngine

PAGE = "https://www.sapphiredigitalagency.com/"
OTHER_PAGE = "https://www.sapphiredigitalagency.com/about-us"
PROJECT = ObjectId()
JOB = "64b7f3a2c9e77a0012345678"
LOGO = "https://sapphiredigitalagency.com/wp-content/uploads/2025/12/sapphire-digital-Agency-1.webp"
AT = datetime.datetime(2026, 10, 16, 14, 0, 0)


def page(header_img, footer_img=""):
    return f"""<html><body>
      <header><div class="et_pb_menu__logo"><a href="https://www.sapphiredigitalagency.com/">{header_img}</a></div></header>
      <main><p>Content</p></main>
      <footer>{footer_img}</footer>
      <noscript><img height="1" width="1" style="display:none" src="https://www.facebook.com/tr?id=1&ev=PageView&noscript=1"/></noscript>
    </body></html>"""


def logo(alt_attr):
    return f'<img fetchpriority="high" width="500" height="193" src="{LOGO}" class="wp-image-130" {alt_attr}>'


def crawl(html):
    soup = BeautifulSoup(html, "lxml")  # the crawler parses with lxml
    seo = {}
    extract_image_data(soup, PAGE, seo)
    return seo["images"]


def analyse(images, url=PAGE):
    issues = ImagesMissingAltTextRule().evaluate({"images": images}, JOB, PROJECT, url)
    return SEORuleEngine.__new__(SEORuleEngine)._deduplicate_issues(issues)


class Memory:
    """seo_page_issues in memory (find / update_many with equality, $in, $nin, $set, $inc, $unset)."""

    def __init__(self, docs=()):
        self.docs = [copy.deepcopy(d) for d in docs]

    @staticmethod
    def _m(d, f):
        for k, v in f.items():
            if isinstance(v, dict) and "$in" in v:
                if d.get(k) not in v["$in"]:
                    return False
            elif isinstance(v, dict) and "$nin" in v:
                if d.get(k) in v["$nin"]:
                    return False
            elif d.get(k) != v:
                return False
        return True

    def find(self, f, p=None):
        return [copy.deepcopy(d) for d in self.docs if self._m(d, f)]

    def update_many(self, f, u):
        n = 0
        for d in self.docs:
            if self._m(d, f):
                d.update(u.get("$set", {}))
                for k, by in u.get("$inc", {}).items():
                    d[k] = d.get(k, 0) + by
                for k in u.get("$unset", {}):
                    d.pop(k, None)
                n += 1
        return type("R", (), {"modified_count": n})()


def persist(findings, url=PAGE):
    """What PAGE_ANALYSIS would have stored: the finding plus the lifecycle fields."""
    return [{**f, "_id": ObjectId(), "projectId": PROJECT, "page_url": url, "status": "open", "fix_count": 0, "regression_count": 0} for f in findings]


def revalidate(collection, html, url=PAGE):
    """What PAGE_ANALYSIS does for ONE successfully analysed page: classify, withdraw provable non-findings, reconcile."""
    images = crawl(html)
    keys = [f["dedup_key"] for f in analyse(images, url)]
    exclude_reclassified_alt_findings(collection, PROJECT, url, images, keys, AT)
    return reconcile_issue_lifecycle(collection, PROJECT, url, keys, AT)


def logo_doc(collection):
    return next(d for d in collection.docs if d["detected_value"] == LOGO)


class GenuinelyMissing(unittest.TestCase):
    def test_a_missing_alt_attribute_is_a_finding_that_says_so(self):
        images = crawl(page(logo("")))                      # no alt attribute at all
        found = [f for f in analyse(images) if f["detected_value"] == LOGO]
        self.assertEqual(len(found), 1)
        snap = found[0]["before_snapshot"]
        self.assertEqual(snap["altState"], "missing")
        self.assertEqual(snap["wpAttachmentId"], 130)
        self.assertEqual(snap["occurrences"], {"total": 1, "withAlt": 0, "withoutAlt": 1})

    def test_an_empty_alt_in_an_unnamed_link_is_a_finding(self):
        found = [f for f in analyse(crawl(page(logo('alt=""')))) if f["detected_value"] == LOGO]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["before_snapshot"]["altState"], "empty")
        self.assertTrue(found[0]["before_snapshot"]["inLink"], "the header logo is the only content of an unnamed link")

    def test_the_tracking_pixel_in_the_same_page_is_never_a_finding(self):
        found = analyse(crawl(page(logo('alt=""'))))
        self.assertTrue(all("facebook.com" not in f["detected_value"] for f in found))


class RenderedHtmlAlreadyHasMeaningfulAlt(unittest.TestCase):
    def test_no_finding_is_raised_for_an_image_whose_html_carries_alt(self):
        images = crawl(page(logo('alt="Sapphire Digital Agency"'), logo('alt="Sapphire Digital Agency"')))
        self.assertEqual([f for f in analyse(images) if f["detected_value"] == LOGO], [])

    def test_a_stale_open_finding_is_resolved_only_by_a_successful_reanalysis_that_no_longer_detects_it(self):
        stale = Memory(persist(analyse(crawl(page(logo('alt=""'))))))
        self.assertEqual(logo_doc(stale)["status"], "open")
        outcome = revalidate(stale, page(logo('alt="Sapphire Digital Agency"')))       # the live page now carries the alt
        self.assertEqual(outcome["resolved"], 1)
        d = logo_doc(stale)
        self.assertEqual((d["status"], d["fix_count"]), ("resolved", 1))
        self.assertEqual(d["resolved_at"], AT)
        self.assertNotIn("excluded_reason", d, "it was revalidated as fixed, not withdrawn")

    def test_a_page_that_was_not_reanalysed_keeps_its_finding(self):
        stale = Memory(persist(analyse(crawl(page(logo('alt=""'))))))
        revalidate(stale, page(logo('alt="Sapphire Digital Agency"')), url=OTHER_PAGE)   # a DIFFERENT page was analysed
        self.assertEqual(logo_doc(stale)["status"], "open")

    def test_the_media_library_is_never_consulted_by_the_audit_so_it_can_never_resolve_a_finding(self):
        # Reconciliation has no media-library input: with the header still alt="", the finding stays open however the library looks.
        stale = Memory(persist(analyse(crawl(page(logo('alt=""'))))))
        self.assertEqual(revalidate(stale, page(logo('alt=""')))["resolved"], 0)
        self.assertEqual(logo_doc(stale)["status"], "open")


class SameImageUsedTwice(unittest.TestCase):
    """The real #130 shape: header logo alt="" in an unnamed link, footer logo with meaningful alt."""

    HTML = page(logo('alt=""'), logo('alt="Sapphire Digital Agency"'))

    def test_the_use_with_alt_does_not_hide_the_use_without_it(self):
        images = crawl(self.HTML)
        self.assertEqual(sum(1 for i in images if i["src"] == LOGO), 2)
        found = [f for f in analyse(images) if f["detected_value"] == LOGO]
        self.assertEqual(len(found), 1, "one finding per image file")
        self.assertEqual(found[0]["before_snapshot"]["occurrences"], {"total": 2, "withAlt": 1, "withoutAlt": 1})
        self.assertTrue(found[0]["before_snapshot"]["inLink"], "the finding describes the HEADER use, the one without alt")

    def test_the_finding_stays_open_across_a_recrawl_while_the_header_is_unchanged(self):
        mem = Memory(persist(analyse(crawl(self.HTML))))
        out = revalidate(mem, self.HTML)
        self.assertEqual((out["resolved"], out["still_open_refreshed"]), (0, 1))
        self.assertEqual(logo_doc(mem)["status"], "open")

    def test_it_resolves_when_the_header_use_gets_alt_and_only_then(self):
        mem = Memory(persist(analyse(crawl(self.HTML))))
        revalidate(mem, page(logo('alt=""'), logo('alt=""')))                                   # footer lost its alt: still open
        self.assertEqual(logo_doc(mem)["status"], "open")
        revalidate(mem, page(logo('alt="Sapphire Digital Agency"'), logo('alt="Sapphire Digital Agency"')))
        self.assertEqual((logo_doc(mem)["status"], logo_doc(mem)["fix_count"]), ("resolved", 1))

    def test_two_empty_uses_are_still_one_finding(self):
        found = [f for f in analyse(crawl(page(logo('alt=""'), logo('alt=""')))) if f["detected_value"] == LOGO]
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["before_snapshot"]["occurrences"], {"total": 2, "withAlt": 0, "withoutAlt": 2})

    def test_a_regression_reopens_a_resolved_finding(self):
        mem = Memory(persist(analyse(crawl(self.HTML))))
        revalidate(mem, page(logo('alt="x y"'), logo('alt="x y"')))
        self.assertEqual(logo_doc(mem)["status"], "resolved")
        revalidate(mem, self.HTML)
        self.assertEqual((logo_doc(mem)["status"], logo_doc(mem)["regression_count"]), ("open", 1))


if __name__ == "__main__":
    unittest.main()
