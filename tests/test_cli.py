"""Setup must not strand an administrator when credential persistence fails."""

import json
import os
import subprocess
import sys

import pytest

from agent_market.demo import write_private
from agent_market.service import Market


def test_bootstrap_rolls_back_if_key_persistence_fails(tmp_path):
    market = Market(tmp_path / "db.sqlite")

    def fail(value):
        raise OSError("unwritable credential destination")

    with pytest.raises(OSError):
        market.bootstrap(credential_sink=fail)
    result = market.bootstrap()
    assert market.authenticate(result["api_key"])["id"] == result["actor"]["id"]


def test_private_credentials_are_exclusive_and_owner_only(tmp_path):
    path = tmp_path / "admin.keys.json"
    write_private(path, {"secret": "synthetic-placeholder"})
    assert (path.stat().st_mode & 0o777) == 0o600
    with pytest.raises(FileExistsError):
        write_private(path, {"secret": "new-value"})
    assert json.loads(path.read_text())["secret"] == "synthetic-placeholder"


def test_installed_cli_demo(tmp_path):
    command = [
        sys.executable,
        "-m",
        "agent_market.cli",
        "--db",
        str(tmp_path / "demo.db"),
        "demo",
        "--key-file",
        str(tmp_path / "demo.keys.json"),
    ]
    result = subprocess.run(command, capture_output=True, text=True, check=True)
    report = json.loads(result.stdout)
    assert [x["decision"] for x in report["outcomes"]] == ["accept", "reject", "non_delivery"]
    assert report["wallets"] == {"executor": 10100, "verifier": 10024}
    assert "api_key" not in result.stdout and "am_" not in result.stdout
    assert os.stat(tmp_path / "demo.keys.json").st_mode & 0o777 == 0o600
    again = subprocess.run(command, capture_output=True, text=True)
    assert again.returncode == 2
