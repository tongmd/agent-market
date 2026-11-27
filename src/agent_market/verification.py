"""Bounded, deterministic checks over frozen JSON artifacts.

These checks inspect supplied data. They do not execute a submitted program,
fetch a URL, or establish the truth of a natural-language claim. External
execution and substantive judgment are explicit protocol boundaries.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from typing import Any

MAX_JSON_BYTES = 2 * 1024 * 1024
MAX_DEPTH = 24
MAX_NODES = 100_000
MAX_CHECKS = 64
MAX_SCHEMA_ERRORS = 32
RUNNER_VERSION = "agent-market-json/1"
NON_REPLAYABLE = frozenset({"external", "manual"})
_KINDS = {
    "required": "exists",
    "equality": "equals",
    "numeric_range": "range",
    "ledger_invariant": "webhook_trace",
}
_FIELDS = {
    "exists": {"not_null"},
    "equals": {"expected"},
    "range": {"min", "max"},
    "contains": {"value"},
    "schema": {"schema"},
    "webhook_trace": {"required_modes"},
    "source_claims": {"sources", "required_claim_ids"},
    "external": {"description"},
    "manual": {"description"},
}
_SCHEMA_KEYS = {
    "type",
    "required",
    "properties",
    "additionalProperties",
    "items",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "enum",
    "const",
    "description",
    "title",
}
_MISSING = object()


def _number(value: Any) -> bool:
    return type(value) in (int, float) and (type(value) is int or math.isfinite(value))


def _canonical(value: Any) -> bytes:
    """Our versioned JSON encoding, not an implementation of RFC 8785."""
    nodes = 0

    def inspect(item: Any, depth: int) -> None:
        nonlocal nodes
        nodes += 1
        if nodes > MAX_NODES or depth > MAX_DEPTH:
            raise ValueError("JSON exceeds node or depth limit")
        if type(item) is dict:
            for key, child in item.items():
                if type(key) is not str:
                    raise ValueError("JSON object keys must be strings")
                inspect(child, depth + 1)
        elif type(item) is list:
            for child in item:
                inspect(child, depth + 1)
        elif item is None or type(item) in (str, bool, int):
            pass
        elif type(item) is float and math.isfinite(item):
            pass
        else:
            raise ValueError("Only finite JSON values are accepted")

    inspect(value, 0)
    try:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        ).encode("utf-8")
    except (ValueError, UnicodeError, OverflowError) as exc:
        raise ValueError("Artifact is not encodable JSON") from exc
    if len(encoded) > MAX_JSON_BYTES:
        raise ValueError("JSON exceeds byte limit")
    return encoded


def artifact_digest(artifact: dict) -> str:
    """Hash every byte of the canonical, bounded JSON object."""
    if type(artifact) is not dict:
        raise ValueError("Artifact must be a JSON object")
    return hashlib.sha256(_canonical(artifact)).hexdigest()


def policy_digest(policy: dict) -> str:
    if type(policy) is not dict:
        raise ValueError("Policy must be a JSON object")
    return hashlib.sha256(_canonical(policy)).hexdigest()


def check_kind(check: dict) -> str:
    kind = check.get("kind")
    return _KINDS.get(kind, kind)


def _pointer(path: Any) -> list[str]:
    if type(path) is not str or len(path) > 1024 or (path and not path.startswith("/")):
        raise ValueError("Check path must be a bounded RFC 6901 JSON pointer")
    if not path:
        return []
    tokens = path[1:].split("/")
    for token in tokens:
        # Only ~0 and ~1 are defined escape sequences.
        remainder = token.replace("~0", "").replace("~1", "")
        if "~" in remainder:
            raise ValueError("Invalid JSON pointer escape")
    return [token.replace("~1", "/").replace("~0", "~") for token in tokens]


def _lookup(artifact: Any, path: str) -> Any:
    value = artifact
    for token in _pointer(path):
        if type(value) is dict:
            value = value.get(token, _MISSING)
        elif (
            type(value) is list
            and token.isascii()
            and token.isdigit()
            and (token == "0" or not token.startswith("0"))
        ):
            index = int(token)
            value = value[index] if index < len(value) else _MISSING
        else:
            return _MISSING
        if value is _MISSING:
            return _MISSING
    return value


def _equal(left: Any, right: Any) -> bool:
    if _number(left) and _number(right):
        return left == right
    if type(left) is not type(right):
        return False
    if type(left) is dict:
        return left.keys() == right.keys() and all(_equal(left[k], right[k]) for k in left)
    if type(left) is list:
        return len(left) == len(right) and all(_equal(a, b) for a, b in zip(left, right))
    return left == right


def _string_list(value: Any, name: str, *, nonempty: bool = True) -> None:
    if (
        type(value) is not list
        or (nonempty and not value)
        or any(type(x) is not str or not x or len(x) > 256 for x in value)
        or len(set(value)) != len(value)
    ):
        raise ValueError(f"{name} must be a list of unique nonempty strings")


def _validate_schema(schema: Any, depth: int = 0) -> None:
    if type(schema) is not dict or depth > 12:
        raise ValueError("Schema must be an object with at most 12 nested schemas")
    unknown = set(schema) - _SCHEMA_KEYS
    if unknown:
        raise ValueError(f"Unsupported schema keywords: {sorted(unknown)}")
    if "type" in schema and schema["type"] not in (
        "object",
        "array",
        "string",
        "number",
        "integer",
        "boolean",
        "null",
    ):
        raise ValueError("Schema type must be one supported scalar type name")
    if "required" in schema:
        _string_list(schema["required"], "Schema required", nonempty=False)
    if "properties" in schema:
        if type(schema["properties"]) is not dict:
            raise ValueError("Schema properties must be an object")
        for subschema in schema["properties"].values():
            _validate_schema(subschema, depth + 1)
    if "additionalProperties" in schema and type(schema["additionalProperties"]) is not bool:
        raise ValueError("Only boolean additionalProperties is supported")
    if "items" in schema:
        _validate_schema(schema["items"], depth + 1)
    for key in ("minItems", "maxItems", "minLength", "maxLength"):
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            raise ValueError(f"{key} must be a nonnegative integer")
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in schema and not _number(schema[key]):
            raise ValueError(f"{key} must be a finite number")
    if "enum" in schema and (type(schema["enum"]) is not list or not schema["enum"]):
        raise ValueError("Schema enum must be a nonempty array")
    for lo, hi in (("minItems", "maxItems"), ("minLength", "maxLength"), ("minimum", "maximum")):
        if lo in schema and hi in schema and schema[lo] > schema[hi]:
            raise ValueError(f"Schema {lo} exceeds {hi}")


def validate_policy(policy: dict) -> None:
    """Reject unsupported/ambiguous checks at admission, before bidding."""
    policy_digest(policy)
    checks = policy.get("checks")
    if type(checks) is not list or not 1 <= len(checks) <= MAX_CHECKS:
        raise ValueError(f"Policy requires 1..{MAX_CHECKS} checks")
    ids = set()
    for check in checks:
        if type(check) is not dict:
            raise ValueError("Each check must be an object")
        identifier = check.get("id")
        if type(identifier) is not str or not identifier or len(identifier) > 128 or identifier in ids:
            raise ValueError("Check IDs must be unique nonempty strings of at most 128 characters")
        ids.add(identifier)
        if type(check.get("kind")) is not str:
            raise ValueError("Check kind must be a string")
        kind = check_kind(check)
        if kind not in _FIELDS:
            raise ValueError(f"Unsupported check kind: {kind}")
        unknown = set(check) - {"id", "kind", "path", "required"} - _FIELDS[kind]
        if unknown:
            raise ValueError(f"Unsupported {kind} options: {sorted(unknown)}")
        _pointer(check.get("path", ""))
        if type(check.get("required", True)) is not bool:
            raise ValueError("Check required must be a boolean")
        if kind == "exists" and type(check.get("not_null", True)) is not bool:
            raise ValueError("not_null must be a boolean")
        if kind == "equals" and "expected" not in check:
            raise ValueError("equals requires expected")
        if kind == "contains" and "value" not in check:
            raise ValueError("contains requires value")
        if kind == "range":
            if not ({"min", "max"} & set(check)):
                raise ValueError("range requires min or max")
            if any(not _number(check[k]) for k in ("min", "max") if k in check):
                raise ValueError("Range bounds must be finite numbers")
            if "min" in check and "max" in check and check["min"] > check["max"]:
                raise ValueError("Range min exceeds max")
        if kind == "schema":
            _validate_schema(check.get("schema"))
        if kind == "webhook_trace":
            modes = check.get("required_modes", ["replay", "concurrent"])
            _string_list(modes, "required_modes")
            if not set(modes) <= {"single", "replay", "concurrent"}:
                raise ValueError("Trace modes must be single, replay or concurrent")
        if kind == "source_claims":
            sources = check.get("sources")
            if type(sources) is not dict or not sources or len(sources) > 128:
                raise ValueError("source_claims requires 1..128 frozen sources")
            for source_id, source in sources.items():
                if (
                    not source_id
                    or type(source) is not dict
                    or type(source.get("text")) is not str
                    or not source["text"]
                ):
                    raise ValueError("Each source requires an ID and nonempty frozen text")
                digest = hashlib.sha256(source["text"].encode("utf-8")).hexdigest()
                if "sha256" in source and source["sha256"] != digest:
                    raise ValueError("Pinned source SHA256 does not match frozen text")
            _string_list(check.get("required_claim_ids", []), "required_claim_ids", nonempty=False)
    if not any(c.get("required", True) for c in checks):
        raise ValueError("At least one check must be required")


def _schema_errors(value: Any, schema: dict, path: str = "") -> list[str]:
    errors: list[str] = []
    types = {
        "object": type(value) is dict,
        "array": type(value) is list,
        "string": type(value) is str,
        "number": _number(value),
        "integer": _number(value) and (type(value) is int or value.is_integer()),
        "boolean": type(value) is bool,
        "null": value is None,
    }
    if "type" in schema and not types[schema["type"]]:
        return [f"{path or '/'}: expected {schema['type']}"]
    if "enum" in schema and not any(_equal(value, option) for option in schema["enum"]):
        errors.append(f"{path or '/'}: outside enum")
    if "const" in schema and not _equal(value, schema["const"]):
        errors.append(f"{path or '/'}: differs from const")
    if type(value) is dict:
        for key in schema.get("required", []):
            if key not in value:
                errors.append(f"{path or '/'}: missing required property {key}")
        properties = schema.get("properties", {})
        for key, child in value.items():
            if len(errors) >= MAX_SCHEMA_ERRORS:
                break
            child_path = path + "/" + key.replace("~", "~0").replace("/", "~1")
            if key in properties:
                errors.extend(_schema_errors(child, properties[key], child_path))
            elif schema.get("additionalProperties") is False:
                errors.append(f"{child_path}: additional property")
    if type(value) in (list, str):
        low, high = ("minItems", "maxItems") if type(value) is list else ("minLength", "maxLength")
        if low in schema and len(value) < schema[low]:
            errors.append(f"{path or '/'}: below {low}")
        if high in schema and len(value) > schema[high]:
            errors.append(f"{path or '/'}: above {high}")
        if type(value) is list and "items" in schema:
            for index, child in enumerate(value):
                if len(errors) >= MAX_SCHEMA_ERRORS:
                    break
                errors.extend(_schema_errors(child, schema["items"], f"{path}/{index}"))
    if _number(value):
        comparisons = {
            "minimum": lambda x: value >= x,
            "maximum": lambda x: value <= x,
            "exclusiveMinimum": lambda x: value > x,
            "exclusiveMaximum": lambda x: value < x,
        }
        for key, satisfies in comparisons.items():
            if key in schema and not satisfies(schema[key]):
                errors.append(f"{path or '/'}: violates {key}")
    return errors[:MAX_SCHEMA_ERRORS]


def _trace_check(value: Any, check: dict) -> tuple[bool, dict]:
    if type(value) is not list or not value or len(value) > 128:
        return False, {"reason": "expected 1..128 trace scenarios"}
    seen_modes, names, results = set(), set(), []
    for scenario in value:
        if type(scenario) is not dict:
            return False, {"reason": "scenario must be an object"}
        name, mode = scenario.get("name"), scenario.get("mode")
        errors = []
        if type(name) is not str or not name or len(name) > 128 or name in names:
            errors.append("missing, duplicate or oversized scenario name")
        else:
            names.add(name)
        if type(mode) is not str or mode not in {"single", "replay", "concurrent"}:
            errors.append("invalid scenario mode")
        else:
            seen_modes.add(mode)
        deliveries, ledger = scenario.get("deliveries"), scenario.get("ledger")
        if (
            type(deliveries) is not list
            or not deliveries
            or len(deliveries) > 2048
            or type(ledger) is not list
            or len(ledger) > 2048
        ):
            errors.append("expected nonempty bounded deliveries and bounded ledger arrays")
        else:
            amounts, counts, effects = {}, Counter(), Counter()
            for row in deliveries:
                if (
                    type(row) is not dict
                    or type(row.get("event_id")) is not str
                    or not row["event_id"]
                    or len(row["event_id"]) > 128
                    or not _number(row.get("amount"))
                    or row["amount"] < 0
                ):
                    errors.append("malformed delivery")
                    continue
                event_id, amount = row["event_id"], row["amount"]
                if event_id in amounts and not _equal(amounts[event_id], amount):
                    errors.append(f"conflicting delivery payload: {event_id}")
                amounts[event_id] = amount
                counts[event_id] += 1
            for row in ledger:
                if (
                    type(row) is not dict
                    or type(row.get("event_id")) is not str
                    or not _number(row.get("amount"))
                ):
                    errors.append("malformed ledger effect")
                    continue
                event_id = row["event_id"]
                effects[event_id] += 1
                if event_id not in amounts or not _equal(row["amount"], amounts[event_id]):
                    errors.append(f"unknown event or wrong credited amount: {event_id}")
            for event_id in sorted(amounts):
                if effects[event_id] != 1:
                    errors.append(f"event {event_id} has {effects[event_id]} effects; expected 1")
            if mode in ("replay", "concurrent") and not any(count > 1 for count in counts.values()):
                errors.append("scenario lacks a repeated event")
        results.append({"name": name, "mode": mode, "errors": errors[:32]})
    missing = sorted(set(check.get("required_modes", ["replay", "concurrent"])) - seen_modes)
    evidence = {"scenarios": results, "missing_modes": missing, "scope": "supplied_trace_invariants"}
    return not missing and all(not row["errors"] for row in results), evidence


def _claims_check(value: Any, check: dict) -> tuple[bool, dict]:
    if type(value) is not list or not value or len(value) > 256:
        return False, {"reason": "expected 1..256 claims"}
    seen, rows = set(), []
    for claim in value:
        if type(claim) is not dict:
            return False, {"reason": "claim must be an object"}
        identifier, source_id, quote = claim.get("id"), claim.get("source_id"), claim.get("quote")
        errors = []
        if type(identifier) is not str or not identifier or len(identifier) > 128 or identifier in seen:
            errors.append("missing, duplicate or oversized claim ID")
        else:
            seen.add(identifier)
        source = check["sources"].get(source_id) if type(source_id) is str else None
        if source is None:
            errors.append("source is not in the frozen approved source set")
        elif type(quote) is not str or not quote.strip() or quote not in source["text"]:
            errors.append("nonempty exact quotation not found in frozen source")
        rows.append({"id": identifier, "source_id": source_id, "errors": errors})
    missing = sorted(set(check.get("required_claim_ids", [])) - seen)
    return not missing and all(not row["errors"] for row in rows), {
        "claims": rows,
        "missing_claim_ids": missing,
        "scope": "source_provenance_not_entailment",
    }


def _run_one(artifact: dict, check: dict) -> dict:
    kind = check_kind(check)
    path = check.get("path", "")
    value = _lookup(artifact, path)
    if kind in NON_REPLAYABLE:
        return {
            "id": check["id"],
            "status": "inconclusive",
            "evidence": {
                "reason": "independent external runner or human judgment required",
                "replayable": False,
            },
        }
    if value is _MISSING:
        passed, evidence = False, {"path": path, "reason": "missing artifact value"}
    elif kind == "exists":
        passed = value is not None or not check.get("not_null", True)
        evidence = {"path": path, "present": True, "non_null": value is not None}
    elif kind == "equals":
        passed = _equal(value, check["expected"])
        evidence = {"path": path, "matched": passed}
    elif kind == "range":
        passed = (
            _number(value)
            and ("min" not in check or value >= check["min"])
            and ("max" not in check or value <= check["max"])
        )
        evidence = {"path": path, "is_number": _number(value), "within_bounds": passed}
    elif kind == "contains":
        expected = check["value"]
        passed = (type(value) is str and type(expected) is str and expected in value) or (
            type(value) is list and any(_equal(item, expected) for item in value)
        )
        evidence = {"path": path, "contained": passed}
    elif kind == "schema":
        errors = _schema_errors(value, check["schema"], path)
        passed, evidence = not errors, {"errors": errors, "max_reported_errors": MAX_SCHEMA_ERRORS}
    elif kind == "webhook_trace":
        passed, evidence = _trace_check(value, check)
    elif kind == "source_claims":
        passed, evidence = _claims_check(value, check)
    else:  # validate_policy makes this unreachable.
        raise ValueError(f"Unsupported check kind: {kind}")
    return {"id": check["id"], "status": "pass" if passed else "fail", "evidence": evidence}


def report_decision(checks: list[dict], policy: dict) -> str:
    required = {check["id"] for check in policy["checks"] if check.get("required", True)}
    statuses = {check["status"] for check in checks if check["id"] in required}
    if "fail" in statuses:
        return "reject"
    if "inconclusive" in statuses:
        return "inconclusive"
    return "accept"


def run_checks(artifact: dict, policy: dict) -> dict:
    """Attempt every declared check, with required failures taking precedence.

    A valid report can reject a delivery. `valid` denotes report protocol
    completeness, not artifact correctness. Rubric review is a service step.
    """
    artifact_sha256 = artifact_digest(artifact)
    validate_policy(policy)
    checks = [_run_one(artifact, check) for check in policy["checks"]]
    report = {
        "runner": RUNNER_VERSION,
        "artifact_sha256": artifact_sha256,
        "policy_sha256": policy_digest(policy),
        "checks": checks,
        "decision": report_decision(checks, policy),
        "valid": True,
    }
    _canonical(report)
    return report


def validate_report(report: dict, artifact: dict, policy: dict) -> None:
    """Validate binding and protocol shape; this does not certify any outcome."""
    validate_policy(policy)
    if type(report) is not dict:
        raise ValueError("Report must be an object")
    _canonical(report)
    if report.get("artifact_sha256") != artifact_digest(artifact):
        raise ValueError("Report is not bound to this artifact")
    if report.get("policy_sha256") != policy_digest(policy):
        raise ValueError("Report is not bound to this frozen policy")
    if report.get("valid") is not True:
        raise ValueError("Report must attest protocol completeness with valid=true")
    results = report.get("checks")
    if type(results) is not list or len(results) != len(policy["checks"]):
        raise ValueError("Report must include every check exactly once")
    seen = set()
    for result in results:
        if type(result) is not dict:
            raise ValueError("Check result must be an object")
        identifier = result.get("id")
        if type(identifier) is not str or identifier in seen:
            raise ValueError("Check result IDs must be unique strings")
        seen.add(identifier)
        if type(result.get("status")) is not str or result["status"] not in {"pass", "fail", "inconclusive"}:
            raise ValueError("Check result status must be pass, fail, or inconclusive")
        if "evidence" not in result or type(result["evidence"]) is not dict:
            raise ValueError("Every check requires an evidence object")
    if seen != {check["id"] for check in policy["checks"]}:
        raise ValueError("Report check IDs differ from the policy")
    if report.get("decision") != report_decision(results, policy):
        raise ValueError("Report decision contradicts required check outcomes")
