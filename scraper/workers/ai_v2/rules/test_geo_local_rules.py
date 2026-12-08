"""GEO Hub phase 2A: clinic schema extraction + the local GEO rules evaluate their own evidence.

Regression for the GEO Hub audit (2026-11-26): on the Krishna Eye Centre
snapshot all seven local GEO issues listed the same 11 URLs because
  - LocalBusiness detection was a hard-coded subtype list that missed
    ["Hospital", "Organization"] and the plugin-emitted "Optometric";
  - every rule FAILed unconditionally when that detection failed;
  - the Maps regex required src="https://..." and missed
    data-lazy-src="//www.google.com/maps/embed?...";
  - GEO-G3 demanded AggregateRating on the business's own site.

The KRISHNA_* fixtures are a sanitized reproduction of the stored homepage
crawl (seo_page_data, job 6acf72f5…, Oct 2026): the same JSON-LD nodes and
the same page structure (top bar with timings + phone, navbar, H1, lazy-loaded
Maps iframes, footer), trimmed to what these rules read.

Stdlib unittest only; no database (the `db` module is stubbed before import).

Run from python_workers/:
    python -m unittest scraper.workers.ai_v2.rules.test_geo_local_rules -v
"""

import copy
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

from scraper.workers.ai_v2.extraction.schema import extract_schema, flatten_jsonld, is_clinic_node  # noqa: E402
from scraper.workers.ai_v2.extraction.geo import (  # noqa: E402
    extract_geo, opening_main_text, phones_equivalent, resolve_city,
)
from scraper.workers.ai_v2.extraction import extractor  # noqa: E402
from scraper.workers.ai_v2.rules.loader import load_all_rules, _ALL_RULES  # noqa: E402
from scraper.workers.ai_v2.rules.retired import RETIRED_RULE_IDS  # noqa: E402
from scraper.workers.ai_v2.rules.schema_hierarchy import satisfies_type  # noqa: E402
from scraper.workers.ai_v2.rules.categories.geo.entity_authority import (  # noqa: E402
    RuleGEO059LocalBusinessSchema, RuleGEO060GeoCoordinates, RuleGEO061OpeningHours,
)
from scraper.workers.ai_v2.rules.categories.geo.knowledge_graph_score import (  # noqa: E402
    RuleGEO062MapsEmbed, RuleGEO063CityMention,
)
from scraper.workers.ai_v2.rules.categories.geo.brand_corroboration import RuleGEOG1NAPConsistency  # noqa: E402


# ── Sanitized Krishna Eye Centre homepage snapshot ────────────────────────────

ADDRESS_HOSPITAL = {
    "@type": "PostalAddress",
    "streetAddress": "2-A, 2nd Floor, Trust House, Global Hospital Annexe, Dr Ernest Borges Road,",
    "addressLocality": "Parel", "addressRegion": "Mumbai", "postalCode": "400012", "addressCountry": "India",
}

KRISHNA_STRUCTURED_DATA = [
    {"@type": "Place", "@id": "https://krishnaeyecentre.com/#place",
     "geo": {"@type": "GeoCoordinates", "latitude": "18.999509346770502", "longitude": " 72.84003516951094"},
     "hasMap": "https://www.google.com/maps/search/?api=1&amp;query=18.999509346770502, 72.84003516951094",
     "address": ADDRESS_HOSPITAL},
    {"@type": ["Hospital", "Organization"], "@id": "https://krishnaeyecentre.com/#organization",
     "name": "Krishna Eye Centre", "url": "https://krishnaeyecentre.com/", "email": "info@krishnaeyecentre.com",
     "address": ADDRESS_HOSPITAL, "priceRange": "$$",
     "openingHours": ["Monday,Tuesday,Wednesday,Thursday,Friday,Saturday,Sunday 09:00-17:00"],
     "location": {"@id": "https://krishnaeyecentre.com/#place"}, "telephone": "+918447637606"},
    {"@type": "WebSite", "@id": "https://krishnaeyecentre.com/#website", "url": "https://krishnaeyecentre.com",
     "name": "Krishna Eye Centre", "publisher": {"@id": "https://krishnaeyecentre.com/#organization"}},
    {"@type": "WebPage", "@id": "https://krishnaeyecentre.com/#webpage", "url": "https://krishnaeyecentre.com/",
     "about": {"@id": "https://krishnaeyecentre.com/#organization"}},
    {"@context": "https://schema.org", "@type": "Optometric", "name": "Krishna Eye Centre", "@id": "",
     "url": "https://krishnaeyecentre.com/", "telephone": "8447637606", "priceRange": "$$",
     "address": {"@type": "PostalAddress",
                 "streetAddress": "2-A, 2nd Floor, Trust House, Global Hospital Annexe, Dr Ernest Borges Road, Parel (E)",
                 "addressLocality": "Mumbai", "postalCode": "400012", "addressCountry": "IN"},
     "geo": {"@type": "GeoCoordinates", "latitude": 18.9993702, "longitude": 72.84058759999999},
     "openingHoursSpecification": {"@type": "OpeningHoursSpecification",
                                   "dayOfWeek": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"],
                                   "opens": "10:00", "closes": "19:00"},
     "sameAs": ["https://www.facebook.com/krishnaeyecentre", "https://www.instagram.com/kec_mumbai/"]},
]

_MAP_PB = "!1m18!1m12!1m3!1d7544.925754516226!2d72.83750659396108!3d18.99!2m3!1f0!2f0!3f0!3m2!1i1024!2i768!4f13.1!3m3!1m2!1s0x0%3A0x0!2sKrishna+Eye+Centre!5e0!3m2!1sen!2sin!4v1563392684621!5m2!1sen!2sin"

KRISHNA_HOMEPAGE_HTML = f"""<!doctype html><html class="no-js"><head><title>Best Eye Hospital in Mumbai</title></head>
<body class="home page-template page-template-template-home">
<section class="row top_bar"><div class="container"><div class="row m0">
  <div class="fleft schedule"><strong>Timing :</strong> Monday - Saturday - 10:00 AM - 7:00 PM | Sunday - 10:00 AM - 4:00 PM</div>
  <div class="fright contact_info"><a href="mailto:info@krishnaeyecentre.com">info@krishnaeyecentre.com</a>
  <a href="tel:8447637606">8447637606</a> <a href="#">Book Appointment</a></div>
</div></div></section>
<nav class="navbar navbar-default navbar-static-top"><ul><li><a href="/about-us/">About Us</a></li><li><a href="/krishna-contact/">Contact</a></li></ul></nav>
<div class="sd-full-width clearfix"><div class="vc_row wpb_row vc_row-fluid"><div class="container"><div class="sd-centered-wrapper">
  <div class="wpb_wrapper"><h1>Best Eye Hospital in Mumbai-Krishna Eye Centre</h1>
  <p>Krishna Eye Centre provides premium eye care with clinics in Parel and Sion.</p></div>
  <iframe style="border: 0;" width="600" height="450" frameborder="0" allowfullscreen="allowfullscreen"
    data-rocket-lazyload="fitvidscompatible" data-lazy-src="//www.google.com/maps/embed?pb={_MAP_PB}"></iframe>
  <noscript><iframe style="border: 0;" src="//www.google.com/maps/embed?pb={_MAP_PB}"></iframe></noscript>
</div></div></div></div>
<footer class="row bgf">2-A, 2nd Floor, Trust House, Dr Ernest Borges Road, Parel (E), Mumbai, Maharashtra 400012</footer>
</body></html>"""


def page_from(structured_data, html="", h1=None, business_context=None, page_type="homepage"):
    """In-memory ai_pages-like doc: schema + geo extraction, nothing persisted."""
    schema = extract_schema({"structured_data": copy.deepcopy(structured_data)})
    content_sig = {"h1": h1 if h1 is not None else [], "first_100_words": ""}
    if html and h1 is None:
        from bs4 import BeautifulSoup
        content_sig["h1"] = [t.get_text(strip=True) for t in BeautifulSoup(html, "lxml").find_all("h1")]
    geo = extract_geo({"url": "https://clinic.example/"}, schema, html, content_sig=content_sig, business_context=business_context)
    return {"page_type": page_type, "schema": schema, "geo": geo}


def krishna_page(**kw):
    return page_from(KRISHNA_STRUCTURED_DATA, KRISHNA_HOMEPAGE_HTML, **kw)


# ── 1. Clinic schema extraction ───────────────────────────────────────────────

class ClinicEntityExtraction(unittest.TestCase):
    def test_hospital_with_array_valued_type_is_a_local_business(self):
        schema = extract_schema({"structured_data": [{"@type": ["Hospital", "Organization"], "name": "H", "telephone": "1"}]})
        self.assertTrue(schema["local_business"]["present"])
        self.assertEqual(schema["local_business"]["types"], ["Hospital", "Organization"])

    def test_stored_optometric_pattern_is_read_as_a_clinic_compat_alias(self):
        # The alias is scoped to GEO clinic detection: the shared hierarchy (used by the
        # on-page Organization rules) still says Optometric is not an Organization.
        self.assertFalse(satisfies_type(["Optometric"], "Organization"))
        self.assertTrue(is_clinic_node(KRISHNA_STRUCTURED_DATA[4]))
        self.assertFalse(is_clinic_node({"@type": "Optometric", "@id": "#o"}))  # bare node: not an entity
        schema = extract_schema({"structured_data": [KRISHNA_STRUCTURED_DATA[4]]})
        self.assertIsNone(schema["organization"])
        lb = schema["local_business"]
        self.assertTrue(lb["present"])
        self.assertEqual(lb["address"]["city"], "Mumbai")
        self.assertTrue(lb["geo"]["present"])
        self.assertEqual(lb["geo"]["source"], "geo")
        self.assertEqual(lb["opening_hours"]["source"], "openingHoursSpecification")
        self.assertEqual(lb["opening_hours"]["count"], 1)

    def test_non_business_types_are_not_clinics(self):
        schema = extract_schema({"structured_data": [{"@type": "MedicalOrganization", "name": "x"}, {"@type": "Place", "geo": {"latitude": 1, "longitude": 2}}]})
        self.assertIsNone(schema["local_business"])
        self.assertEqual(schema["local_businesses"], [])

    def test_referenced_place_coordinates_resolve_via_location_id(self):
        schema = extract_schema({"structured_data": KRISHNA_STRUCTURED_DATA[:2]})
        hospital = schema["local_businesses"][0]
        self.assertEqual(hospital["types"], ["Hospital", "Organization"])
        self.assertTrue(hospital["geo"]["present"])
        self.assertEqual(hospital["geo"]["source"], "location.geo")
        self.assertAlmostEqual(hospital["geo"]["latitude"], 18.9995093, places=5)
        self.assertAlmostEqual(hospital["geo"]["longitude"], 72.8400352, places=5)  # " 72.84…" (leading space) parses

    def test_opening_hours_string_form_and_specification_form(self):
        spec = extract_schema({"structured_data": [{"@type": "Dentist", "name": "D", "openingHoursSpecification": [
            {"@type": "OpeningHoursSpecification", "dayOfWeek": "Monday", "opens": "09:00", "closes": "17:00"},
            {"@type": "OpeningHoursSpecification", "dayOfWeek": "Tuesday", "opens": "09:00", "closes": "17:00"}]}]})
        self.assertEqual((spec["local_business"]["opening_hours"]["source"], spec["local_business"]["opening_hours"]["count"]), ("openingHoursSpecification", 2))
        string = extract_schema({"structured_data": [{"@type": "Dentist", "name": "D", "openingHours": "Mo-Fr 09:00-17:00"}]})
        self.assertEqual((string["local_business"]["opening_hours"]["source"], string["local_business"]["opening_hours"]["count"]), ("openingHours", 1))
        none = extract_schema({"structured_data": [{"@type": "Dentist", "name": "D"}]})
        self.assertFalse(none["local_business"]["opening_hours"]["present"])

    def test_two_entities_keep_their_own_values(self):
        sd = [
            {"@type": "MedicalClinic", "@id": "#parel", "name": "Clinic Parel", "telephone": "+91 22 1111 1111",
             "address": {"streetAddress": "1 A Rd", "addressLocality": "Mumbai"}, "geo": {"latitude": 18.99, "longitude": 72.84}},
            {"@type": "MedicalClinic", "@id": "#sion", "name": "Clinic Sion", "telephone": "+91 22 2222 2222",
             "address": {"streetAddress": "2 B Rd", "addressLocality": "Mumbai"}, "openingHours": "Mo-Sa 10:00-19:00"},
        ]
        ents = {e["name"]: e for e in extract_schema({"structured_data": sd})["local_businesses"]}
        self.assertEqual(ents["Clinic Parel"]["telephone"], "+91 22 1111 1111")
        self.assertEqual(ents["Clinic Sion"]["telephone"], "+91 22 2222 2222")
        self.assertTrue(ents["Clinic Parel"]["geo"]["present"])
        self.assertFalse(ents["Clinic Sion"]["geo"]["present"])
        self.assertFalse(ents["Clinic Parel"]["opening_hours"]["present"])
        self.assertTrue(ents["Clinic Sion"]["opening_hours"]["present"])

        page = page_from(sd)
        geo_r = RuleGEO060GeoCoordinates().evaluate(page)
        self.assertEqual(geo_r.result, "FAIL")
        self.assertEqual(geo_r.evidence["entities_missing_geocoords"], ["Clinic Sion"])
        hours_r = RuleGEO061OpeningHours().evaluate(page)
        self.assertEqual(hours_r.evidence["entities_missing_hours"], ["Clinic Parel"])

    def test_graph_container_is_flattened(self):
        nodes = flatten_jsonld({"@context": "https://schema.org", "@graph": KRISHNA_STRUCTURED_DATA[:2]})
        self.assertEqual([n.get("@type") for n in nodes], ["Place", ["Hospital", "Organization"]])
        schema = extract_schema({"structured_data": {"@context": "https://schema.org", "@graph": KRISHNA_STRUCTURED_DATA[:2]}})
        self.assertTrue(schema["local_businesses"][0]["geo"]["present"])

    def test_raw_html_fallback_expands_graph(self):
        import json
        html = ('<html><head><script type="application/ld+json">'
                + json.dumps({"@context": "https://schema.org", "@graph": KRISHNA_STRUCTURED_DATA[:2]})
                + "</script></head><body><h1>x</h1></body></html>")
        page_data = {"url": "https://clinic.example/", "raw_html": html}
        extractor._enrich_from_raw_html(page_data)
        self.assertIn(["Hospital", "Organization"], [n.get("@type") for n in page_data["structured_data"]])
        self.assertTrue(extract_schema(page_data)["local_business"]["geo"]["present"])


# ── 2. Rules evaluate their own evidence ──────────────────────────────────────

class EntityRules(unittest.TestCase):
    def test_krishna_snapshot_entity_rules_pass(self):
        page = krishna_page()
        self.assertEqual(len(page["schema"]["local_businesses"]), 2)
        self.assertEqual(RuleGEO059LocalBusinessSchema().evaluate(page).result, "PASS")
        self.assertEqual(RuleGEO060GeoCoordinates().evaluate(page).result, "PASS")
        self.assertEqual(RuleGEO061OpeningHours().evaluate(page).result, "PASS")

    def test_coordinates_and_hours_skip_without_a_clinic_entity(self):
        page = page_from([{"@type": "WebSite", "name": "x"}])
        self.assertEqual(RuleGEO059LocalBusinessSchema().evaluate(page).result, "FAIL")
        self.assertEqual(RuleGEO060GeoCoordinates().evaluate(page).result, "SKIPPED")
        self.assertEqual(RuleGEO061OpeningHours().evaluate(page).result, "SKIPPED")

    def test_older_ai_pages_doc_with_only_local_business_still_reads(self):
        page = {"schema": {"local_business": {"present": True, "name": "N", "telephone": "1", "address": {"complete": True},
                                              "geo": {"present": False}, "opening_hours": {"present": True, "count": 1}}}}
        self.assertEqual(RuleGEO059LocalBusinessSchema().evaluate(page).result, "PASS")
        self.assertEqual(RuleGEO060GeoCoordinates().evaluate(page).result, "FAIL")
        self.assertEqual(RuleGEO061OpeningHours().evaluate(page).result, "PASS")


class CityRule(unittest.TestCase):
    CITY = {"verified_city": "Mumbai", "verified_city_source": "verified_business.city"}
    SD = [{"@type": "MedicalClinic", "name": "Eye Clinic", "address": {"streetAddress": "1 Rd", "addressLocality": "Mumbai"}}]

    def _html(self, h1, opening, header="Timing : Mon-Sat | Mumbai branch 8447637606"):
        return (f'<html><body><section class="row top_bar">{header}</section><nav class="navbar">Mumbai Home</nav>'
                f"<div><h1>{h1}</h1><p>{opening}</p></div><footer>Mumbai, Maharashtra</footer></body></html>")

    def test_city_in_h1_only_passes(self):
        page = page_from(self.SD, self._html("Best Eye Hospital in Mumbai", "We treat cataract and glaucoma."), business_context=self.CITY)
        r = RuleGEO063CityMention().evaluate(page)
        self.assertEqual(r.result, "PASS")
        self.assertEqual((r.evidence["in_h1"], r.evidence["in_opening_content"]), (True, False))

    def test_city_in_opening_content_only_passes(self):
        page = page_from(self.SD, self._html("About Us", "Krishna Eye Centre has served patients in Mumbai since 1995."), business_context=self.CITY)
        r = RuleGEO063CityMention().evaluate(page)
        self.assertEqual(r.result, "PASS")
        self.assertEqual((r.evidence["in_h1"], r.evidence["in_opening_content"]), (False, True))

    def test_city_only_in_global_header_nav_footer_does_not_count(self):
        page = page_from(self.SD, self._html("About Us", "We treat cataract and glaucoma."), business_context=self.CITY)
        r = RuleGEO063CityMention().evaluate(page)
        self.assertEqual(r.result, "FAIL")
        self.assertNotIn("Timing", r.evidence["opening_preview"])
        self.assertEqual(r.evidence["opening_source"], "after_h1")

    def test_skips_when_city_cannot_be_determined(self):
        page = page_from([{"@type": "WebSite"}], self._html("Hello", "World"))
        self.assertEqual(RuleGEO063CityMention().evaluate(page).result, "SKIPPED")

    def test_city_is_independent_of_local_business_detection(self):
        page = page_from([{"@type": "WebSite"}], self._html("Eye care in Mumbai", "x"), business_context=self.CITY)
        self.assertEqual(RuleGEO059LocalBusinessSchema().evaluate(page).result, "FAIL")
        self.assertEqual(RuleGEO063CityMention().evaluate(page).result, "PASS")

    def test_schema_neighbourhood_is_not_taken_as_the_city(self):
        info = resolve_city(None, extract_schema({"structured_data": KRISHNA_STRUCTURED_DATA})["local_businesses"])
        self.assertEqual(info["city"], "Mumbai")
        self.assertEqual(info["neighbourhoods_ignored"], ["parel"])

    def test_confirmed_listing_city_wins_over_free_text_target_city(self):
        ctx = extractor.business_context_from_project({
            "verified_business": {"confirmedByUser": True, "city": "Mumbai"}, "target_city": "parel", "location_source": "google_places"})
        self.assertEqual(ctx, {"verified_city": "Mumbai", "verified_city_source": "verified_business.city"})
        ctx = extractor.business_context_from_project({"verified_business": {"city": "mumbai"}, "target_city": "Pune", "location_source": "user_entered"})
        self.assertEqual(ctx["verified_city"], "Pune")
        ctx = extractor.business_context_from_project({"verified_business": {"city": "mumbai"}, "target_city": "Pune", "location_source": "website_inferred"})
        self.assertIsNone(ctx["verified_city"])

    def test_krishna_snapshot_homepage_passes_on_h1(self):
        r = RuleGEO063CityMention().evaluate(krishna_page(business_context=self.CITY))
        self.assertEqual(r.result, "PASS")
        self.assertTrue(r.evidence["in_h1"])

    def test_opening_text_starts_after_h1_and_drops_top_bar(self):
        text, source = opening_main_text(KRISHNA_HOMEPAGE_HTML)
        self.assertEqual(source, "after_h1")
        self.assertTrue(text.startswith("Krishna Eye Centre provides premium eye care"))
        self.assertNotIn("8447637606", text)


class NapRule(unittest.TestCase):
    def _page(self, schema_phone, visible, contact_point=None):
        node = {"@type": "MedicalClinic", "name": "Eye Clinic", "address": {"streetAddress": "1 Rd", "addressLocality": "Mumbai"}}
        if schema_phone:
            node["telephone"] = schema_phone
        if contact_point:
            node["contactPoint"] = {"@type": "ContactPoint", "telephone": contact_point, "contactType": "customer support"}
        html = f'<html><body><section class="top_bar">{visible}</section><h1>Eye Clinic</h1></body></html>'
        return page_from([node], html)

    def test_phone_formats_are_normalised_without_conflating_numbers(self):
        self.assertTrue(phones_equivalent("+918447637606", "8447637606"))
        self.assertTrue(phones_equivalent("+91 84476 37606", "084476-37606"))
        self.assertTrue(phones_equivalent("0091 8447637606", "(844) 763-7606"))
        self.assertFalse(phones_equivalent("0674 617 2561", "8447637606"))
        self.assertFalse(phones_equivalent("8447637606", "8447637607"))

    def test_equivalent_numbers_pass(self):
        r = RuleGEOG1NAPConsistency().evaluate(self._page("+918447637606", "Call 8447637606"))
        self.assertEqual(r.result, "PASS")

    def test_missing_visible_phone_skips_not_mismatch(self):
        self.assertEqual(RuleGEOG1NAPConsistency().evaluate(self._page("+918447637606", "Call us today")).result, "SKIPPED")

    def test_missing_schema_phone_skips_not_mismatch(self):
        self.assertEqual(RuleGEOG1NAPConsistency().evaluate(self._page(None, "Call 8447637606")).result, "SKIPPED")

    def test_no_clinic_entity_skips(self):
        page = page_from([{"@type": "WebSite"}], "<html><body>Call 8447637606</body></html>")
        self.assertEqual(RuleGEOG1NAPConsistency().evaluate(page).result, "SKIPPED")

    def test_genuine_mismatch_fails_with_both_values(self):
        r = RuleGEOG1NAPConsistency().evaluate(self._page("0674 617 2561", "Call 8447637606"))
        self.assertEqual(r.result, "FAIL")
        self.assertEqual(r.evidence["schema_phones"], ["0674 617 2561"])
        self.assertEqual(r.evidence["visible_phones"], ["8447637606"])
        self.assertIn("0674 617 2561", r.evidence["reason"])
        self.assertIn("8447637606", r.evidence["reason"])

    def test_contact_point_of_another_role_is_not_compared_with_the_main_number(self):
        r = RuleGEOG1NAPConsistency().evaluate(self._page("8447637606", "Call 8447637606", contact_point="0674 617 2561"))
        self.assertEqual(r.result, "PASS")

    def test_dates_and_coordinates_are_not_read_as_phones(self):
        r = RuleGEOG1NAPConsistency().evaluate(self._page("8447637606", "Updated 2024-10-30, at 18.999509346770502"))
        self.assertEqual(r.result, "SKIPPED")

    def test_krishna_snapshot_nap_is_consistent(self):
        r = RuleGEOG1NAPConsistency().evaluate(krishna_page())
        self.assertEqual(r.result, "PASS")


# ── 3. GEO-062 Maps detection ─────────────────────────────────────────────────

class MapsRule(unittest.TestCase):
    def _r(self, html, sd=None):
        return RuleGEO062MapsEmbed().evaluate(page_from(sd or [{"@type": "WebSite"}], html))

    def test_lazy_loaded_protocol_relative_iframe_is_detected(self):
        html = '<iframe data-rocket-lazyload="fitvidscompatible" data-lazy-src="//www.google.com/maps/embed?pb=!1m18"></iframe>'
        r = self._r(f"<html><body>{html}</body></html>")
        self.assertEqual(r.result, "PASS")
        self.assertTrue(r.evidence["maps_embed_present"])

    def test_standard_iframe_variants(self):
        for src in ("https://www.google.com/maps/embed?pb=!1m18", "https://maps.google.com/maps?q=clinic&output=embed",
                    "https://www.google.co.in/maps/embed?pb=x", "https://www.google.com/maps/d/embed?mid=abc"):
            with self.subTest(src=src):
                self.assertEqual(self._r(f'<html><body><iframe src="{src}"></iframe></body></html>').result, "PASS")

    def test_independent_of_local_business_detection(self):
        page = page_from([{"@type": "WebSite"}], '<html><body><iframe data-src="//www.google.com/maps/embed?pb=1"></iframe></body></html>')
        self.assertEqual(RuleGEO059LocalBusinessSchema().evaluate(page).result, "FAIL")
        self.assertEqual(RuleGEO062MapsEmbed().evaluate(page).result, "PASS")

    def test_directions_link_to_the_clinic_location_passes(self):
        sd = [{"@type": "MedicalClinic", "name": "Krishna Eye Centre", "geo": {"latitude": 18.9993702, "longitude": 72.8405876}}]
        r = self._r('<html><body><a href="https://www.google.com/maps/dir/?api=1&destination=18.99937,72.84058">Directions</a></body></html>', sd)
        self.assertEqual(r.result, "PASS")
        self.assertTrue(r.evidence["directions_present"])

    def test_directions_link_elsewhere_is_not_accepted(self):
        sd = [{"@type": "MedicalClinic", "name": "Krishna Eye Centre", "geo": {"latitude": 18.9993702, "longitude": 72.8405876}}]
        r = self._r('<html><body><a href="https://www.google.com/maps/dir/?api=1&destination=28.61,77.20">Delhi</a></body></html>', sd)
        self.assertEqual(r.result, "FAIL")
        self.assertIn("unverified_links", r.evidence)

    def test_has_map_on_the_clinic_entity_passes(self):
        page = page_from(KRISHNA_STRUCTURED_DATA[:2], "<html><body><h1>Contact</h1></body></html>")
        r = RuleGEO062MapsEmbed().evaluate(page)
        self.assertEqual(r.result, "PASS")
        self.assertEqual(len(r.evidence["has_map"]), 1)

    def test_missing_map_is_advisory(self):
        r = self._r("<html><body><h1>Hi</h1></body></html>")
        self.assertEqual(r.result, "FAIL")
        self.assertEqual(r.severity, "low")
        self.assertTrue(r.evidence["advisory"])

    def test_krishna_snapshot_homepage_embed(self):
        page = krishna_page()
        self.assertTrue(page["geo"]["maps_embed_present"])
        self.assertEqual(RuleGEO062MapsEmbed().evaluate(page).result, "PASS")


# ── 4. GEO-G3 retired ─────────────────────────────────────────────────────────

class RetiredAggregateRating(unittest.TestCase):
    def test_geo_g3_is_not_registered_or_evaluated(self):
        self.assertIn("GEO-G3", RETIRED_RULE_IDS)
        self.assertNotIn("GEO-G3", [r.RULE_ID for r in _ALL_RULES])
        results = load_all_rules().evaluate_page(krishna_page(page_type="homepage"))
        self.assertNotIn("GEO-G3", results)

    def test_no_actionable_geo_g3_issue_is_generated(self):
        import scraper.workers.ai_v2.issues.issue_engine as issue_engine

        class Fake:
            def __init__(self): self.inserted = []
            def delete_many(self, *_a, **_k): pass
            def insert_many(self, docs): self.inserted.extend(docs)

        fake, original = Fake(), issue_engine.ai_issues
        issue_engine.ai_issues = fake
        try:
            page = page_from([{"@type": "MedicalClinic", "name": "N"}], "<html><body><h1>x</h1></body></html>")
            results = load_all_rules().evaluate_page(page)
            issue_engine.generate_and_save_issues(results, {"_id": None, "url": "https://clinic.example/"}, {"_id": None}, "0" * 24, "1" * 24)
        finally:
            issue_engine.ai_issues = original
        self.assertNotIn("GEO-G3", [d["rule_id"] for d in fake.inserted])


# ── End-to-end on the fixture (in memory, through the real registry gate) ─────

class KrishnaFixtureEndToEnd(unittest.TestCase):
    def test_homepage_rule_outcomes(self):
        page = krishna_page(business_context={"verified_city": "Mumbai", "verified_city_source": "verified_business.city"})
        results = load_all_rules().evaluate_page(page)
        outcome = {rid: results[rid].result for rid in ("GEO-059", "GEO-060", "GEO-061", "GEO-062", "GEO-063", "GEO-G1")}
        self.assertEqual(outcome, {rid: "PASS" for rid in outcome})


if __name__ == "__main__":
    unittest.main()
