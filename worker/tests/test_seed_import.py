"""Tests for the Fact Bank seed bundle import + base resume registration."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from job_db.models import AuditLog, BaseResume, VerifiedFact
from pypdf import PdfReader
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.policy.types import FactStatus
from app.services.fact_bank import FactBankService
from app.services.resume_pdf import inspect_resume_pdf
from app.services.seed_import import (
    SeedImportError,
    import_seed_bundle,
    load_seed_bundle,
    parse_partial_date,
)

# ---------------------------------------------------------------------------
# Mini seed bundle helpers (tests never depend on the gitignored data/seed)
# ---------------------------------------------------------------------------


def _mini_resume_markdown(label: str) -> str:
    contact_line = (
        "+91 8825828926 | dinesh143code@gmail.com | linkedin.com/in/dinesh-a-dev | "
        "github.com/Dinesh5300 | dineshathiyannan.dev"
    )
    location_line = (
        "Komarapalayam, Salem, Tamil Nadu, India "
        "(Open to Relocation Anywhere in India - Bengaluru Preferred)"
    )
    return f"""DINESH A (Dinesh Athiyannan)
{label} | Embedded Systems | Edge AI
{location_line}
{contact_line}

PROFILE SUMMARY
Final-year B.E. Electrical & Electronics Engineering student (Expected 2027) targeting
{label} internships in Bengaluru.

TECHNICAL SKILLS
Languages & Core CS: C, C++ (OOP, Pointers, STL Fundamentals), Python (simulation, CV & CLI)
Active Upskilling / Roadmap (In Progress - Not Yet Project-Proven): ROS 2, Gazebo, Nav2

EXPERIENCE
Director, Technology & Product Development - NXRA INSIGHTS Pvt Ltd | Mar 2025 - May 2026
- Owned the complete hardware function for embedded, IoT, and automation builds.

SELECTED PROJECTS
Web-Controlled 4-DOF Robotic Arm | ESP32, C/C++, 4x SG90 Servos
- Built a wireless 4-axis manipulator served from an ESP32 Wi-Fi access point.

EDUCATION
B.E. Electrical and Electronics Engineering - Excel Engineering College (Autonomous) | Expected 2027

CERTIFICATIONS & TRAINING
- Workshops: Arduino Robotics, IoT & Raspberry Pi, AI & ML.

ACHIEVEMENTS & LEADERSHIP
- Smart Helmet MVP shortlisted at a national-level hardware innovation competition.
"""


def _mini_facts() -> list[dict[str, Any]]:
    return [
        {
            "fact_id": "F001",
            "kind": "proven_skill",
            "name": "C & C++ Programming",
            "statement": "Programmed in C and C++ with OOP and pointers.",
            "evidence_quote": "Languages & Core CS: C, C++ (OOP, Pointers, STL Fundamentals)",
            "source_ref": "PDF1 (Technical Skills)",
            "verification_status": "verified",
        },
        {
            "fact_id": "F002",
            "kind": "experience",
            "name": "Director - NXRA INSIGHTS Pvt Ltd",
            "statement": "Owned the complete hardware function in an 8-member team.",
            "evidence_quote": "Owned the hardware side in an 8-member team.",
            "source_ref": "PDF1 (Experience)",
            "valid_from": "2025-03",
            "valid_until": "2026-05",
            "verification_status": "verified",
        },
        {
            "fact_id": "F003",
            "kind": "roadmap_skill",
            "name": "ROS 2 (In Progress)",
            "statement": "Actively learning ROS 2 nodes and topics; not yet proven in a project.",
            "evidence_quote": "ROS 2 Humble/Jazzy (In Progress)",
            "source_ref": "PDF1 (Active Upskilling)",
            "verification_status": "verified",
        },
        {
            "fact_id": "F004",
            "kind": "proven_skill",
            "name": "Python",
            "statement": "Writes Python for simulation and CLI workflows.",
            "evidence_quote": "Python (used in physics simulation, computer vision & CLI projects)",
            "source_ref": "PDF1 (Technical Skills)",
            "verification_status": "unverified",
        },
    ]


def _mini_manifest() -> dict[str, Any]:
    return {
        "default_base_resume_id": "01_robotics_autonomy_ros2_roadmap",
        "variants": [
            {
                "id": "01_robotics_autonomy_ros2_roadmap",
                "pdf_file": "01_robotics_autonomy_ros2_roadmap.pdf",
                "source_md": "resumes/01_robotics_autonomy_ros2_roadmap.md",
                "domain_tier": "#1 Robotics",
                "target_roles": ["Robotics Software Intern", "Autonomy Engineer Intern"],
                "job_type": "both",
                "is_default": True,
                "fact_codes": ["F001", "F002"],
                "roadmap_fact_codes": ["F003"],
            },
            {
                "id": "04_embedded_firmware_esp32_arduino",
                "pdf_file": "04_embedded_firmware_esp32_arduino.pdf",
                "source_md": "resumes/04_embedded_firmware_esp32_arduino.md",
                "domain_tier": "#2 Embedded",
                "target_roles": ["Embedded Firmware Intern"],
                "job_type": "both",
                "is_default": False,
                "fact_codes": ["F001"],
                "roadmap_fact_codes": ["F003"],
            },
        ],
    }


def _write_bundle(
    root: Path,
    *,
    facts: list[dict[str, Any]] | None = None,
    manifest: dict[str, Any] | None = None,
    profile_overrides: dict[str, Any] | None = None,
    prefs_overrides: dict[str, Any] | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "resumes").mkdir(exist_ok=True)
    profile: dict[str, Any] = {
        "full_name": "Dinesh Athiyannan",
        "display_name": "DINESH A (Dinesh Athiyannan)",
        "email": "dinesh143code@gmail.com",
        "phone": "+91 8825828926",
        "include_phone_on_pdf": True,
        "current_location": "Komarapalayam, Salem, Tamil Nadu, India",
        "earliest_start_date": "Immediate (internships) / June 2027 (full-time)",
    }
    if profile_overrides:
        profile.update(profile_overrides)
    prefs: dict[str, Any] = {
        "minimum_stipend_inr_per_month": 10000,
        "minimum_ctc_lpa": 6.0,
        "unpaid_internship_policy": "reject_unpaid_except_top_research_labs",
        "excluded_companies": [],
        "target_job_types": ["internship", "2027_new_grad"],
    }
    if prefs_overrides:
        prefs.update(prefs_overrides)
    resolved_manifest = manifest if manifest is not None else _mini_manifest()
    (root / "candidate_profile.json").write_text(json.dumps(profile), encoding="utf-8")
    (root / "job_preferences.json").write_text(json.dumps(prefs), encoding="utf-8")
    (root / "verified_facts_seed.json").write_text(
        json.dumps(facts if facts is not None else _mini_facts()), encoding="utf-8"
    )
    (root / "base_resumes_manifest.json").write_text(
        json.dumps(resolved_manifest), encoding="utf-8"
    )
    for variant in resolved_manifest["variants"]:
        if not isinstance(variant, dict):
            continue
        source_md = variant.get("source_md")
        if isinstance(source_md, str):
            path = root / source_md
            path.parent.mkdir(parents=True, exist_ok=True)
            label = str(variant.get("domain_tier", "Engineering"))
            path.write_text(_mini_resume_markdown(label), encoding="utf-8")
    return root


def _settings(tmp_path: Path, *, storage_dir: Path | None = None) -> Settings:
    return Settings(
        _env_file=None,
        database_url="postgresql+psycopg://jobapp:jobapp-local@localhost:5432/jobapp_test",
        object_storage_backend="local",
        local_storage_dir=str(storage_dir or (tmp_path / "storage")),
        package_storage_dir=str(tmp_path / "packages"),
    )


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------


def test_parse_partial_date() -> None:
    assert parse_partial_date(None) is None
    assert parse_partial_date("") is None
    assert parse_partial_date("2027") == date(2027, 1, 1)
    assert parse_partial_date("2025-03") == date(2025, 3, 1)
    assert parse_partial_date("2025-12-15") == date(2025, 12, 15)
    for bad in ("March 2025", "2025-13", "2025-02-30", "25-01-01", 202503):
        with pytest.raises(SeedImportError):
            parse_partial_date(bad)


def test_load_seed_bundle_validates_placeholders_and_mapping(tmp_path: Path) -> None:
    bundle = load_seed_bundle(_write_bundle(tmp_path / "ok"))
    assert len(bundle.facts) == 4
    assert bundle.candidate_profile["full_name"] == "Dinesh Athiyannan"
    assert bundle.manifest["default_base_resume_id"] == "01_robotics_autonomy_ros2_roadmap"
    assert len(bundle.resumes_markdown) == 2

    placeholder_root = _write_bundle(
        tmp_path / "placeholder", profile_overrides={"earliest_start_date": "CONFIRM_BEFORE_ENABLE"}
    )
    with pytest.raises(SeedImportError, match="placeholder"):
        load_seed_bundle(placeholder_root)

    bad_prefs = _write_bundle(
        tmp_path / "prefs", prefs_overrides={"minimum_stipend_inr_per_month": -1}
    )
    with pytest.raises(SeedImportError, match="minimum_stipend_inr_per_month"):
        load_seed_bundle(bad_prefs)

    bad_facts = _mini_facts()
    bad_facts[0]["evidence_quote"] = "confirm depth"
    with pytest.raises(SeedImportError, match="placeholder"):
        load_seed_bundle(_write_bundle(tmp_path / "bad_facts", facts=bad_facts))

    duplicate_facts = _mini_facts() + [_mini_facts()[0]]
    with pytest.raises(SeedImportError, match="duplicate fact_id"):
        load_seed_bundle(_write_bundle(tmp_path / "dup_facts", facts=duplicate_facts))

    bad_order = _mini_facts()
    bad_order[1]["valid_from"] = "2026-01"
    bad_order[1]["valid_until"] = "2025-01"
    with pytest.raises(SeedImportError, match="valid_until before valid_from"):
        load_seed_bundle(_write_bundle(tmp_path / "bad_order", facts=bad_order))

    roadmap_as_proven = _mini_manifest()
    roadmap_as_proven["variants"][0]["fact_codes"] = ["F001", "F003"]
    with pytest.raises(SeedImportError, match="roadmap fact F003 as a proven fact"):
        load_seed_bundle(_write_bundle(tmp_path / "roadmap_proven", manifest=roadmap_as_proven))

    proven_as_roadmap = _mini_manifest()
    proven_as_roadmap["variants"][0]["roadmap_fact_codes"] = ["F001"]
    with pytest.raises(SeedImportError, match="non-roadmap fact F001 as a roadmap fact"):
        load_seed_bundle(_write_bundle(tmp_path / "proven_roadmap", manifest=proven_as_roadmap))

    unknown_ref = _mini_manifest()
    unknown_ref["variants"][0]["fact_codes"] = ["F999"]
    with pytest.raises(SeedImportError, match="unknown fact F999"):
        load_seed_bundle(_write_bundle(tmp_path / "unknown_ref", manifest=unknown_ref))

    default_mismatch = _mini_manifest()
    default_mismatch["default_base_resume_id"] = "04_embedded_firmware_esp32_arduino"
    with pytest.raises(SeedImportError, match="does not match"):
        load_seed_bundle(_write_bundle(tmp_path / "default_mismatch", manifest=default_mismatch))

    source_md = _mini_manifest()
    source_md["variants"][0]["source_md"] = "resumes/missing.md"
    missing_md_root = _write_bundle(tmp_path / "missing_md", manifest=source_md)
    (missing_md_root / "resumes" / "missing.md").unlink()
    with pytest.raises(SeedImportError, match="markdown resume not found"):
        load_seed_bundle(missing_md_root)

    resume_placeholder = _write_bundle(tmp_path / "resume_placeholder")
    md_path = resume_placeholder / "resumes" / "01_robotics_autonomy_ros2_roadmap.md"
    md_path.write_text(
        md_path.read_text(encoding="utf-8").replace(
            "Python (simulation, CV & CLI)", "Python (confirm depth)"
        ),
        encoding="utf-8",
    )
    with pytest.raises(SeedImportError, match="placeholder"):
        load_seed_bundle(resume_placeholder)


def test_import_fails_closed_when_s3_storage_is_unconfigured(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://jobapp:jobapp-local@localhost:5432/jobapp_test",
        object_storage_backend="s3",
        s3_bucket="",
        s3_access_key_id="",
        s3_secret_access_key="",
    )
    with pytest.raises(SeedImportError, match="object storage is not configured"):
        import_seed_bundle(Session(), settings, _write_bundle(tmp_path / "seed"))  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Integration tests (live Postgres)
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_import_seed_bundle_facts_resumes_and_idempotent_rerun(
    db_session: Session, tmp_path: Path
) -> None:
    seed_dir = _write_bundle(tmp_path / "seed")
    settings = _settings(tmp_path)

    report = import_seed_bundle(db_session, settings, seed_dir)
    db_session.flush()

    assert report.facts_total == 4
    assert report.facts_created == 4
    # F001, F002, F003 are marked verified in the seed; F004 stays unverified.
    assert report.facts_verified == 3
    assert report.facts_skipped == 0
    assert report.base_resumes_total == 2
    assert report.base_resumes_registered == 2
    assert report.base_resumes_skipped == 0
    assert report.default_base_resume_id == "01_robotics_autonomy_ros2_roadmap"
    assert report.candidate_profile_valid is True
    assert report.job_preferences_valid is True
    assert all(item["ats_allowed"] is True for item in report.pdfs)
    assert all(item["pages"] == 1 for item in report.pdfs)

    service = FactBankService(db_session)
    by_code = {row.code: row for row in service.list_facts()}
    assert set(by_code) == {"F001", "F002", "F003", "F004"}
    assert by_code["F001"].status == FactStatus.VERIFIED.value
    assert by_code["F002"].status == FactStatus.VERIFIED.value
    assert by_code["F003"].status == FactStatus.VERIFIED.value
    assert by_code["F003"].kind == "roadmap_skill"
    assert by_code["F004"].status == FactStatus.UNVERIFIED.value
    assert by_code["F002"].valid_from == date(2025, 3, 1)
    assert by_code["F002"].valid_until == date(2026, 5, 1)

    usable_codes = {row.code for row in service.usable_facts()}
    # Historical experience (F002) stays usable past its end date; roadmap and
    # unverified facts never appear as usable.
    assert usable_codes == {"F001", "F002"}
    assert report.facts_rejected_skipped == ()

    audit_rows = list(db_session.scalars(select(AuditLog).order_by(AuditLog.id)).all())
    created_actions = [row for row in audit_rows if row.action == "fact.created"]
    verified_actions = [row for row in audit_rows if row.action == "fact.verified"]
    assert len(created_actions) == 4
    assert len(verified_actions) == 3
    assert all(str(row.actor_type) == "user" for row in verified_actions)
    assert all(row.entity_type == "verified_fact" for row in verified_actions)

    base_rows = list(db_session.scalars(select(BaseResume).order_by(BaseResume.id)).all())
    assert [row.name for row in base_rows] == [
        "01_robotics_autonomy_ros2_roadmap",
        "04_embedded_firmware_esp32_arduino",
    ]
    assert [row.is_active for row in base_rows] == [True, False]
    default_row = base_rows[0]
    assert default_row.domain_tier == "#1 Robotics"
    assert default_row.job_type == "both"
    assert default_row.target_roles == ["Robotics Software Intern", "Autonomy Engineer Intern"]
    assert default_row.fact_codes == ["F001", "F002"]
    assert default_row.roadmap_fact_codes == ["F003"]
    assert default_row.storage_backend == "local"
    assert default_row.storage_key == (
        "base_resumes/01_robotics_autonomy_ros2_roadmap/v1/01_robotics_autonomy_ros2_roadmap.pdf"
    )
    stored_pdf = Path(default_row.file_path)
    assert stored_pdf.is_file()
    assert stored_pdf.read_bytes().startswith(b"%PDF-")
    assert hashlib.sha256(stored_pdf.read_bytes()).hexdigest() == default_row.sha256
    ats_report = inspect_resume_pdf(stored_pdf)
    assert ats_report.allowed is True
    assert ats_report.page_count == 1
    text = "\n".join(page.extract_text() or "" for page in PdfReader(str(stored_pdf)).pages)
    assert "+91 8825828926" in text
    assert "dinesh143code@gmail.com" in text
    registered_audit = [row for row in audit_rows if row.action == "base_resume.registered"]
    assert len(registered_audit) == 2
    assert all(str(row.actor_type) == "user" for row in registered_audit)

    # Idempotent rerun: no duplicate facts or base resumes, no new audit rows.
    rerun = import_seed_bundle(db_session, settings, seed_dir)
    db_session.flush()
    assert rerun.facts_created == 0
    assert rerun.facts_verified == 0
    assert rerun.facts_skipped == 4
    assert rerun.base_resumes_registered == 0
    assert rerun.base_resumes_skipped == 2
    assert len(list(db_session.scalars(select(VerifiedFact)).all())) == 4
    assert len(list(db_session.scalars(select(BaseResume)).all())) == 2
    audit_after = list(db_session.scalars(select(AuditLog)).all())
    assert len(audit_after) == len(audit_rows)


@pytest.mark.integration
def test_import_resync_moves_existing_resumes_to_new_storage(
    db_session: Session, tmp_path: Path
) -> None:
    seed_dir = _write_bundle(tmp_path / "seed")
    first_settings = _settings(tmp_path, storage_dir=tmp_path / "storage_a")
    import_seed_bundle(db_session, first_settings, seed_dir)
    db_session.flush()
    before = list(db_session.scalars(select(BaseResume).order_by(BaseResume.id)).all())
    original_shas = {row.name: row.sha256 for row in before}
    original_ids = [row.id for row in before]

    second_settings = _settings(tmp_path, storage_dir=tmp_path / "storage_b")
    report = import_seed_bundle(db_session, second_settings, seed_dir, resync_storage=True)
    db_session.flush()
    assert report.base_resumes_registered == 0
    assert report.base_resumes_skipped == 0
    assert report.base_resumes_resynced == 2
    assert report.facts_created == 0

    after = list(db_session.scalars(select(BaseResume).order_by(BaseResume.id)).all())
    assert [row.id for row in after] == original_ids
    for row in after:
        assert row.file_path.startswith(str((tmp_path / "storage_b").resolve()))
        assert Path(row.file_path).is_file()
        # Deterministic ReportLab rendering keeps the checksum stable.
        assert row.sha256 == original_shas[row.name]
        assert row.is_active == (row.name == "01_robotics_autonomy_ros2_roadmap")
    resync_audit = list(
        db_session.scalars(select(AuditLog).where(AuditLog.action == "base_resume.resynced")).all()
    )
    assert len(resync_audit) == 2


@pytest.mark.integration
def test_import_does_not_override_rejected_fact(db_session: Session, tmp_path: Path) -> None:
    seed_dir = _write_bundle(tmp_path / "seed")
    settings = _settings(tmp_path)
    service = FactBankService(db_session)
    from app.services.fact_bank import FactInput

    seed_fact = _mini_facts()[0]
    row = service.create(
        FactInput(
            kind="proven_skill",
            code="F001",
            name=seed_fact["name"],
            statement=seed_fact["statement"],
            evidence_quote=seed_fact["evidence_quote"],
            source_ref=seed_fact["source_ref"],
        ),
        status="unverified",
    )
    service.reject(row.id, actor_type="user")
    db_session.flush()

    report = import_seed_bundle(db_session, settings, seed_dir)
    db_session.flush()
    assert report.facts_rejected_skipped == ("F001",)
    refreshed = service.get_by_code("F001")
    assert refreshed is not None
    assert refreshed.status == FactStatus.REJECTED.value
    assert report.facts_verified == 2  # F002 + F003; F004 stays unverified
