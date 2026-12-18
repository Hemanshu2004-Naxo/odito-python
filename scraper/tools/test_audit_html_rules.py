"""audit_html_rules: the auditor's rules on one HTML copy, offline (throwaway database, test DB guard)."""
import unittest

from scraper.tools import audit_html_rules as tool

ARTICLE = """<!doctype html><html lang="en"><head><title>Cataract surgery recovery: a week-by-week guide</title>
<script type="application/ld+json">{"@context":"https://schema.org","@graph":[
 {"@type":"BlogPosting","@id":"https://clinic.test/blog/cataract/#article","headline":"Cataract surgery recovery",
  "datePublished":"2026-11-01T09:00:00+00:00","author":{"@id":"https://clinic.test/#/schema/person/1"}},
 {"@type":"Person","@id":"https://clinic.test/#/schema/person/1","name":"Dr Rao"}]}</script></head>
<body><main><article><h1>Cataract surgery recovery</h1><h2>Week one</h2><p>Rest.</p><h4>Eye drops</h4><p>Use them.</p></article></main></body></html>"""


class AuditHtmlRulesTest(unittest.TestCase):
    def test_pins_a_throwaway_database(self):
        import os
        self.assertIn("odito_test_", os.environ["MONGODB_URI"])

    def test_raises_the_auditors_issues_and_returns_the_stored_structured_data(self):
        out = tool.audit_html(ARTICLE, "https://clinic.test/blog/cataract/", ["heading_hierarchy_skipped", "article_schema", "person_schema_linked"])
        rules = {i["rule_id"] for i in out["issues"]}
        self.assertIn("heading_hierarchy_skipped", rules)          # H2 -> H4
        self.assertIn("article_schema", rules)                     # no dateModified
        self.assertIn("person_schema_linked", rules)               # Person without worksFor
        self.assertTrue(all(r in {"heading_hierarchy_skipped", "article_schema", "person_schema_linked"} for r in rules))
        types = [n.get("@type") for n in out["structured_data"]]
        self.assertIn("BlogPosting", types)
        self.assertIn("Person", types)


if __name__ == "__main__":
    unittest.main()
