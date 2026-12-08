"""Core immutable contracts for foliorun.chat (zero host-app dependencies)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ScopeKind(StrEnum):
    """Server-bound authorization scope granularity."""

    PROJECT = "project"
    USER = "user"
    ADMIN = "admin"


class ExecutionScope(BaseModel):
    """Immutable server-bound execution scope (never exposed in model tool schemas)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: ScopeKind
    tenant_id: str = Field(min_length=1, max_length=128)
    user_id: str = Field(min_length=1, max_length=128)
    project_id: str | None = Field(default=None, max_length=128)
    company_id: str | None = Field(default=None, max_length=128)
    session_id: str | None = Field(default=None, max_length=128)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _validate_scope_bindings(self) -> ExecutionScope:
        if self.kind == ScopeKind.PROJECT and not (self.project_id and self.project_id.strip()):
            raise ValueError("project_id is required when scope kind is 'project'")
        return self

    @property
    def scope_key(self) -> str:
        """Stable server-side isolation key derived from bound scope identifiers."""
        if self.kind == ScopeKind.PROJECT:
            return f"project:{self.tenant_id}:{self.project_id}"
        if self.kind == ScopeKind.ADMIN:
            return f"admin:{self.tenant_id}:{self.user_id}"
        return f"user:{self.tenant_id}:{self.user_id}"


class Lane(StrEnum):
    """Execution lane selected by ExecutionRouter for a single chat turn."""

    FAST = "fast"
    SANDBOX = "sandbox"


class StorageTier(StrEnum):
    """Three-tier artifact lifecycle model."""

    EPHEMERAL_WORK = "ephemeral_work"
    SESSION_STAGING = "session_staging"
    BUSINESS_PERMANENT = "business_permanent"


class FileAttachment(BaseModel):
    """Reference to an uploaded or explicitly promoted Tier-2 session artifact."""

    model_config = ConfigDict(frozen=True)

    artifact_id: UUID = Field(default_factory=uuid4)
    filename: str = Field(min_length=1, max_length=255)
    media_type: str = Field(default="application/octet-stream", max_length=128)
    sha256: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(ge=0)
    object_key: str = Field(min_length=1, max_length=512)
    tier: StorageTier = StorageTier.SESSION_STAGING
    source: str = Field(default="upload", max_length=64)
    expires_at: datetime | None = None


class BusinessAssetRef(BaseModel):
    """Opaque reference returned by a plugin PromotionHook for Tier-3 permanent assets."""

    model_config = ConfigDict(frozen=True)

    asset_id: str = Field(min_length=1, max_length=128)
    asset_kind: str = Field(min_length=1, max_length=64)
    object_key: str = Field(min_length=1, max_length=512)
    sha256: str = Field(min_length=64, max_length=64)
    byte_size: int = Field(ge=0)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SandboxLimits(BaseModel):
    """Hard resource, network, archive-extraction, and output promotion ceilings."""

    model_config = ConfigDict(frozen=True)

    cpu: str = "1"
    memory: str = "512Mi"
    container_ttl_seconds: int = Field(default=300, ge=30, le=1800)
    ready_timeout_seconds: int = Field(default=60, ge=10, le=300)
    command_timeout_seconds: int = Field(default=45, ge=5, le=300)
    max_input_files: int = Field(default=5, ge=1, le=20)
    max_input_file_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)
    max_output_file_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    max_output_files: int = Field(default=10, ge=1, le=50)
    max_sync_back_total_bytes: int = Field(default=50 * 1024 * 1024, ge=1024)
    max_zip_entries: int = Field(default=200, ge=1, le=5000)
    max_zip_uncompressed_bytes: int = Field(default=150 * 1024 * 1024, ge=1024)
    max_zip_compression_ratio: float = Field(default=100.0, ge=1.0)
    max_stdout_chars: int = Field(default=12_000, ge=256)
    network_egress: bool = False
    cap_drop_all: bool = True


class SandboxTelemetry(BaseModel):
    """Measured execution timings and container lifecycle audit for a turn."""

    lane: Lane
    sandbox_created: bool = False
    sandbox_id: str | None = None
    cold_start_ms: float = 0.0
    upload_ms: float = 0.0
    extract_ms: float = 0.0
    agent_ms: float = 0.0
    promote_ms: float = 0.0
    cleanup_ms: float = 0.0
    total_ms: float = 0.0
    sandbox_killed: bool = False
    cleanup_error: str | None = None
    work_files_written_to_storage: int = 0
    promoted_output_count: int = 0


@dataclass
class TurnContext:
    """Per-turn execution context passed to plugins, providers, tools, and hooks."""

    tenant_id: str
    user_id: str
    session_id: str
    run_id: str = field(default_factory=lambda: uuid4().hex)
    message: str = ""
    attachments: list[FileAttachment] = field(default_factory=list)
    available_staging_files: list[FileAttachment] = field(default_factory=list)
    promoted_artifacts: list[FileAttachment] = field(default_factory=list)
    business_assets: list[BusinessAssetRef] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    scope: ExecutionScope | None = None

    @property
    def effective_scope(self) -> ExecutionScope:
        """Return explicit ExecutionScope or derive a default USER scope."""
        if self.scope is not None:
            return self.scope
        return ExecutionScope(
            kind=ScopeKind.USER,
            tenant_id=self.tenant_id,
            user_id=self.user_id,
            session_id=self.session_id,
        )


@dataclass
class TurnResult:
    """Completed chat turn output across both Fast Lane and Durable Sandbox Lane."""

    run_id: str
    lane: Lane
    reply: str
    telemetry: SandboxTelemetry
    promoted_artifacts: tuple[FileAttachment, ...] = ()
    business_assets: tuple[BusinessAssetRef, ...] = ()
    plugin_result: Any = None
    events: tuple[Any, ...] = ()
    messages: tuple[Any, ...] = ()
