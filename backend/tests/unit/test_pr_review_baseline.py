import json
from pathlib import Path

FIXTURES = Path(__file__).parents[1] / "fixtures" / "pr_review_baseline.json"


def test_curated_pr_review_baseline_has_known_issue_and_clean_cases() -> None:
    cases = json.loads(FIXTURES.read_text())
    known = [item for item in cases if item["classification"] == "known_issue"]
    clean = [item for item in cases if item["classification"] == "clean"]

    assert len(cases) >= 10
    assert len(known) == 6
    assert len(clean) == 6
    assert all(item["language"] in {"python", "javascript"} for item in cases)
    assert all(
        item["expected_outcome"] in {"finding", "no_findings", "unsupported"} for item in cases
    )
