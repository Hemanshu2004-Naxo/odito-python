"""
Runs the auditor's own page rules on ONE page's HTML, offline: the same extractor the crawler uses
(orchestrator.extract_comprehensive_seo_data) and the same rule engine (page_analysis.analyze_page_seo).
Nothing is fetched, stored or reconciled; it prints the issues the auditor WOULD raise for that page.

For local / staging checks where the worker crawl cannot reach the site (for example the Author & Schema
Auto-Fix staging test on localhost). Production verification uses the real single-page crawl.

    python -m scraper.tools.audit_html_rules <page_url> [rule_id ...] < page.html
    python -m scraper.tools.audit_html_rules --fetch [--cache-bypass] <page_url> [rule_id ...]
        fetches the page with the crawler's own fetcher (fetcher.fetch_html; --cache-bypass = the verification scrape:
        unique query parameter + no-cache headers) instead of reading stdin; adds "fetched" and "raw_html" to the output.
prints ONE JSON line, last on stdout (module imports print setup lines before it):
    {"issues": [{"rule_id", "data_path", "severity", "issue_message"}], "skipped": reason|null,
     "structured_data": [...]}   (the structured-data nodes the crawler would store in seo_page_data)

Database: importing the page-analysis modules opens MongoDB and ensures indexes. This tool needs no data, so it
pins MONGODB_URI to a throwaway local database (odito_test_audit_html, or AUDIT_HTML_MONGODB_URI when set) BEFORE
any import, and loads the test DB guard, which refuses odito_dev and remote hosts. Drop that database afterwards.
"""
import json
import os
import sys

os.environ["MONGODB_URI"] = os.environ.get("AUDIT_HTML_MONGODB_URI") or "mongodb://localhost:27017/odito_test_audit_html"
import shared.test_db_guard  # noqa: E402,F401  (refuses odito_dev / remote hosts)

_LOCAL_ID = "000000000000000000000000"  # the engine wants ObjectId-shaped job / project ids; nothing is stored


def audit_html(html: str, url: str, rule_ids=None) -> dict:
    from scraper.shared.orchestrator import extract_comprehensive_seo_data
    from scraper.workers.seo.page_analysis.page_analysis import analyze_page_seo

    page = extract_comprehensive_seo_data(html, url, {})
    page["url"] = url
    page["http_status_code"] = 200
    page["final_url"] = url
    page.setdefault("raw_html", html)
    result = analyze_page_seo(page, _LOCAL_ID, _LOCAL_ID) or {}
    wanted = set(rule_ids or [])
    issues = []
    for issue in result.get("issues") or []:
        rid = issue.get("rule_id") or issue.get("issue_code")
        if wanted and rid not in wanted:
            continue
        issues.append({
            "rule_id": rid,
            "data_path": issue.get("data_path"),
            "severity": issue.get("severity"),
            "issue_message": issue.get("issue_message"),
        })
    summary = result.get("summary") or {}
    structured = page.get("structured_data")
    return {
        "issues": issues,
        "skipped": summary.get("reason") if summary.get("skipped") else None,
        "structured_data": structured if isinstance(structured, list) else [],
    }


def main(argv):
    args = list(argv[1:])
    fetch = "--fetch" in args
    bypass = "--cache-bypass" in args
    args = [a for a in args if a not in ("--fetch", "--cache-bypass")]
    if not args:
        print("usage: python -m scraper.tools.audit_html_rules [--fetch [--cache-bypass]] <page_url> [rule_id ...] [< page.html]", file=sys.stderr)
        return 2
    url, rule_ids = args[0], args[1:]
    fetched = None
    if fetch:
        from scraper.shared.fetcher import fetch_html
        html, status, _rt, _headers, final_url = fetch_html(url, 30, cache_bypass=bypass)
        fetched = {"status": status, "final_url": final_url, "cache_bypass": bypass}
    else:
        html = sys.stdin.read()
    out = audit_html(html, url, rule_ids)
    if fetched is not None:
        out["fetched"] = fetched
        out["raw_html"] = html
    sys.stdout.write("\n" + json.dumps(out, ensure_ascii=True, default=str) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
