"""Unit tests for scripts/db_backup.py helper logic (no Docker needed)."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

from tests.conftest import REPO_ROOT

SCRIPT_PATH = REPO_ROOT / "scripts" / "db_backup.py"


def load_backup_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("db_backup_script", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


backup = load_backup_module()


def test_load_dotenv_parses_and_ignores_comments(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        '\ufeff# comment\nPOSTGRES_USER=jobapp\nPOSTGRES_DB="jobapp"\n'
        "POSTGRES_PASSWORD='p=a ss'\nexport_not_supported=1\nEMPTY=\n",
        encoding="utf-8",
    )
    values = backup.load_dotenv(env_file)
    assert values["POSTGRES_USER"] == "jobapp"
    assert values["POSTGRES_DB"] == "jobapp"
    assert values["POSTGRES_PASSWORD"] == "p=a ss"
    assert values["EMPTY"] == ""
    assert "# comment" not in values
    assert backup.load_dotenv(tmp_path / "missing.env") == {}


def test_sha256_file_matches_hashlib(tmp_path: Path) -> None:
    payload = b"job-platform-backup-bytes"
    file_path = tmp_path / "dump.bin"
    file_path.write_bytes(payload)
    assert backup.sha256_file(file_path) == hashlib.sha256(payload).hexdigest()


def test_prune_old_backups_removes_only_expired_dumps_and_sidecars(
    tmp_path: Path, monkeypatch: object
) -> None:
    now = datetime(2027, 1, 15, 12, 0, tzinfo=UTC)
    old_dump = tmp_path / "job_platform_20261220T000000Z.dump"
    old_sidecar = tmp_path / "job_platform_20261220T000000Z.dump.sha256"
    recent_dump = tmp_path / "job_platform_20270110T000000Z.dump"
    recent_sidecar = tmp_path / "job_platform_20270110T000000Z.dump.sha256"
    unrelated = tmp_path / "notes.txt"
    for path in (old_dump, old_sidecar, recent_dump, recent_sidecar, unrelated):
        path.write_text("x", encoding="utf-8")

    old_time = (now - timedelta(days=20)).timestamp()
    recent_time = (now - timedelta(days=5)).timestamp()
    for path, stamp in (
        (old_dump, old_time),
        (old_sidecar, old_time),
        (recent_dump, recent_time),
        (recent_sidecar, recent_time),
        (unrelated, old_time),
    ):
        import os

        os.utime(path, (stamp, stamp))

    monkeypatch.setattr(backup, "BACKUP_DIR", tmp_path)  # type: ignore[attr-defined]
    removed = backup.prune_old_backups(14, now=now)
    assert sorted(removed) == sorted([old_dump.name, old_sidecar.name])
    assert not old_dump.exists()
    assert not old_sidecar.exists()
    assert recent_dump.exists()
    assert recent_sidecar.exists()
    assert unrelated.exists()


def test_verify_checksum_accepts_valid_and_rejects_tampered(tmp_path: Path) -> None:
    dump = tmp_path / "job_platform_20270101T000000Z.dump"
    dump.write_bytes(b"valid dump bytes")
    digest = hashlib.sha256(dump.read_bytes()).hexdigest()
    sidecar = dump.with_name(dump.name + ".sha256")
    sidecar.write_text(f"{digest}  {dump.name}\n", encoding="utf-8")

    backup.verify_checksum(dump)

    dump.write_bytes(b"tampered dump bytes")
    try:
        backup.verify_checksum(dump)
    except RuntimeError as exc:
        assert "checksum mismatch" in str(exc)
    else:  # pragma: no cover - failure path
        raise AssertionError("tampered dump must fail checksum verification")

    sidecar.unlink()
    try:
        backup.verify_checksum(dump)
    except RuntimeError as exc:
        assert "sidecar missing" in str(exc)
    else:  # pragma: no cover - failure path
        raise AssertionError("missing sidecar must fail verification")


def test_script_is_stdlib_only() -> None:
    source = SCRIPT_PATH.read_text(encoding="utf-8")
    for third_party in ("psycopg", "sqlalchemy", "requests", "docker "):
        assert f"import {third_party}" not in source
