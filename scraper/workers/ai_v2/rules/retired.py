"""
Retired V2 rule IDs.

A retired rule is no longer registered (loader.py), evaluated, scored or
written to ai_issues. Older audit snapshots can still hold ai_issues /
ai_scores entries under these IDs; readers must ignore them rather than
present them as actionable findings:

  - project_aggregator.py excludes them from issue counts;
  - aiHubController.js (RETIRED_GEO_RULE_IDS) excludes them from the GEO Hub
    issue list, issue detail, severity distribution and signal rows.

Keep this set and RETIRED_GEO_RULE_IDS in aiHubController.js in sync.
"""

RETIRED_RULE_IDS: dict[str, str] = {
    # A business's own site cannot earn review rich results for itself: Google's
    # review-snippet guidelines treat LocalBusiness / Organization reviews the
    # business publishes about itself as self-serving. Absence of AggregateRating
    # on the business's own site is therefore not an issue to fix.
    "GEO-G3": "AggregateRating Schema Missing — self-serving reviews of LocalBusiness/Organization are not eligible for review snippets",
}
