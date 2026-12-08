"""PageSpeed extraction tests (stdlib unittest, no network).

Run from python_workers/:
    python -m unittest api.test_domain_performance_extract -v
"""

import unittest

from api.domain_performance import (
    extract_field_data,
    extract_metrics,
    extract_performance_audits,
    extract_score_weights,
)


def psi_payload():
    """A trimmed Lighthouse 13 shaped PSI response."""
    audits = {
        "first-contentful-paint": {"score": 0.22, "numericValue": 4073, "displayValue": "4.1 s"},
        "largest-contentful-paint": {"score": 0.01, "numericValue": 8852, "displayValue": "8.9 s"},
        "total-blocking-time": {"score": 0, "numericValue": 4935, "displayValue": "4,940 ms"},
        "cumulative-layout-shift": {"score": 0.59, "numericValue": 0.212, "displayValue": "0.212"},
        "speed-index": {"score": 0, "numericValue": 27694, "displayValue": "27.7 s"},
        "render-blocking-insight": {
            "title": "Render-blocking requests", "score": 0, "scoreDisplayMode": "metricSavings",
            "displayValue": "Est savings of 2,260 ms", "metricSavings": {"FCP": 2250, "LCP": 0},
            "details": {"type": "table", "items": [{"url": f"https://x.test/{i}.css", "wastedMs": i} for i in range(40)]},
        },
        "inp-breakdown-insight": {"score": None, "scoreDisplayMode": "notApplicable"},
        "network-requests": {"score": 1, "scoreDisplayMode": "informative", "details": {"items": []}},
        "resource-summary": {"score": 1, "scoreDisplayMode": "informative",
                             "details": {"items": [{"resourceType": "total", "transferSize": 100, "requestCount": 3}]}},
        "unused-javascript": {"score": 0.5, "scoreDisplayMode": "metricSavings", "details": {"items": [{"url": "a" * 900}]}},
    }
    refs = [
        {"id": "first-contentful-paint", "weight": 10, "group": "metrics"},
        {"id": "largest-contentful-paint", "weight": 25, "group": "metrics"},
        {"id": "total-blocking-time", "weight": 30, "group": "metrics"},
        {"id": "cumulative-layout-shift", "weight": 25, "group": "metrics"},
        {"id": "speed-index", "weight": 10, "group": "metrics"},
        {"id": "render-blocking-insight", "weight": 0, "group": "insights"},
        {"id": "inp-breakdown-insight", "weight": 0, "group": "insights"},
        {"id": "unused-javascript", "weight": 0, "group": "diagnostics"},
        {"id": "network-requests", "weight": 0, "group": "hidden"},
        {"id": "resource-summary", "weight": 0, "group": "hidden"},
    ]
    return {
        "lighthouseResult": {
            "lighthouseVersion": "13.6.0",
            "configSettings": {"formFactor": "mobile", "throttlingMethod": "simulate",
                               "throttling": {"rttMs": 150, "throughputKbps": 1638.4, "cpuSlowdownMultiplier": 4}},
            "categories": {"performance": {"score": 0.17, "auditRefs": refs}},
            "audits": audits,
        },
        "loadingExperience": {
            "overall_category": "AVERAGE",
            "metrics": {
                "LARGEST_CONTENTFUL_PAINT_MS": {"percentile": 2571, "category": "AVERAGE",
                                                "distributions": [{"proportion": 0.74}, {"proportion": 0.17}, {"proportion": 0.09}]},
                "CUMULATIVE_LAYOUT_SHIFT_SCORE": {"percentile": 12, "category": "AVERAGE", "distributions": []},
            },
        },
    }


class ExtractMetricsTests(unittest.TestCase):
    def test_old_keys_unchanged_and_new_keys_added(self):
        m = extract_metrics(psi_payload())
        self.assertNotIn("error", m)
        for key in ("opportunities", "diagnostics", "lcp", "tbt", "metrics"):
            self.assertIn(key, m)
        self.assertEqual(m["lcp"]["value"], 8.852)
        self.assertEqual(m["metrics"]["tbt"]["score"], 0)
        self.assertEqual(m["metrics"]["cls"]["score"], 0.59)
        self.assertEqual(m["lab_environment"]["lighthouse_version"], "13.6.0")
        self.assertEqual(m["lab_environment"]["cpu_slowdown"], 4)

    def test_weights_come_from_auditrefs(self):
        cats = psi_payload()["lighthouseResult"]["categories"]
        self.assertEqual(extract_score_weights(cats), {
            "first-contentful-paint": 10, "largest-contentful-paint": 25, "total-blocking-time": 30,
            "cumulative-layout-shift": 25, "speed-index": 10,
        })

    def test_audits_include_insights_skip_metrics_na_and_hidden(self):
        lr = psi_payload()["lighthouseResult"]
        ids = [a["id"] for a in extract_performance_audits(lr["categories"], lr["audits"])]
        self.assertEqual(ids, ["render-blocking-insight", "unused-javascript", "resource-summary"])

    def test_details_are_trimmed(self):
        lr = psi_payload()["lighthouseResult"]
        audits = {a["id"]: a for a in extract_performance_audits(lr["categories"], lr["audits"])}
        rb = audits["render-blocking-insight"]
        self.assertEqual(len(rb["details"]["items"]), 20)
        self.assertEqual(rb["metricSavings"], {"FCP": 2250, "LCP": 0})
        self.assertLessEqual(len(audits["unused-javascript"]["details"]["items"][0]["url"]), 401)

    def test_field_data_url_level_and_cls_scaling(self):
        fd = extract_field_data(psi_payload())
        self.assertEqual(fd["scope"], "url")
        self.assertEqual(fd["url"]["metrics"]["lcp"]["p75"], 2571)
        self.assertEqual(fd["url"]["metrics"]["cls"]["p75"], 0.12)
        self.assertEqual(fd["url"]["overall_category"], "AVERAGE")
        self.assertIsNone(fd["origin"])

    def test_field_data_absent(self):
        self.assertIsNone(extract_field_data({"lighthouseResult": {}}))
        self.assertIsNone(extract_field_data({"loadingExperience": {"metrics": {}}}))

    def test_origin_fallback(self):
        p = {"originLoadingExperience": psi_payload()["loadingExperience"]}
        self.assertEqual(extract_field_data(p)["scope"], "origin")


if __name__ == "__main__":
    unittest.main()
