# Verification and independent replay

Agent Market freezes a JSON artifact and its admitted acceptance policy before
verification. An operator attempts **every** declared check. Required failures
take precedence over inconclusive checks; acceptance requires all required
checks to pass. Optional check failures remain in the report. A subsequent
rubric review, where configured, is a separate service step.

```python
from agent_market.verification import run_checks, validate_report
from agent_market.audits import audit_report

policy = {"checks": [
    {"id": "answer", "kind": "equals", "path": "/answer", "expected": 42},
    {"id": "confidence", "kind": "range", "path": "/score", "min": 0, "max": 1},
]}
artifact = {"answer": 42, "score": 0.8}
report = run_checks(artifact, policy)
validate_report(report, artifact, policy)
assert audit_report(artifact, policy, report)["valid"] is True
```

`validate_report` checks report completeness and binding, **not the truth of a
claimed result**. `audit_report` independently reruns deterministic checks over
the frozen inputs and compares each result and its diagnostic evidence. Honest
rejection is a valid report; a forged pass is an invalid report. Matching replay
establishes reproducibility under that policy. It does not prove that the
operator originally performed the calculation or that the policy captures every
part of the buyer's intent.

## Admitted check definitions

Policies have 1–64 checks with unique IDs and at least one required check.
`required` defaults to `true`. `path` is an RFC 6901 JSON pointer; `""` selects the
whole artifact, `/answer` selects a field, `/items/0` selects an array element,
and `~0` / `~1` encode `~` / `/`. Dot notation is not supported. Missing values
fail a deterministic check.

| Kind | Additional fields | What it establishes |
| --- | --- | --- |
| `exists` | `not_null` (default true) | The selected value exists and meets the null rule. |
| `equals` | `expected` | Recursive JSON equality; booleans differ from numbers. |
| `range` | `min` and/or `max` | A finite numeric value lies inside inclusive bounds. |
| `contains` | `value` | Literal substring or JSON array membership. |
| `schema` | `schema` | The bounded schema subset described below. |
| `webhook_trace` | `required_modes` (default replay and concurrent) | Exactly one correct ledger effect per delivered event in supplied traces. |
| `source_claims` | `sources`, `required_claim_ids` | Claim coverage, approved source IDs, and exact quotations in frozen text. |
| `external`, `manual` | optional `description` | Built-in result is inconclusive; an independent execution or judgment is needed. |

Aliases `required`, `equality`, `numeric_range`, and `ledger_invariant` map to
`exists`, `equals`, `range`, and `webhook_trace`. Unsupported kinds and options
are rejected during policy admission. Regex, shell commands, Python evaluation,
JSON Schema references, and automatic URL requests are deliberately absent.

The schema subset supports `type` (one of object, array, string, number, integer,
boolean, null), `required`, `properties`, boolean `additionalProperties`, `items`,
`minItems`, `maxItems`, `minLength`, `maxLength`, `minimum`, `maximum`, numeric
`exclusiveMinimum` and `exclusiveMaximum`, `enum`, and `const`. `title` and
`description` are annotations. This is a documented subset, not a general JSON
Schema implementation. Properties permit additional fields unless explicitly
disabled. At most 32 schema errors are reported per check.

## Worked webhook delivery

Run the local example:

```sh
uv run python examples/verification/demo.py
```

The example verifies [the accepted trace](../examples/verification/webhook_accepted.json)
and rejects [the duplicate-credit trace](../examples/verification/webhook_rejected.json).
It then fabricates a passing report and demonstrates that independent replay
detects the false result and inconsistent evidence.

A trace scenario has `name`, `mode`, `deliveries`, and `ledger`. Each delivery
and ledger row contains an `event_id` and numeric `amount`. The verifier rejects
missing effects, duplicate effects, invented effects, conflicting delivery
payloads, and wrong amounts. Replay/concurrent scenarios must contain at least
one repeated delivery. All required modes must appear. Inputs are limited to
128 scenarios and 2,048 deliveries/effects per scenario.

**These example files are illustrative supplied traces, not executions of a
submitted repair.** A mode named `concurrent` is a declared scenario label, not
evidence of actual concurrency. The checker establishes invariants of those
traces. A production code-repair policy needs an isolated execution service
that binds the submitted source digest, pinned test harness, execution image,
test cases and resulting traces. It must produce execution provenance that an
independent auditor can inspect or reproduce. This repository does not execute
untrusted source code on the API host or claim a container sandbox it has not
implemented and tested.

## Source-backed writing

[The claims example](../examples/verification/claims_policy.json) pins approved
source text inside the policy. Each claim supplies a unique `id`, `source_id`,
and nonempty exact `quote`. The verifier checks required claim coverage and
quotation provenance. A source can additionally declare `sha256`, the SHA-256
digest of its UTF-8 text; policy admission rejects mismatches. Source URLs can
be metadata but are never fetched by the runner.

Exact quotation does not establish entailment, completeness, timeliness or
truth. An operator or independent rubric reviewer must assess those properties;
changing a claim's conclusion while preserving its valid source quotation can
still pass the provenance check. Tests explicitly preserve this distinction.

## Offsite operators and evaluator outages

An operator can run this package offsite against the frozen artifact and exact
stored policy, then submit its complete report through the authenticated API.
The report includes `artifact_sha256`, `policy_sha256`, `checks`, `decision`,
`valid`, and an informational `runner` version. All policy checks must appear
exactly once, with `pass`, `fail`, or `inconclusive` and a JSON evidence object.
Authentication and operator assignment are enforced by the service, not by
these pure functions.

For `external` or `manual` checks the built-in runner returns `inconclusive`.
External operators may supply outcomes and execution evidence, but replay
returns `valid: null`, `status: inconclusive` for checks it cannot reproduce.
That state requires independent investigation; it must **not** automatically
forfeit collateral or be relabeled as an established protocol violation.
An outage is similarly unresolved, rather than a passing outcome. A detected
deterministic misreport still yields `valid: false` when another check is
unresolved. There is no model API call or external-runner adapter hidden behind
the external check kind.

The service assigns separate provisioned reviewers to operational replay, each
of the two rubric reviews, adjudication, and substantive reference assessment.
Only the assigned reviewer receives the artifact through the audit-job queue.
Substantive jobs and their sample membership remain hidden until settlement.
If a pool is too small, a role remains vacant; an administrator can provision a
new reviewer and explicitly assign that role with a recorded reason. Completed
assessments cannot be silently reassigned.

For an inconclusive operational audit, the assigned fresh adjudicator can
submit `operational_valid` with nonempty `operational_evidence`, an acceptance
decision and a reason. This is an attributed independent finding, not automatic
proof supplied by the operator. Acceptance cannot override a reproduced
mandatory failure or skip the two configured rubric reviews. Unresolved audit
status is never converted into fraud simply because its deadline passed.

A submitted artifact has one policy `review_seconds` interval for the operator
to report. Once reported, the review window lasts `review_seconds`; an
unresolved operational audit has one additional such interval. Expiry creates
`VERIFICATION_FAILED`, refunds the remaining execution price and verification
fee, and releases collateral unless a protocol violation has independently
been established already. The delivery stays recorded with `accepted: null`
and no correctness label. Previously incurred cash preparation is not refunded.
If late replay changes the provisional verdict, a fresh review interval
preserves the executor's appeal opportunity. Either supplier can invoke the
mechanical settlement/expiry action after the applicable deadline.

Post-settlement reference disagreement opens an investigation. Recovery needs
a separately recorded administrator-confirmed fraud finding with evidence and
is capped at that supplier's original task payout less previous recoveries.
Recovery credits the original funding account and never rewrites the original
settlement.

## Frozen input encoding and resource bounds

The runner accepts JSON objects with string keys, arrays, strings, finite
numbers, booleans and null. Inputs/reports are limited to 2 MiB of canonical
UTF-8 JSON, 100,000 value nodes and nesting depth 24. Cycles, NaN, infinity,
non-string keys and invalid Unicode are rejected. A policy has at most 12
nested schema levels.

Digests use Python `json.dumps` with sorted keys, compact separators,
`ensure_ascii=False`, and `allow_nan=False`, followed by UTF-8 and SHA-256.
This versioned encoding is **not RFC 8785**: cross-language runners should use
the supplied Python implementation or match its serialization exactly. Numeric
`1` and `1.0` can satisfy equality while producing distinct artifact digests.
`policy_sha256` covers the entire exact stored policy, including identity,
version and metadata. The report must use the stored policy returned by the
service, not the original creation request.

## Committed independent audit draws

The service generates a cryptographically random secret seed, publishes its
domain-separated SHA-256 commitment before bidding, and reveals the seed after
the relevant decision. `sample(seed, task_id, kind, rate)` uses HMAC-SHA-256
and exact rational threshold comparison. `operational` and `substantive` kinds
produce separate draws for the same task. Rates 0 and 1 are exact boundaries.
After reveal, participants can reproduce both the commitment and selection.
Funded qualification pilots always receive both audit types, including when
their base policy declares lower sampling rates.

The pure functions do not generate, persist or reveal seeds. Callers should use
at least 32 random bytes of entropy, e.g. `secrets.token_hex(32)`. Audit selection
is unpredictable to participants only while that seed remains secret. A
commitment does not prevent platform seed grinding, premature leakage or
selective refusal to reveal; a threat model with an untrusted platform needs
independent public randomness and enforcement of reveals.
