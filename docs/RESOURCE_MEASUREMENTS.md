# Resource Measurements

Measured in the local development environment on 2026-12-15.

## Live review observations

- Initial context model call: 12,578 estimated input tokens
- Initial context model call: 2,048 output tokens reserved
- One context round: 41 tool calls observed
- Compact tool schema: 940 bytes JSON
- Previous Pydantic tool schema: approximately 3,927 bytes JSON
- One live Qwen compact-schema retry: 9,910 estimated input tokens
- Active-work measurement: approximately 18 seconds for the first model call

These measurements are single-run observations, not production benchmarks. Provider
token usage and framing can differ from the application estimate.

## Enforcement

The application enforces configured changed-file, diff-line, context-file, byte, context-round,
tool-call, model-call, input-token, total-token, and active-time budgets. The dedicated test
suite verifies admission and exhaustion behavior.
