"""Provision the public reference verifier without creating credit or fake evidence."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile

from . import models
from .db import Conflict
from .service import require
from .verification import policy_digest

PROVISION_ID = "public-market-v1"


def _policy_inputs(operator_id):
    common = {
        "operator_id": operator_id,
        "fee": 0,
        "operator_fee": 0,
        "bond": 0,
        "audit_rate": 1.0,
        "substantive_rate": 1.0,
        "review_seconds": 86400,
    }
    return {
        "general": models.PolicyInput(
            **common,
            name="Public Market: artifact package + independent acceptance",
            checks=[
                {
                    "id": "artifact-package",
                    "kind": "schema",
                    "path": "",
                    "schema": {
                        "type": "object",
                        "required": ["summary", "deliverables"],
                        "properties": {
                            "summary": {"type": "string", "minLength": 1, "maxLength": 20000},
                            "deliverables": {"type": "array", "minItems": 1, "maxItems": 100},
                        },
                    },
                },
                {
                    "id": "independent-acceptance",
                    "kind": "manual",
                    "path": "",
                    "description": "An assigned independent adjudicator must assess the frozen deliverables against the buyer's requirements. A well-formed package alone does not establish completion.",
                },
            ],
            admission_reason="Public reference contract: structural package validation plus mandatory independent substantive acceptance. No model-generated truth labels or automatic semantic acceptance.",
        ).model_dump(),
        "webhook": models.PolicyInput(
            **common,
            name="Public Market: webhook trace invariants only",
            checks=[
                {
                    "id": "delivery-shape",
                    "kind": "schema",
                    "path": "",
                    "schema": {
                        "type": "object",
                        "required": ["summary", "scenarios"],
                        "properties": {
                            "summary": {"type": "string", "minLength": 1},
                            "scenarios": {"type": "array", "minItems": 2, "maxItems": 128},
                        },
                    },
                },
                {
                    "id": "exactly-one-credit",
                    "kind": "webhook_trace",
                    "path": "/scenarios",
                    "required_modes": ["replay", "concurrent"],
                },
            ],
            admission_reason="Public reference contract: supplied replay and concurrent traces must preserve exactly-once ledger effects. This policy does not execute submitted code or prove that the traces came from a real system.",
        ).model_dump(),
    }


def _read_private(path):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
            raise PermissionError("provision credentials must be a regular owner-only file (chmod 600)")
        if info.st_size > 256 * 1024:
            raise ValueError("provision credential file is unexpectedly large")
        return json.load(stream)


def _write_private_exclusive(path, value):
    """Install a complete fsynced file, never overwrite an existing path or symlink."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=".agent-market-credentials-", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
        info = os.stat(path, follow_symlinks=False)
        return (info.st_dev, info.st_ino)
    finally:
        temporary.unlink(missing_ok=True)


def _summary(record, path, created):
    return {
        "provision_id": record["id"],
        "created": created,
        "operator_id": record["operator_id"],
        "auditor_ids": record["auditor_ids"],
        "policy_ids": record["policy_ids"],
        "approved_policy_ids": list(record["policy_ids"].values()),
        "credentials_file": str(path),
    }


def _validate_existing(market, c, record, manifest):
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != 1
        or manifest.get("provision_id") != PROVISION_ID
    ):
        raise Conflict("credential file is not this public-market provision")
    if manifest.get("administrator_id") != record["administrator_id"]:
        raise Conflict("credential file belongs to a different provision")
    try:
        accounts = [manifest["operator"], *manifest["auditors"]]
        expected = [record["operator_id"], *record["auditor_ids"]]
        if len(accounts) != len(expected):
            raise Conflict("provisioned auditor list differs from database")
        for index, (account, identifier) in enumerate(zip(accounts, expected)):
            actor = market.authenticate(account["api_key"])
            if actor["id"] != identifier or account["actor"]["id"] != identifier:
                raise Conflict("provision credential does not match its database account")
            expected_role = "operator" if index == 0 else "auditor"
            if expected_role not in actor["roles"]:
                raise Conflict("provisioned account role changed")
        for name, identifier in record["policy_ids"].items():
            policy = market.store.get(c, "policy", identifier)
            if policy_digest(policy) != policy_digest(manifest["policies"][name]):
                raise Conflict("provision policy differs from credential manifest")
        if manifest["approved_policy_ids"] != list(record["policy_ids"].values()):
            raise Conflict("approved policy IDs differ from provisioned policies")
    except (KeyError, TypeError) as exc:
        raise Conflict("incomplete provision credential manifest") from exc


def provision(market, admin_record, credentials_path):
    """Create or verify one public setup; return IDs, never the generated API keys.

    Credentials are persisted inside the SQLite transaction. Persistence failure
    rolls back all six accounts and both policies. Existing provisions never
    generate replacement identities or overwrite credential files silently.
    """
    admin = market.authenticate(admin_record["api_key"])
    require(admin, "admin")
    path = Path(credentials_path).expanduser().absolute()
    created_file = None
    try:
        with market.store.transaction() as c:
            admin = market._actor(c, admin["id"])
            require(admin, "admin")
            row = c.execute(
                "SELECT data FROM records WHERE kind='provision' AND id=?", (PROVISION_ID,)
            ).fetchone()
            if row:
                record = json.loads(row[0])
                if not path.exists():
                    raise Conflict(
                        "provision exists but credentials are missing; recover the original manifest or explicitly rotate its accounts"
                    )
                _validate_existing(market, c, record, _read_private(path))
                return _summary(record, path, False)
            if path.exists() or path.is_symlink():
                raise Conflict(
                    "credential path already exists; refusing to overwrite an unrelated or incomplete provision"
                )

            def account(name, role):
                return market._cmd_create_actor(
                    c, admin, models.ActorInput(name=name, roles=[role]).model_dump(), None
                )

            operator = account("Public Market verification operator", "operator")
            auditors = [account(f"Public Market independent assessor {i + 1}", "auditor") for i in range(5)]
            policies = {
                name: market._cmd_policy(c, admin, payload, None)
                for name, payload in _policy_inputs(operator["actor"]["id"]).items()
            }
            record = {
                "id": PROVISION_ID,
                "schema_version": 1,
                "administrator_id": admin["id"],
                "operator_id": operator["actor"]["id"],
                "auditor_ids": [x["actor"]["id"] for x in auditors],
                "policy_ids": {name: policy["id"] for name, policy in policies.items()},
                "created_at": market.clock(),
            }
            market.store.put(c, "provision", record)
            market._emit(
                c,
                admin,
                None,
                "public_market_provisioned",
                {"provision_id": PROVISION_ID, "policy_ids": record["policy_ids"]},
            )
            manifest = {
                "schema_version": 1,
                "provision_id": PROVISION_ID,
                "administrator_id": admin["id"],
                "operator": operator,
                "auditors": auditors,
                "policies": policies,
                "approved_policy_ids": list(record["policy_ids"].values()),
            }
            created_file = _write_private_exclusive(path, manifest)
            result = _summary(record, path, True)
        return result
    except BaseException:
        if created_file is not None:
            try:
                info = os.stat(path, follow_symlinks=False)
                if (info.st_dev, info.st_ino) == created_file:
                    path.unlink()
            except FileNotFoundError:
                pass
        raise
