"""V2 schema extraction: an Organization typed only with a subtype is still an Organization.

Regression for AISO-A1 "Organization Schema Missing" firing on sites whose entity is typed
["Hospital", "Organization"] (found) or simply "Hospital" / "Optician" (previously missed), which
led to a duplicate Organization being recommended.

Run from python_workers/:
    python -m unittest scraper.workers.ai_v2.extraction.test_schema_org_subtypes -v
"""

import unittest

from scraper.workers.ai_v2.extraction.entities import extract_entities
from scraper.workers.ai_v2.extraction.schema import extract_schema


def run(structured):
    schema = extract_schema({"structured_data": structured})
    return schema, extract_entities({"url": "https://clinic.example/"}, schema, [])


class OrganizationSubtypes(unittest.TestCase):
    def test_multi_typed_entity_is_present(self):
        _, ent = run([{"@type": ["Hospital", "Organization"], "name": "Clinic", "url": "https://clinic.example/"}])
        self.assertTrue(ent["organization_present"])
        self.assertEqual(ent["organization_name"], "Clinic")

    def test_bare_medical_subtypes_are_present(self):
        for t in ("Hospital", "Optician", "Physician", "Pharmacy", "MedicalClinic", "Dentist"):
            _, ent = run([{"@type": t, "name": "Clinic"}])
            self.assertTrue(ent["organization_present"], t)

    def test_non_organization_types_are_not(self):
        _, ent = run([{"@type": "Person", "name": "A"}, {"@type": "WebSite", "name": "S"}, {"@type": "Article", "headline": "H"}])
        self.assertFalse(ent["organization_present"])

    def test_plain_organization_still_works(self):
        schema, ent = run([{"@type": "Organization", "name": "Acme", "logo": "https://acme.example/l.png"}])
        self.assertTrue(ent["organization_present"])
        self.assertTrue(schema["organization"]["logo"])


if __name__ == "__main__":
    unittest.main()
