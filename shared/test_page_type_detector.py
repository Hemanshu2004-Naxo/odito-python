"""Page-type detection: title wording and query-string roots.

Regression for the GEO Hub audit (2026-11-26, Krishna Eye Centre): the bare
title rule `\\babout\\b` typed articles such as "Everything you need to know
about Glaucoma" as About pages, and "/?post_type=events" was typed Homepage
because the URL check ignored the query string.

Run from python_workers/:
    python -m unittest shared.test_page_type_detector -v
"""

import unittest

from shared.page_type_detector import page_type_detector as d


class TitleWording(unittest.TestCase):
    def test_about_inside_an_article_title_is_not_an_about_page(self):
        for title in ("Everything you need to know about Glaucoma", "6 Important Facts About Glaucoma You Should Know!",
                      "Busted! Top 5 Misconceptions About Cataract Surgery Debunked"):
            with self.subTest(title=title):
                self.assertNotEqual(d.detect_structured(url="https://k.example/" + title.lower().replace(" ", "-"), title=title, h1=title)["name"], "About")

    def test_real_about_and_contact_titles_still_detected(self):
        self.assertEqual(d.detect_structured(url="https://k.example/our-team-page", title="About Krishna Eye Centre")["name"], "About")
        self.assertEqual(d.detect_structured(url="https://k.example/x", title="Clinic | Mumbai", h1="About Us")["name"], "About")
        self.assertEqual(d.detect_structured(url="https://k.example/x", title="Contact")["name"], "Contact")
        self.assertEqual(d.detect_structured(url="https://k.example/x", title="Book an appointment", h1="Contact us")["name"], "Contact")

    def test_contact_lenses_is_not_a_contact_page(self):
        self.assertNotEqual(d.detect_structured(url="https://k.example/lens-guide", title="Contact lenses: a buying guide")["name"], "Contact")


class QueryStringRoot(unittest.TestCase):
    def test_root_with_query_is_not_the_homepage(self):
        for url in ("https://k.example/?post_type=events", "https://k.example/?p=123", "https://k.example/?s=cataract"):
            with self.subTest(url=url):
                self.assertNotEqual(d.detect_structured(url=url)["name"], "Homepage")

    def test_plain_root_is_still_the_homepage(self):
        self.assertEqual(d.detect_structured(url="https://k.example/")["name"], "Homepage")
        self.assertEqual(d.detect_structured(url="https://k.example")["name"], "Homepage")


if __name__ == "__main__":
    unittest.main()
