"""Regression tests for the audit remediation round (see docs/maintained)."""

import json
import sqlite3
from pathlib import Path

import pytest
from tools import instance_check

from astrbot.core.workspace import normalize_umo_for_workspace

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCALES = REPO_ROOT / "dashboard" / "src" / "i18n" / "locales"
RESERVED = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@pytest.mark.parametrize("raw", ["..", ".", "a/../b", "../../etc"])
def test_workspace_rejects_traversal(raw: str) -> None:
    name = normalize_umo_for_workspace(raw)
    assert name and name not in {".", ".."}
    assert ".." not in name.split("_")


@pytest.mark.parametrize("raw", ["CON", "nul.txt", "COM1", "con.tar.gz"])
def test_workspace_escapes_windows_reserved_names(raw: str) -> None:
    name = normalize_umo_for_workspace(raw)
    assert name.split(".")[0].upper() not in RESERVED


def test_workspace_mapping_is_stable() -> None:
    umo = "aiocqhttp:GroupMessage:123456"
    assert normalize_umo_for_workspace(umo) == normalize_umo_for_workspace(umo)


def test_locale_json_has_no_bom() -> None:
    offenders = [
        str(path.relative_to(REPO_ROOT))
        for path in LOCALES.rglob("*.json")
        if path.read_bytes().startswith(b"\xef\xbb\xbf")
    ]
    assert offenders == []


def test_instance_check_reads_disabled_plugins(tmp_path: Path) -> None:
    db = tmp_path / instance_check.DB_PATH
    db.parent.mkdir(parents=True)
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE preferences (key TEXT PRIMARY KEY, value TEXT)")
    con.execute(
        "INSERT INTO preferences VALUES (?, ?)",
        ("inactivated_plugins", json.dumps({"val": ["a.plugin_b"]})),
    )
    con.commit()
    con.close()

    assert instance_check.check_disabled_plugins(tmp_path) is True
