"""Withdraw findings that the image classifier now says were never content images (tracking pixels) — without calling them fixed.

Why a separate step: `reconcile_issue_lifecycle` resolves every open issue that a fresh analysis no longer detects and counts it as a fix
(status "resolved", fix_count + 1). A tracking pixel that was wrongly reported and is no longer reported was never FIXED, and a task
waiting on it must not be told "verified fixed". So, for the pages this run actually re-analysed, those findings are moved to status
"excluded" FIRST (no fix_count change, reason and time recorded, document kept), and only then does the lifecycle reconcile the rest.

Rules that keep it narrow:
  - only findings of images_missing_alt_text, only OPEN ones, only on pages analysed this run, only ones that are not detected now;
  - only when the classifier calls that image a tracking endpoint (by its own URL, or because this run's crawl of the page shows that
    exact src as a tracker). Nothing else is touched; nothing is deleted; no other issue type, page or project is read for writing.
  - "excluded" is neither "open" (so it is not counted as outstanding) nor "resolved" (so it is not counted as progress).
  - if a later analysis detects the same finding again (the classifier changed), it goes back to "open" with no regression counted.
"""

from scraper.shared.image_classifier import TRACKING, classify_image, classify_image_record, decorative_reason_for_snapshot

ALT_RULE_ID = "images_missing_alt_text"
EXCLUDED_STATUS = "excluded"
EXCLUDED_BY = "image_classifier_v1"
REASON_TRACKING = "tracking_endpoint"
REASON_DECORATIVE = "decorative_image"


def tracking_srcs_of(page_images, page_url):
    """The src of every image in this run's crawl of the page that the classifier calls a tracking endpoint."""
    out = set()
    for image in page_images or []:
        if isinstance(image, dict) and image.get("src") and classify_image_record(image, page_url=page_url)["kind"] == TRACKING:
            out.add(image["src"])
    return out


def excludable_with_reasons(open_docs, page_url, tracking_srcs, current_dedup_keys):
    """[(id, reason)] for open alt findings that are not detected this run AND are provably not content images: a tracking endpoint, or
    an image decorative by the evidence stored in the finding itself (explicit role/aria-hidden, or inside a named link). Pure."""
    current = set(current_dedup_keys or [])
    out = []
    for doc in open_docs:
        if doc.get("dedup_key") in current:
            continue  # still detected: the rule decided it is a content image — leave it alone
        src = doc.get("detected_value")
        if not isinstance(src, str) or not src:
            continue
        if src in tracking_srcs or classify_image(src, page_url=page_url)["kind"] == TRACKING:
            out.append((doc["_id"], REASON_TRACKING))
        elif decorative_reason_for_snapshot(doc.get("before_snapshot")):
            out.append((doc["_id"], REASON_DECORATIVE))
    return out


def select_excludable(open_docs, page_url, tracking_srcs, current_dedup_keys):
    """Ids only (see excludable_with_reasons)."""
    return [i for i, _ in excludable_with_reasons(open_docs, page_url, tracking_srcs, current_dedup_keys)]


def exclude_reclassified_alt_findings(collection, project_id, page_url, page_images, current_dedup_keys, at):
    """Run for ONE re-analysed page, BEFORE reconcile_issue_lifecycle. Returns {"excluded": n, "reinstated": n}."""
    from bson.objectid import ObjectId
    project_oid = project_id if isinstance(project_id, ObjectId) else ObjectId(project_id)
    keys = list(current_dedup_keys or [])

    reinstated = 0
    if keys:
        reinstated = collection.update_many(
            {"projectId": project_oid, "page_url": page_url, "rule_id": ALT_RULE_ID, "status": EXCLUDED_STATUS,
             "excluded_by": EXCLUDED_BY, "dedup_key": {"$in": keys}},
            {"$set": {"status": "open", "last_verified_at": at}, "$unset": {"excluded_at": "", "excluded_reason": "", "excluded_by": ""}},
        ).modified_count

    open_docs = list(collection.find(
        {"projectId": project_oid, "page_url": page_url, "rule_id": ALT_RULE_ID, "status": "open"},
        {"detected_value": 1, "dedup_key": 1, "before_snapshot": 1},
    ))
    pairs = excludable_with_reasons(open_docs, page_url, tracking_srcs_of(page_images, page_url), keys)
    excluded = 0
    for reason in (REASON_TRACKING, REASON_DECORATIVE):
        ids = [i for i, r in pairs if r == reason]
        if not ids:
            continue
        excluded += collection.update_many(
            {"_id": {"$in": ids}, "status": "open"},
            {"$set": {"status": EXCLUDED_STATUS, "excluded_at": at, "excluded_reason": reason,
                      "excluded_by": EXCLUDED_BY, "last_verified_at": at}},
        ).modified_count
    return {"excluded": excluded, "reinstated": reinstated}
