# PR Review Fixture Baseline

The curated baseline contains 12 deterministic cases: 6 known-issue cases and 6 clean or unsupported cases.
Fixtures are stored in `backend/tests/fixtures/pr_review_baseline.json`.

## Baseline status

This is a fixture-backed implementation baseline, not a claim of model quality:

- Known-issue fixture recall: not estimated against a live model
- Precision: not estimated against a live model
- Human dismissals: not measured
- Token usage: measured only in separate resource probes
- Latency: measured only in separate resource probes

The fixtures cover correctness, security, maintainability, deletion locations, unsupported
languages, and missing patches. Live model quality still requires a separately authorized
fixture-backed evaluation with a stable provider and recorded outputs.
