import re

import os

from datetime import datetime

from bson.objectid import ObjectId

from pymongo import UpdateOne

from pymongo.errors import BulkWriteError

from fastapi import HTTPException

import requests

from db import seo_internal_links, seo_external_links, seo_social_links, seo_page_data, seo_page_issues, seo_page_performance, seo_page_summary, db
from urllib.parse import urlparse
from shared.worker_auth import worker_headers






def safe_string(value):

    """Safely extract string value from various data types"""

    if isinstance(value, str):

        return value

    if isinstance(value, list) and value and isinstance(value[0], str):

        return value[0]

    return ""



def normalize_text(value):

    """Normalize text values from seo_page_data - prevents all .split() errors"""

    if value is None:

        return ""

    if isinstance(value, str):

        return value.strip()

    if isinstance(value, list):

        if value and isinstance(value[0], str):

            return value[0].strip()

        elif value:

            return str(value[0]).strip()

        return ""

    if isinstance(value, dict):

        # Handle nested objects from scraper

        text_val = value.get("text") or value.get("content") or value.get("value")

        if text_val:

            return str(text_val).strip()

        return ""

    return str(value).strip()


def _normalize_lookup_url(url):
    """Normalize URL for consistent lookup matching.
    Strips trailing slashes, lowercases scheme+host, preserves path casing.
    Prevents silent lookup misses from trivial URL differences."""
    if not url or not isinstance(url, str):
        return ""
    url = url.strip()
    parsed = urlparse(url)
    scheme = (parsed.scheme or "https").lower()
    host = (parsed.netloc or "").lower()
    path = parsed.path.rstrip("/")
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{host}{path}{query}" if host else url.rstrip("/")



def send_progress_update(job_id: str, percentage: int, step: str, message: str, subtext: str = None):

    """Send progress update to Node.js backend"""

    try:

        # Validate required environment variables
        node_backend_url = os.environ.get("NODE_BACKEND_URL")
        if not node_backend_url:
            raise Exception("NODE_BACKEND_URL is required")

        progress_url = f"{node_backend_url}/api/jobs/{job_id}/progress"

        

        payload = {

            "percentage": percentage,

            "step": step,

            "message": message,

            "subtext": subtext

        }

        

        response = requests.post(progress_url, json=payload, headers=worker_headers(), timeout=5)

        response.raise_for_status()

        

    except Exception as e:

        # Don't raise exception - progress updates are non-critical

        pass



def execute_page_analysis_logic(job):

    # Track start time for duration calculation

    start_time = datetime.utcnow()

    duration_ms = 0  # Initialize before try block

    

    """Execute PAGE_ANALYSIS job logic"""

    try:

        # Validation guard - ensure job_id is available

        job_id = getattr(job, 'jobId', None)

        assert job_id is not None, "job_id missing in PAGE_ANALYSIS"

        

        print(f"[WORKER] PAGE_ANALYSIS started | jobId={job_id}")

        

        # Check for cancellation early

        if is_job_cancelled(job_id):

            print(f"[WORKER] PAGE_ANALYSIS cancelled | jobId={job_id}")

            return {"status": "cancelled", "jobId": job_id, "message": "Job cancelled by user"}

        

        # Query pages scraped by the project (not by specific jobId)

        # P2-001: optional URL-scope filter. An empty/absent job.urls (the
        # default) leaves this query byte-identical to Full Audit's — same
        # dict, same find() call, same absence of a sort (so match ordering
        # is whatever Mongo's natural order already was, unchanged either
        # way). A non-empty list narrows via $in, matching the existing
        # canonical_urls-empty-means-no-override convention already used by
        # PAGE_SCRAPING/HEADLESS_ACCESSIBILITY (an empty list is treated the
        # same as "not provided", not as "these zero URLs").

        page_query = {

            "projectId": ObjectId(job.projectId),

            "scrape_status": "SUCCESS"

        }

        url_filter = getattr(job, 'urls', None)

        if url_filter:

            page_query["url"] = {"$in": url_filter}

        pages = list(seo_page_data.find(page_query))

        

        # Also fetch performance data for this project

        performance_data = list(seo_page_performance.find({

            "projectId": ObjectId(job.projectId)

        }))

        

        # Create lookup map for performance data by page_url and device_type

        performance_lookup = {}

        for perf in performance_data:

            page_url = perf.get("page_url", "")

            device_type = perf.get("device_type", "")

            if page_url and device_type:

                if page_url not in performance_lookup:

                    performance_lookup[page_url] = {}

                performance_lookup[page_url][device_type] = perf

        

        # Bulk-fetch remaining collections (once per job, not per page)

        technical_report = db.domain_technical_report.find_one({"projectId": ObjectId(job.projectId)}) or {}

        headless_data_list = list(db.seo_headless_data.find({"projectId": ObjectId(job.projectId)}))
        headless_lookup = {_normalize_lookup_url(h.get("url", "")): h for h in headless_data_list}
        
        # Process headless data for accessibility analysis

        crawl_graph_list = list(db.seo_crawl_graph.find({"projectId": ObjectId(job.projectId)}))
        crawl_graph_lookup = {_normalize_lookup_url(c.get("page_url", "")): c for c in crawl_graph_list}

        # Where the business entity lives across the WHOLE site, computed once per job: the Organization rule needs it to
        # tell "this page lacks the entity" apart from "the site's entity is on its homepage".
        try:
            from scraper.workers.seo.page_analysis.site_entities import prepare_site_entities
            registry_pages = pages
            if url_filter:
                # A URL-scoped run analyses only some pages, but the business entity lives on OTHER pages (the
                # homepage): the registry must describe the whole site, or the filtered run would report an entity as
                # missing that the site has. Only url + structured_data are read, scoped to this project.
                try:
                    registry_pages = list(db.seo_page_data.find(
                        {"projectId": ObjectId(job.projectId), "scrape_status": "SUCCESS"},
                        {"url": 1, "structured_data": 1},
                    ))
                except Exception:
                    registry_pages = pages
            site_entities = prepare_site_entities(registry_pages, normalize_url=normalize_text)
        except Exception as site_err:
            print(f"[SITE_ENTITIES] skipped | jobId={job_id} | {type(site_err).__name__}: {site_err}")
            site_entities = None

        # Organization logo health: one SSRF-safe verification pass per job (never per page), merged
        # into each page's rule context like the lookups above. A failure here only means "logos
        # unverified" - it must not fail the audit, and an unverified logo is never reported.
        try:
            from scraper.workers.seo.page_analysis.logo_verification import prepare_logo_verification
            logo_verification = prepare_logo_verification(pages, normalize_url=normalize_text)
        except Exception as logo_err:
            print(f"[LOGO_VERIFICATION] skipped | jobId={job_id} | {type(logo_err).__name__}: {logo_err}")
            logo_verification = {"probes": {}, "owner": {}}

        print(f"[WORKER] PAGE_ANALYSIS started | jobId={job_id} | pagesFound={len(pages)} | performanceRecords={len(performance_data)} | headlessRecords={len(headless_data_list)} | crawlGraphRecords={len(crawl_graph_list)}")

        

        if not pages:

            print(f"[WORKER] PAGE_ANALYSIS completed | jobId={job_id} | analyzed=0 | failed=0 | issues=0")

            stats = {

                "totalPages": 0,

                "pagesAnalyzed": 0,

                "issuesFound": 0

            }

            send_completion_callback(job_id, stats)

            return {

                "status": "success",

                "jobId": job_id,

                "stats": stats,

                "message": "No pages to analyze"

            }

        

        print(f"[WORKER] PAGE_ANALYSIS started | jobId={job_id} | pagesFound={len(pages)}")

        

        # Analyze each page and collect issues and summaries
        all_issues = []
        all_summaries = []
        # P3-002: URLs actually re-analyzed THIS run (success path only — a
        # page that threw and hit the `except` below never gets here). Only
        # these pages' issue lifecycle may be reconciled after the upsert;
        # a page that failed/was skipped was never re-checked, so nothing
        # about its previously-open issues can be concluded either way.
        successfully_analyzed_pages = []
        successful_analyses = 0
        failed_analyses = 0
        completed_analyses = 0
        total_pages = len(pages)

        

        for page in pages:

            try:

                # Check cancellation before processing each page

                if is_job_cancelled(job_id):

                    print(f"🛑 Job {job_id} cancelled during analysis")

                    return {"status": "cancelled", "jobId": job_id, "message": "Job cancelled by user"}

                

                page_result = analyze_page_seo(
                    page, job_id, job.projectId,
                    performance_lookup=performance_lookup,
                    headless_lookup=headless_lookup,
                    crawl_graph_lookup=crawl_graph_lookup,
                    technical_report=technical_report,
                    logo_verification=logo_verification,
                    site_entities=site_entities
                )

                # Extract issues and summary from new engine return format
                page_issues = issues_to_persist(page_result)
                page_summary = page_result.get("summary", {})

                # Create summary document for storage
                summary_doc = {
                    "projectId": ObjectId(job.projectId),
                    "seo_jobId": ObjectId(job_id),
                    "page_url": page.get("url"),
                    **page_summary,
                    "created_at": datetime.utcnow()
                }
                all_summaries.append(summary_doc)
                all_issues.extend(page_issues)
                # Same source field + same normalization analyze_page_seo
                # uses internally for every issue's page_url (normalize_text
                # via normalize_page_data) — guarantees an exact string match
                # against the page_url stored on each of this page's issues,
                # without needing analyze_page_seo to hand the value back.
                successfully_analyzed_pages.append(normalize_text(page.get("url")))

                successful_analyses += 1

                completed_analyses += 1

                

                # Send progress update after each successful page analysis

                percentage = int((completed_analyses / total_pages) * 100)

                send_progress_update(

                    job_id, 

                    percentage, 

                    "Analyzing", 

                    "Analyzing SEO issues", 

                    f"{completed_analyses} of {total_pages} pages analyzed"

                )

                

            except Exception as page_error:

                print(f"[ERROR] PAGE_ANALYSIS page failed | jobId={job_id} | url={page.get('url', 'unknown')} | reason=\"{page_error}\"")

                failed_analyses += 1

                completed_analyses += 1

                

                # Send progress update after each failed page analysis

                percentage = int((completed_analyses / total_pages) * 100)

                send_progress_update(

                    job_id, 

                    percentage, 

                    "Analyzing", 

                    "Analyzing SEO issues", 

                    f"{completed_analyses} of {total_pages} pages analyzed"

                )

                

                continue

        

        # 🔥 HARD LOGS: PAGE_ANALYSIS INSERT
        print(f"PAGE_ANALYSIS inserting: {len(all_issues)} total issues")
        print(f"PAGE_ANALYSIS inserting: {len(all_summaries)} total summaries")

        # Upsert issues keyed on dedup_key (P0-005) — see upsert_issues for
        # the full contract. Replaces the previous insert_many, which
        # appended duplicate rows on every re-analysis of the same page.
        if all_issues:
            try:
                result = upsert_issues(all_issues)
                print(f"PAGE_ANALYSIS upserted: inserted={result.upserted_count} updated={result.modified_count} of {len(all_issues)} issues")
            except Exception as insert_error:
                print(f"PAGE_ANALYSIS upsert failed: {insert_error}")
                # Try one by one to see which fail
                for i, issue in enumerate(all_issues):
                    try:
                        upsert_issues([issue])
                        print(f"PAGE_ANALYSIS upserted {i}: {issue.get('issue_code')}")
                    except Exception as single_error:
                        print(f"PAGE_ANALYSIS failed {i}: {issue.get('issue_code')} - {single_error}")
        else:
            print("PAGE_ANALYSIS no issues to insert!")

        # P3-002: reconcile issue lifecycle (OPEN/RESOLVED/REOPENED) for
        # every page that was ACTUALLY re-analyzed this run — never for a
        # page that threw and hit the per-page `except` above, since that
        # page's current state is simply unknown, not "no issues found".
        # Scoping to successfully_analyzed_pages (not all `pages`) is what
        # makes this safe for a single-URL Verification run (exactly one
        # page) as well as a chunked/partial full-crawl batch: a page
        # outside THIS job's scope never has its issues touched.
        if successfully_analyzed_pages:
            from scraper.workers.seo.page_analysis.rules.issue_identity import reconcile_issue_lifecycle
            dedup_keys_by_page = {}
            for issue in all_issues:
                # Defensive .get(): every real factory-produced issue always
                # has both fields, but must never let one malformed entry
                # crash the whole PAGE_ANALYSIS job.
                page_url = issue.get("page_url")
                dedup_key = issue.get("dedup_key")
                if page_url and dedup_key:
                    dedup_keys_by_page.setdefault(page_url, set()).add(dedup_key)

            verified_at = datetime.utcnow()
            # Images this run's crawl of each page shows as tracking endpoints, so a stale "missing alt" finding for one is
            # WITHDRAWN (status "excluded", never counted as a fix) before the lifecycle would resolve it as if fixed.
            images_by_page = {normalize_text(p.get("url")): p.get("images") or [] for p in pages}
            for url in successfully_analyzed_pages:
                try:
                    from scraper.workers.seo.page_analysis.rules.issue_reclassification import exclude_reclassified_alt_findings
                    reclass = exclude_reclassified_alt_findings(
                        seo_page_issues, job.projectId, url, images_by_page.get(url, []),
                        dedup_keys_by_page.get(url, set()), verified_at,
                    )
                    if reclass["excluded"] or reclass["reinstated"]:
                        print(f"PAGE_ANALYSIS image reclassification | url={url} | excluded={reclass['excluded']} | reinstated={reclass['reinstated']}")
                except Exception as reclass_error:
                    print(f"PAGE_ANALYSIS image reclassification failed (lifecycle continues) | url={url} | error={reclass_error}")
                try:
                    outcome = reconcile_issue_lifecycle(
                        seo_page_issues, job.projectId, url,
                        dedup_keys_by_page.get(url, set()), verified_at
                    )
                    print(f"PAGE_ANALYSIS lifecycle reconciled | url={url} | resolved={outcome['resolved']} | reopened={outcome['reopened']}")
                except Exception as reconcile_error:
                    print(f"PAGE_ANALYSIS lifecycle reconciliation failed | url={url} | error={reconcile_error}")

        # Insert summaries (new logic)
        if all_summaries:
            try:
                result = seo_page_summary.insert_many(all_summaries, ordered=False)
                print(f"PAGE_ANALYSIS inserted: {len(result.inserted_ids)} summaries")
            except Exception as insert_error:
                print(f"PAGE_ANALYSIS summary insert failed: {insert_error}")
                # Try one by one to see which fail
                for i, summary in enumerate(all_summaries):
                    try:
                        seo_page_summary.insert_one(summary)
                        print(f"PAGE_ANALYSIS inserted summary {i}: {summary.get('page_url')}")
                    except Exception as single_error:
                        print(f"PAGE_ANALYSIS failed summary {i}: {summary.get('page_url')} - {single_error}")
        else:
            print("PAGE_ANALYSIS no summaries to insert!")

        

        # Update seo_internal_links with analysis completion status

        try:

            # Get all URLs that were analyzed for this job

            analyzed_urls = [page.get("url") for page in pages]

            

            # Update each internal link with analysis completion

            if analyzed_urls:

                # Trace back to original LINK_DISCOVERY job ID

                # PAGE_ANALYSIS -> PAGE_SCRAPING -> LINK_DISCOVERY

                original_seo_job_id = None

                if hasattr(job, 'sourceJobId') and job.sourceJobId:

                    # Get the PAGE_SCRAPING job to find its source (LINK_DISCOVERY)

                    page_scraping_job = db.jobs.find_one({"_id": ObjectId(job.sourceJobId)})

                    if page_scraping_job and page_scraping_job.get("input_data", {}).get("source_job_id"):

                        original_seo_job_id = page_scraping_job["input_data"]["source_job_id"]

                

                # Fallback to current job ID if tracing fails

                target_seo_job_id = ObjectId(original_seo_job_id) if original_seo_job_id else ObjectId(job.jobId)

                

                seo_internal_links.update_many(

                    {"url": {"$in": analyzed_urls}, "seo_jobId": target_seo_job_id},

                    {

                        "$set": {

                            "analyzedAt": datetime.utcnow()

                        }

                    }

                )

                print(f"[WORKER] Updated internal links analysis status | jobId={job_id} | analyzed={len(analyzed_urls)}")

        except Exception as update_error:

            print(f"[ERROR] Failed to update internal links analysis status | jobId={job_id} | reason=\"{str(update_error)}\"")

        

        # Prepare completion stats

        stats = {

            "totalPages": len(pages),

            "pagesAnalyzed": successful_analyses,

            "failedAnalyses": failed_analyses,

            "issuesFound": len(all_issues)

        }



        # Calculate duration before sending callbacks

        end_time = datetime.utcnow()

        duration_ms = int((end_time - start_time).total_seconds() * 1000)

        

        # Store stats in result_data for summary aggregation

        result_data = {

            "totalPages": len(pages),

            "pagesAnalyzed": successful_analyses,

            "failedAnalyses": failed_analyses,

            "issuesFound": len(all_issues),

            "duration_ms": duration_ms

        }

        

        print(f"[WORKER] PAGE_ANALYSIS completed | jobId={job_id} | analyzed={successful_analyses} | failed={failed_analyses} | issues={len(all_issues)}")

        

        # Update seo_internal_links with analysis status

        try:

            # Get all URLs that were successfully analyzed

            analyzed_urls = [page.get("url") for page in pages if page.get("url")]

            

            if analyzed_urls:

                result = seo_internal_links.update_many(

                    {"url": {"$in": analyzed_urls}, "projectId": ObjectId(job.projectId)},

                    {

                        "$set": {

                            "analyzedAt": datetime.utcnow()

                        }

                    }

                )

                print(f"[WORKER] Updated internal links analysis status | jobId={job_id} | matched={result.matched_count} | modified={result.modified_count}")

                if result.matched_count == 0:

                    print(f"[WARNING] No matching internal links found for analysis status update | jobId={job_id} | projectId={job.projectId}")

                elif result.modified_count < result.matched_count:

                    print(f"[WARNING] Some internal links already analyzed | jobId={job_id} | modified={result.modified_count}/{result.matched_count}")

        except Exception as update_error:

            print(f"[ERROR] Failed to update internal links analysis status | jobId={job_id} | reason=\"{str(update_error)}\"")

        

        # Send completion callback to Node.js

        send_completion_callback(job_id, stats, result_data)

        

        # Send crawl summary to Node.js (additional call)

        send_crawl_summary(job_id, job.projectId, stats, duration_ms, job.sourceJobId)

        

        return {

            "status": "success",

            "jobId": job_id,

            "stats": stats,

            "duration_ms": duration_ms,

            "message": "Page analysis completed and issues stored"

        }

        

    except Exception as e:

        print(f"[ERROR] PAGE_ANALYSIS failed | jobId={job_id} | reason=\"{str(e)}\"")

        

        # Safely compute duration even in exception case

        end_time = datetime.utcnow()

        duration_ms = int((end_time - start_time).total_seconds() * 1000)

        

        # Send failure callback to Node.js

        send_failure_callback(job_id, str(e))

        

        raise HTTPException(status_code=500, detail=f"Page analysis failed: {str(e)}")



def normalize_page_data(page):

    """Centralized normalization function for all SEO data extraction."""

    # Convert content.headings dict to flat list of heading objects

    content_headings = page.get("content", {}).get("headings", {})

    headings_list = []

    if content_headings and isinstance(content_headings, dict):

        for level, headings in content_headings.items():

            if isinstance(headings, list):

                for text in headings:

                    headings_list.append({

                        "tag": level,

                        "text": text,

                        "level": int(level[1:]) if level.startswith("h") else 0

                    })

    

    # Convert tracking to synthetic scripts list for analytics rules

    tracking = page.get("tracking", {})

    scripts_list = []

    # IMPORTANT: Handle tracking even if empty dict to preserve structure
    # Empty dict is falsy in Python, so we check if it's a dict instead
    if isinstance(tracking, dict):

        # Create synthetic script objects from tracking data

        # Check both old field names and new analytics_detected flag for compatibility
        if tracking.get("google_analytics") or tracking.get("analytics_detected"):

            scripts_list.append({

                "src": "https://www.googletagmanager.com/gtag/js?id=GA-ANALYTICS",

                "content": "Google Analytics",

                "type": "analytics"

            })

        # Check for GTM via old or new field names
        has_gtm = tracking.get("google_tag_manager") or ("GTM" in tracking.get("analytics_types", []))
        if has_gtm:

            scripts_list.append({

                "src": "https://www.googletagmanager.com/gtm.js?id=GTM-CONTAINER",

                "content": "Google Tag Manager",

                "type": "analytics"

            })

        if tracking.get("facebook_pixel"):

            scripts_list.append({

                "src": "https://connect.facebook.net/en_US/fbevents.js",

                "content": "Facebook Pixel",

                "type": "tracking"

            })

        if tracking.get("linkedin_pixel"):

            scripts_list.append({

                "src": "https://px.ads.linkedin.com/collect/",

                "content": "LinkedIn Pixel",

                "type": "tracking"

            })

    

    # Normalize images: convert width/height to integers if numeric strings
    images_normalized = []
    for img in page.get("images", []):
        normalized_img = dict(img)  # Shallow copy
        # Convert width to int if it's a numeric string
        if normalized_img.get("width") is not None:
            try:
                if isinstance(normalized_img["width"], str) and normalized_img["width"].isdigit():
                    normalized_img["width"] = int(normalized_img["width"])
            except (ValueError, TypeError):
                pass  # Keep original value if conversion fails
        # Convert height to int if it's a numeric string
        if normalized_img.get("height") is not None:
            try:
                if isinstance(normalized_img["height"], str) and normalized_img["height"].isdigit():
                    normalized_img["height"] = int(normalized_img["height"])
            except (ValueError, TypeError):
                pass  # Keep original value if conversion fails
        images_normalized.append(normalized_img)

    # Normalize all fields with proper fallbacks - FIXED MAPPING
    
    # 1. Start with a full copy of the raw page data to prevent losing any signals
    # This preserves raw_html, navigation_detection, author_signals, etc.
    result = dict(page)
    
    # 2. Extract the string text for backwards compatibility with rules
    content_text_val = normalize_text(page.get("content", {}).get("text"))
    
    # 3. Apply specific normalizations on top
    result.update({
        # Top-level fields (correct as-is)
        "url": normalize_text(page.get("url")),
        "title": normalize_text(page.get("title")),
        "canonical": normalize_text(page.get("canonical")),
        "html_lang": page.get("html_lang"),
        "structured_data": page.get("structured_data", []),
        "hreflangs": page.get("hreflangs", []),
        "images": images_normalized,
        "image_analysis": page.get("image_analysis", {}),
        "tracking": tracking,
        "doctype": page.get("doctype_present"),
        "theme_color_present": page.get("theme_color_present", False),

        # NESTED fields — these were all broken before
        "headings": headings_list,  # Already properly converted from content.headings
        
        # FIX: Provide content as a string for rules that call .lower() on it, 
        # while keeping content_text for newer implementations
        "content": content_text_val,
        "content_text": content_text_val,
        
        "word_count": page.get("content", {}).get("word_count", 0),
        "meta_description": normalize_text(page.get("meta_tags", {}).get("description", "")),
        "viewport": normalize_text(page.get("meta_tags", {}).get("viewport", "")),

        # OG tags — rebuild as flat dict from meta_tags (FIXED)
        "og_tags": {
            "title": normalize_text(page.get("meta_tags", {}).get("og:title", "")),
            "description": normalize_text(page.get("meta_tags", {}).get("og:description", "")),
            "image": normalize_text(page.get("meta_tags", {}).get("og:image", "")),
            "url": normalize_text(page.get("meta_tags", {}).get("og:url", "")),
            "type": normalize_text(page.get("meta_tags", {}).get("og:type", "")),
        },

        # Social — map from actual social structure
        "social": page.get("social", {}),

        # meta_tags — pass full dict for charset, robots, author, keywords rules
        "meta_tags": page.get("meta_tags", {}),

        # Scripts — synthetic list from tracking (keep existing logic)
        "scripts": scripts_list,

        # Include new page signals for enhanced rule compatibility
        "review_schema_present": page.get("review_schema_present", False),
        "hreflang_present": page.get("hreflang_present", False),
        
        # Include HTML and Link metrics missing from normalization
        "code_to_html_ratio": page.get("code_to_html_ratio", 0),
        "broken_links_count": page.get("broken_links_count", 0),
        "broken_links": page.get("broken_links", []),
        
        # Page classification — written by context_enrichment.py in page_scraping.py.
        # Rules should call _get_page_type(normalized) (defined in schema_rules.py and
        # accessible via the rule module) rather than reading these fields directly,
        # but both are exposed here so the field is discoverable.
        "page_type": page.get("page_type", "generic"),
        "page_type_confidence": page.get("page_type_confidence", 0),
        "page_context": page.get("page_context", {}),

        # Include 404 analysis metrics missing from normalization
        "is_404_page": page.get("is_404_page", False),
        "custom_404_detected": page.get("custom_404_detected", False),
        "has_navigation": page.get("has_navigation", False),
        "has_home_link": page.get("has_home_link", False)
    })
    
    return result



def _is_document_complete(normalized):
    """
    Returns False if the document is missing critical content fields.
    These indicate a failed or incomplete scrape — rules should not run.
    """
    required_fields = ["title", "content_text", "headings", "images"]
    missing = [f for f in required_fields if not normalized.get(f)]
    if len(missing) >= 3:  # if 3+ core fields missing, skip this page
        return False
    return True


def issues_to_persist(page_result):
    """Every finding from a page_result that must be written to
    seo_page_issues, regardless of severity tier.

    SEORuleEngine.analyze_page() splits a rule's findings into "issues"
    (severity high/medium) and "recommendations" (severity low/info) purely
    for the coverage summary's bookkeeping — see analyze_page() in
    seo_rule_engine.py. That split is NOT a signal that recommendations
    aren't real findings; every document in both lists was built by the same
    create_issue() factory and has the full P0-003 lifecycle identity
    (dedup_key, status, etc.) already stamped on it.

    Before this function existed, the caller below only read
    page_result["issues"], so any rule whose finding used severity="low"/
    "info" — whether via the rule's class-level severity or a per-call
    create_issue(severity=...) override — silently never reached
    seo_page_issues at all. Confirmed pre-existing for og_tags_missing,
    og_tags_incomplete, twitter_card_tags_missing, and
    low_code_to_html_ratio's low-severity branch: zero documents for any of
    them across the whole database. Surfaced concretely when
    OrganizationSchemaRule's recommended-fields-missing finding was
    corrected from severity="high" to "low" and promptly vanished from the
    On-Page Issues list even though the rule was still creating it.
    """
    return page_result.get("issues", []) + page_result.get("recommendations", [])


def analyze_page_seo(page, job_id, project_id,
                     performance_lookup=None, headless_lookup=None,
                     crawl_graph_lookup=None, technical_report=None,
                     logo_verification=None, site_entities=None):

    """Analyze a single page for SEO issues using modular rule engine"""

    try:

        normalized = normalize_page_data(page)

        url = normalized["url"]

    except Exception as norm_error:

        print(f"[ERROR] Normalization failed for {page.get('url', 'unknown')}: {norm_error}")

        return {"issues": [], "summary": {"skipped": True, "reason": "normalization_failed"}}

    # Check document completeness BEFORE running any rules
    if not _is_document_complete(normalized):
        print(f"[SKIP] Incomplete document for {url} — scrape may have failed")
        return {"issues": [], "summary": {"skipped": True, "reason": "incomplete_document"}}

    # Build unified rule context (superset of normalized — backward compatible)
    lookup_url = _normalize_lookup_url(url)
    
    # Match headless data for this URL
    headless_match = (headless_lookup or {}).get(lookup_url)
    
    rule_context = {
        **normalized,
        "performance": (performance_lookup or {}).get(lookup_url, (performance_lookup or {}).get(url, {})),
        "headless": (headless_lookup or {}).get(lookup_url, {}),
        "crawl_graph": (crawl_graph_lookup or {}).get(lookup_url, {}),
        "technical_report": technical_report or {},
        "logo_verification": logo_verification or {},
        # None (not {}) when unavailable: the rule then falls back to its page-local behaviour.
        "site_entities": site_entities,
    }
    
    # Process headless data for accessibility analysis

    # Use the modular rule engine
    from scraper.workers.seo.page_analysis.rules.seo_rule_engine import get_seo_engine

    engine = get_seo_engine()

    return engine.analyze_page(rule_context, job_id, project_id, url)


def create_issue(job_id, project_id, url, rule_no, category, severity, issue_code, issue_message, detected_value, expected_value, data_key=None, data_path=None):
    """Create a standardized issue document.

    Note: the live issue factory is BaseSEORuleV2.create_issue (every rule
    goes through it) — this module-level factory currently has no callers,
    but is kept field-identical so any future caller produces complete
    documents, including the P0-003 lifecycle metadata.
    """

    from scraper.workers.seo.page_analysis.rules.issue_identity import lifecycle_fields

    created_at = datetime.utcnow()

    return {
        "projectId": ObjectId(project_id),
        "seo_jobId": ObjectId(job_id),
        "page_url": url,
        "rule_no": rule_no,
        "category": category,
        "severity": severity,
        "issue_code": issue_code,
        "rule_id": issue_code,  # NEW: Primary identifier for SEO rules
        "issue_message": issue_message,
        "detected_value": detected_value,
        "expected_value": expected_value,
        "data_key": data_key,  # NEW: Reference to seo_page_data field
        "data_path": data_path,  # NEW: Optional sub-filter for complex data
        "created_at": created_at,
        # P0-003 lifecycle metadata — see issue_identity.py for the
        # dedup_key contract. Additive only.
        **lifecycle_fields(project_id, url, issue_code, data_path, created_at)
    }


# Lifecycle fields written once at issue creation and NEVER refreshed by
# re-analysis (P0-005). They mirror issue_identity.lifecycle_fields' keys:
# lifecycle state belongs to the (future, P3-002) transition function, not to
# the analysis write path — an upsert refreshing an existing issue must not
# reset a fix_count or flip a status back to "open".
LIFECYCLE_INSERT_ONLY_FIELDS = ("status", "first_detected_at", "last_verified_at", "fix_count", "regression_count")


def upsert_issues(issues, collection=None):
    """Persist analysis issues via dedup_key-keyed upsert (P0-005).

    Replaces the previous insert_many write. dedup_key (P0-003) is the
    issue's identity, enforced unique by db.py's unique_dedup_key index:

    - New identity  → full document inserted ($set + $setOnInsert union is
      exactly the factory document — Full Audit output unchanged).
    - Existing identity → analysis payload refreshed ($set of everything
      except lifecycle fields); lifecycle state untouched ($setOnInsert).

    Single bulk_write, ordered=False — same batching/ordering behavior as
    the insert_many it replaces. A duplicate-key error (11000) can still
    occur when two concurrent upserts race to insert the SAME missing
    dedup_key; the losers are retried once (on retry the document exists and
    the update leg matches). Any non-duplicate write error is re-raised
    unchanged.

    collection is injectable for tests only; production call sites omit it.
    """
    if collection is None:
        collection = seo_page_issues

    def _ops(docs):
        ops = []
        for issue in docs:
            set_fields = {
                key: value for key, value in issue.items()
                if key not in LIFECYCLE_INSERT_ONLY_FIELDS and key not in ("dedup_key", "_id")
            }
            insert_only = {key: issue[key] for key in LIFECYCLE_INSERT_ONLY_FIELDS if key in issue}
            insert_only["dedup_key"] = issue["dedup_key"]
            ops.append(UpdateOne(
                {"dedup_key": issue["dedup_key"]},
                {"$set": set_fields, "$setOnInsert": insert_only},
                upsert=True,
            ))
        return ops

    try:
        return collection.bulk_write(_ops(issues), ordered=False)
    except BulkWriteError as bwe:
        write_errors = bwe.details.get("writeErrors", [])
        non_duplicate_errors = [we for we in write_errors if we.get("code") != 11000]
        if non_duplicate_errors:
            raise
        retry_docs = [issues[we["index"]] for we in write_errors]
        result = collection.bulk_write(_ops(retry_docs), ordered=False)
        print(f"[WORKER] Retried {len(retry_docs)} seo_page_issues upsert(s) after a concurrent duplicate-key race")
        return result


def is_job_cancelled(job_id):

    """Check if a job has been cancelled"""

    from main import cancelled_jobs, cancelled_jobs_lock

    with cancelled_jobs_lock:

        return job_id in cancelled_jobs



def send_completion_callback(job_id, stats, result_data=None):

    """Send completion callback to Node.js"""

    import requests

    import os

    try:

        # Validate required environment variables
        node_backend_url = os.environ.get("NODE_BACKEND_URL")
        if not node_backend_url:
            raise Exception("NODE_BACKEND_URL is required")

        node_url = f"{node_backend_url}/api/jobs/{job_id}/complete"

        callback_payload = {"stats": stats}

        

        # Include result_data if provided

        if result_data:

            callback_payload["result_data"] = result_data

        

        response = requests.post(node_url, json=callback_payload, headers=worker_headers(), timeout=30)

        response.raise_for_status()

        

        print(f"✅ Successfully notified Node.js of page analysis completion")

        

    except Exception as callback_error:

        print(f"⚠️ Failed to notify Node.js of completion: {callback_error}")

        # Don't raise - job execution is complete regardless of notification



def send_failure_callback(job_id, error_message):

    """Send failure callback to Node.js"""

    import requests

    import os

    try:

        # Validate required environment variables
        node_backend_url = os.environ.get("NODE_BACKEND_URL")
        if not node_backend_url:
            raise Exception("NODE_BACKEND_URL is required")

        node_fail_url = f"{node_backend_url}/api/jobs/{job_id}/fail"

        fail_payload = {"error": error_message}

        requests.post(node_fail_url, json=fail_payload, headers=worker_headers(), timeout=10)

    except:

        pass



def send_crawl_summary(job_id, project_id, analysis_stats, analysis_duration_ms, source_job_id=None):

    """Send crawl summary to Node.js after PAGE_ANALYSIS completion"""

    import requests

    import os

    try:

        # Get previous job results from MongoDB for complete summary

        

        def to_object_id(value):

            try:

                return ObjectId(value)

            except Exception:

                return None



        project_object_id = to_object_id(project_id)

        source_job_object_id = to_object_id(source_job_id) if source_job_id else None



        # Get PAGE_SCRAPING results (prefer chain from PAGE_ANALYSIS -> PAGE_SCRAPING)

        page_scraping_job = None

        if source_job_object_id:

            page_scraping_job = db.jobs.find_one({"_id": source_job_object_id})



        if not page_scraping_job and project_object_id:

            page_scraping_job = db.jobs.find_one({

                "project_id": project_object_id,

                "jobType": "PAGE_SCRAPING",

                "status": "completed"

            }, sort=[("created_at", -1)])



        # Get LINK_DISCOVERY results (prefer chain from PAGE_SCRAPING -> LINK_DISCOVERY)

        link_discovery_job = None

        if page_scraping_job:

            link_discovery_job_id = to_object_id(page_scraping_job.get("input_data", {}).get("source_job_id"))

            if link_discovery_job_id:

                link_discovery_job = db.jobs.find_one({"_id": link_discovery_job_id})



        if not link_discovery_job and project_object_id:

            link_discovery_job = db.jobs.find_one({

                "project_id": project_object_id,

                "jobType": "LINK_DISCOVERY",

                "status": "completed"

            }, sort=[("created_at", -1)])

        

        # Build crawl summary payload with complete data from DATABASE (primary source)

        link_discovery_result = link_discovery_job.get("result_data", {}) if link_discovery_job else {}

        page_scraping_result = page_scraping_job.get("result_data", {}) if page_scraping_job else {}



        # PRIMARY: Read from database collections (source of truth)

        internal_links = 0

        external_links = 0

        social_links = 0

        

        if project_object_id:

            internal_links = seo_internal_links.count_documents({"projectId": project_object_id})

            external_links = 0  # External links disabled

            social_links = seo_social_links.count_documents({"projectId": project_object_id})



        discovered_total = internal_links + external_links + social_links



        # PRIMARY: Read crawled pages from database

        scraped_successful = 0

        scraped_failed = 0

        scraped_total = 0

        

        if project_object_id:

            scraped_successful = seo_page_data.count_documents({

                "projectId": project_object_id,

                "scrape_status": "SUCCESS"

            })

            scraped_failed = seo_page_data.count_documents({

                "projectId": project_object_id,

                "scrape_status": "FAILED"

            })

            scraped_total = scraped_successful + scraped_failed



        # Calculate success rate from actual database counts

        scraped_success_rate = round((scraped_successful / scraped_total) * 100, 2) if scraped_total > 0 else 0



        link_discovery_duration_ms = link_discovery_result.get("duration_ms", 0)

        page_scraping_duration_ms = page_scraping_result.get("duration_ms", 0)

        total_crawl_duration_ms = link_discovery_duration_ms + page_scraping_duration_ms + analysis_duration_ms



        crawl_summary = {

            "projectId": project_id,

            "seo_jobId": job_id,

            "crawl_summary": {

                "discovered_links": {

                    "internal_links": internal_links,

                    "external_links": external_links,

                    "social_links": social_links,

                    "total": discovered_total

                },

                "crawled_pages": {

                    "total": scraped_total,

                    "successful": scraped_successful,

                    "failed": scraped_failed,

                    "success_rate": scraped_success_rate

                },

                "analysis_results": {

                    "pages_analyzed": seo_page_data.count_documents({

                        "projectId": project_object_id,

                        "scrape_status": "SUCCESS"

                    }),

                    "issues_found": next(iter(seo_page_issues.aggregate([
                        {"$match": {"projectId": project_object_id}},
                        {"$group": {"_id": {"issue_code": "$issue_code", "page_url": "$page_url"}}},
                        {"$count": "total"}
                    ])), {}).get("total", 0),

                    "failed_analyses": analysis_stats.get("failedAnalyses", 0)

                },

                "timing": {

                    "page_analysis_duration_ms": analysis_duration_ms,

                    "total_crawl_duration_ms": total_crawl_duration_ms

                }

            }

        }

        

        # Validate and log summary data completeness

        discovered_total = crawl_summary['crawl_summary']['discovered_links']['total']

        crawled_successful = crawl_summary['crawl_summary']['crawled_pages']['successful']

        analyzed_pages = crawl_summary['crawl_summary']['analysis_results']['pages_analyzed']

        total_duration = crawl_summary['crawl_summary']['timing']['total_crawl_duration_ms']

        

        print(f"[API] Crawl summary from database | jobId={job_id} | discovered={discovered_total} | crawled={crawled_successful} | analyzed={analyzed_pages} | duration={total_duration}ms")

        

        # Send summary to Node.js

        # Validate required environment variables
        node_backend_url = os.environ.get("NODE_BACKEND_URL")
        if not node_backend_url:
            raise Exception("NODE_BACKEND_URL is required")

        summary_url = f"{node_backend_url}/api/jobs/{job_id}/summary"

        

        response = requests.post(summary_url, json=crawl_summary, headers=worker_headers(), timeout=30)

        response.raise_for_status()

        

        print(f"✅ Successfully sent crawl summary to Node.js | jobId={job_id} | total_duration={crawl_summary['crawl_summary']['timing']['total_crawl_duration_ms']}ms")

        

    except Exception as summary_error:

        print(f"⚠️ Failed to send crawl summary to Node.js | jobId={job_id} | error=\"{str(summary_error)}\"")

        # Don't raise - analysis completion is more important than summary

