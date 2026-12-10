"""
Version of the on-page SEO rule set.

Bump SEO_RULES_VERSION whenever a rule changes what it reports, and add an entry to
SEO_RULES_CHANGES. The version is written on every page summary (seo_page_summary.rules_version)
and on the context of issues from versioned rules, so the app can show an "audit rules updated"
note and tell results from the old and new rules apart.

The backend keeps the user-facing text for each version in
odito_backend/src/config/seoRulesVersions.js; a test checks both files list the same versions.
"""

SEO_RULES_VERSION = "2026-12-10.2"

SEO_RULES_CHANGES = {
    "2026-12-10.1": {
        "rules": ["author_name_bio", "author_photo", "heading_hierarchy_skipped", "invalid_schema_type"],
        "requires_signals": "page_structure_signals",
        "min_signals_version": 1,
    },
    # Crawler fix: JSON-LD is parsed before content analysis removes <script> tags. Before, every
    # crawled page reported no JSON-LD to the enhanced signals (author_signals.author_schema_count,
    # schema_format_signals, faq_howto_signals, breadcrumb_schema_signals).
    "2026-12-10.2": {
        "rules": ["author_name_bio", "author_photo", "schema_markup", "faq_schema", "breadcrumblist_schema"],
        "requires_signals": "page_structure_signals",
        "min_signals_version": 2,
    },
}
