"""Unified three-partition Copy-on-Write VFS (/project RO, /skills RO, /work RW + /work/.base)."""

from __future__ import annotations

import hashlib
import inspect
import mimetypes
import os
import shutil
import stat
import tempfile
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import uuid4

from ..chat.contracts import ExecutionScope
from .errors import WorkspaceAccessError

PARTITION_ROOTS = ("/project", "/skills", "/work")
WORK_BASE_ROOT = "/work/.base"

HOST_SKILL_STUB_HEADER = "[HOST-EXECUTED SKILL — SOURCE READ DISABLED]"
HOST_SKILL_REFERENCE_HEADER = "[HOST-EXECUTED SKILL — READ-ONLY REFERENCE]"

_UNSET: Any = object()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def normalize_vfs_path(path: str, *, allow_root: bool = False) -> str:
    """Validate and canonicalize a logical POSIX path inside the three-partition VFS."""
    if not isinstance(path, str) or not path.strip():
        raise WorkspaceAccessError("invalid_vfs_path", "Path must be a non-empty string")
    raw = path.strip()
    if "\x00" in raw or "\\" in raw or any(ord(ch) < 32 for ch in raw):
        raise WorkspaceAccessError("invalid_vfs_path", "Path contains forbidden control characters")
    if not raw.startswith("/"):
        raise WorkspaceAccessError("invalid_vfs_path", "Path must be an absolute POSIX path")
    parsed = PurePosixPath(raw)
    if ".." in parsed.parts:
        raise WorkspaceAccessError("path_traversal", "Path traversal '..' is forbidden")
    normalized = str(parsed)
    if normalized == "/":
        if allow_root:
            return "/"
        raise WorkspaceAccessError("invalid_vfs_path", "Root '/' is not a valid file target")
    top = f"/{parsed.parts[1]}"
    if top not in PARTITION_ROOTS:
        raise WorkspaceAccessError(
            "invalid_partition",
            f"Path must be inside {', '.join(PARTITION_ROOTS)}",
        )
    return normalized


def is_work_base_path(path: str) -> bool:
    """Return True if ``path`` refers to ``/work/.base`` or anything beneath it."""
    norm = normalize_vfs_path(path, allow_root=True)
    return norm == WORK_BASE_ROOT or norm.startswith(f"{WORK_BASE_ROOT}/")


@dataclass(frozen=True)
class MountEntry:
    """Metadata for a file or directory projected into the unified VFS."""

    path: str
    kind: Literal["file", "dir"] = "file"
    size: int = 0
    description: str = ""
    read_only: bool = True
    media_type: str = "application/octet-stream"
    sha256: str | None = None


@runtime_checkable
class ReadOnlyMount(Protocol):
    """Lazy read-only projection protocol for /project (or /skills) mounts.

    Implementations list metadata on demand and load file bytes ONLY when ``read_bytes``
    is explicitly called, avoiding eager database dumps to disk.
    """

    def list_entries(
        self, path: str = "/project"
    ) -> Sequence[MountEntry] | Awaitable[Sequence[MountEntry]]: ...

    def read_bytes(self, path: str) -> bytes | Awaitable[bytes]: ...


ProjectMount = ReadOnlyMount


def _extract_skill_description(path: str, data: bytes) -> str:
    if not path.endswith("/SKILL.md"):
        return ""
    header = data[:4096].decode("utf-8", errors="replace")
    if header.startswith("---\n") and "\n---" in header[4:]:
        for line in header.split("---", 2)[1].splitlines():
            key, sep, val = line.partition(":")
            if sep and key.strip() == "description":
                return val.strip()[:240]
    return ""


class MemoryProjectMount:
    """In-memory lazy read-only projection for /project/... (or custom root)."""

    def __init__(
        self,
        files: Mapping[str, bytes | str] | None = None,
        *,
        descriptions: Mapping[str, str] | None = None,
        root: str = "/project",
    ) -> None:
        self.root = normalize_vfs_path(root)
        self._files: dict[str, bytes] = {}
        self._descriptions: dict[str, str] = {}
        self.read_counts: dict[str, int] = {}
        desc_map = dict(descriptions or {})
        for raw_path, body in (files or {}).items():
            full = self._canonicalize_key(raw_path)
            raw_bytes = body.encode("utf-8") if isinstance(body, str) else bytes(body)
            self._files[full] = raw_bytes
            desc = desc_map.get(raw_path) or desc_map.get(full) or ""
            self._descriptions[full] = desc

    def _canonicalize_key(self, raw_path: str) -> str:
        cleaned = raw_path if raw_path.startswith("/") else f"{self.root}/{raw_path.lstrip('/')}"
        norm = normalize_vfs_path(cleaned)
        if not (norm == self.root or norm.startswith(f"{self.root}/")):
            raise WorkspaceAccessError(
                "invalid_mount_path", f"Mount path {norm} must stay under {self.root}"
            )
        return norm

    def list_entries(self, path: str = "/project") -> tuple[MountEntry, ...]:
        norm = normalize_vfs_path(path)
        prefix = f"{norm}/"
        entries: list[MountEntry] = []
        for file_path, raw in sorted(self._files.items()):
            if file_path == norm or file_path.startswith(prefix):
                entries.append(
                    MountEntry(
                        path=file_path,
                        kind="file",
                        size=len(raw),
                        description=self._descriptions.get(file_path, ""),
                        read_only=True,
                        media_type=mimetypes.guess_type(file_path)[0] or "application/octet-stream",
                        sha256=sha256_bytes(raw),
                    )
                )
        return tuple(entries)

    def read_bytes(self, path: str) -> bytes:
        norm = normalize_vfs_path(path)
        if norm not in self._files:
            raise FileNotFoundError(norm)
        self.read_counts[norm] = self.read_counts.get(norm, 0) + 1
        return self._files[norm]


class DirectoryReadOnlyMount:
    """Lazy read-only projection backed by a local host directory (symlink-safe)."""

    def __init__(self, directory: Path | str, *, root: str = "/project") -> None:
        self.base_dir = Path(directory).resolve()
        self.root = normalize_vfs_path(root)
        self.read_counts: dict[str, int] = {}

    def _resolve_local(self, vfs_path: str) -> Path:
        norm = normalize_vfs_path(vfs_path)
        if norm == self.root:
            return self.base_dir
        if not norm.startswith(f"{self.root}/"):
            raise WorkspaceAccessError("invalid_mount_path", f"Path {norm} outside {self.root}")
        rel = norm[len(self.root) + 1 :]
        candidate = self.base_dir / rel
        # Check every component for symlinks before resolving.
        cur = self.base_dir
        for part in PurePosixPath(rel).parts:
            cur = cur / part
            if cur.is_symlink():
                raise WorkspaceAccessError("symlink_forbidden", f"Symlink not allowed: {norm}")
        resolved = candidate.resolve()
        if not resolved.is_relative_to(self.base_dir):
            raise WorkspaceAccessError("path_traversal", f"Path escapes mount root: {norm}")
        return resolved

    def list_entries(self, path: str = "/project") -> tuple[MountEntry, ...]:
        local = self._resolve_local(path)
        if not local.exists():
            return ()
        entries: list[MountEntry] = []
        if local.is_file():
            norm = normalize_vfs_path(path)
            st = local.stat()
            entries.append(
                MountEntry(
                    path=norm,
                    kind="file",
                    size=st.st_size,
                    read_only=True,
                    media_type=mimetypes.guess_type(norm)[0] or "application/octet-stream",
                )
            )
            return tuple(entries)
        for dp, dirnames, filenames in os.walk(local, followlinks=False):
            # Prune symlink directories
            dirnames[:] = [d for d in sorted(dirnames) if not (Path(dp) / d).is_symlink()]
            for fn in sorted(filenames):
                fp = Path(dp) / fn
                if fp.is_symlink() or not fp.is_file():
                    continue
                rel = fp.relative_to(self.base_dir).as_posix()
                vfs_p = f"{self.root}/{rel}"
                st = fp.stat()
                entries.append(
                    MountEntry(
                        path=vfs_p,
                        kind="file",
                        size=st.st_size,
                        read_only=True,
                        media_type=mimetypes.guess_type(vfs_p)[0] or "application/octet-stream",
                    )
                )
        return tuple(entries)

    def read_bytes(self, path: str) -> bytes:
        local = self._resolve_local(path)
        if not local.is_file():
            raise FileNotFoundError(path)
        norm = normalize_vfs_path(path)
        self.read_counts[norm] = self.read_counts.get(norm, 0) + 1
        return local.read_bytes()


def render_host_skill_stub(
    path: str,
    *,
    description: str = "",
    usage_hint: str = "",
) -> str:
    """Render the default read-only stub when ``allow_source_read=False``."""
    lines = [
        f"# {HOST_SKILL_STUB_HEADER}",
        "# Execution environment: HOST APPLICATION PROCESS (NOT inside the isolated sandbox).",
        "# Source code reading is disabled by host policy (allow_source_read=False).",
        f'# Invoke via: run(mode="skill", script="{path}", args={{...}})',
    ]
    if description.strip():
        lines.append(f"# Description: {description.strip()}")
    if usage_hint.strip():
        lines.append(f"# Usage: {usage_hint.strip()}")
    return "\n".join(lines) + "\n"


def render_host_skill_reference(
    path: str,
    source: str,
    *,
    description: str = "",
    usage_hint: str = "",
) -> str:
    """Wrap readable host skill source with a mandatory unbypassable environment header."""
    lines = [
        "# =============================================================================",
        f"# {HOST_SKILL_REFERENCE_HEADER}",
        "# Execution environment: HOST APPLICATION PROCESS (NOT inside your sandbox container).",
        "# This skill runs on the host and may use host-only modules or server-bound context.",
        "# Do NOT execute or import this file directly via sandbox python/bash.",
        f'# Trigger ONLY via: run(mode="skill", script="{path}", args={{...}})',
        "# Source below is read-only reference so you can understand its logic before writing",
        "# your own sandbox script.",
    ]
    if description.strip():
        lines.append(f"# Description: {description.strip()}")
    if usage_hint.strip():
        lines.append(f"# Usage: {usage_hint.strip()}")
    lines.append("# =============================================================================")
    body = source if source.endswith("\n") else f"{source}\n"
    return "\n".join(lines) + "\n\n" + body


def _resolve_handler_source_text(
    handler: HostSkillHandler,
    *,
    registered_raw_bytes: bytes | None = None,
) -> str:
    """Safely resolve readable source text for a HostSkillHandler without ever raising."""
    if handler.source_text is not None:
        return handler.source_text
    if handler.source_path is not None:
        try:
            return Path(handler.source_path).read_text(encoding="utf-8", errors="replace")
        except (OSError, TypeError, ValueError) as exc:
            return (
                "# [Source unavailable: could not read configured source_path "
                f"({type(exc).__name__}).]\n"
            )
    if registered_raw_bytes is not None:
        return registered_raw_bytes.decode("utf-8", errors="replace")
    try:
        return inspect.getsource(handler.handler)
    except (OSError, TypeError, ValueError):
        return (
            "# [Source unavailable: callable source cannot be inspected dynamically "
            "(e.g. built-in, C extension, or runtime-generated function).]\n"
        )


@dataclass(frozen=True, init=False)
class HostSkillHandler:
    """Host-signed trusted built-in skill handler executed in the host process (0 containers)."""

    path: str
    handler: Callable[[Any, dict[str, Any]], Any]
    description: str
    sha256: str | None
    mutates_work: bool
    allow_source_read: bool
    source_text: str | None
    source_path: Path | str | None
    usage_hint: str
    _allow_source_read_override: bool | None

    def __init__(
        self,
        path: str,
        handler: Callable[[Any, dict[str, Any]], Any],
        *,
        description: str = "",
        sha256: str | None = None,
        mutates_work: bool = True,
        allow_source_read: Any = _UNSET,
        source_text: str | None = None,
        source_path: Path | str | None = None,
        usage_hint: str = "",
    ) -> None:
        norm = normalize_vfs_path(path)
        parts = PurePosixPath(norm).parts
        if len(parts) < 4 or parts[1] != "skills":
            raise WorkspaceAccessError(
                "invalid_skill_path",
                f"Skill handler path must be under /skills/<skill-name>/...: {path}",
            )
        override = None if allow_source_read is _UNSET else bool(allow_source_read)
        effective_flag = False if override is None else override
        object.__setattr__(self, "path", norm)
        object.__setattr__(self, "handler", handler)
        object.__setattr__(self, "description", description)
        object.__setattr__(self, "sha256", sha256)
        object.__setattr__(self, "mutates_work", mutates_work)
        object.__setattr__(self, "allow_source_read", effective_flag)
        object.__setattr__(self, "source_text", source_text)
        object.__setattr__(self, "source_path", source_path)
        object.__setattr__(self, "usage_hint", usage_hint)
        object.__setattr__(self, "_allow_source_read_override", override)


class SkillMount:
    """Read-only /skills/... mount holding SKILL.md docs, helper modules, and signed handlers."""

    def __init__(
        self,
        files: Mapping[str, bytes | str] | None = None,
        handlers: Sequence[HostSkillHandler] = (),
        *,
        descriptions: Mapping[str, str] | None = None,
        default_allow_source_read: bool = False,
    ) -> None:
        self.default_allow_source_read = bool(default_allow_source_read)
        self._files: dict[str, bytes] = {}
        self._signature_sources: dict[str, bytes] = {}
        self._handler_allow_source_read: dict[str, bool] = {}
        self._descriptions: dict[str, str] = {}
        self._handlers: dict[str, HostSkillHandler] = {}
        desc_map = dict(descriptions or {})
        for raw_path, body in (files or {}).items():
            self.register_file(
                raw_path,
                body,
                description=desc_map.get(raw_path, ""),
            )
        for h in handlers:
            self.register_handler(h)

    @staticmethod
    def _canonicalize_skill_path(raw_path: str) -> str:
        cleaned = raw_path if raw_path.startswith("/") else f"/skills/{raw_path.lstrip('/')}"
        norm = normalize_vfs_path(cleaned)
        if not norm.startswith("/skills/"):
            raise WorkspaceAccessError("invalid_skill_path", "Skill path must be under /skills/")
        return norm

    def _render_handler_view(self, handler: HostSkillHandler, *, allow_source_read: bool) -> bytes:
        if not allow_source_read:
            return render_host_skill_stub(
                handler.path,
                description=handler.description,
                usage_hint=handler.usage_hint,
            ).encode("utf-8")
        source = _resolve_handler_source_text(
            handler, registered_raw_bytes=self._signature_sources.get(handler.path)
        )
        return render_host_skill_reference(
            handler.path,
            source,
            description=handler.description,
            usage_hint=handler.usage_hint,
        ).encode("utf-8")

    def register_file(
        self,
        path: str,
        content: bytes | str,
        *,
        description: str = "",
    ) -> str:
        norm = self._canonicalize_skill_path(path)
        raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        if norm in self._handlers:
            self._signature_sources[norm] = raw
            handler = self._handlers[norm]
            allow = self._handler_allow_source_read.get(norm, self.default_allow_source_read)
            self._files[norm] = self._render_handler_view(handler, allow_source_read=allow)
            if description:
                self._descriptions[norm] = description
            return norm
        self._files[norm] = raw
        self._descriptions[norm] = description or _extract_skill_description(norm, raw)
        return norm

    def register_directory(self, skill_name: str, local_dir: Path | str) -> list[str]:
        base = Path(local_dir).resolve()
        registered: list[str] = []
        for dp, dirnames, filenames in os.walk(base, followlinks=False):
            dirnames[:] = [d for d in sorted(dirnames) if not (Path(dp) / d).is_symlink()]
            for fn in sorted(filenames):
                fp = Path(dp) / fn
                if fp.is_symlink() or not fp.is_file():
                    continue
                rel = fp.relative_to(base).as_posix()
                registered.append(
                    self.register_file(f"/skills/{skill_name}/{rel}", fp.read_bytes())
                )
        return registered

    def register_handler(
        self,
        handler: HostSkillHandler,
        *,
        allow_source_read: bool | None = None,
    ) -> None:
        if (
            handler.path not in self._handlers
            and handler.path in self._files
            and handler.path not in self._signature_sources
        ):
            # Preserve pre-registered raw bytes for SHA-256 verification before rendering
            # the model-visible stub or header-prefixed reference view.
            self._signature_sources[handler.path] = self._files[handler.path]

        if allow_source_read is not None:
            effective_allow = bool(allow_source_read)
        elif handler._allow_source_read_override is not None:
            effective_allow = handler._allow_source_read_override
        else:
            effective_allow = self.default_allow_source_read

        self._handlers[handler.path] = handler
        self._handler_allow_source_read[handler.path] = effective_allow
        self._files[handler.path] = self._render_handler_view(
            handler, allow_source_read=effective_allow
        )
        if handler.description and not self._descriptions.get(handler.path):
            self._descriptions[handler.path] = handler.description

    def is_source_read_allowed(self, path: str) -> bool:
        """Return whether ``allow_source_read`` is enabled for the registered host skill."""
        norm = normalize_vfs_path(path)
        return self._handler_allow_source_read.get(norm, False)

    def get_handler(self, path: str) -> HostSkillHandler | None:
        norm = normalize_vfs_path(path)
        return self._handlers.get(norm)

    def has_file(self, path: str) -> bool:
        norm = normalize_vfs_path(path)
        return norm in self._files

    def verify_handler_signature(self, handler: HostSkillHandler) -> str:
        """Verify pinned SHA-256 against raw script bytes (independent of stub/header view)."""
        raw = self._signature_sources.get(handler.path)
        if raw is None and handler.source_text is not None:
            raw = handler.source_text.encode("utf-8")
        if raw is None and handler.source_path is not None:
            try:
                raw = Path(handler.source_path).read_bytes()
            except OSError as exc:
                if handler.sha256 is not None:
                    raise WorkspaceAccessError(
                        "skill_source_unreadable",
                        f"Cannot read source_path for pinned skill {handler.path}: {exc}",
                    ) from exc
        if raw is None:
            raw = self._files.get(handler.path)
        computed = sha256_bytes(raw) if raw is not None else sha256_bytes(handler.path.encode())
        if handler.sha256 is not None and computed != handler.sha256:
            raise WorkspaceAccessError(
                "skill_signature_mismatch",
                f"Skill {handler.path} SHA-256 mismatch: expected {handler.sha256}, got {computed}",
            )
        return computed

    def all_files(self) -> dict[str, bytes]:
        return dict(self._files)

    def list_entries(self, path: str = "/skills") -> tuple[MountEntry, ...]:
        norm = normalize_vfs_path(path)
        prefix = f"{norm}/"
        entries: list[MountEntry] = []
        for file_path, raw in sorted(self._files.items()):
            if file_path == norm or file_path.startswith(prefix):
                entries.append(
                    MountEntry(
                        path=file_path,
                        kind="file",
                        size=len(raw),
                        description=self._descriptions.get(file_path, ""),
                        read_only=True,
                        media_type=mimetypes.guess_type(file_path)[0] or "application/octet-stream",
                        sha256=sha256_bytes(raw),
                    )
                )
        return tuple(entries)

    def read_bytes(self, path: str) -> bytes:
        norm = normalize_vfs_path(path)
        if norm not in self._files:
            raise FileNotFoundError(norm)
        return self._files[norm]


@dataclass(frozen=True)
class WorkDiff:
    """Comparison between live /work/ copy and immutable /work/.base/ snapshot."""

    added: tuple[str, ...] = ()
    modified: tuple[str, ...] = ()
    deleted: tuple[str, ...] = ()
    unchanged: tuple[str, ...] = ()

    @property
    def has_changes(self) -> bool:
        return bool(self.added or self.modified or self.deleted)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _chmod_tree_writable(root: Path) -> None:
    """Restore owner write bits strictly during temporary directory teardown."""
    if not root.exists():
        return
    for dp, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        for fn in filenames:
            fp = Path(dp) / fn
            if not fp.is_symlink():
                try:
                    os.chmod(fp, stat.S_IRUSR | stat.S_IWUSR)
                except OSError:
                    pass
        for dn in dirnames:
            dp_sub = Path(dp) / dn
            if not dp_sub.is_symlink():
                try:
                    os.chmod(dp_sub, stat.S_IRWXU)
                except OSError:
                    pass
    try:
        os.chmod(root, stat.S_IRWXU)
    except OSError:
        pass


class WorkspaceVFS:
    """Single logical POSIX path space unifying /project (RO), /skills (RO), and /work (CoW RW).

    - ``/project/...``: lazy read-only projection backed by ``ReadOnlyMount``.
    - ``/skills/...``: read-only skills, shared helpers, and host-signed handlers.
    - ``/work/...``: isolated host Copy-on-Write working directory with immutable
      ``/work/.base/...`` baseline snapshot for diffing, rollback, and atomic commit.
    """

    def __init__(
        self,
        *,
        project_mount: ReadOnlyMount | None = None,
        skill_mount: SkillMount | None = None,
        scope: ExecutionScope | None = None,
        work_dir: Path | str | None = None,
        initial_work_files: Mapping[str, bytes | str] | None = None,
    ) -> None:
        self.project_mount: ReadOnlyMount = project_mount or MemoryProjectMount()
        self.skill_mount: SkillMount = skill_mount or SkillMount()
        self.scope = scope
        self._owns_work_dir = work_dir is None
        if work_dir is None:
            self._tmp_dir = Path(tempfile.mkdtemp(prefix="foliorun-work-")).resolve()
            self.work_dir = self._tmp_dir
        else:
            self._tmp_dir = None
            self.work_dir = Path(work_dir).resolve()
            self.work_dir.mkdir(parents=True, exist_ok=True)
        self.base_dir = self.work_dir / ".base"
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._base_hashes: dict[str, str] = {}
        self._active_temp_paths: set[Path] = set()
        self._closed = False
        if initial_work_files:
            self.seed_work(initial_work_files)

    def _work_rel(self, path: str, *, allow_base: bool = False) -> str:
        cleaned = path if path.startswith("/") else f"/work/{path.lstrip('/')}"
        norm = normalize_vfs_path(cleaned)
        if not norm.startswith("/work/"):
            raise WorkspaceAccessError("read_only_mount", f"Cannot mutate non-/work path: {norm}")
        if not allow_base and is_work_base_path(norm):
            raise WorkspaceAccessError(
                "base_snapshot_immutable", f"Baseline snapshot {norm} is immutable"
            )
        return norm[len("/work/") :]

    def _resolve_work_host_path(self, rel: str) -> Path:
        parts = PurePosixPath(rel).parts
        if not parts or ".." in parts:
            raise WorkspaceAccessError("path_traversal", f"Unsafe relative work path: {rel}")
        cur = self.work_dir
        for part in parts:
            cur = cur / part
            if cur.is_symlink():
                raise WorkspaceAccessError(
                    "symlink_forbidden", f"Symlink forbidden in /work: {rel}"
                )
        resolved = cur.resolve()
        if not resolved.is_relative_to(self.work_dir):
            raise WorkspaceAccessError("path_traversal", f"Work path escapes root: {rel}")
        return resolved

    def _check_path_prefix_conflicts(self, rel_paths: Sequence[str]) -> None:
        """Reject batches where any path is a directory ancestor of another path."""
        rel_set = set(rel_paths)
        for rel in rel_set:
            for parent in PurePosixPath(rel).parents:
                parent_str = parent.as_posix()
                if parent_str != "." and parent_str in rel_set:
                    raise WorkspaceAccessError(
                        "path_conflict",
                        f"Conflicting file and directory paths: /work/{parent_str} vs /work/{rel}",
                    )

    def _prune_empty_work_dirs(self) -> None:
        """Remove empty directories under /work/ (never removing /work itself or /work/.base)."""
        for dp, dirnames, filenames in os.walk(self.work_dir, topdown=False, followlinks=False):
            dp_path = Path(dp)
            if dp_path == self.work_dir or dp_path == self.base_dir:
                continue
            if dp_path.is_relative_to(self.base_dir):
                continue
            try:
                if not any(dp_path.iterdir()):
                    dp_path.rmdir()
            except OSError:
                pass

    def _validate_single_file_target(self, root: Path, rel: str, *, error_code: str) -> None:
        """Reject file<->directory conflicts without deleting any existing files."""
        parts = PurePosixPath(rel).parts
        cur = root
        for part in parts[:-1]:
            cur = cur / part
            if cur.is_symlink():
                raise WorkspaceAccessError("symlink_forbidden", f"Symlink forbidden: {rel}")
            if cur.exists() and not cur.is_dir():
                raise WorkspaceAccessError(
                    error_code, f"Ancestor path is a regular file, not a directory: {rel}"
                )
        target = cur / parts[-1]
        if target.is_symlink():
            raise WorkspaceAccessError("symlink_forbidden", f"Symlink forbidden: {rel}")
        if target.is_dir():
            raise WorkspaceAccessError(error_code, f"Target path is an existing directory: {rel}")

    def seed_work(self, files: Mapping[str, bytes | str]) -> list[str]:
        """Seed initial working files into /work/ and record immutable /work/.base/ snapshots."""
        # Pre-validate the ENTIRE batch against both /work and /work/.base before writing anything.
        prepared: list[tuple[str, bytes]] = []
        seen_rels: set[str] = set()
        for raw_path, body in files.items():
            rel = self._work_rel(raw_path, allow_base=False)
            if rel in seen_rels:
                raise WorkspaceAccessError(
                    "duplicate_seed_path",
                    f"Duplicate normalized seed path: /work/{rel}",
                )
            seen_rels.add(rel)
            base_fp = self.base_dir / rel
            if base_fp.exists():
                raise WorkspaceAccessError(
                    "base_snapshot_immutable",
                    f"Baseline snapshot already exists for /work/{rel}",
                )
            self._validate_single_file_target(
                self.base_dir, rel, error_code="base_snapshot_immutable"
            )
            self._validate_single_file_target(self.work_dir, rel, error_code="path_conflict")
            self._resolve_work_host_path(rel)
            data = body.encode("utf-8") if isinstance(body, str) else bytes(body)
            prepared.append((rel, data))
        self._check_path_prefix_conflicts([rel for rel, _ in prepared])

        seeded: list[str] = []
        for rel, data in prepared:
            work_fp = self._resolve_work_host_path(rel)
            work_fp.parent.mkdir(parents=True, exist_ok=True)
            work_fp.write_bytes(data)

            base_fp = self.base_dir / rel
            base_fp.parent.mkdir(parents=True, exist_ok=True)
            base_fp.write_bytes(data)
            try:
                os.chmod(base_fp, 0o444)
            except OSError:
                pass
            vfs_path = f"/work/{rel}"
            self._base_hashes[vfs_path] = sha256_bytes(data)
            seeded.append(vfs_path)
        return seeded

    def work_host_path(self, path: str, *, for_write: bool = False) -> Path:
        """Return the host Path corresponding to a ``/work/...`` virtual path."""
        rel = self._work_rel(path, allow_base=not for_write)
        return self._resolve_work_host_path(rel)

    def write_work_bytes(self, path: str, data: bytes | str) -> str:
        """Write a /work/ file (rejects RO mounts, /work/.base, and dir/file conflicts)."""
        rel = self._work_rel(path, allow_base=False)
        raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        self._validate_single_file_target(self.work_dir, rel, error_code="path_conflict")
        target = self._resolve_work_host_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        # Use a short unique temp name so long target filenames never exceed 255-byte FS limits.
        tmp = target.with_name(f".foliorun.{uuid4().hex[:12]}.tmp")
        self._active_temp_paths.add(tmp)
        try:
            tmp.write_bytes(raw)
            os.replace(tmp, target)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            self._active_temp_paths.discard(tmp)
        return f"/work/{rel}"

    def delete_work_file(self, path: str) -> bool:
        """Delete a file inside /work/ (never deletes /work/.base or read-only mounts)."""
        rel = self._work_rel(path, allow_base=False)
        target = self._resolve_work_host_path(rel)
        if target.is_file():
            target.unlink()
            return True
        return False

    def verify_base_integrity(self) -> None:
        """Verify all immutable /work/.base/ files still match their original SHA-256 hashes."""
        for vfs_path, expected_hash in self._base_hashes.items():
            rel = vfs_path[len("/work/") :]
            fp = self.base_dir / rel
            if not fp.is_file() or fp.is_symlink():
                raise WorkspaceAccessError(
                    "base_snapshot_corrupted", f"Baseline snapshot missing or symlink: {vfs_path}"
                )
            if sha256_bytes(fp.read_bytes()) != expected_hash:
                raise WorkspaceAccessError(
                    "base_snapshot_corrupted", f"Baseline snapshot hash mismatch: {vfs_path}"
                )

    def iter_work_files(self, *, include_base: bool = False) -> dict[str, bytes]:
        """Collect all regular files under /work/ (and optionally /work/.base/)."""
        out: dict[str, bytes] = {}
        for dp, dirnames, filenames in os.walk(self.work_dir, followlinks=False):
            dp_path = Path(dp)
            if not include_base and dp_path == self.work_dir and ".base" in dirnames:
                dirnames.remove(".base")
            for dn in list(dirnames):
                if (dp_path / dn).is_symlink():
                    raise WorkspaceAccessError(
                        "symlink_forbidden", f"Symlink directory in /work: {dn}"
                    )
            dirnames.sort()
            for fn in sorted(filenames):
                fp = dp_path / fn
                if fp in self._active_temp_paths:
                    continue
                if fp.is_symlink():
                    raise WorkspaceAccessError("symlink_forbidden", f"Symlink file in /work: {fn}")
                if not fp.is_file():
                    continue
                rel = fp.relative_to(self.work_dir).as_posix()
                out[f"/work/{rel}"] = fp.read_bytes()
        return out

    def iter_base_files(self) -> dict[str, bytes]:
        """Collect all immutable baseline files mapped to their /work/.base/... paths."""
        out: dict[str, bytes] = {}
        if not self.base_dir.exists():
            return out
        for dp, dirnames, filenames in os.walk(self.base_dir, followlinks=False):
            dirnames.sort()
            for fn in sorted(filenames):
                fp = Path(dp) / fn
                if fp.is_symlink() or not fp.is_file():
                    continue
                rel = fp.relative_to(self.base_dir).as_posix()
                out[f"{WORK_BASE_ROOT}/{rel}"] = fp.read_bytes()
        return out

    def work_snapshot_hashes(self) -> dict[str, str]:
        return {p: sha256_bytes(b) for p, b in self.iter_work_files(include_base=False).items()}

    def base_snapshot_hashes(self) -> dict[str, str]:
        return dict(self._base_hashes)

    def diff_from_base(self) -> WorkDiff:
        """Diff live /work/ against immutable /work/.base/ snapshot."""
        live = self.work_snapshot_hashes()
        base = self._base_hashes
        added = tuple(sorted(p for p in live if p not in base))
        deleted = tuple(sorted(p for p in base if p not in live))
        modified = tuple(sorted(p for p in live if p in base and live[p] != base[p]))
        unchanged = tuple(sorted(p for p in live if p in base and live[p] == base[p]))
        return WorkDiff(added=added, modified=modified, deleted=deleted, unchanged=unchanged)

    def reset_to_base(self, path: str | None = None, *, force: bool = False) -> list[str]:
        """Restore one file or the entire /work/ workspace back to /work/.base/."""
        self.verify_base_integrity()
        restored: list[str] = []
        if path is not None:
            rel = self._work_rel(path, allow_base=False)
            vfs_path = f"/work/{rel}"
            base_fp = self.base_dir / rel
            if not base_fp.is_file():
                raise FileNotFoundError(f"No baseline snapshot for {vfs_path}")
            raw_base = base_fp.read_bytes()

            # Check target and ancestors before mutating anything.
            parts = PurePosixPath(rel).parts
            cur = self.work_dir
            blocking_file: Path | None = None
            for part in parts[:-1]:
                cur = cur / part
                if cur.is_symlink():
                    raise WorkspaceAccessError("symlink_forbidden", f"Symlink in /work: {rel}")
                if cur.is_file():
                    blocking_file = cur
                    break

            target = self._resolve_work_host_path(rel) if blocking_file is None else None
            if target is not None and target.is_dir():
                if target == self.base_dir or target.is_relative_to(self.base_dir):
                    raise WorkspaceAccessError(
                        "base_snapshot_immutable", f"Cannot overwrite baseline: {vfs_path}"
                    )
                if any(target.iterdir()):
                    if not force:
                        raise WorkspaceAccessError(
                            "path_conflict",
                            f"Cannot restore {vfs_path}: non-empty directory exists "
                            "(pass force=True to replace)",
                        )
                    shutil.rmtree(target)
                else:
                    target.rmdir()

            # Stage restored bytes in a short unique temp file first, and preserve any
            # blocking ancestor file via a rollback backup until installation succeeds.
            staged = self.work_dir / f".foliorun.{uuid4().hex[:12]}.tmp"
            backup: Path | None = None
            self._active_temp_paths.add(staged)
            try:
                staged.write_bytes(raw_base)
                if blocking_file is not None:
                    backup = self.work_dir / f".foliorun.{uuid4().hex[:12]}.bak.tmp"
                    self._active_temp_paths.add(backup)
                    os.replace(blocking_file, backup)
                final_target = self._resolve_work_host_path(rel)
                final_target.parent.mkdir(parents=True, exist_ok=True)
                os.replace(staged, final_target)
            except BaseException:
                staged.unlink(missing_ok=True)
                if backup is not None and backup.exists() and blocking_file is not None:
                    if blocking_file.is_dir():
                        shutil.rmtree(blocking_file, ignore_errors=True)
                    os.replace(backup, blocking_file)
                raise
            else:
                if backup is not None:
                    backup.unlink(missing_ok=True)
            finally:
                self._active_temp_paths.discard(staged)
                if backup is not None:
                    self._active_temp_paths.discard(backup)
            return [vfs_path]

        # Remove all non-.base files and empty dirs first, then restore every .base file.
        for live_path in list(self.iter_work_files(include_base=False)):
            self.delete_work_file(live_path)
        self._prune_empty_work_dirs()
        for vfs_path in sorted(self._base_hashes):
            rel = vfs_path[len("/work/") :]
            self.write_work_bytes(vfs_path, (self.base_dir / rel).read_bytes())
            restored.append(vfs_path)
        return restored

    def apply_sync_back(
        self,
        synced_files: Mapping[str, bytes],
        *,
        max_file_bytes: int,
        max_total_bytes: int,
        max_files: int,
    ) -> WorkDiff:
        """Safely overwrite host /work/ with verified container /work/ files."""
        if len(synced_files) > max_files:
            raise WorkspaceAccessError(
                "sync_back_too_many_files",
                f"Synced file count {len(synced_files)} exceeds limit {max_files}",
            )
        normalized: dict[str, bytes] = {}
        total_bytes = 0
        for raw_path, raw_bytes in synced_files.items():
            norm = normalize_vfs_path(raw_path)
            if not norm.startswith("/work/") or is_work_base_path(norm):
                raise WorkspaceAccessError(
                    "sync_back_forbidden_path",
                    f"Container sync-back attempted forbidden path: {raw_path}",
                )
            data = bytes(raw_bytes)
            if len(data) > max_file_bytes:
                raise WorkspaceAccessError(
                    "sync_back_file_too_large",
                    f"Synced file {norm} ({len(data)} bytes) exceeds limit {max_file_bytes}",
                )
            total_bytes += len(data)
            if total_bytes > max_total_bytes:
                raise WorkspaceAccessError(
                    "sync_back_total_too_large",
                    f"Total sync-back bytes ({total_bytes}) exceeds limit {max_total_bytes}",
                )
            normalized[norm] = data

        self._check_path_prefix_conflicts([p[len("/work/") :] for p in normalized])

        existing = set(self.iter_work_files(include_base=False))
        for removed in sorted(existing - set(normalized)):
            self.delete_work_file(removed)
        self._prune_empty_work_dirs()
        for vfs_path, data in sorted(normalized.items()):
            self.write_work_bytes(vfs_path, data)
        self.verify_base_integrity()
        return self.diff_from_base()

    async def list_entries(self, path: str = "/") -> tuple[MountEntry, ...]:
        """List files/entries under '/', '/project', '/skills', or '/work'."""
        norm = normalize_vfs_path(path, allow_root=True)
        if norm == "/":
            return (
                MountEntry(
                    path="/project",
                    kind="dir",
                    read_only=True,
                    description="Read-only lazy project projection",
                ),
                MountEntry(
                    path="/skills",
                    kind="dir",
                    read_only=True,
                    description="Read-only skills, helpers, and signed built-in handlers",
                ),
                MountEntry(
                    path="/work",
                    kind="dir",
                    read_only=False,
                    description="Copy-on-Write working copy (with immutable /work/.base)",
                ),
            )
        if norm == "/project" or norm.startswith("/project/"):
            raw_entries = await _maybe_await(self.project_mount.list_entries(norm))
            return tuple(raw_entries)
        if norm == "/skills" or norm.startswith("/skills/"):
            return self.skill_mount.list_entries(norm)

        # /work or /work/...
        include_base = norm == WORK_BASE_ROOT or norm.startswith(f"{WORK_BASE_ROOT}/")
        all_files = self.iter_work_files(include_base=True)
        prefix = f"{norm}/"
        entries: list[MountEntry] = []
        for file_path, raw in sorted(all_files.items()):
            is_base = is_work_base_path(file_path)
            if is_base and not include_base:
                continue
            if file_path == norm or file_path.startswith(prefix):
                entries.append(
                    MountEntry(
                        path=file_path,
                        kind="file",
                        size=len(raw),
                        read_only=is_base,
                        description="Immutable baseline snapshot" if is_base else "Working copy",
                        media_type=mimetypes.guess_type(file_path)[0] or "application/octet-stream",
                        sha256=sha256_bytes(raw),
                    )
                )
        return tuple(entries)

    async def read_bytes(self, path: str) -> bytes:
        """Read raw bytes from /project (lazy), /skills, or /work (including /work/.base)."""
        norm = normalize_vfs_path(path)
        if norm.startswith("/project/"):
            return bytes(await _maybe_await(self.project_mount.read_bytes(norm)))
        if norm.startswith("/skills/"):
            return self.skill_mount.read_bytes(norm)
        if norm.startswith("/work/"):
            rel = self._work_rel(norm, allow_base=True)
            fp = self._resolve_work_host_path(rel)
            if not fp.is_file():
                raise FileNotFoundError(norm)
            return fp.read_bytes()
        raise FileNotFoundError(norm)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._owns_work_dir and self._tmp_dir is not None and self._tmp_dir.exists():
            _chmod_tree_writable(self._tmp_dir)
            shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def __enter__(self) -> WorkspaceVFS:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
