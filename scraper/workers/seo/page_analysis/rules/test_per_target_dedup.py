"""The engine keeps ONE finding PER IMAGE for the alt-text rule (stdlib unittest). Run from python_workers/:
    python -m unittest scraper.workers.seo.page_analysis.rules.test_per_target_dedup -v

Before: the engine's global dedup key was rule_id + message + url, and every alt finding on a page has the same message, so six
unlabelled images collapsed to the FIRST one — often a tracking pixel that hid every real image.
"""

import unittest

from scraper.workers.seo.page_analysis.rules.categories.image_rules import ImagesMissingAltTextRule
from scraper.workers.seo.page_analysis.rules.seo_rule_engine import PER_TARGET_RULE_IDS, SEORuleEngine

JOB, PROJECT, PAGE = "64b7f3a2c9e77a0012345678", "64b7f3a2c9e77a0012345679", "https://site.example/about-us"
FB = "https://www.facebook.com/tr?id=1064713942451011&ev=PageView&noscript=1"


def run_through_engine(images):
    issues = ImagesMissingAltTextRule().evaluate({"images": images}, JOB, PROJECT, PAGE)
    return SEORuleEngine.__new__(SEORuleEngine)._deduplicate_issues(issues)


def upload(n):
    return {"src": f"https://site.example/wp-content/uploads/2025/12/img{n}.webp", "alt": "", "alt_state": "empty", "width": "120", "height": "120"}


class PerImageFindings(unittest.TestCase):
    def test_every_unlabelled_image_on_a_page_survives_the_engine(self):
        kept = run_through_engine([upload(i) for i in range(6)])
        self.assertEqual(len(kept), 6)
        self.assertEqual(len({i["dedup_key"] for i in kept}), 6)

    def test_the_real_sapphire_shape_a_tracker_first_then_real_images_reports_only_the_real_images(self):
        images = [{"src": FB, "alt": "", "width": "1", "height": "1"}] + [upload(i) for i in range(5)]
        kept = run_through_engine(images)
        self.assertEqual(len(kept), 5, "the pixel is not a finding and does not hide the real images")
        self.assertTrue(all("facebook.com" not in i["detected_value"] for i in kept))

    def test_a_genuinely_duplicated_image_is_still_one_finding(self):
        self.assertEqual(len(run_through_engine([upload(1), upload(1)])), 1)

    def test_other_rules_keep_their_existing_dedup_behaviour(self):
        self.assertEqual(PER_TARGET_RULE_IDS, frozenset({"images_missing_alt_text"}))
        same = [{"rule_id": "some_other_rule", "issue_message": "m", "page_url": PAGE, "data_path": f"p{i}"} for i in range(3)]
        self.assertEqual(len(SEORuleEngine.__new__(SEORuleEngine)._deduplicate_issues(same)), 1)


if __name__ == "__main__":
    unittest.main()
