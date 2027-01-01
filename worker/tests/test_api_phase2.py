"""Integration tests for Phase 2 API endpoints (live Postgres, fake LLM provider)."""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from job_db.models import (
    ApplicationPackage,
    AuditLog,
    DeadLetterJob,
    JobListing,
    LlmUsage,
)
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from app.config import Settings
from app.llm.types import LlmProviderError
from app.main import create_app
from tests.factories import make_job_listing
from tests.phase2_helpers import (
    FakeProvider,
    build_draft_payload,
    seed_facts,
    valid_cover_text,
    valid_draft_payload,
)

pytestmark = pytest.mark.integration

SECRET_KEY = "AIzaAPI_SECRET_KEY_FOR_TESTS_123456"

TRUNCATE_TABLES = (
    "task_queue",
    "dead_letter_jobs",
    "application_packages",
    "applications",
    "job_scores",
    "llm_usage",
    "audit_log",
    "base_resumes",
    "verified_facts",
    "job_listings",
)


@pytest.fixture
def clean_phase2_tables(db_engine: Engine) -> Iterator[None]:
    def _clean() -> None:
        with db_engine.begin() as conn:
            conn.execute(
                text("TRUNCATE TABLE " + ", ".join(TRUNCATE_TABLES) + " RESTART IDENTITY CASCADE")
            )

    _clean()
    yield
    _clean()


def _client(
    database_url: str,
    tmp_path: Path,
    *,
    provider: FakeProvider | None = None,
    **overrides: object,
) -> TestClient:
    values: dict[str, object] = {
        "_env_file": None,
        "database_url": database_url,
        "package_storage_dir": str(tmp_path / "packages"),
        "gemini_api_key": SECRET_KEY,
    }
    values.update(overrides)
    settings = Settings(**values)  # type: ignore[arg-type]
    return TestClient(create_app(settings, llm_provider=provider))


def _seed(db_engine: Engine, *, with_facts: bool = True) -> tuple[dict[str, Any], Any]:
    with Session(db_engine, expire_on_commit=False) as session:
        facts = seed_facts(session) if with_facts else {}
        job = make_job_listing(
            session,
            url="https://boards.greenhouse.io/acme/jobs/1",
            company="Acme Robotics",
            title="Robotics Software Intern",
            location="Bengaluru",
        )
        job.jd_text = "We need a robotics intern with ROS 2 and embedded C experience."
        session.commit()
        return facts, job


def test_status_exposes_llm_public_status_without_api_key(
    migrated_database_url: str, tmp_path: Path
) -> None:
    with _client(migrated_database_url, tmp_path) as client:
        response = client.get("/api/v1/status")
    assert response.status_code == 200
    body = response.json()
    assert body["llm"] == {
        "configured": True,
        "cheap_model": "gemini-2.5-flash-lite",
        "strong_model": "gemini-2.5-pro",
    }
    assert body["storage"] == {"backend": "local", "configured": True, "bucket": None}
    assert SECRET_KEY not in response.text
    assert "gemini_api_key" not in response.text


def test_fact_api_create_verify_reject_list(
    migrated_database_url: str, tmp_path: Path, clean_phase2_tables: None
) -> None:
    payload = {
        "kind": "proven_skill",
        "name": "ROS 2",
        "statement": "Built ROS 2 navigation nodes for a robot.",
        "evidence_quote": "Developed ROS 2 Nav2 navigation stack, 3,000 lines.",
        "source_ref": "github.com/Dinesh5300/robot-nav",
        "code": "F900",
    }
    with _client(migrated_database_url, tmp_path) as client:
        created = client.post("/api/v1/facts", json=payload)
        assert created.status_code == 201
        body = created.json()
        assert body["status"] == "unverified"
        assert body["code"] == "F900"
        fact_id = body["id"]

        duplicate_code = client.post("/api/v1/facts", json=payload)
        assert duplicate_code.status_code == 400

        listed = client.get("/api/v1/facts")
        assert listed.status_code == 200
        listed_body = listed.json()
        assert [item["id"] for item in listed_body["facts"]] == [fact_id]
        assert listed_body["usable_fact_ids"] == []
        assert listed_body["counts"] == {"total": 1, "verified": 0, "roadmap": 0}

        by_code = client.get("/api/v1/facts", params={"code": "F900"})
        assert by_code.status_code == 200
        assert [item["id"] for item in by_code.json()["facts"]] == [fact_id]
        assert client.get("/api/v1/facts", params={"code": "F999"}).json()["facts"] == []

        verified = client.post(f"/api/v1/facts/{fact_id}/verify")
        assert verified.status_code == 200
        assert verified.json()["status"] == "verified"

        verified_list = client.get("/api/v1/facts", params={"status": "verified"})
        assert [item["id"] for item in verified_list.json()["facts"]] == [fact_id]
        assert verified_list.json()["usable_fact_ids"] == [str(fact_id)]

        rejected = client.post(f"/api/v1/facts/{fact_id}/reject")
        assert rejected.status_code == 200
        assert rejected.json()["status"] == "rejected"
        rejected_list = client.get("/api/v1/facts", params={"status": "rejected"})
        assert [item["id"] for item in rejected_list.json()["facts"]] == [fact_id]
        assert rejected_list.json()["usable_fact_ids"] == []

        missing = client.post("/api/v1/facts/999999/verify")
        assert missing.status_code == 404

        bad_window = client.post(
            "/api/v1/facts",
            json={**payload, "valid_from": "2026-02-01", "valid_until": "2026-01-01"},
        )
        assert bad_window.status_code == 400


def test_base_resume_api_registers_and_lists(
    migrated_database_url: str, tmp_path: Path, clean_phase2_tables: None
) -> None:
    base_file = tmp_path / "base_resume.pdf"
    content = b"%PDF-1.4\nbase resume api fixture\n"
    base_file.write_bytes(content)
    expected_sha = hashlib.sha256(content).hexdigest()
    with _client(migrated_database_url, tmp_path) as client:
        created = client.post(
            "/api/v1/base-resumes",
            json={
                "name": "Base",
                "file_path": str(base_file),
                "version": 1,
                "is_active": True,
                "domain_tier": "#1 Robotics",
                "job_type": "both",
                "target_roles": ["Robotics Software Intern"],
                "fact_codes": ["F001", "F002"],
                "roadmap_fact_codes": ["F021"],
            },
        )
        assert created.status_code == 201
        body = created.json()
        assert body["sha256"] == expected_sha
        assert body["is_active"] is True
        assert body["domain_tier"] == "#1 Robotics"
        assert body["job_type"] == "both"
        assert body["target_roles"] == ["Robotics Software Intern"]
        assert body["fact_codes"] == ["F001", "F002"]
        assert body["roadmap_fact_codes"] == ["F021"]
        assert body["storage_backend"] == "local"
        assert body["storage_key"] is None

        # Legacy path-only rows are intentionally not downloadable via the API.
        not_managed = client.get(f"/api/v1/base-resumes/{body['id']}/download")
        assert not_managed.status_code == 404
        assert client.get("/api/v1/base-resumes/999999/download").status_code == 404

        duplicate = client.post(
            "/api/v1/base-resumes",
            json={"name": "Base", "file_path": str(base_file), "version": 1},
        )
        assert duplicate.status_code == 400

        missing_file = client.post(
            "/api/v1/base-resumes",
            json={"name": "Missing", "file_path": str(tmp_path / "missing.pdf")},
        )
        assert missing_file.status_code == 400

        listed = client.get("/api/v1/base-resumes")
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["base_resumes"]] == [body["id"]]


def test_base_resume_download_from_managed_storage(
    migrated_database_url: str,
    db_engine: Engine,
    tmp_path: Path,
    clean_phase2_tables: None,
) -> None:
    from app.services.base_resumes import BaseResumeService
    from app.services.storage import LocalStorage

    storage_root = tmp_path / "storage"
    content = b"%PDF-1.4\nmanaged base resume download fixture\n"
    expected_sha = hashlib.sha256(content).hexdigest()
    with Session(db_engine, expire_on_commit=False) as session:
        row = BaseResumeService(session).register_content(
            name="01_robotics_autonomy_ros2_roadmap",
            content=content,
            storage_key="base_resumes/01/v1/01.pdf",
            storage=LocalStorage(storage_root),
            version=1,
            is_active=True,
            job_type="both",
        )
        session.commit()
        resume_id = row.id

    with _client(
        migrated_database_url,
        tmp_path,
        local_storage_dir=str(storage_root),
    ) as client:
        downloaded = client.get(f"/api/v1/base-resumes/{resume_id}/download")
        assert downloaded.status_code == 200
        assert downloaded.headers["content-type"] == "application/pdf"
        assert "01_robotics_autonomy_ros2_roadmap" in downloaded.headers["content-disposition"]
        assert downloaded.content == content
        assert hashlib.sha256(downloaded.content).hexdigest() == expected_sha

    with _client(
        migrated_database_url,
        tmp_path,
        local_storage_dir=str(storage_root),
        object_storage_backend="s3",
        s3_bucket="",
        s3_access_key_id="",
        s3_secret_access_key="",
    ) as client:
        unconfigured = client.get(f"/api/v1/base-resumes/{resume_id}/download")
        assert unconfigured.status_code == 503
        assert "S3_BUCKET" in unconfigured.json()["detail"]


def test_generate_package_api_ready_and_download_resume(
    migrated_database_url: str,
    db_engine: Engine,
    tmp_path: Path,
    clean_phase2_tables: None,
) -> None:
    facts, job = _seed(db_engine)
    provider = FakeProvider(draft_responses=[valid_draft_payload(facts)])
    with _client(migrated_database_url, tmp_path, provider=provider) as client:
        response = client.post(
            "/api/v1/packages/generate",
            json={
                "job_listing_id": job.id,
                "required_keywords": ["ROS 2", "FreeRTOS", "Kubernetes"],
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ready"
        assert body["revision_count"] == 0
        assert body["qa_report"]["passed"] is True
        assert body["keyword_report"]["matched"] == ["ROS 2"]
        assert body["keyword_report"]["missing"] == ["FreeRTOS"]
        assert body["keyword_report"]["cannot_claim"] == ["Kubernetes"]
        assert len(body["bullet_citations"]) == 2
        assert body["resume_sha256"]
        assert SECRET_KEY not in response.text

        package_id = body["id"]
        fetched = client.get(f"/api/v1/packages/{package_id}")
        assert fetched.status_code == 200
        assert fetched.json()["resume_sha256"] == body["resume_sha256"]

        listed = client.get("/api/v1/packages", params={"job_listing_id": job.id})
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()["packages"]] == [package_id]

        pdf = client.get(f"/api/v1/packages/{package_id}/resume")
        assert pdf.status_code == 200
        assert pdf.headers["content-type"].startswith("application/pdf")
        assert pdf.content.startswith(b"%PDF")
        assert hashlib.sha256(pdf.content).hexdigest() == body["resume_sha256"]

        llm = client.get("/api/v1/llm/status")
        assert llm.status_code == 200
        llm_body = llm.json()
        assert llm_body["configured"] is True
        assert llm_body["budget_level"] == "ok"
        assert llm_body["daily_cap_usd"] == "2"
        assert llm_body["today_spend_usd"] != "0"
        assert SECRET_KEY not in llm.text

    with Session(db_engine) as session:
        stored_job = session.get(JobListing, job.id)
        assert stored_job is not None
        assert stored_job.status == "package_ready"
        packages = list(session.scalars(select(ApplicationPackage)).all())
        assert len(packages) == 1
        assert packages[0].status == "ready"
        usages = list(session.scalars(select(LlmUsage)).all())
        assert len(usages) == 2


def test_generate_package_api_dead_letter_has_no_resume(
    migrated_database_url: str,
    db_engine: Engine,
    tmp_path: Path,
    clean_phase2_tables: None,
) -> None:
    facts, job = _seed(db_engine)
    ros_id = str(facts["ros"].id)
    fw_id = str(facts["fw"].id)
    bad_draft = build_draft_payload(
        [
            (
                "Built the ROS 2 Nav2 navigation stack for an autonomous robot using "
                "9,000 lines of C++.",
                [ros_id],
            )
        ],
        valid_cover_text(),
        [ros_id, fw_id],
    )
    provider = FakeProvider(draft_responses=[bad_draft, bad_draft])
    with _client(migrated_database_url, tmp_path, provider=provider) as client:
        response = client.post("/api/v1/packages/generate", json={"job_listing_id": job.id})
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "dead_letter"
        assert body["revision_count"] == 1
        assert body["qa_report"]["passed"] is False
        assert body["resume_pdf_path"] is None
        package_id = body["id"]
        resume = client.get(f"/api/v1/packages/{package_id}/resume")
        assert resume.status_code == 404

    with Session(db_engine) as session:
        dead_letters = list(session.scalars(select(DeadLetterJob)).all())
        assert len(dead_letters) == 1
        assert dead_letters[0].agent_name == "tailor"
        assert dead_letters[0].payload["package_id"] == package_id
        stored_job = session.get(JobListing, job.id)
        assert stored_job is not None
        assert stored_job.status != "package_ready"


def test_generate_package_api_precondition_errors(
    migrated_database_url: str,
    db_engine: Engine,
    tmp_path: Path,
    clean_phase2_tables: None,
) -> None:
    facts, job = _seed(db_engine)
    provider = FakeProvider(draft_responses=[])

    # No provider injected and no API key -> fail closed with 503.
    with _client(migrated_database_url, tmp_path, gemini_api_key="") as client:
        response = client.post("/api/v1/packages/generate", json={"job_listing_id": job.id})
    assert response.status_code == 503
    assert "GEMINI_API_KEY" in response.json()["detail"]

    with _client(
        migrated_database_url,
        tmp_path,
        provider=provider,
        daily_llm_cost_cap_usd="0",
    ) as client:
        response = client.post("/api/v1/packages/generate", json={"job_listing_id": job.id})
    assert response.status_code == 429
    assert "hard stop" in response.json()["detail"].lower()
    assert provider.calls == []

    with _client(
        migrated_database_url,
        tmp_path,
        provider=provider,
        automation_paused=True,
    ) as client:
        response = client.post("/api/v1/packages/generate", json={"job_listing_id": job.id})
    assert response.status_code == 423
    assert "paused" in response.json()["detail"].lower()

    with Session(db_engine) as session:
        actions = [entry.action for entry in session.scalars(select(AuditLog)).all()]
        assert "automation.paused_refusal" in actions
        assert list(session.scalars(select(ApplicationPackage)).all()) == []

    with _client(migrated_database_url, tmp_path, provider=provider) as client:
        missing_job = client.post("/api/v1/packages/generate", json={"job_listing_id": 999999})
    assert missing_job.status_code == 404

    # A job with no usable facts -> 409.
    with Session(db_engine) as session:
        for table in (
            "application_packages",
            "dead_letter_jobs",
            "llm_usage",
            "audit_log",
            "base_resumes",
            "verified_facts",
            "job_listings",
        ):
            session.execute(text(f"DELETE FROM {table}"))
        job_without_facts = make_job_listing(
            session,
            url="https://boards.greenhouse.io/acme/jobs/2",
            company="No Facts Co",
            title="Embedded Intern",
            location="Remote India",
        )
        session.commit()
        no_facts_job_id = job_without_facts.id
    with _client(migrated_database_url, tmp_path, provider=provider) as client:
        no_facts = client.post(
            "/api/v1/packages/generate", json={"job_listing_id": no_facts_job_id}
        )
    assert no_facts.status_code == 409


def test_generate_package_api_llm_provider_error_returns_502_and_persists_qa_failed(
    migrated_database_url: str,
    db_engine: Engine,
    tmp_path: Path,
    clean_phase2_tables: None,
) -> None:
    seed_facts_result, job = _seed(db_engine)
    assert seed_facts_result
    provider = FakeProvider(draft_responses=[])
    provider.draft_responses = [LlmProviderError("Gemini API network error")]
    with _client(migrated_database_url, tmp_path, provider=provider) as client:
        response = client.post("/api/v1/packages/generate", json={"job_listing_id": job.id})
    assert response.status_code == 502
    assert "LlmProviderError" in response.json()["detail"]
    assert SECRET_KEY not in response.text

    with Session(db_engine) as session:
        package = session.scalars(select(ApplicationPackage)).one()
        assert package.status == "qa_failed"
        assert package.qa_report["issues"][0]["code"] == "llm_error"
        actions = [entry.action for entry in session.scalars(select(AuditLog)).all()]
        assert "package.qa_failed" in actions


def test_phase2_endpoints_return_503_when_database_unreachable(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+psycopg://nobody:nothing@127.0.0.1:1/none",
        package_storage_dir=str(tmp_path / "packages"),
    )
    with TestClient(create_app(settings)) as client:
        facts = client.get("/api/v1/facts")
        generate = client.post("/api/v1/packages/generate", json={"job_listing_id": 1})
    assert facts.status_code == 503
    assert facts.json() == {"detail": "database unavailable"}
    assert generate.status_code == 503
    assert generate.json() == {"detail": "database unavailable"}
