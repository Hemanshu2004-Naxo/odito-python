"""
Version of the on-page SEO rule set.

Bump SEO_RULES_VERSION whenever a rule changes what it reports, and add an entry to
SEO_RULES_CHANGES. The version is written on every page summary (seo_page_summary.rules_version)
and on the context of issues from versioned rules, so the app can show an "audit rules updated"
note and tell results from the old and new rules apart.

The backend keeps the user-facing text for each version in
odito_backend/src/config/seoRulesVersions.js; a test checks both files list the same versions.
"""

SEO_RULES_VERSION = "2026-12-14.4"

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
    # Author checks run only on single articles. Rank Math and Yoast put Article schema and og:type "article"
    # on every page, so service, legal, contact and home pages were checked for an author. WordPress body
    # classes ("single-post" vs "page") decide first, then the detected page type. person_schema_linked
    # had no page check at all.
    "2026-12-12.1": {
        "rules": ["author_name_bio", "author_photo", "person_schema_linked"],
        "requires_signals": "page_structure_signals",
        "min_signals_version": 2,
    },
    # "Article schema missing" used the same og:type / article:published_time shortcut, so Rank Math
    # sites got it on every WordPress Page (naxonify /landing, /shop, /team, /services). The same
    # body-class check (wordpress_post_decision) now decides first.
    "2026-12-14.1": {
        "rules": ["article_schema"],
        "requires_signals": "page_structure_signals",
        "min_signals_version": 2,
    },
    # OrganizationSchemaRule judges from the shared detection (scraper/shared/organization_entities.py, the same function
    # the fix engine runs on the live page): a Person node (Rank Math "Person" mode prints ["Person", "Organization"]) is never
    # the Organization, the finding names who prints the entity (Rank Math / Yoast / theme or snippet), and a missing address
    # is worded as a recommended field. Pages crawled before this have no entity sources until they are crawled again.
    "2026-12-14.2": {
        "rules": ["organization_schema"],
        "requires_signals": "page_structure_signals",
        "min_signals_version": 2,
    },
    # One entity printed by Rank Math AND a theme / snippet under the same @id names both sources; a partial copy of the
    # home page's entity on another page is not flagged for an address the home page already carries.
    "2026-12-14.3": {
        "rules": ["organization_schema"],
        "requires_signals": "page_structure_signals",
        "min_signals_version": 2,
    },
    # sameAs is judged on the merged Organization entity (copies with one @id combined, subtypes count, Person never).
    "2026-12-14.4": {
        "rules": ["sameas_array"],
        "requires_signals": "page_structure_signals",
        "min_signals_version": 2,
    },
}
