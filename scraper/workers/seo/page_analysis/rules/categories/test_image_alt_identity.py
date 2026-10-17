"""ALT finding data contract (stdlib unittest, no network).

A finding must identify the EXACT image and tell a missing alt attribute from an intentionally empty one, without
changing which images are flagged. Run from python_workers/:
    python -m unittest scraper.workers.seo.page_analysis.rules.categories.test_image_alt_identity -v
"""

import unittest

from bs4 import BeautifulSoup

from scraper.shared.image_identity import alt_state, image_identity_hints, is_tracking_pixel, srcset_urls, wp_attachment_id
from scraper.workers.seo.page_analysis.rules.categories.image_rules import ImagesMissingAltTextRule

JOB = "64b7f3a2c9e77a0012345678"
PROJECT = "64b7f3a2c9e77a0012345679"
BASE = "https://site.example/"


def img(html):
    return BeautifulSoup(html, "html.parser").find("img")


class AltState(unittest.TestCase):
    def test_missing_empty_present_and_blank_are_four_different_states(self):
        self.assertEqual(alt_state(img('<img src="/a.jpg">')), "missing")
        self.assertEqual(alt_state(img('<img src="/a.jpg" alt="">')), "empty")
        self.assertEqual(alt_state(img('<img src="/a.jpg" alt="Dr Rao">')), "present")
        self.assertEqual(alt_state(img('<img src="/a.jpg" alt="   ">')), "blank")


class WordPressAttachmentHint(unittest.TestCase):
    def test_the_wp_image_class_is_read_as_a_hint(self):
        self.assertEqual(wp_attachment_id(img('<img src="/a.jpg" class="aligncenter wp-image-42 size-large">')), 42)

    def test_no_class_a_lookalike_or_two_different_ids_give_no_hint(self):
        self.assertIsNone(wp_attachment_id(img('<img src="/a.jpg">')))
        self.assertIsNone(wp_attachment_id(img('<img src="/a.jpg" class="wp-image-42x">')))
        self.assertIsNone(wp_attachment_id(img('<img src="/a.jpg" class="wp-image-1 wp-image-2">')), "ambiguous is not a hint")


class ResponsiveUrls(unittest.TestCase):
    def test_srcset_is_resolved_to_absolute_urls_deduplicated_and_data_uris_dropped(self):
        tag = img('<img src="/a.jpg" srcset="/a-300x200.jpg 300w, /a-300x200.jpg 300w, data:image/gif;base64,AAA 1w, https://cdn.example/a.jpg 2x">')
        self.assertEqual(srcset_urls(tag, BASE), ["https://site.example/a-300x200.jpg", "https://cdn.example/a.jpg"])

    def test_the_real_url_of_a_lazy_loaded_image_is_kept(self):
        hints = image_identity_hints(img('<img src="data:image/gif;base64,AAA" data-src="/real.jpg">'), BASE)
        self.assertEqual(hints["lazy_src"], "https://site.example/real.jpg")


class Context(unittest.TestCase):
    def test_caption_link_and_role_are_captured_as_context_not_identity(self):
        soup = BeautifulSoup('<figure><a href="/x" title="Open"><img src="/a.jpg" role="Presentation" aria-hidden="true"></a><figcaption> Dr  Rao with a patient </figcaption></figure>', "html.parser")
        hints = image_identity_hints(soup.find("img"), BASE)
        self.assertEqual(hints["figcaption"], "Dr Rao with a patient")
        self.assertEqual(hints["link_title"], "Open")
        self.assertTrue(hints["in_link"])
        self.assertTrue(hints["aria_hidden"])
        self.assertEqual(hints["role"], "presentation")


class TrackingPixel(unittest.TestCase):
    FB_PIXEL = '<noscript><img height="1" width="1" style="display:none" src="https://www.facebook.com/tr?id=1064713942451011&ev=PageView&noscript=1"/></noscript>'

    def test_the_facebook_pixel_noscript_fallback_is_a_tracking_pixel(self):
        # html.parser (the non-JS fetch path) exposes the <img> inside <noscript>, which is how it became a "finding".
        self.assertTrue(is_tracking_pixel(img(self.FB_PIXEL)))
        self.assertTrue(image_identity_hints(img(self.FB_PIXEL), BASE)["tracking_pixel"])

    def test_pixel_sizes_are_read_from_the_markup_only(self):
        self.assertTrue(is_tracking_pixel(img('<img src="/p.gif" width="1px" height=" 1 ">')))
        self.assertTrue(is_tracking_pixel(img('<img src="/p.gif" width="0" height="0">')))

    def test_real_and_ambiguous_images_are_never_treated_as_pixels(self):
        self.assertFalse(is_tracking_pixel(img('<img src="/a.jpg" width="1" height="400">')), "a 1px-wide banner is not a pixel")
        self.assertFalse(is_tracking_pixel(img('<img src="/a.jpg" width="1">')), "one dimension alone is not enough")
        self.assertFalse(is_tracking_pixel(img('<img src="/a.jpg">')))
        self.assertFalse(is_tracking_pixel(img('<img src="/a.jpg" width="100%" height="1">')), "a percentage is not a pixel size")
        # A host name alone never decides: a facebook.com image without a declared 1x1 size is still judged as an image.
        self.assertFalse(is_tracking_pixel(img('<img src="https://www.facebook.com/tr?id=1" alt="">')))


class DecorativeEvidence(unittest.TestCase):
    """An empty alt alone is NOT proof of a decorative image; explicit markup or a named link is."""

    def run_rule(self, images):
        return ImagesMissingAltTextRule().evaluate({"images": images}, JOB, PROJECT, "https://site.example/page")

    def img(self, **over):
        return {"src": "https://site.example/wp-content/uploads/2025/12/a.webp", "alt": "", "alt_state": "empty", "in_link": False, "role": None, "aria_hidden": False, "link_text": None, "link_title": None, "link_label": None, **over}

    def test_explicit_decorative_markup_is_not_a_finding(self):
        self.assertEqual(self.run_rule([self.img(role="presentation")]), [])
        self.assertEqual(self.run_rule([self.img(role="none")]), [])
        self.assertEqual(self.run_rule([self.img(aria_hidden=True)]), [])

    def test_an_empty_alt_alone_is_still_a_finding_to_review(self):
        # a builder prints alt="" when its field is blank: that is a missing description, not an author's choice
        self.assertEqual(len(self.run_rule([self.img()])), 1)
        self.assertEqual(len(self.run_rule([self.img(alt_state="missing", alt=None)])), 1)

    def test_alt_empty_inside_a_link_that_already_has_a_name_is_correct(self):
        self.assertEqual(self.run_rule([self.img(in_link=True, link_text="Read our case study")]), [])
        self.assertEqual(self.run_rule([self.img(in_link=True, link_title="Case study")]), [])
        self.assertEqual(self.run_rule([self.img(in_link=True, link_label="Home")]), [])

    def test_the_only_content_of_an_unnamed_link_is_never_decorative(self):
        # the real Sapphire header logo: <a href="/"><img alt=""></a> — the link has no accessible name
        self.assertEqual(len(self.run_rule([self.img(in_link=True)])), 1)
        self.assertEqual(len(self.run_rule([self.img(in_link=True, role="presentation", aria_hidden=True)])), 1)

    def test_a_missing_alt_attribute_in_a_named_link_is_still_reported(self):
        # only an explicit alt="" counts as the author's statement; a missing attribute is not
        self.assertEqual(len(self.run_rule([self.img(in_link=True, link_text="Case study", alt_state="missing", alt=None)])), 1)

    def test_the_link_label_is_extracted_from_aria_label(self):
        soup = BeautifulSoup('<a href="/" aria-label="Home"><img src="/a.webp" alt=""></a>', "html.parser")
        self.assertEqual(image_identity_hints(soup.find("img"), BASE)["link_label"], "Home")


class RuleFindings(unittest.TestCase):
    def run_rule(self, images):
        return ImagesMissingAltTextRule().evaluate({"images": images}, JOB, PROJECT, "https://site.example/page")

    def test_detection_is_unchanged_missing_and_empty_are_still_flagged_and_present_is_not(self):
        issues = self.run_rule([
            {"src": "https://site.example/a.jpg", "alt": "", "alt_state": "missing"},
            {"src": "https://site.example/b.jpg", "alt": "", "alt_state": "empty"},
            {"src": "https://site.example/c.jpg", "alt": "A real description", "alt_state": "present"},
        ])
        self.assertEqual([i["detected_value"] for i in issues], ["https://site.example/a.jpg", "https://site.example/b.jpg"])
        self.assertEqual(len({i["dedup_key"] for i in issues}), 2, "one finding per image")

    def test_a_tracking_pixel_is_not_flagged_but_a_real_image_next_to_it_still_is(self):
        issues = self.run_rule([
            {"src": "https://www.facebook.com/tr?id=1&ev=PageView&noscript=1", "alt": "", "alt_state": "missing", "tracking_pixel": True},
            {"src": "https://site.example/a.jpg", "alt": "", "alt_state": "missing", "tracking_pixel": False},
        ])
        self.assertEqual([i["detected_value"] for i in issues], ["https://site.example/a.jpg"])

    def test_the_snapshot_carries_the_identity_facts(self):
        [issue] = self.run_rule([{
            "src": "https://site.example/wp-content/uploads/2024/10/a-768x512.jpg", "alt": "", "alt_state": "empty",
            "wp_attachment_id": 42, "srcset_urls": ["https://site.example/wp-content/uploads/2024/10/a-300x200.jpg"], "lazy_src": None,
            "role": "presentation", "aria_hidden": True, "in_link": True, "figcaption": "A caption", "link_text": None, "link_title": None,
        }])
        snap = issue["before_snapshot"]
        self.assertEqual(snap["type"], "image_alt")
        self.assertEqual(snap["src"], "https://site.example/wp-content/uploads/2024/10/a-768x512.jpg")
        self.assertIsNone(snap["alt"])
        self.assertEqual(snap["altState"], "empty")
        self.assertEqual(snap["wpAttachmentId"], 42)
        self.assertEqual(snap["srcsetUrls"], ["https://site.example/wp-content/uploads/2024/10/a-300x200.jpg"])
        self.assertTrue(snap["ariaHidden"])
        self.assertTrue(snap["inLink"], "aria-hidden is not decorative when the image is the only content of an unnamed link")
        self.assertEqual(snap["role"], "presentation")
        self.assertEqual(snap["figcaption"], "A caption")

    def test_a_record_crawled_before_these_facts_existed_is_honestly_unknown(self):
        [issue] = self.run_rule([{"src": "https://site.example/a.jpg", "alt": ""}])
        snap = issue["before_snapshot"]
        self.assertEqual(snap["altState"], "unknown")
        self.assertIsNone(snap["wpAttachmentId"])
        self.assertEqual(snap["srcsetUrls"], [])


if __name__ == "__main__":
    unittest.main()
