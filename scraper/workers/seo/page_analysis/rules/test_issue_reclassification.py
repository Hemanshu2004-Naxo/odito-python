"""Stale tracking-pixel findings are WITHDRAWN (status "excluded"), never "resolved" (stdlib unittest, in-memory collection). Run from python_workers/:
    python -m unittest scraper.workers.seo.page_analysis.rules.test_issue_reclassification -v
"""

import copy
import datetime
import unittest

from bson.objectid import ObjectId

from scraper.workers.seo.page_analysis.rules.issue_identity import reconcile_issue_lifecycle
from scraper.workers.seo.page_analysis.rules.issue_reclassification import (
    EXCLUDED_STATUS, exclude_reclassified_alt_findings, select_excludable, tracking_srcs_of,
)

PROJECT = ObjectId()
PAGE = "https://site.example/about-us"
FB = "https://www.facebook.com/tr?id=1064713942451011&ev=PageView&noscript=1"
AT = datetime.datetime(2026, 10, 16, 12, 0, 0)


class Result:
    def __init__(self, n): self.modified_count = n


class FakeCollection:
    """Just enough of a pymongo collection: equality, $in and $nin filters, $set/$inc/$unset updates."""

    def __init__(self, docs): self.docs = [copy.deepcopy(d) for d in docs]

    @staticmethod
    def _match(doc, flt):
        for k, v in flt.items():
            if isinstance(v, dict) and "$in" in v:
                if doc.get(k) not in v["$in"]: return False
            elif isinstance(v, dict) and "$nin" in v:
                if doc.get(k) in v["$nin"]: return False
            elif doc.get(k) != v:
                return False
        return True

    def find(self, flt, projection=None): return [copy.deepcopy(d) for d in self.docs if self._match(d, flt)]

    def update_many(self, flt, upd):
        n = 0
        for d in self.docs:
            if not self._match(d, flt): continue
            d.update(upd.get("$set", {}))
            for k, by in upd.get("$inc", {}).items(): d[k] = d.get(k, 0) + by
            for k in upd.get("$unset", {}): d.pop(k, None)
            n += 1
        return Result(n)

    def get(self, _id): return next(d for d in self.docs if d["_id"] == _id)


def finding(src, status="open", page=PAGE, rule="images_missing_alt_text", **extra):
    return {"_id": ObjectId(), "projectId": PROJECT, "page_url": page, "rule_id": rule, "issue_code": rule, "status": status,
            "detected_value": src, "dedup_key": f"{rule}|{page}|{src}", "fix_count": 0, "regression_count": 0, **extra}


class Selection(unittest.TestCase):
    def test_a_tracking_url_is_selected_by_its_own_url(self):
        d = finding(FB)
        self.assertEqual(select_excludable([d], PAGE, set(), []), [d["_id"]])

    def test_a_real_image_is_never_selected(self):
        docs = [finding("https://site.example/wp-content/uploads/2024/10/a.jpg"), finding("https://cdn.example.com/hero.jpg"),
                finding("https://www.facebook.com/sapphire/picture")]
        self.assertEqual(select_excludable(docs, PAGE, set(), []), [])

    def test_a_still_detected_finding_is_left_alone_even_if_it_looks_like_a_tracker(self):
        d = finding(FB)
        self.assertEqual(select_excludable([d], PAGE, set(), [d["dedup_key"]]), [])

    def test_a_declared_1x1_image_in_this_runs_crawl_selects_its_stale_finding(self):
        src = "https://stats.example.net/p.gif"
        srcs = tracking_srcs_of([{"src": src, "width": "1", "height": "1"}, {"src": "https://site.example/a.jpg", "width": "800", "height": "600"}], PAGE)
        self.assertEqual(srcs, {src})
        d = finding(src)
        self.assertEqual(select_excludable([d], PAGE, srcs, []), [d["_id"]])


class Lifecycle(unittest.TestCase):
    def run_pipeline(self, docs, page_images, current_keys=()):
        col = FakeCollection(docs)
        reclass = exclude_reclassified_alt_findings(col, PROJECT, PAGE, page_images, list(current_keys), AT)
        lifecycle = reconcile_issue_lifecycle_fake(col, current_keys)
        return col, reclass, lifecycle

    def test_the_stale_pixel_is_excluded_not_resolved_and_no_fix_is_counted(self):
        pixel = finding(FB)
        col, reclass, _ = self.run_pipeline([pixel], [{"src": FB, "width": "1", "height": "1"}])
        doc = col.get(pixel["_id"])
        self.assertEqual(reclass, {"excluded": 1, "reinstated": 0})
        self.assertEqual(doc["status"], EXCLUDED_STATUS)
        self.assertEqual(doc["fix_count"], 0, "withdrawn is not fixed")
        self.assertEqual(doc["excluded_reason"], "tracking_endpoint")
        self.assertEqual(doc["excluded_at"], AT)
        self.assertNotIn("resolved_at", doc)
        self.assertEqual(len(col.docs), 1, "nothing is deleted")

    def test_other_findings_are_untouched_and_a_genuinely_fixed_image_is_still_resolved_normally(self):
        pixel = finding(FB)
        fixed = finding("https://site.example/wp-content/uploads/2024/10/fixed.jpg")      # no longer detected: really fixed
        still = finding("https://site.example/wp-content/uploads/2024/10/still.jpg")      # still detected
        other_issue = finding("https://site.example/x", rule="title_missing")
        other_page = finding(FB, page="https://site.example/other")
        col, reclass, lifecycle = self.run_pipeline([pixel, fixed, still, other_issue, other_page], [], current_keys=[still["dedup_key"]])
        self.assertEqual(reclass["excluded"], 1)
        self.assertEqual(col.get(pixel["_id"])["status"], EXCLUDED_STATUS)
        self.assertEqual(col.get(fixed["_id"])["status"], "resolved")
        self.assertEqual(col.get(fixed["_id"])["fix_count"], 1, "a real fix still counts")
        self.assertEqual(col.get(still["_id"])["status"], "open")
        self.assertEqual(col.get(other_issue["_id"])["status"], "resolved", "other issue types follow the normal lifecycle")
        self.assertEqual(col.get(other_page["_id"])["status"], "open", "another page is never touched")

    def test_excluded_findings_are_not_picked_up_again_by_the_lifecycle(self):
        pixel = finding(FB)
        col, _, _ = self.run_pipeline([pixel], [])
        reconcile_issue_lifecycle_fake(col, [])
        self.assertEqual(col.get(pixel["_id"])["status"], EXCLUDED_STATUS)
        self.assertEqual(col.get(pixel["_id"])["fix_count"], 0)

    def test_running_twice_changes_nothing_more(self):
        pixel = finding(FB)
        col, first, _ = self.run_pipeline([pixel], [])
        second = exclude_reclassified_alt_findings(col, PROJECT, PAGE, [], [], AT)
        self.assertEqual((first["excluded"], second["excluded"]), (1, 0))

    def test_a_finding_detected_again_is_reinstated_without_a_regression(self):
        d = finding(FB, status=EXCLUDED_STATUS, excluded_by="image_classifier_v1", excluded_reason="tracking_endpoint", excluded_at=AT)
        col = FakeCollection([d])
        out = exclude_reclassified_alt_findings(col, PROJECT, PAGE, [], [d["dedup_key"]], AT)
        doc = col.get(d["_id"])
        self.assertEqual(out["reinstated"], 1)
        self.assertEqual((doc["status"], doc["regression_count"]), ("open", 0))
        self.assertNotIn("excluded_reason", doc)

    def test_a_manually_excluded_finding_of_another_origin_is_not_reinstated(self):
        d = finding(FB, status=EXCLUDED_STATUS, excluded_by="someone_else")
        col = FakeCollection([d])
        self.assertEqual(exclude_reclassified_alt_findings(col, PROJECT, PAGE, [], [d["dedup_key"]], AT)["reinstated"], 0)


def reconcile_issue_lifecycle_fake(col, current_keys):
    # The real function, against the in-memory collection (it only uses update_many).
    return reconcile_issue_lifecycle(col, PROJECT, PAGE, list(current_keys), AT)


if __name__ == "__main__":
    unittest.main()


class DecorativeFindings(unittest.TestCase):
    """Stale findings for images that are decorative by evidence are withdrawn — never resolved as if fixed."""

    def snap(self, **over):
        return {"altState": "empty", "role": None, "ariaHidden": False, "inLink": False, "linkText": None, "linkTitle": None, "linkLabel": None, **over}

    def test_decorative_by_evidence_is_withdrawn_with_its_own_reason(self):
        explicit = finding("https://site.example/wp-content/uploads/a.webp", before_snapshot=self.snap(role="presentation"))
        named = finding("https://site.example/wp-content/uploads/b.webp", before_snapshot=self.snap(inLink=True, linkText="Case study"))
        col = FakeCollection([explicit, named])
        out = exclude_reclassified_alt_findings(col, PROJECT, PAGE, [], [], AT)
        self.assertEqual(out["excluded"], 2)
        self.assertEqual({col.get(explicit["_id"])["excluded_reason"], col.get(named["_id"])["excluded_reason"]}, {"decorative_image"})
        self.assertEqual(col.get(explicit["_id"])["fix_count"], 0, "withdrawn is not fixed")

    def test_an_empty_alt_alone_and_an_unnamed_link_logo_are_NOT_withdrawn(self):
        plain = finding("https://site.example/wp-content/uploads/c.webp", before_snapshot=self.snap())
        logo = finding("https://site.example/wp-content/uploads/logo.webp", before_snapshot=self.snap(inLink=True, role="presentation", ariaHidden=True))
        col = FakeCollection([plain, logo])
        self.assertEqual(exclude_reclassified_alt_findings(col, PROJECT, PAGE, [], [plain["dedup_key"], logo["dedup_key"]], AT)["excluded"], 0)
        # even if they were not detected this run, an unnamed-link image is not provably decorative
        col2 = FakeCollection([logo])
        self.assertEqual(exclude_reclassified_alt_findings(col2, PROJECT, PAGE, [], [], AT)["excluded"], 0)

    def test_a_finding_with_no_stored_evidence_is_left_to_the_normal_lifecycle(self):
        old = finding("https://site.example/wp-content/uploads/d.webp")
        self.assertEqual(select_excludable([old], PAGE, set(), []), [])
