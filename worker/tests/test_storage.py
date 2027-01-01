"""Unit tests for the local and S3-compatible object storage adapters."""

from __future__ import annotations

import io
from pathlib import Path
from typing import Any

import pytest

from app.config import Settings
from app.services.storage import (
    LocalStorage,
    S3Storage,
    StorageError,
    StorageNotConfiguredError,
    StorageObjectNotFoundError,
    build_storage,
    normalize_storage_key,
)


class FakeS3Client:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.content_types: dict[tuple[str, str], str] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, ContentType: str) -> dict[str, Any]:
        self.objects[(Bucket, Key)] = bytes(Body)
        self.content_types[(Bucket, Key)] = ContentType
        return {}

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, Any]:
        if (Bucket, Key) not in self.objects:
            raise KeyError(Key)
        return {"Body": io.BytesIO(self.objects[(Bucket, Key)])}


class FailingS3Client:
    def put_object(self, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("network down: secret-value-should-not-leak")


def test_normalize_storage_key_rejects_traversal() -> None:
    assert normalize_storage_key("base_resumes\\v1.pdf") == "base_resumes/v1.pdf"
    assert normalize_storage_key("/base_resumes/v1.pdf") == "base_resumes/v1.pdf"
    for bad in ("", "   ", ".", "..", "a/../b", "a/./b"):
        with pytest.raises(StorageError):
            normalize_storage_key(bad)


def test_local_storage_put_get_and_containment(tmp_path: Path) -> None:
    storage = LocalStorage(tmp_path / "root")
    stored = storage.put("base_resumes/v1.pdf", b"%PDF-1.4\nlocal fixture\n")
    assert stored.backend == "local"
    assert stored.key == "base_resumes/v1.pdf"
    assert stored.size_bytes == len(b"%PDF-1.4\nlocal fixture\n")
    assert (tmp_path / "root" / "base_resumes" / "v1.pdf").is_file()
    assert storage.get("base_resumes/v1.pdf") == b"%PDF-1.4\nlocal fixture\n"

    with pytest.raises(StorageObjectNotFoundError):
        storage.get("base_resumes/missing.pdf")
    with pytest.raises(StorageObjectNotFoundError):
        LocalStorage(tmp_path).get("base_resumes/missing.pdf")
    with pytest.raises(StorageError):
        storage.put("../escape.pdf", b"x")
    with pytest.raises(StorageError):
        storage.put("ok.pdf", "not bytes")  # type: ignore[arg-type]


def test_s3_storage_put_get_prefix_and_error_redaction() -> None:
    client = FakeS3Client()
    storage = S3Storage(
        bucket="job-resumes",
        access_key_id="id",
        secret_access_key="secret",
        endpoint_url="https://example.storage.supabase.co/storage/v1/s3",
        region="ap-south-1",
        prefix="job_applying_auto",
        client=client,
    )
    stored = storage.put("base_resumes/v1.pdf", b"%PDF-1.4\ns3 fixture\n")
    assert stored.backend == "s3"
    assert stored.key == "base_resumes/v1.pdf"
    assert stored.uri == "s3://job-resumes/job_applying_auto/base_resumes/v1.pdf"
    assert client.objects[("job-resumes", "job_applying_auto/base_resumes/v1.pdf")] == (
        b"%PDF-1.4\ns3 fixture\n"
    )
    assert client.content_types[("job-resumes", "job_applying_auto/base_resumes/v1.pdf")] == (
        "application/pdf"
    )
    assert storage.get("base_resumes/v1.pdf") == b"%PDF-1.4\ns3 fixture\n"

    with pytest.raises(StorageObjectNotFoundError):
        storage.get("base_resumes/missing.pdf")

    failing = S3Storage(
        bucket="job-resumes",
        access_key_id="id",
        secret_access_key="secret",
        client=FailingS3Client(),
    )
    with pytest.raises(StorageError) as exc_info:
        failing.put("base_resumes/v1.pdf", b"x")
    assert "secret-value-should-not-leak" not in str(exc_info.value)
    assert "RuntimeError" in str(exc_info.value)


def test_build_storage_fails_closed_for_incomplete_s3_settings(tmp_path: Path) -> None:
    local_settings = Settings(
        _env_file=None,
        object_storage_backend="local",
        local_storage_dir=str(tmp_path / "local"),
    )
    storage = build_storage(local_settings)
    assert isinstance(storage, LocalStorage)
    assert storage.root == (tmp_path / "local").resolve()

    incomplete = Settings(
        _env_file=None,
        object_storage_backend="s3",
        s3_bucket="",
        s3_access_key_id="",
        s3_secret_access_key="",
    )
    assert incomplete.object_storage_configured is False
    with pytest.raises(StorageNotConfiguredError):
        build_storage(incomplete)

    configured = Settings(
        _env_file=None,
        object_storage_backend="s3",
        s3_bucket="job-resumes",
        s3_endpoint_url="https://example.storage.supabase.co/storage/v1/s3",
        s3_region="ap-south-1",
        s3_access_key_id="ACCESS_KEY_SENTINEL",
        s3_secret_access_key="SECRET_KEY_SENTINEL",
    )
    assert configured.object_storage_configured is True
    public = configured.storage_public_status()
    assert public == {
        "backend": "s3",
        "configured": True,
        "bucket": "job-resumes",
    }
    assert "ACCESS_KEY_SENTINEL" not in repr(configured)
    assert "SECRET_KEY_SENTINEL" not in repr(configured)
    assert "SECRET_KEY_SENTINEL" not in str(public)
