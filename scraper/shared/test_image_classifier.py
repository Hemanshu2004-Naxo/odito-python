"""Image resource classification (stdlib unittest, no network). Run from python_workers/:
    python -m unittest scraper.shared.test_image_classifier -v
"""

import json
import os
import unittest

from bs4 import BeautifulSoup

from scraper.shared.image_classifier import (
    CONTENT, EXTERNAL, TRACKING, WP_MEDIA, classify_image, classify_image_record, has_pixel_dimensions, is_tracking_endpoint,
)
from scraper.shared.image_identity import image_identity_hints

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "image_resource_cases.json")
with open(FIXTURE, encoding="utf-8") as fh:
    DATA = json.load(fh)


class SharedCases(unittest.TestCase):
    def test_every_shared_case_classifies_as_expected(self):
        for c in DATA["cases"]:
            with self.subTest(c["name"]):
                got = classify_image(c["src"], page_url=DATA["pageUrl"], width=c.get("width"), height=c.get("height"), lazy_src=c.get("lazy_src"))
                self.assertEqual(got["kind"], c["kind"])
                self.assertEqual(got["actionable"], c["kind"] != TRACKING)

    def test_only_trackers_are_withheld_everything_else_stays_reported(self):
        kinds = {c["kind"] for c in DATA["cases"]}
        self.assertTrue({"wp_media", "theme_asset", "plugin_asset", "core_asset", "external_image", "content_image", "data_url"} <= kinds)
        for c in DATA["cases"]:
            if c["kind"] != TRACKING:
                self.assertTrue(classify_image(c["src"], page_url=DATA["pageUrl"], width=c.get("width"), height=c.get("height"), lazy_src=c.get("lazy_src"))["actionable"], c["name"])


class Evidence(unittest.TestCase):
    def test_evidence_never_repeats_the_tracking_identifier(self):
        got = classify_image("https://www.facebook.com/tr?id=1064713942451011&ev=PageView&noscript=1", page_url="https://site.example/")
        self.assertNotIn("1064713942451011", " ".join(got["evidence"]))

    def test_a_host_alone_never_decides(self):
        self.assertFalse(is_tracking_endpoint("https://www.facebook.com/sapphire/picture"))
        self.assertTrue(is_tracking_endpoint("https://www.facebook.com/tr?id=1"))

    def test_pixel_dimensions_need_both_sides_as_plain_pixels(self):
        self.assertTrue(has_pixel_dimensions("1", "1"))
        self.assertTrue(has_pixel_dimensions(1, 0))
        self.assertFalse(has_pixel_dimensions("1", None))
        self.assertFalse(has_pixel_dimensions("100%", "1"))
        self.assertFalse(has_pixel_dimensions("2", "2"))


class StoredRecordsAndExtraction(unittest.TestCase):
    def test_a_stored_record_from_before_the_hints_existed_is_still_classified(self):
        rec = {"src": "https://www.facebook.com/tr?id=1&ev=PageView&noscript=1", "alt": "", "width": None, "height": None}
        self.assertEqual(classify_image_record(rec, page_url="https://site.example/")["kind"], TRACKING)

    def test_extraction_hints_carry_the_kind_and_the_noscript_context(self):
        soup = BeautifulSoup('<noscript><img height="1" width="1" style="display:none" src="https://www.facebook.com/tr?id=1&ev=PageView&noscript=1"/></noscript>', "html.parser")
        hints = image_identity_hints(soup.find("img"), "https://site.example/")
        self.assertEqual(hints["resource_kind"], TRACKING)
        self.assertTrue(hints["tracking_pixel"])
        self.assertTrue(hints["in_noscript"])

    def test_a_real_upload_and_an_external_image_are_not_trackers_in_extraction(self):
        soup = BeautifulSoup('<img src="/wp-content/uploads/2024/10/a.jpg"><img src="https://cdn.example.com/x.jpg">', "html.parser")
        a, b = soup.find_all("img")
        self.assertEqual(image_identity_hints(a, "https://site.example/")["resource_kind"], WP_MEDIA)
        self.assertEqual(image_identity_hints(b, "https://site.example/")["resource_kind"], EXTERNAL)
        self.assertFalse(image_identity_hints(b, "https://site.example/")["tracking_pixel"])
        self.assertEqual(image_identity_hints(soup.new_tag("img", src="/p.jpg"), "https://site.example/")["resource_kind"], CONTENT)


if __name__ == "__main__":
    unittest.main()
