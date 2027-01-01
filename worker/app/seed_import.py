"""CLI: import the Fact Bank seed bundle and register base resumes.

Usage (from the repo root):
    worker\\.venv\\Scripts\\python.exe -m app.seed_import --seed-dir data\\seed

Environment: DATABASE_URL (hosted or local PostgreSQL), OBJECT_STORAGE_BACKEND
(``local`` or ``s3``), LOCAL_STORAGE_DIR, and S3_* settings when using Supabase
Storage / Cloudflare R2 / AWS S3. Set ``--resync-storage`` to re-render and move
already registered base resumes to the currently configured storage backend.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from job_db.session import make_engine, make_session_factory
from sqlalchemy.exc import SQLAlchemyError

from app.config import get_settings
from app.services.seed_import import SeedImportError, import_seed_bundle

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_SEED_DIR = _REPO_ROOT / "data" / "seed"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.seed_import",
        description="Import candidate seed facts (unverified -> verified) and base resume PDFs.",
    )
    parser.add_argument(
        "--seed-dir",
        default=os.environ.get("SEED_DIR", str(_DEFAULT_SEED_DIR)),
        help="Directory containing candidate_profile.json, job_preferences.json, "
        "verified_facts_seed.json, base_resumes_manifest.json and resumes/*.md",
    )
    parser.add_argument(
        "--resync-storage",
        action="store_true",
        help="Re-render existing base resumes and move them to the configured storage backend",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    settings = get_settings()
    engine = make_engine(settings.database_url)
    factory = make_session_factory(engine)
    try:
        with factory() as session:
            try:
                report = import_seed_bundle(
                    session,
                    settings,
                    args.seed_dir,
                    resync_storage=bool(args.resync_storage),
                )
            except SeedImportError as exc:
                session.rollback()
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
                return 1
            except SQLAlchemyError as exc:
                session.rollback()
                print(
                    json.dumps(
                        {"ok": False, "error": f"database error: {type(exc).__name__}"},
                    )
                )
                return 1
            session.commit()
    finally:
        engine.dispose()
    print(json.dumps({"ok": True, "report": report.as_dict()}, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
