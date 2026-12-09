"""Three-tier artifact storage with SHA-256 content-addressed dedup, TTL, and deterministic GC.

Tier 1 (EPHEMERAL_WORK):
    Inside /workspace/work in an ephemeral sandbox container. Zero writes to object storage;
    destroyed automatically when the container is killed.

Tier 2 (SESSION_STAGING):
    Uploaded user files (/workspace/input) and explicitly exported sandbox outputs
    (/workspace/output). Stored under tenant-scoped content-addressed keys:
        staging/{tenant_id}/blobs/{sha256}
    Deduplicated by SHA-256 across uploads/sessions within the same tenant; tracked by
    logical staging records with explicit TTL (`expires_at`). Deterministic `ArtifactGC`
    reclaims expired records and deletes physical blobs ONLY when live refcount == 0.

Tier 3 (BUSINESS_PERMANENT):
    Domain assets committed via PromotionHook under a completely separate prefix:
        business/{tenant_id}/{asset_kind}/{asset_id}/{sha256}
    Never touched by Tier-2 TTL expiration, GC sweeps, or session deletion.
"""

from __future__ import annotations

import hashlib
import mimetypes
import re
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any, Protocol, runtime_checkable
from uuid import UUID, uuid4

from .contracts import BusinessAssetRef, FileAttachment, StorageTier
from .errors import InvalidInputError, PayloadTooLargeError


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sanitize_filename(
    filename: str | None, fallback: str = "file.bin", *, max_utf8_bytes: int = 255
) -> str:
    raw = PurePosixPath((filename or "").replace("\\", "/")).name
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", "", raw).strip()
    if not cleaned or cleaned in {".", ".."}:
        return fallback
    if len(cleaned.encode("utf-8")) <= max_utf8_bytes:
        return cleaned
    # Preserve extension and append a short hash suffix of the original name when truncating
    # so distinct overlong filenames never collide after byte-length truncation.
    tag = f"_{sha256_hex(cleaned.encode('utf-8'))[:8]}"
    tag_bytes = tag.encode("utf-8")
    suffix = PurePosixPath(cleaned).suffix
    suffix_bytes = suffix.encode("utf-8")
    if suffix and (len(suffix_bytes) + len(tag_bytes)) < max_utf8_bytes:
        stem = cleaned[: -len(suffix)]
        budget = max_utf8_bytes - len(suffix_bytes) - len(tag_bytes)
        trimmed_stem = stem.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip()
        if trimmed_stem and trimmed_stem not in {".", ".."}:
            return f"{trimmed_stem}{tag}{suffix}"
    budget = max(0, max_utf8_bytes - len(tag_bytes))
    trimmed = cleaned.encode("utf-8")[:budget].decode("utf-8", errors="ignore").strip()
    if not trimmed or trimmed in {".", ".."}:
        return fallback
    return f"{trimmed}{tag}"


@runtime_checkable
class StagingStoreProtocol(Protocol):
    """Host-pluggable Tier-2 staging store (in-memory/S3 or database+S3 repository)."""

    def put_staging(
        self,
        *,
        tenant_id: str,
        session_id: str,
        filename: str,
        data: bytes,
        media_type: str | None = None,
        source: str = "upload",
        ttl_seconds: int | None = None,
        now: datetime | None = None,
    ) -> tuple[FileAttachment, bool]: ...

    def read_staging_bytes(self, artifact_id: UUID) -> bytes: ...


@runtime_checkable
class BlobBackend(Protocol):
    """Minimal object-storage protocol (S3/MinIO or in-memory)."""

    def exists(self, key: str) -> bool: ...

    def put_bytes(self, key: str, data: bytes, *, content_type: str) -> None: ...

    def get_bytes(self, key: str) -> bytes: ...

    def delete(self, key: str) -> None: ...

    def list_keys(self, prefix: str = "") -> list[str]: ...


class MemoryBlobBackend:
    """In-memory object store for fast deterministic unit tests."""

    def __init__(self) -> None:
        self._objects: dict[str, tuple[bytes, str]] = {}
        self.put_count: int = 0
        self.dedup_skip_count: int = 0

    def exists(self, key: str) -> bool:
        return key in self._objects

    def put_bytes(self, key: str, data: bytes, *, content_type: str) -> None:
        self._objects[key] = (bytes(data), content_type)
        self.put_count += 1

    def get_bytes(self, key: str) -> bytes:
        if key not in self._objects:
            raise FileNotFoundError(key)
        return self._objects[key][0]

    def delete(self, key: str) -> None:
        self._objects.pop(key, None)

    def list_keys(self, prefix: str = "") -> list[str]:
        return sorted(k for k in self._objects if k.startswith(prefix))


class S3BlobBackend:
    """S3 / MinIO backend using boto3 with explicit bucket scoping."""

    def __init__(
        self,
        *,
        bucket: str,
        endpoint_url: str | None,
        access_key_id: str,
        secret_access_key: str,
        region_name: str = "us-east-1",
    ) -> None:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import ClientError

        self._client_error = ClientError
        self.bucket = bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            region_name=region_name,
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            config=Config(
                connect_timeout=5,
                read_timeout=30,
                retries={"max_attempts": 2},
                s3={"addressing_style": "path"},
            ),
        )
        self.put_count: int = 0

    def ensure_bucket(self) -> None:
        try:
            self.client.head_bucket(Bucket=self.bucket)
        except self._client_error:
            self.client.create_bucket(Bucket=self.bucket)

    def exists(self, key: str) -> bool:
        try:
            self.client.head_object(Bucket=self.bucket, Key=key)
            return True
        except self._client_error as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return False
            raise

    def put_bytes(self, key: str, data: bytes, *, content_type: str) -> None:
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )
        self.put_count += 1

    def get_bytes(self, key: str) -> bytes:
        try:
            resp = self.client.get_object(Bucket=self.bucket, Key=key)
        except self._client_error as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey"}:
                raise FileNotFoundError(key) from exc
            raise
        body = resp["Body"]
        try:
            return body.read()
        finally:
            body.close()

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=key)

    def list_keys(self, prefix: str = "") -> list[str]:
        keys: list[str] = []
        paginator = self.client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=self.bucket, Prefix=prefix):
            for obj in page.get("Contents", ()):
                keys.append(str(obj["Key"]))
        return sorted(keys)

    def delete_bucket_and_all_objects(self) -> None:
        """Teardown helper for isolated test buckets only."""
        for key in self.list_keys():
            self.delete(key)
        self.client.delete_bucket(Bucket=self.bucket)

    def close(self) -> None:
        self.client.close()


@dataclass
class StagingRecord:
    """Logical Tier-2 session artifact row referencing a content-addressed blob."""

    artifact: FileAttachment
    tenant_id: str
    session_id: str
    created_at: datetime
    expires_at: datetime
    deleted: bool = False


@dataclass(frozen=True)
class GCReport:
    """Deterministic summary produced by ArtifactGC.sweep()."""

    swept_at: datetime
    expired_records_deleted: int
    physical_blobs_deleted: int
    physical_blobs_retained_by_live_refs: int
    business_assets_untouched: int
    deleted_blob_keys: tuple[str, ...] = ()


@dataclass
class ThreeTierArtifactStore:
    """Content-addressed Tier-2 staging store + isolated Tier-3 permanent business store."""

    backend: BlobBackend
    default_ttl_seconds: int = 30 * 24 * 3600
    max_staging_bytes: int = 50 * 1024 * 1024
    staging_records: dict[UUID, StagingRecord] = field(default_factory=dict)
    business_assets: dict[str, BusinessAssetRef] = field(default_factory=dict)
    dedup_hits: int = 0
    physical_uploads: int = 0
    pending_blob_deletions: set[str] = field(default_factory=set)
    _lock: threading.RLock = field(default_factory=threading.RLock, init=False, repr=False)

    def _staging_blob_key(self, tenant_id: str, digest: str) -> str:
        return f"staging/{tenant_id}/blobs/{digest}"

    def _business_asset_key(
        self, tenant_id: str, asset_kind: str, asset_id: str, digest: str, suffix: str
    ) -> str:
        clean_suffix = suffix if suffix.startswith(".") else f".{suffix}" if suffix else ""
        return f"business/{tenant_id}/{asset_kind}/{asset_id}/{digest}{clean_suffix}"

    def put_staging(
        self,
        *,
        tenant_id: str,
        session_id: str,
        filename: str,
        data: bytes,
        media_type: str | None = None,
        source: str = "upload",
        ttl_seconds: int | None = None,
        now: datetime | None = None,
    ) -> tuple[FileAttachment, bool]:
        """Store a Tier-2 staging file with SHA-256 content-addressed dedup.

        Returns ``(FileAttachment, deduplicated)``.
        """
        if not data:
            raise InvalidInputError("empty_file", "File payload cannot be empty")
        if len(data) > self.max_staging_bytes:
            raise PayloadTooLargeError(
                "file_too_large",
                f"File exceeds staging limit ({len(data)} > {self.max_staging_bytes} bytes)",
            )
        clean_name = sanitize_filename(filename)
        resolved_type = (
            media_type or mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
        )
        digest = sha256_hex(data)
        key = self._staging_blob_key(tenant_id, digest)

        with self._lock:
            deduplicated = self.backend.exists(key)
            if deduplicated:
                self.dedup_hits += 1
            else:
                self.backend.put_bytes(key, data, content_type=resolved_type)
                self.physical_uploads += 1
            self.pending_blob_deletions.discard(key)

            ts = now or datetime.now(UTC)
            ttl = self.default_ttl_seconds if ttl_seconds is None else ttl_seconds
            expires_at = ts + timedelta(seconds=ttl)
            artifact = FileAttachment(
                artifact_id=uuid4(),
                filename=clean_name,
                media_type=resolved_type,
                sha256=digest,
                byte_size=len(data),
                object_key=key,
                tier=StorageTier.SESSION_STAGING,
                source=source,
                expires_at=expires_at,
            )
            self.staging_records[artifact.artifact_id] = StagingRecord(
                artifact=artifact,
                tenant_id=tenant_id,
                session_id=session_id,
                created_at=ts,
                expires_at=expires_at,
            )
            return artifact, deduplicated

    def read_staging_bytes(self, artifact_id: UUID) -> bytes:
        with self._lock:
            rec = self.staging_records.get(artifact_id)
            if rec is None or rec.deleted:
                raise FileNotFoundError(f"Staging artifact not found: {artifact_id}")
            return self.backend.get_bytes(rec.artifact.object_key)

    def put_business_asset(
        self,
        *,
        tenant_id: str,
        asset_kind: str,
        asset_id: str,
        data: bytes,
        content_type: str,
        suffix: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> BusinessAssetRef:
        """Persist an immutable Tier-3 permanent business asset decoupled from session TTL."""
        digest = sha256_hex(data)
        key = self._business_asset_key(tenant_id, asset_kind, asset_id, digest, suffix)
        if not self.backend.exists(key):
            self.backend.put_bytes(key, data, content_type=content_type)
        ref = BusinessAssetRef(
            asset_id=asset_id,
            asset_kind=asset_kind,
            object_key=key,
            sha256=digest,
            byte_size=len(data),
            metadata=dict(metadata or {}),
        )
        self.business_assets[asset_id] = ref
        return ref

    def read_business_bytes(self, asset_id: str) -> bytes:
        ref = self.business_assets.get(asset_id)
        if ref is None:
            raise FileNotFoundError(f"Business asset not found: {asset_id}")
        return self.backend.get_bytes(ref.object_key)

    def expire_session_staging(self, session_id: str, *, before: datetime | None = None) -> int:
        """Mark all Tier-2 staging rows of a session as expired (for session delete / GC tests)."""
        ts = before or (datetime.now(UTC) - timedelta(seconds=1))
        count = 0
        with self._lock:
            for rec in self.staging_records.values():
                if rec.session_id == session_id and not rec.deleted:
                    rec.expires_at = ts
                    count += 1
        return count


class MemoryStagingStore(ThreeTierArtifactStore):
    """Convenience in-memory three-tier staging store requiring zero boilerplate."""

    def __init__(
        self,
        *,
        default_ttl_seconds: int = 30 * 24 * 3600,
        max_staging_bytes: int = 50 * 1024 * 1024,
    ) -> None:
        super().__init__(
            backend=MemoryBlobBackend(),
            default_ttl_seconds=default_ttl_seconds,
            max_staging_bytes=max_staging_bytes,
        )


class ArtifactGC:
    """Deterministic Tier-2 TTL garbage collector that NEVER touches Tier-3 business assets."""

    def __init__(self, store: ThreeTierArtifactStore) -> None:
        self.store = store

    def sweep(self, *, now: datetime | None = None) -> GCReport:
        cutoff = now or datetime.now(UTC)
        expired_ids: list[UUID] = []
        candidate_keys: set[str] = set()
        deleted_blob_keys: list[str] = []
        retained = 0

        with self.store._lock:
            for artifact_id, rec in self.store.staging_records.items():
                if rec.deleted:
                    continue
                if rec.expires_at <= cutoff:
                    rec.deleted = True
                    expired_ids.append(artifact_id)
                    candidate_keys.add(rec.artifact.object_key)

            # Retry any previously failed physical blob deletions alongside new candidates.
            candidate_keys.update(self.store.pending_blob_deletions)

            live_ref_keys: set[str] = {
                rec.artifact.object_key
                for rec in self.store.staging_records.values()
                if not rec.deleted
            }

            for key in sorted(candidate_keys):
                if not key.startswith("staging/"):
                    self.store.pending_blob_deletions.discard(key)
                    continue
                if key in live_ref_keys:
                    self.store.pending_blob_deletions.discard(key)
                    retained += 1
                    continue
                self.store.pending_blob_deletions.add(key)

            for key in sorted(list(self.store.pending_blob_deletions)):
                self.store.backend.delete(key)
                self.store.pending_blob_deletions.discard(key)
                deleted_blob_keys.append(key)

            business_untouched = len(self.store.business_assets)

        return GCReport(
            swept_at=cutoff,
            expired_records_deleted=len(expired_ids),
            physical_blobs_deleted=len(deleted_blob_keys),
            physical_blobs_retained_by_live_refs=retained,
            business_assets_untouched=business_untouched,
            deleted_blob_keys=tuple(deleted_blob_keys),
        )
