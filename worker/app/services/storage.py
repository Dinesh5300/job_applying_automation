"""Object storage abstraction for base resumes (local filesystem or S3-compatible).

The local backend stores files under ``Settings.local_storage_root`` (default:
gitignored repo ``data/`` or a temp dir on Vercel). The S3 backend supports any
S3-compatible endpoint (Supabase Storage, Cloudflare R2, AWS S3) using
server-side credentials only; secrets are never logged or returned to clients.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

from app.config import Settings


class StorageError(Exception):
    """Base error for object storage operations."""


class StorageNotConfiguredError(StorageError):
    """Raised when the configured storage backend lacks required settings."""


class StorageObjectNotFoundError(StorageError):
    """Raised when an object does not exist in storage."""


@dataclass(frozen=True)
class StoredObject:
    backend: str
    key: str
    uri: str
    sha256: str
    size_bytes: int


def normalize_storage_key(key: str) -> str:
    """Normalize a forward-slash object key and reject traversal/absolute keys."""
    cleaned = key.replace("\\", "/").strip().lstrip("/")
    if not cleaned:
        raise StorageError("storage key is required")
    raw_parts = cleaned.split("/")
    if any(part in ("", ".", "..") for part in raw_parts):
        raise StorageError(f"invalid storage key: {key!r}")
    parts = PurePosixPath(cleaned).parts
    if any(part in ("", ".", "..") for part in parts):
        raise StorageError(f"invalid storage key: {key!r}")
    return "/".join(parts)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class ObjectStorage(Protocol):
    backend: str

    def put(
        self, key: str, data: bytes, *, content_type: str = "application/pdf"
    ) -> StoredObject: ...

    def get(self, key: str) -> bytes: ...


class LocalStorage:
    """Filesystem-backed object storage confined to a root directory."""

    backend = "local"

    def __init__(self, root: Path | str) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _resolve_key_path(self, key: str) -> tuple[str, Path]:
        normalized = normalize_storage_key(key)
        candidate = (self.root / normalized).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError:
            raise StorageError(f"storage key escapes local storage root: {key!r}") from None
        return normalized, candidate

    def put(self, key: str, data: bytes, *, content_type: str = "application/pdf") -> StoredObject:
        del content_type  # local filesystem does not persist MIME metadata
        if not isinstance(data, (bytes, bytearray)):
            raise StorageError("put() requires bytes")
        payload = bytes(data)
        normalized, path = self._resolve_key_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        return StoredObject(
            backend=self.backend,
            key=normalized,
            uri=str(path),
            sha256=_sha256_hex(payload),
            size_bytes=len(payload),
        )

    def get(self, key: str) -> bytes:
        _, path = self._resolve_key_path(key)
        if not path.is_file():
            raise StorageObjectNotFoundError(f"storage object not found: {key}")
        return path.read_bytes()


class S3Storage:
    """S3-compatible object storage (Supabase Storage, Cloudflare R2, AWS S3)."""

    backend = "s3"

    def __init__(
        self,
        *,
        bucket: str,
        access_key_id: str,
        secret_access_key: str,
        endpoint_url: str = "",
        region: str = "us-east-1",
        prefix: str = "",
        force_path_style: bool = True,
        client: Any | None = None,
    ) -> None:
        if not bucket.strip():
            raise StorageNotConfiguredError("S3 bucket is required")
        if not access_key_id.strip() or not secret_access_key.strip():
            raise StorageNotConfiguredError("S3 access key id and secret access key are required")
        self.bucket = bucket.strip()
        self.endpoint_url = endpoint_url.strip()
        self.region = region.strip() or "us-east-1"
        self.prefix = prefix.strip().strip("/")
        if client is None:
            import boto3
            from botocore.config import Config

            client = boto3.client(
                "s3",
                endpoint_url=self.endpoint_url or None,
                region_name=self.region,
                aws_access_key_id=access_key_id.strip(),
                aws_secret_access_key=secret_access_key.strip(),
                config=Config(
                    signature_version="s3v4",
                    s3={"addressing_style": "path" if force_path_style else "virtual"},
                ),
            )
        self._client: Any = client

    def _object_key(self, key: str) -> str:
        normalized = normalize_storage_key(key)
        return f"{self.prefix}/{normalized}" if self.prefix else normalized

    def put(self, key: str, data: bytes, *, content_type: str = "application/pdf") -> StoredObject:
        if not isinstance(data, (bytes, bytearray)):
            raise StorageError("put() requires bytes")
        payload = bytes(data)
        normalized = normalize_storage_key(key)
        object_key = self._object_key(normalized)
        try:
            self._client.put_object(
                Bucket=self.bucket,
                Key=object_key,
                Body=payload,
                ContentType=content_type,
            )
        except Exception as exc:
            raise StorageError(f"S3 put failed for key {normalized}: {type(exc).__name__}") from exc
        return StoredObject(
            backend=self.backend,
            key=normalized,
            uri=f"s3://{self.bucket}/{object_key}",
            sha256=_sha256_hex(payload),
            size_bytes=len(payload),
        )

    def get(self, key: str) -> bytes:
        object_key = self._object_key(key)
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=object_key)
            body = response["Body"]
            data = body.read() if hasattr(body, "read") else body
        except StorageObjectNotFoundError:
            raise
        except Exception as exc:
            raise StorageObjectNotFoundError(f"storage object not found: {key}") from exc
        if not isinstance(data, (bytes, bytearray)):
            raise StorageError("S3 get_object returned a non-bytes body")
        return bytes(data)


def build_storage(settings: Settings) -> ObjectStorage:
    """Create the storage backend configured in settings (fail closed if incomplete)."""
    if settings.object_storage_backend == "s3":
        if not settings.object_storage_s3_configured:
            raise StorageNotConfiguredError(
                "OBJECT_STORAGE_BACKEND=s3 requires S3_BUCKET, S3_ACCESS_KEY_ID and "
                "S3_SECRET_ACCESS_KEY (plus S3_ENDPOINT_URL for Supabase Storage)"
            )
        return S3Storage(
            bucket=settings.s3_bucket,
            access_key_id=settings.s3_access_key_id,
            secret_access_key=settings.s3_secret_access_key,
            endpoint_url=settings.s3_endpoint_url,
            region=settings.s3_region,
            prefix=settings.s3_prefix,
            force_path_style=settings.s3_force_path_style,
        )
    return LocalStorage(settings.local_storage_root)
