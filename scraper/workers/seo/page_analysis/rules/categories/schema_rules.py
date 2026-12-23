"""
Schema / Structured Data SEO Rules
Rules for JSON-LD schema markup validation and optimization.
"""

import re
from ..base_seo_rule import BaseSEORuleV2
from ..structure_checks import (
    check_author_photo, check_author_validation, check_heading_hierarchy,
    check_invalid_schema_types, is_article_page, wordpress_post_decision,
)
from shared.seo_rules_version import SEO_RULES_VERSION
from shared.page_schema_type import page_schema_verdict, shared_rule_enabled
try:  # scraper/shared (the crawler's package); the bare path when run from inside scraper/
    from scraper.shared.organization_entities import assess_structured_data, is_organization, is_person, source_label
except ImportError:  # pragma: no cover
    from shared.organization_entities import assess_structured_data, is_organization, is_person, source_label
import sys
import os
from urllib.parse import urlparse
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from .eeat_rules import ContextValidator
from shared.page_type_detector import page_type_detector
from shared.schema_applicability import (
    SCHEMA_APPLICABILITY,
    SCHEMA_FAMILIES,
    CONFLICTING_FAMILIES,
    UNIVERSAL_SCHEMAS,
)

# schema.org hierarchy shared with the AI-visibility (V2) rules, so "is this an
# Organization?" means the same thing everywhere: a Hospital, MedicalClinic or
# LocalBusiness IS an Organization, and ["Hospital", "Organization"] is one entity.
try:
    from scraper.workers.ai_v2.rules.schema_hierarchy import satisfies_type
except ImportError:  # pragma: no cover - alternate import root
    from workers.ai_v2.rules.schema_hierarchy import satisfies_type

# Display names for page types (mirrors page_type_detector._DISPLAY_NAMES)
_PAGE_TYPE_DISPLAY = {
    "homepage": "Homepage", "article": "Article", "service": "Service",
    "product": "Product", "collection": "Collection", "faq": "FAQ",
    "about": "About", "contact": "Contact", "pricing": "Pricing",
    "legal": "Legal", "listing": "Listing", "blog": "Blog",
    "location": "Location", "generic": "Generic",
}


# ── Schema applicability matrix ───────────────────────────────────────────────
#
# Mirrors the pattern in ai_v2/rules/page_type_matrix.py.
# Canonical page types come from page_type_detector.py (always lowercase):
#   homepage  article  service  product  collection  faq
#   about     contact  pricing  legal    listing     blog  generic

# WHERE the business entity is expected.
#
# The Organization / LocalBusiness entity describes the business, not each page, so it is assessed where it
# canonically lives:
#   homepage                    the site's primary entity (the only page that MUST carry it)
#   contact, location           a physical business is also described where its address is published
# Everything else - about, service, appointment, gallery, content, generic pages - REFERENCES the homepage entity
# (publisher / isPartOf by @id) and does not need a standalone copy. A page type of "generic" (anything the URL/title
# classifier has no rule for: /gallery, /book-an-appointment, ...) used to be treated as an entity page, which turned
# one site-level fact into one finding per page.
_ORG_APPLICABLE: frozenset[str] = frozenset({"homepage"})
_LOCATION_PAGES: frozenset[str] = frozenset({"contact", "location"})
# Pages on which an entity that IS present is also checked for completeness (name/url/logo/address).
_ENTITY_COMPLETENESS_PAGES: frozenset[str] = frozenset({"homepage", "about", "contact", "location"})

# Retained for backwards compatibility with callers that import it.
_LOCALBUSINESS_REQUIRED: frozenset[str] = _LOCATION_PAGES

# Pages where Article/BlogPosting absence is an error.
_ARTICLE_APPLICABLE: frozenset[str] = frozenset({
    "article", "blog",
})

# Pages where BreadcrumbList validation is skipped entirely.
# Breadcrumbs are not a meaningful signal on root-level or transactional pages.
_BREADCRUMB_SKIP: frozenset[str] = frozenset({
    "homepage", "contact", "pricing", "legal",
})

# Pages where AggregateRating validation is applicable.
_AGGREGATE_RATING_APPLICABLE: frozenset[str] = frozenset({
    "homepage", "about", "service", "product", "location", "generic",
})

# Numeric rating pattern: must be something like "4.5/5", "98/100", "5 stars",
# "★★★★★", etc. — not just the word "reviews" or "rating" in prose.
_NUMERIC_RATING_RE = re.compile(
    r'\b[1-5](?:\.\d)?\s*/\s*5\b'           # 4.5/5, 5/5
    r'|\b[1-9]\d?\s*/\s*100\b'               # 98/100
    r'|\b[1-5]\s*(?:stars?|out\s+of\s+5)\b'  # "5 stars", "4 out of 5"
    r'|★{2,}|⭐{2,}'                         # ★★★★ or ⭐⭐⭐⭐
    r'|\b(?:4|5|4\.[0-9]|5\.0)\s*(?:stars?|rating)\b',  # "4.5 stars", "5 rating"
    re.IGNORECASE,
)


# ── Module-level helpers ──────────────────────────────────────────────────────

def _get_page_type(normalized: dict) -> str:
    """
    Return the canonical lowercase page type for this page.

    URL pattern detection takes priority over the stored `page_type` field because
    stored values may be stale — the old classifier used schema @type as the
    highest-confidence signal (90), causing pages with Article schema (e.g. a
    WordPress plugin on every page) to be misclassified as "article" even when the
    URL clearly indicated a different type (about, contact, blog index, etc.).

    Reading order:
    1. URL-pattern detection — immune to stale schema-first classification data.
       If the URL matches a pattern with confidence ≥ 65, use it.
    2. Stored `page_type` flat field — used when URL gives no pattern match
       (e.g. custom slugs like /about-naxonify that need content signals too).
    3. Full multi-signal detection via page_type_detector.detect_structured().
    """
    url = normalized.get("url", "")

    # 1. URL-based detection (most reliable; immune to stale data)
    if url:
        url_result = page_type_detector._from_url(url)
        if url_result:
            ptype, conf = url_result
            if ptype != "generic" and conf >= 65:
                return ptype

    # 2. Stored page_type (may be stale from old schema-first classifier)
    raw = normalized.get("page_type", "")
    if raw and raw.strip().lower() not in ("", "generic", "general"):
        return raw.strip().lower()

    # 3. Full multi-signal detection as last resort
    if url:
        detected = page_type_detector.detect_structured(url=url)
        name = detected.get("name", "generic").lower()
        if name != "generic" and detected.get("confidence", 0) >= 55:
            return name

    return "generic"


def _get_structured_data(normalized: dict) -> list:
    """Return structured data from the best available source in normalized."""
    sd = normalized.get("structured_data", [])
    if sd:
        return sd
    return (
        normalized.get("schema_data", {}).get("structured_data", [])
        or normalized.get("enhanced_extraction_v2", {}).get("schema_data", {}).get("structured_data", [])
        or normalized.get("body_signals", {}).get("structured_data", [])
    )


def _types_of(schema) -> list:
    """@type as a list of non-empty strings (the value may be a string or an array)."""
    raw = schema.get("@type") if isinstance(schema, dict) else None
    items = raw if isinstance(raw, list) else [raw]
    return [t for t in items if isinstance(t, str) and t.strip()]


def _host_of(url) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except (ValueError, AttributeError):
        return ""
    return host[4:] if host.startswith("www.") else host


def _is_own_entity(schema: dict, page_url: str) -> bool:
    """False for an entity whose own `url` is on a different site (a reviewed business, a
    partner, an embedded third-party widget) - it is not THIS site's organization."""
    node_url = schema.get("url")
    if not isinstance(node_url, str) or not node_url.startswith("http"):
        return True
    node_host, page_host = _host_of(node_url), _host_of(page_url)
    return not node_host or not page_host or node_host == page_host


def _has_entity_reference(structured_data: list) -> bool:
    """
    Return True if any schema on this page references an external Organization
    entity via a typed @id link.

    This satisfies the entity-relationship requirement for non-entity pages
    (blog, service, article, etc.) that link to the homepage Organization entity:
        {"publisher": {"@id": "https://example.com/#organization"}}

    That is equivalent to Organisation entity presence — a duplicate full schema
    should NOT be required on every page.
    """
    reference_keys = ("publisher", "isPartOf", "author", "provider", "sourceOrganization")
    for schema in structured_data:
        for key in reference_keys:
            ref = schema.get(key)
            if isinstance(ref, dict) and ref.get("@id"):
                return True
            if isinstance(ref, str) and ref.startswith("http"):
                return True
    return False


# ── Rules ─────────────────────────────────────────────────────────────────────

class OrganizationSchemaRule(BaseSEORuleV2):
    """Is the business entity present where it belongs, and is it the right KIND of entity?

    Scope (see _ORG_APPLICABLE): the homepage must carry the site's Organization/LocalBusiness entity; contact/location
    pages are additionally checked when the business is physical; every other page is not an entity page. Existing
    entities in ANY form (string/array @type, @graph, subtypes such as Hospital/MedicalClinic) count, and an
    entity that lives on another page of the site is a site-level fact, not a defect of this page.

    Each finding carries its schema INTENT in `context.schema_intent` ("organization_schema" or "local_business_schema")
    so the recommendation engine builds the matching kind of entity instead of guessing from the issue title.
    """
    rule_id = "organization_schema"
    rule_no = 96
    category = "Schema"
    severity = "high"
    description = "Primary entity schema is required for AI and Knowledge Graph to identify the brand"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []

        page_type = _get_page_type(normalized)
        structured_data = _get_structured_data(normalized)
        site = normalized.get("site_entities") or None   # prepared once per job; absent for direct/legacy callers

        # A page that declares a canonical pointing at ANOTHER page of the site is a duplicate/alias: whatever it
        # lacks belongs to the page it canonicalizes to.
        from ...site_entities import canonicalized_elsewhere
        if canonicalized_elsewhere(url, normalized.get("canonical") or ""):
            return issues

        # The shared detection (scraper/shared/organization_entities.py): every entity with the source that printed it.
        # Pages crawled before it existed get the same rules on their stored structured data (source "unknown").
        detection = normalized.get("organization_entities") or assess_structured_data(structured_data)

        # ── Locate this page's own entity ────────────────────────────────────
        # A node typed Person is never the Organization, even as ["Person", "Organization"] (Rank Math's Person mode).
        org_schema = None
        for schema in structured_data:
            if not isinstance(schema, dict) or not _is_own_entity(schema, url):
                continue
            types = _types_of(schema)
            if is_person(types):
                continue
            if satisfies_type(types, "LocalBusiness"):
                org_schema = schema
                break
            if is_organization(types) and org_schema is None:
                org_schema = schema
        entity = None
        if org_schema is not None:
            entity = next((e for e in detection.get("organizations") or [] if org_schema.get("@id") and e.get("id") == org_schema.get("@id")), None) \
                or detection.get("primary")
        org_context = {
            "status": detection.get("status"),
            "source": (entity or {}).get("source"),
            "sources": (entity or {}).get("sources") or [],
            "entity_id": (entity or {}).get("id"),
            "types": (entity or {}).get("types") or [],
            "seo_plugin_person": detection.get("seo_plugin_person"),
            "duplicate": bool(detection.get("duplicate")),
        }

        norm_url = normalized.get("url", url)
        is_home = page_type in _ORG_APPLICABLE
        if site and not site.get("home_url") and site.get("fallback_owner") == norm_url and page_type not in _LOCATION_PAGES:
            # The crawl has no homepage: the shallowest page stands in for it, but only if NO page has the entity.
            is_home = not site.get("entity_pages")
        is_location = page_type in _LOCATION_PAGES

        primary = (site or {}).get("primary")
        context_base = {
            "page_type": page_type,
            "site_entity_page": primary.get("url") if primary else None,
            "site_entity_types": primary.get("types") if primary else None,
        }

        # ── Missing entity ───────────────────────────────────────────────────
        if org_schema is None:
            if is_home:
                person_by = detection.get("seo_plugin_person")
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    # Rank Math / Yoast in Person mode publish the site as a person: say so, it is the real cause.
                    f"No Organization schema ({source_label(person_by)} is set to Person)" if person_by else "Missing Organization or LocalBusiness schema",
                    "Only a Person entity is published" if person_by else "No entity schema found",
                    "Organization or LocalBusiness JSON-LD with name, url, logo, sameAs, address",
                    data_key="structured_data",
                    data_path="structured_data.organization",
                    impact="Missing entity schema prevents AI and Knowledge Graph from properly identifying your brand, limiting entity recognition and authority building.",
                    recommendation="Add the site's primary entity to the homepage: Organization, or a LocalBusiness subtype (Hospital, MedicalClinic, ...) when the business has a physical location. Other pages reference it by @id.",
                    severity="high",
                    context={**context_base, "schema_intent": "organization_schema", "scope": "site", "organization": {**org_context, "status": "missing"}},
                ))
            elif is_location:
                if site is None:
                    # Legacy / direct callers without a site registry: the old, page-local behaviour for location pages.
                    issues.append(self._missing_localbusiness_issue(job_id, project_id, url, {**context_base, "scope": "location_page"}, "high"))
                elif site.get("entity_pages") and not (primary and primary.get("physical")) and site.get("has_address_evidence"):
                    # The site HAS an entity, but it is not a physical-location one although the site publishes an
                    # address: the location page can carry the LocalBusiness entity for that location.
                    issues.append(self._missing_localbusiness_issue(job_id, project_id, url, {**context_base, "scope": "location_page"}, "medium"))
                # else: the homepage issue (no entity at all) or the existing physical entity already covers this page
            return issues

        # ── An entity is present: judge its completeness on entity pages ─────
        if page_type not in _ENTITY_COMPLETENESS_PAGES:
            return issues

        required_fields = ["name", "url"]
        recommended_fields = ["logo", "sameAs", "address"]
        missing_fields = [f for f in required_fields if not org_schema.get(f)]
        missing_recommended = [f for f in recommended_fields if not org_schema.get(f)]
        if entity is not None:
            # Copies of one entity (same @id) are merged by the detection: a field present on any copy counts.
            missing_fields = list(entity.get("missing_required") or [])
            missing_recommended = [f for f in missing_recommended if f == "sameAs"] + list(entity.get("missing_recommended") or [])
        # The SEO plugin first, then whatever else prints a copy under the same @id.
        printed_by = " and ".join(source_label(s) for s in sorted(org_context["sources"] or [org_context["source"]], key=lambda s: s in ("other", "microdata", "unknown")))
        if (
            not is_home and entity is not None and primary and primary.get("has_address")
            and entity.get("id") and primary.get("id") == entity.get("id") and primary.get("url") != norm_url
        ):
            # This page prints a partial copy of the home page's entity (same @id): Google reads the address from there.
            missing_recommended = [f for f in missing_recommended if f != "address"]
        physical = bool((primary or {}).get("physical")) or satisfies_type(_types_of(org_schema), "LocalBusiness")

        if missing_fields:
            issues.append(self.create_issue(
                job_id, project_id, url,
                f"Organization schema missing required fields: {', '.join(missing_fields)}",
                f"Missing: {missing_fields}",
                f"Complete schema with: {', '.join(required_fields)}",
                data_key="structured_data",
                data_path="structured_data.organization.missing_fields",
                impact="Incomplete Organization schema reduces entity recognition and Knowledge Graph building effectiveness.",
                recommendation="Add missing required fields to Organization schema for proper entity identification.",
                severity="high",
                context={**context_base, "schema_intent": "schema_already_present", "scope": "site", "organization": {**org_context, "missing": missing_fields}},
            ))

        # sameAs is intentionally excluded here — SameAsArrayRule owns that check.
        non_sameas_missing = [f for f in missing_recommended if f != "sameAs"]
        if non_sameas_missing:
            optional_note = "" if physical or "address" not in non_sameas_missing else \
                " The address is optional for a business customers do not visit; add it only if you have a public location."
            issues.append(self.create_issue(
                job_id, project_id, url,
                # A RECOMMENDED field (low priority), never worded like a required-field error.
                f"Organization schema missing recommended field{'s' if len(non_sameas_missing) > 1 else ''}: {', '.join(non_sameas_missing)}",
                f"Missing recommended: {', '.join(non_sameas_missing)} (entity {org_context['entity_id'] or 'without @id'} printed by {printed_by})",
                f"Enhanced schema with: {', '.join(recommended_fields)}",
                data_key="structured_data",
                data_path="structured_data.organization.incomplete",
                impact="Missing recommended fields weakens AI entity recognition and Knowledge Graph completeness.",
                recommendation=f"Add the {' and '.join(non_sameas_missing)} to the Organization entity printed by {printed_by}.{optional_note}",
                severity="low",
                context={**context_base, "schema_intent": "schema_already_present", "scope": "site", "priority": "recommended",
                         "organization": {**org_context, "missing": non_sameas_missing, "address_optional": not physical}},
            ))

        return issues

    def _missing_localbusiness_issue(self, job_id, project_id, url, context, severity):
        return self.create_issue(
            job_id, project_id, url,
            "Missing LocalBusiness schema",
            "No entity schema found",
            "LocalBusiness (or a specific subtype such as Hospital / MedicalClinic) JSON-LD with name, url, address, telephone",
            data_key="structured_data",
            data_path="structured_data.localbusiness",
            impact="Without a LocalBusiness entity, search engines and AI systems cannot tie this location's address, phone and hours to your brand.",
            recommendation="Add a LocalBusiness entity (or the most specific subtype that accurately describes the business) for this location, using its verified address and phone.",
            severity=severity,
            context={**context, "schema_intent": "local_business_schema"},
        )


def _is_article_page(normalized: dict, page_type: str, url: str, structured_data: list) -> bool:
    """True only when the page itself shows it is an article (see ArticleSchemaRule)."""
    # On WordPress the <body> classes decide first: Rank Math / Yoast print og:type "article" (and often
    # article:published_time) on ordinary Pages, so those tags alone flagged /landing, /shop, /team as articles.
    wp = wordpress_post_decision(normalized.get("page_structure_signals") or {}, normalized)
    if wp is not None:
        return wp["is_article"]
    if any(isinstance(s, dict) and satisfies_type(_types_of(s), "Article") for s in structured_data):
        return True
    og_type = ((normalized.get("og_tags") or {}).get("type") or "").strip().lower()
    if og_type == "article":
        return True
    meta = normalized.get("meta_tags") or {}
    if meta.get("article:published_time"):
        return True
    if page_type in ("article", "blog"):
        try:
            segments = [seg for seg in urlparse(url).path.split("/") if seg]
        except ValueError:
            segments = []
        has_h1 = any(isinstance(h, dict) and h.get("tag") == "h1" and (h.get("text") or "").strip()
                     for h in (normalized.get("headings") or []))
        return len(segments) >= 2 and (normalized.get("word_count") or 0) >= 300 and has_h1
    return False


class ArticleSchemaRule(BaseSEORuleV2):
    rule_id = "article_schema"
    rule_no = 97
    category = "Schema"
    severity = "high"
    description = "Article schema with publish date is required for Google News and AI recency signals"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []

        # ── Applicability gate: only genuine article content ────────────────────
        # A page is an article candidate only on evidence about the page itself - existing
        # Article markup, og:type=article, a declared publication date, or an article/blog
        # classification that also looks like ONE post (post-style path, real length). The
        # old fallback treated every "generic" page whose text merely contained a word like
        # "post" or "guide" (ContextValidator's "general"/"blog") as an article, so contact,
        # landing and service pages were told to add Article schema. Known non-content types
        # (service, product, contact, ...) are skipped; if Article schema IS present on those,
        # InvalidSchemaTypeRule reports it as "Invalid schema for page type".
        stored_pt = _get_page_type(normalized)
        structured_data = _get_structured_data(normalized)
        if not _is_article_page(normalized, stored_pt, url, structured_data):
            return issues

        # ── Check Article schema existence (any Article subtype, @type string or array) ──
        has_article_schema = False
        article_schema = None
        for schema in structured_data:
            if isinstance(schema, dict) and satisfies_type(_types_of(schema), "Article"):
                has_article_schema = True
                article_schema = schema
                break

        if not has_article_schema:
            issues.append(self.create_issue(
                job_id, project_id, url,
                "Article schema missing on content page",
                "No Article schema found",
                "Article JSON-LD with headline, datePublished, dateModified, author",
                data_key="structured_data",
                data_path="structured_data.article",
                impact="Missing Article schema prevents Google News inclusion and reduces AI recency signals for content pages.",
                recommendation="Add Article (or BlogPosting/NewsArticle) schema with headline, datePublished, dateModified, and author fields."
            ))
            return issues

        # ── Completeness check ────────────────────────────────────────────────
        required_fields = ["datePublished", "dateModified", "headline"]
        missing_fields  = [f for f in required_fields if not article_schema.get(f)]
        if missing_fields:
            issues.append(self.create_issue(
                job_id, project_id, url,
                f"Article schema missing required fields: {', '.join(missing_fields)}",
                f"Missing: {missing_fields}",
                "Complete Article schema with headline, datePublished, dateModified",
                data_key="structured_data",
                data_path="structured_data.article.incomplete",
                impact="Incomplete Article schema reduces rich result eligibility and AI date/recency scoring.",
                recommendation=f"Add missing fields to Article schema: {', '.join(missing_fields)}."
            ))

        return issues


class BreadcrumbListSchemaRule(BaseSEORuleV2):
    rule_id = "breadcrumblist_schema"
    rule_no = 98
    category = "Schema"
    severity = "medium"
    description = "Breadcrumb schema enables rich results and helps AI understand site hierarchy"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []

        # ── Page-type applicability gate ─────────────────────────────────────
        # BreadcrumbList is not meaningful on root/transactional pages where
        # breadcrumbs are unusual or absent by design.
        page_type = _get_page_type(normalized)
        if page_type in _BREADCRUMB_SKIP:
            return issues

        structured_data = _get_structured_data(normalized)
        breadcrumb_schema_present = normalized.get("breadcrumb_schema_present", False)
        breadcrumb_detected = normalized.get("breadcrumb_detected", False)

        if not breadcrumb_schema_present:
            breadcrumb_schema_present = (
                normalized.get("schema_analysis", {}).get("breadcrumb_schema_present", False) or
                normalized.get("breadcrumb_schema_signals", {}).get("breadcrumb_schema_present", False)
            )

        if not breadcrumb_detected:
            breadcrumb_detected = (
                normalized.get("breadcrumb_dom_signals", {}).get("breadcrumb_detected", False) or
                normalized.get("navigation_detection", {}).get("breadcrumb_detected", False)
            )

        validation_results = {
            'exists': False,
            'is_contextually_valid': False,
            'is_complete': False,
            'is_user_visible': False,
            'is_semantically_correct': False
        }
        failure_reasons = []

        # 1. SCHEMA EXISTENCE
        has_breadcrumb_schema = False
        breadcrumb_schema = None
        for schema in structured_data:
            schema_type = schema.get("@type")
            types = schema_type if isinstance(schema_type, list) else [schema_type]
            if "BreadcrumbList" in types:
                has_breadcrumb_schema = True
                breadcrumb_schema = schema
                break

        if has_breadcrumb_schema:
            validation_results['exists'] = True
        else:
            failure_reasons.append("No BreadcrumbList schema found")

        # 2. UI VISIBILITY
        content = normalized.get("content", "")
        breadcrumb_indicators = ["breadcrumb", "nav", "breadcrumb-nav", "breadcrumb-list", "breadcrumbs"]
        has_breadcrumb_nav = ContextValidator.is_ui_visible(content, breadcrumb_indicators)

        if has_breadcrumb_nav or breadcrumb_detected:
            validation_results['is_user_visible'] = True
        else:
            failure_reasons.append("No visible breadcrumb navigation in page content")

        # 3. COMPLETENESS
        if has_breadcrumb_schema and breadcrumb_schema:
            breadcrumb_list = breadcrumb_schema.get("itemListElement", [])
            if breadcrumb_list and len(breadcrumb_list) > 0:
                validation_results['is_complete'] = True
            else:
                failure_reasons.append("BreadcrumbList schema has no items")

        # 4. SEMANTIC CORRECTNESS
        if has_breadcrumb_schema and breadcrumb_schema and validation_results['is_complete']:
            breadcrumb_list = breadcrumb_schema.get("itemListElement", [])
            valid_items = sum(
                1 for item in breadcrumb_list
                if item.get("@type") == "ListItem" and item.get("name") and item.get("item")
            )
            if valid_items > 0:
                validation_results['is_semantically_correct'] = True
            else:
                failure_reasons.append("Breadcrumb items missing required fields (name, item)")

        # 5. CONTEXTUAL VALIDATION
        if sum(validation_results.values()) >= 3:
            validation_results['is_contextually_valid'] = True

        if not validation_results['exists']:
            issues.append(self.create_issue(
                job_id, project_id, url,
                "Missing BreadcrumbList schema markup",
                f"No breadcrumb schema found | UI breadcrumbs: {validation_results['is_user_visible']}",
                "BreadcrumbList schema with proper navigation structure",
                data_key="structured_data",
                data_path="structured_data.breadcrumblist",
                impact="Missing breadcrumb schema loses rich snippet opportunities and reduces AI understanding of site structure.",
                recommendation="Add BreadcrumbList schema markup that matches your visible breadcrumb navigation. Include proper ListItem structure with name and item fields."
            ))
        elif not validation_results['is_contextually_valid']:
            issues.append(self.create_issue(
                job_id, project_id, url,
                f"Breadcrumb schema implementation incomplete: {', '.join(failure_reasons)}",
                f"Validations passed: {sum(validation_results.values())}/5 | Issues: {failure_reasons}",
                "Complete breadcrumb schema with visible navigation and proper structure",
                data_key="structured_data",
                data_path="structured_data.breadcrumblist.incomplete",
                impact="Incomplete breadcrumb schema reduces rich snippet effectiveness and AI site structure understanding.",
                recommendation="Ensure breadcrumb schema is complete, visible, and semantically correct. Match schema items with visible breadcrumb navigation."
            ))

        return issues


class LogoUrlReturns200Rule(BaseSEORuleV2):
    """Organization `logo` that the site declares must serve an actual image.

    Reads `logo_verification`, prepared once per job by page_analysis/logo_verification.py with
    the SSRF-safe prober - this rule performs no network I/O itself. Only a CONCLUSIVE result is
    a finding (404/410, a successful response that is not an image, a tracking-pixel-sized
    image). A timeout, blocked destination, 401/403/429/5xx or an unavailable verifier says
    nothing certain about the asset, so it is never reported. Each broken logo is reported once,
    on its owner page (the homepage when it declares the logo), not once per page.
    """
    rule_id = "logo_url_returns_200"
    rule_no = 119
    category = "Schema"
    severity = "medium"
    description = "A logo URL that 404s or is not an image breaks the Organization entity in Google's Knowledge Graph"

    def evaluate(self, normalized, job_id, project_id, url):
        verification = normalized.get("logo_verification") or {}
        probes = verification.get("probes") or {}
        owners = verification.get("owner") or {}
        if not probes:
            return []

        from ...logo_verification import org_logo_urls

        issues = []
        for logo_url in org_logo_urls(_get_structured_data(normalized), url):
            probe = probes.get(logo_url)
            if not probe or probe.get("ok") or not probe.get("conclusive"):
                continue
            if owners.get(logo_url) != url:
                continue
            reason = probe.get("reason") or probe.get("status") or "unusable"
            issues.append(self.create_issue(
                job_id, project_id, url,
                "Organization logo URL does not return a usable image",
                logo_url,
                "Logo URL returns an image file (HTTP 200 with image content)",
                data_key="structured_data",
                data_path="structured_data.organization.logo",
                impact="A broken logo URL in Organization schema is ignored by Google and weakens the brand entity in the Knowledge Graph and in AI answers.",
                recommendation="Replace the logo URL in your Organization schema (or your SEO plugin's Knowledge Graph / logo setting) with the address of a logo image that loads.",
                context={
                    "logo_url": logo_url,
                    "probe_status": probe.get("status"),
                    "http_status": probe.get("http_status"),
                    "content_type": probe.get("content_type"),
                    "reason": reason,
                },
            ))
        return issues


class ProductSchemaRule(BaseSEORuleV2):
    rule_id = "product_schema"
    rule_no = 99
    category = "Schema"
    severity = "medium"
    description = "Product schema with price and availability powers Shopping rich results"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []
        structured_data = _get_structured_data(normalized)

        is_product_page = self._is_product_page(normalized, url, structured_data)

        if is_product_page:
            has_product_schema = False
            product_schema = None

            for schema in structured_data:
                if schema.get("@type") == "Product":
                    has_product_schema = True
                    product_schema = schema
                    break

            if not has_product_schema:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    "Product page missing Product schema",
                    "No Product schema found on product page",
                    "Product JSON-LD with nested Offer schema",
                    data_key="structured_data",
                    data_path="structured_data.product"
                ))
            else:
                offers = product_schema.get("offers", [])
                if not offers:
                    issues.append(self.create_issue(
                        job_id, project_id, url,
                        "Product schema missing Offer information",
                        "No offers found in Product schema",
                        "Product schema with nested Offer containing price and availability",
                        data_key="structured_data",
                        data_path="structured_data.product.offers"
                    ))

        return issues

    @staticmethod
    def _is_product_page(normalized, url, structured_data):
        """
        Determine whether a page is a genuine product page using a confidence-ranked
        signal hierarchy. Raw content keywords are NOT a valid signal — they fire on
        service, about, blog, and home pages that merely mention "price" or "product".

        Priority (highest → lowest):
          1. page_type flat field (from page_type_detector, set by context enrichment)
          2. Schema.org @type = Product / ProductGroup on the page
          3. URL path segments that unambiguously indicate a product detail page
        """
        # 1. Stored page_type (most authoritative)
        stored_pt = _get_page_type(normalized)
        if stored_pt == "product":
            return True
        if stored_pt and stored_pt not in ("generic",):
            return False  # Explicit non-product type

        # 2. Schema.org @type
        for schema in structured_data:
            schema_type = schema.get("@type")
            types = schema_type if isinstance(schema_type, list) else [schema_type]
            if any(t in ("Product", "ProductGroup") for t in types if t):
                return True

        # 3. URL path — only patterns that unambiguously point to product detail pages
        detected = page_type_detector.detect_structured(url=url)
        if detected.get("name", "").lower() == "product" and detected.get("confidence", 0) >= 75:
            return True

        return False


class AggregateRatingSchemaRule(BaseSEORuleV2):
    rule_id = "aggregate_rating_schema"
    rule_no = 100
    category = "Schema"
    severity = "high"
    description = "AggregateRating enables star ratings in SERPs — high-CTR rich result"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []

        # ── Page-type applicability gate ─────────────────────────────────────
        # AggregateRating is applicable on pages that can legitimately display
        # ratings: homepage, about, service pages, product pages, location pages.
        # It is NOT applicable on pure content pages (article, blog), contact,
        # pricing, legal, or FAQ pages.
        page_type = _get_page_type(normalized)
        if page_type not in _AGGREGATE_RATING_APPLICABLE:
            return issues

        structured_data = _get_structured_data(normalized)
        content = normalized.get("content", "").lower()

        # ── Rating evidence: require numeric rating signals, not just keywords ─
        # Keywords like "reviews", "testimonials", "rating" appear in prose and
        # navigation menus on nearly every page — they are not evidence of actual
        # ratings being displayed.  Only fire when there are measurable rating
        # artefacts: star symbols, numeric scores, or an explicit rating scale.
        has_numeric_rating = bool(_NUMERIC_RATING_RE.search(content))

        # Testimonials section is an acceptable signal on its own because dedicated
        # testimonial blocks with names/quotes indicate social proof content.
        # BUT require at least one specific testimonial keyword (not just "reviews").
        specific_testimonial_keywords = [
            "what our clients say",
            "client testimonials",
            "customer testimonials",
            "what agencies say",
            "satisfied clients",
            "testimonials",
        ]
        has_testimonials = any(kw in content for kw in specific_testimonial_keywords)

        # Fire only when there is BOTH a testimonial section AND numeric rating
        # evidence, OR when numeric ratings alone are clearly displayed.
        should_check = has_numeric_rating or (has_testimonials and has_numeric_rating)
        if not should_check:
            return issues

        # ── Check for AggregateRating schema ─────────────────────────────────
        has_aggregate_rating = False
        for schema in structured_data:
            if schema.get("@type") == "AggregateRating":
                has_aggregate_rating = True
                break
            if "aggregateRating" in schema:
                has_aggregate_rating = True
                break

        if not has_aggregate_rating:
            evidence_parts = []
            if has_testimonials:
                evidence_parts.append("testimonials section")
            if has_numeric_rating:
                evidence_parts.append("numeric rating indicators")
            evidence_text = ", ".join(evidence_parts)

            issues.append(self.create_issue(
                job_id, project_id, url,
                f"Page displays {evidence_text} but no AggregateRating schema",
                f"Found: {evidence_text} | Missing: AggregateRating structured data",
                "AggregateRating JSON-LD for star ratings in SERPs",
                data_key="structured_data",
                data_path="structured_data.aggregate_rating",
                impact="Missing AggregateRating schema prevents star ratings from appearing in search results, reducing CTR and trust signals.",
                recommendation="Add AggregateRating schema with ratingValue, reviewCount, and bestRating fields to enable star rich snippets in search results.",
                # The verified rating figures live on seo_page_data.rating_signals
                # (read by the backend's issue-context layer); only counts are
                # duplicated here so the issue row stays small.
                context={
                    "rating_candidate_count": (normalized.get("rating_signals") or {}).get("rating_candidate_count", 0),
                    "rating_extracted": bool((normalized.get("rating_signals") or {}).get("rating_extracted", False)),
                },
            ))

        return issues


def _merged_organizations(structured_data):
    """
    The page's Organization entities, one per @id: copies of one entity printed by different sources (e.g. Rank Math's
    bare Organization and a header snippet's ProfessionalService, both @id <home>/#organization) are ONE entity, so their
    sameAs / name / url are combined. Subtypes (ProfessionalService, Dentist, ...) count; a Person never does.
    """
    merged, order = {}, []
    for node in structured_data or []:
        if not isinstance(node, dict):
            continue
        types = _types_of(node)
        if is_person(types) or not is_organization(types):
            continue
        key = node.get("@id") if isinstance(node.get("@id"), str) and node.get("@id") else f"__node_{len(order)}"
        if key not in merged:
            merged[key] = {"@type": [], "sameAs": []}
            order.append(key)
        entity = merged[key]
        entity["@type"] = list(dict.fromkeys([*entity["@type"], *types]))
        same_as = node.get("sameAs") or []
        if isinstance(same_as, str):
            same_as = [same_as]
        entity["sameAs"] = list(dict.fromkeys([*entity["sameAs"], *[u for u in same_as if isinstance(u, str)]]))
        for field in ("name", "url"):
            if node.get(field) and not entity.get(field):
                entity[field] = node.get(field)
    return [merged[k] for k in order]


class SameAsArrayRule(BaseSEORuleV2):
    rule_id = "sameas_array"
    rule_no = 101
    category = "Schema"
    severity = "high"
    description = "sameAs links are how AI and Knowledge Graph connect your brand across the web"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []

        structured_data = _get_structured_data(normalized)

        for schema in _merged_organizations(structured_data):
            types = _types_of(schema)
            schema_type = "Organization" if "Organization" in types else ("LocalBusiness" if "LocalBusiness" in types else types[0])

            # Guard: only validate sameAs when required fields (name, url) are present.
            # If name or url are missing, OrganizationSchemaRule already reports the broader
            # incompleteness.  Firing a sameAs-specific issue on top of that is misleading —
            # the root problem is not sameAs, it is the schema being fundamentally incomplete.
            if not schema.get("name") or not schema.get("url"):
                continue

            same_as = schema.get("sameAs", [])
            if isinstance(same_as, str):
                same_as = [same_as]

            validation_results = {
                'exists': len(same_as) > 0,
                'is_contextually_valid': False,
                'has_multiple': len(same_as) >= 2,
                'has_social_profiles': False,
                'excludes_self_reference': True
            }
            failure_reasons = []

            social_domains = ['facebook.com', 'twitter.com', 'linkedin.com', 'instagram.com', 'youtube.com', 'pinterest.com']
            social_count = 0
            current_domain = normalized.get("url", "").replace("https://", "").replace("http://", "").split("/")[0]

            for sa_url in same_as:
                if any(domain in sa_url.lower() for domain in social_domains):
                    social_count += 1
                if current_domain and current_domain in sa_url.lower():
                    validation_results['excludes_self_reference'] = False
                    failure_reasons.append("Contains self-referencing URL")

            validation_results['has_social_profiles'] = social_count >= 2

            if not validation_results['exists']:
                failure_reasons.append("No sameAs array found")
            elif not validation_results['has_multiple']:
                failure_reasons.append("Less than 2 sameAs URLs")
            elif not validation_results['has_social_profiles']:
                failure_reasons.append("No social media profiles found")

            passed_validations = sum(validation_results.values())
            if passed_validations >= 3:
                validation_results['is_contextually_valid'] = True

            if not validation_results['exists']:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    f"{schema_type} schema missing sameAs array",
                    "No social profile links in entity schema",
                    "sameAs array with 2+ social media URLs",
                    data_key="structured_data",
                    data_path=f"structured_data.{schema_type.lower()}.sameas",
                    impact="Missing sameAs array prevents AI and Knowledge Graph from connecting your brand across social platforms, weakening entity authority.",
                    recommendation="Add sameAs array to Organization schema with links to Facebook, LinkedIn, Instagram, Twitter, and other social profiles."
                ))
            elif not validation_results['is_contextually_valid']:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    f"sameAs array validation failed: {', '.join(failure_reasons)}",
                    f"Social profiles: {social_count} | Total URLs: {len(same_as)} | Validations passed: {passed_validations}/5",
                    "sameAs array with 2+ valid social media URLs",
                    data_key="structured_data",
                    data_path=f"structured_data.{schema_type.lower()}.sameas",
                    impact="Incomplete or invalid sameAs array reduces AI entity recognition and Knowledge Graph building effectiveness.",
                    recommendation="Enhance sameAs array with at least 2-3 social media profile URLs. Remove self-referencing URLs and ensure all links are valid social profiles."
                ))

        return issues


class DeprecatedSchemaTypesRule(BaseSEORuleV2):
    rule_id = "deprecated_schema_types"
    rule_no = 102
    category = "Schema"
    severity = "high"
    description = "Several schema types deprecated in 2025–2026 return zero rich result value"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []
        structured_data = _get_structured_data(normalized)

        deprecated_types = [
            "Blog",       # Deprecated in favour of BlogPosting
            "Recipe",     # Some deprecated properties
        ]

        for schema in structured_data:
            schema_type = schema.get("@type")
            if schema_type in deprecated_types:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    f"Deprecated schema type found: {schema_type}",
                    f"Deprecated type: {schema_type}",
                    "Current schema.org supported types",
                    data_key="structured_data",
                    data_path=f"structured_data.{schema_type.lower()}"
                ))

        return issues


class DuplicateSchemaFormatsRule(BaseSEORuleV2):
    rule_id = "duplicate_schema_formats"
    rule_no = 103
    category = "Schema"
    severity = "medium"
    description = "Having both JSON-LD and Microdata for same entity creates validation errors"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []

        json_ld_schemas = normalized.get("structured_data", [])
        microdata_schemas = normalized.get("microdata", [])

        json_ld_types = set(schema.get("@type") for schema in json_ld_schemas if schema.get("@type"))
        microdata_types = set(item.get("itemtype") for item in microdata_schemas if item.get("itemtype"))

        overlapping_types = json_ld_types.intersection(microdata_types)

        if overlapping_types:
            issues.append(self.create_issue(
                job_id, project_id, url,
                f"Duplicate schema formats for: {', '.join(overlapping_types)}",
                f"Found in both JSON-LD and Microdata: {overlapping_types}",
                "Single markup format per entity (JSON-LD preferred)",
                data_key="structured_data",
                data_path="structured_data.duplicate_formats"
            ))

        return issues


class InvalidSchemaTypeRule(BaseSEORuleV2):
    rule_id = "invalid_schema_type"
    rule_no = 104
    category = "Schema"
    severity = "medium"
    description = "Detects schema types that don't match what the page is"

    @staticmethod
    def _impact(types, page_display):
        described = "an article" if any(t == "Article" or t.endswith(("Article", "Posting")) for t in types) else f"a {types[0]}"
        return (f"This markup describes the page as {described}, but it is a {page_display} page. "
                f"The correct type helps search engines understand it.")

    def _shared_evaluate(self, normalized, signals, job_id, project_id, url):
        """The same decision the AI Agent makes on the live page (shared/page_schema_type.py)."""
        schema = signals.get("schema") or {}
        v = page_schema_verdict(normalized.get("raw_html") or "",
                                (schema.get("page_level_types") or []) + (schema.get("main_entity_types") or []))
        if not v["report"]:
            return []
        listed, suggested = ", ".join(v["wrong_types"]), " + ".join(v["recommended"])
        return [self.create_issue(
            job_id, project_id, url,
            f"Schema type doesn't match page: {listed} on a {v['label'].lower()}",
            f"Found: {listed} | Page type: {v['label']}",
            f"Use {suggested}",
            data_key="structured_data",
            data_path="structured_data.invalid_type",
            impact=self._impact(v["wrong_types"], re.sub(r"\s+page$", "", v["label"].lower())),
            recommendation=f"Replace {listed} with {suggested}.",
            context={
                "invalid_types": v["wrong_types"],
                "invalid_type": v["wrong_types"][0],
                "page_type": v["type"],
                "confidence": v["confidence"],
                "reason": v["reason"],
                "needs_review": v["needs_review"],
                "manual_reason": v["manual_reason"],
                "page_level_types": schema.get("page_level_types") or [],
                "main_entity_types": schema.get("main_entity_types") or [],
                "suggested": v["recommended"][0],
                "rules_version": SEO_RULES_VERSION,
            },
        )]

    def evaluate(self, normalized, job_id, project_id, url):
        signals = normalized.get("page_structure_signals") or {}
        if shared_rule_enabled(project_id) and signals.get("version") and not signals.get("error") and normalized.get("raw_html"):
            return self._shared_evaluate(normalized, signals, job_id, project_id, url)
        if not signals.get("version") or signals.get("error"):
            # Page crawled before rules {SEO_RULES_VERSION}: old logic until it is re-crawled.
            return self._legacy_evaluate(normalized, job_id, project_id, url)
        page_type = _get_page_type(normalized)
        if page_type == "generic":
            return []
        applicability = SCHEMA_APPLICABILITY.get(page_type, SCHEMA_APPLICABILITY["generic"])
        not_applicable = applicability.get("not_applicable", frozenset())
        if not not_applicable:
            return []
        invalid = check_invalid_schema_types(signals, not_applicable, UNIVERSAL_SCHEMAS)
        if not invalid:
            return []
        page_display = _PAGE_TYPE_DISPLAY.get(page_type, page_type.capitalize())
        recommended = applicability.get("recommended", frozenset())
        suggested = ", ".join(sorted(recommended)[:3]) if recommended else "WebPage"
        listed = ", ".join(invalid)
        schema = signals.get("schema") or {}
        return [self.create_issue(
            job_id, project_id, url,
            f"Schema type doesn't match page: {listed} on a {page_display} page",
            f"Found: {listed} | Page type: {page_display}",
            f"Use schema appropriate for {page_display} pages (e.g., {suggested})",
            data_key="structured_data",
            data_path="structured_data.invalid_type",
            impact=self._impact(invalid, page_display),
            recommendation=f"Replace the page-level {listed} schema with a type that fits a {page_display} page.",
            context={
                "invalid_types": invalid,
                "invalid_type": invalid[0],
                "page_type": page_type,
                "page_level_types": schema.get("page_level_types") or [],
                "main_entity_types": schema.get("main_entity_types") or [],
                "suggested": suggested,
                "rules_version": SEO_RULES_VERSION,
            },
        )]

    def _legacy_evaluate(self, normalized, job_id, project_id, url):
        issues = []

        page_type = _get_page_type(normalized)
        if page_type == "generic":
            return issues  # Can't determine invalid vs valid without a known page type

        applicability = SCHEMA_APPLICABILITY.get(page_type, SCHEMA_APPLICABILITY["generic"])
        not_applicable = applicability.get("not_applicable", frozenset())
        if not not_applicable:
            return issues

        structured_data = _get_structured_data(normalized)
        if not structured_data:
            return issues

        # Collect all @types present on the page
        detected_types = []
        for schema in structured_data:
            schema_type_val = schema.get("@type")
            if isinstance(schema_type_val, list):
                detected_types.extend(t for t in schema_type_val if t)
            elif isinstance(schema_type_val, str) and schema_type_val:
                detected_types.append(schema_type_val)

        page_display = _PAGE_TYPE_DISPLAY.get(page_type, page_type.capitalize())
        recommended  = applicability.get("recommended", frozenset())
        suggested    = ", ".join(sorted(recommended)[:3]) if recommended else "WebPage"

        for invalid_type in detected_types:
            if invalid_type in not_applicable and invalid_type not in UNIVERSAL_SCHEMAS:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    f"Schema type doesn't match page: {invalid_type} on a {page_display} page",
                    f"Found: {invalid_type} | Page type: {page_display}",
                    f"Use schema appropriate for {page_display} pages (e.g., {suggested})",
                    data_key="structured_data",
                    data_path=f"structured_data.{invalid_type.lower()}",
                    impact=self._impact([invalid_type], page_display),
                    recommendation=(
                        f"Remove {invalid_type} schema from this {page_display} page "
                        f"and add the appropriate schema type instead."
                    ),
                    context={
                        "invalid_type":    invalid_type,
                        "page_type":       page_type,
                        "detected_types":  detected_types,
                        "suggested":       suggested,
                    }
                ))

        return issues


class SchemaTypeConflictRule(BaseSEORuleV2):
    rule_id = "schema_type_conflict"
    rule_no = 105
    category = "Schema"
    severity = "medium"
    description = "Detects mutually exclusive schema types present on the same page"

    def evaluate(self, normalized, job_id, project_id, url):
        issues = []

        structured_data = _get_structured_data(normalized)
        if not structured_data:
            return issues

        # Collect all @types present on the page
        detected_types = []
        for schema in structured_data:
            schema_type_val = schema.get("@type")
            if isinstance(schema_type_val, list):
                detected_types.extend(t for t in schema_type_val if t)
            elif isinstance(schema_type_val, str) and schema_type_val:
                detected_types.append(schema_type_val)

        if not detected_types:
            return issues

        page_type   = _get_page_type(normalized)
        page_display = _PAGE_TYPE_DISPLAY.get(page_type, page_type.capitalize())

        # Check each conflicting schema family
        for family_name in CONFLICTING_FAMILIES:
            family_types = SCHEMA_FAMILIES.get(family_name, frozenset())
            found_in_family = [t for t in detected_types if t in family_types]
            if len(found_in_family) >= 2:
                issues.append(self.create_issue(
                    job_id, project_id, url,
                    f"Conflicting {family_name} schema types: {', '.join(found_in_family)}",
                    f"Multiple {family_name} schemas: {', '.join(found_in_family)}",
                    f"Use only the most specific {family_name} schema type for this page",
                    data_key="structured_data",
                    data_path="structured_data.conflict",
                    impact=(
                        f"Having {len(found_in_family)} conflicting {family_name} schemas "
                        f"({', '.join(found_in_family)}) causes search engine confusion about "
                        f"page content type and may invalidate rich result eligibility."
                    ),
                    recommendation=(
                        f"Keep only the most specific {family_name} schema "
                        f"and remove the others: {', '.join(found_in_family[1:])}."
                    ),
                    context={
                        "conflicting_types": found_in_family,
                        "family":            family_name,
                        "page_type":         page_type,
                    }
                ))

        return issues


def register_schema_rules(registry):
    """Register all schema rules with the registry."""
    registry.register(OrganizationSchemaRule())
    registry.register(ArticleSchemaRule())
    registry.register(BreadcrumbListSchemaRule())
    registry.register(LogoUrlReturns200Rule())
    registry.register(ProductSchemaRule())
    registry.register(AggregateRatingSchemaRule())
    registry.register(SameAsArrayRule())
    registry.register(DeprecatedSchemaTypesRule())
    registry.register(DuplicateSchemaFormatsRule())
    registry.register(InvalidSchemaTypeRule())
    registry.register(SchemaTypeConflictRule())
