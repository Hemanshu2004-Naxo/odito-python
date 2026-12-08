"""
AEO — Answer Readiness card rules (1 rule).

AEO-053  No AI Filler Phrases

(AEO-046 Direct Answer In First 60 Words and AEO-050 Long Intro were removed.)
"""

from typing import Any
from ...base import BaseRule, RuleResult


class RuleAEO053NoFillerPhrases(BaseRule):
    RULE_ID  = "AEO-053"
    HUB, CARD, SEVERITY = "aeo", "answer_readiness", "medium"
    ISSUE_TITLE       = "AI Filler Phrases Detected"
    ISSUE_DESCRIPTION = "AI filler phrases were found in this page's content. These phrases signal padding and low-quality writing to AI content evaluators, reducing citation likelihood."
    RECOMMENDATION    = "Remove each flagged filler phrase and replace with direct, specific statements. The evidence list contains the exact phrases found."
    EXPECTED_IMPACT   = "medium"
    _MAX_FILLERS = 2

    def evaluate(self, page: dict[str, Any]) -> RuleResult:
        filler = page.get("content", {}).get("filler_phrases", {})
        count  = int(filler.get("count", 0))
        found  = filler.get("found", [])
        if count <= self._MAX_FILLERS:
            return self._pass({"filler_count": count, "threshold": self._MAX_FILLERS})
        return self._fail({
            "filler_count": count,
            "threshold": self._MAX_FILLERS,
            "examples": found[:5],
        })


RULES = [
    RuleAEO053NoFillerPhrases(),
]
