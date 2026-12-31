#!/usr/bin/env python3
"""PostgreSQL backup + restore-drill helper (stdlib only, works on Windows + Linux).

Usage (from the repo root, with the `postgres` compose service running):
    python scripts/db_backup.py backup [--retention-days 14]
    python scripts/db_backup.py restore-drill [--dump backups/job_platform_<UTC>.dump]
    python scripts/db_backup.py all

`backup` streams a custom-format pg_dump out of the postgres container into
backups/job_platform_<UTC>.dump, writes a .sha256 sidecar, and prunes dumps older
than the retention window (default 14 days, per AGENTS.md operations rules).

`restore-drill` verifies the dump checksum, restores it into a scratch database
`jobapp_restore_drill`, compares the table list, every table's row count, and the
Alembic version against the source database, then drops the scratch database.
Any mismatch exits 1.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKUP_DIR = REPO_ROOT / "backups"
SCRATCH_DB = "jobapp_restore_drill"
DEFAULT_RETENTION_DAYS = 14


def load_dotenv(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[key] = value
    return values


class Settings:
    def __init__(self) -> None:
        env = load_dotenv(REPO_ROOT / ".env")
        self.pg_user = env.get("POSTGRES_USER", "jobapp")
        self.pg_db = env.get("POSTGRES_DB", "jobapp")


def run_compose(
    args: list[str],
    *,
    input_bytes: bytes | None = None,
    timeout: int = 600,
) -> subprocess.CompletedProcess[bytes]:
    command = ["docker", "compose", *args]
    try:
        return subprocess.run(
            command,
            cwd=REPO_ROOT,
            input=input_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise SystemExit(f"docker executable not found: {exc}") from exc


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace").strip()


def psql_scalar(settings: Settings, database: str, sql: str) -> str:
    result = run_compose(
        [
            "exec",
            "-T",
            "postgres",
            "psql",
            "-U",
            settings.pg_user,
            "-d",
            database,
            "-X",
            "-q",
            "-A",
            "-t",
            "-v",
            "ON_ERROR_STOP=1",
            "-c",
            sql,
        ],
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError(f"psql failed: {_decode(result.stderr)}")
    return _decode(result.stdout)


def ensure_postgres_running() -> None:
    result = run_compose(["ps", "--status", "running", "--services"], timeout=60)
    services = set(_decode(result.stdout).splitlines())
    if result.returncode != 0 or "postgres" not in services:
        raise SystemExit(
            "postgres compose service is not running. Start it with "
            "`docker compose up -d postgres` (after copying .env.example to .env)."
        )


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def prune_old_backups(retention_days: int, *, now: datetime | None = None) -> list[str]:
    removed: list[str] = []
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    if not BACKUP_DIR.exists():
        return removed
    for dump in sorted(BACKUP_DIR.glob("job_platform_*.dump")):
        modified = datetime.fromtimestamp(dump.stat().st_mtime, tz=UTC)
        if modified >= cutoff:
            continue
        for path in (dump, dump.with_name(dump.name + ".sha256")):
            if path.exists():
                path.unlink()
                removed.append(path.name)
    return removed


def create_backup(settings: Settings, retention_days: int) -> Path:
    ensure_postgres_running()
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    dump_path = BACKUP_DIR / f"job_platform_{timestamp}.dump"
    result = run_compose(
        [
            "exec",
            "-T",
            "postgres",
            "pg_dump",
            "-U",
            settings.pg_user,
            "-d",
            settings.pg_db,
            "--format=custom",
            "--no-owner",
            "--no-privileges",
        ],
        timeout=900,
    )
    if result.returncode != 0:
        raise RuntimeError(f"pg_dump failed: {_decode(result.stderr)}")
    if not result.stdout:
        raise RuntimeError("pg_dump produced an empty dump")
    dump_path.write_bytes(result.stdout)
    checksum = sha256_file(dump_path)
    sidecar = dump_path.with_name(dump_path.name + ".sha256")
    sidecar.write_text(f"{checksum}  {dump_path.name}\n", encoding="utf-8")

    removed = prune_old_backups(retention_days)
    print(f"backup created: {dump_path.relative_to(REPO_ROOT)} ({dump_path.stat().st_size} bytes)")
    print(f"sha256: {checksum}")
    if removed:
        print(f"pruned {len(removed)} expired backup file(s) older than {retention_days} days")
    return dump_path


def latest_backup() -> Path:
    dumps = sorted(BACKUP_DIR.glob("job_platform_*.dump"), key=lambda p: p.stat().st_mtime)
    if not dumps:
        raise SystemExit("no backup found in backups/. Run `python scripts/db_backup.py backup` first.")
    return dumps[-1]


def verify_checksum(dump_path: Path) -> None:
    sidecar = dump_path.with_name(dump_path.name + ".sha256")
    if not sidecar.exists():
        raise RuntimeError(f"checksum sidecar missing: {sidecar.name}")
    expected = sidecar.read_text(encoding="utf-8").split()[0].strip().lower()
    actual = sha256_file(dump_path)
    if expected != actual:
        raise RuntimeError(f"checksum mismatch for {dump_path.name}: expected {expected}, got {actual}")
    print(f"checksum OK: {dump_path.name}")


def list_tables(settings: Settings, database: str) -> list[str]:
    raw = psql_scalar(
        settings,
        database,
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = 'public' AND table_type = 'BASE TABLE' "
        "ORDER BY table_name",
    )
    return [line.strip() for line in raw.splitlines() if line.strip()]


def snapshot(settings: Settings, database: str) -> dict[str, object]:
    tables = list_tables(settings, database)
    counts: dict[str, int] = {}
    for table in tables:
        counts[table] = int(psql_scalar(settings, database, f'SELECT count(*) FROM "{table}"'))
    alembic_version: str | None = None
    if "alembic_version" in tables:
        alembic_version = psql_scalar(settings, database, "SELECT version_num FROM alembic_version")
    return {"tables": tables, "counts": counts, "alembic_version": alembic_version}


def restore_drill(settings: Settings, dump_path: Path | None) -> bool:
    ensure_postgres_running()
    target = dump_path or latest_backup()
    if not target.exists():
        raise SystemExit(f"dump not found: {target}")
    verify_checksum(target)

    print(f"restore drill source dump: {target.relative_to(REPO_ROOT)}")
    print(f"restoring into scratch database: {SCRATCH_DB}")

    psql_scalar(
        settings,
        "postgres",
        f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)',
    )
    psql_scalar(settings, "postgres", f'CREATE DATABASE "{SCRATCH_DB}"')

    try:
        restore = run_compose(
            [
                "exec",
                "-T",
                "postgres",
                "pg_restore",
                "-U",
                settings.pg_user,
                "-d",
                SCRATCH_DB,
                "--no-owner",
                "--no-privileges",
                "--exit-on-error",
            ],
            input_bytes=target.read_bytes(),
            timeout=900,
        )
        if restore.returncode != 0:
            raise RuntimeError(f"pg_restore failed: {_decode(restore.stderr)}")

        source = snapshot(settings, settings.pg_db)
        restored = snapshot(settings, SCRATCH_DB)

        problems: list[str] = []
        if source["tables"] != restored["tables"]:
            problems.append(f"table list differs: source={source['tables']} restored={restored['tables']}")
        if source["counts"] != restored["counts"]:
            for table in sorted(set(source["counts"]) | set(restored["counts"])):  # type: ignore[arg-type]
                left = source["counts"][table]  # type: ignore[index]
                right = restored["counts"].get(table)  # type: ignore[union-attr]
                if left != right:
                    problems.append(f"row count mismatch in {table}: source={left} restored={right}")
        if source["alembic_version"] != restored["alembic_version"]:
            problems.append(
                f"alembic version differs: source={source['alembic_version']} "
                f"restored={restored['alembic_version']}"
            )

        if problems:
            print("RESTORE DRILL FAILED")
            for problem in problems:
                print(f"  - {problem}")
            return False

        counts = restored["counts"]
        assert isinstance(counts, dict)
        total_rows = sum(int(v) for v in counts.values())
        print(
            f"RESTORE DRILL PASSED: {len(restored['tables'])} tables, {total_rows} rows, "
            f"alembic_version={restored['alembic_version']}"
        )
        print(json.dumps(counts, indent=2, sort_keys=True))
        return True
    finally:
        drop = run_compose(
            [
                "exec",
                "-T",
                "postgres",
                "psql",
                "-U",
                settings.pg_user,
                "-d",
                "postgres",
                "-X",
                "-q",
                "-v",
                "ON_ERROR_STOP=1",
                "-c",
                f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)',
            ],
            timeout=120,
        )
        if drop.returncode != 0:
            print(f"warning: could not drop scratch database: {_decode(drop.stderr)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Backup and restore-drill helper")
    subparsers = parser.add_subparsers(dest="command", required=True)

    backup_parser = subparsers.add_parser("backup", help="create a pg_dump backup + checksum")
    backup_parser.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)

    drill_parser = subparsers.add_parser(
        "restore-drill", help="verify a backup by restoring into a scratch database"
    )
    drill_parser.add_argument("--dump", type=Path, default=None)

    all_parser = subparsers.add_parser("all", help="backup then restore-drill the new dump")
    all_parser.add_argument("--retention-days", type=int, default=DEFAULT_RETENTION_DAYS)

    args = parser.parse_args(argv)
    settings = Settings()

    if args.command == "backup":
        create_backup(settings, args.retention_days)
        return 0
    if args.command == "restore-drill":
        try:
            return 0 if restore_drill(settings, args.dump) else 1
        except RuntimeError as exc:
            print(f"RESTORE DRILL FAILED: {exc}", file=sys.stderr)
            return 1
    if args.command == "all":
        started = time.monotonic()
        try:
            dump = create_backup(settings, args.retention_days)
            ok = restore_drill(settings, dump)
        except RuntimeError as exc:
            print(f"FAILED: {exc}", file=sys.stderr)
            return 1
        print(f"completed in {time.monotonic() - started:.1f}s")
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
