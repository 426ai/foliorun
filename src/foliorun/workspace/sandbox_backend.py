"""Lazy OpenSandbox backend for Tier-2 workspace hydration, execution, and safe sync-back."""

from __future__ import annotations

import asyncio
import json
import logging
import shlex
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import dataclass
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any, Protocol, runtime_checkable

from ..chat.contracts import ExecutionScope
from ..chat.sandbox import OpenSandboxConfig
from .errors import WorkspaceAccessError, WorkspaceSandboxError
from .vfs import WORK_BASE_ROOT, is_work_base_path, normalize_vfs_path, sha256_bytes

logger = logging.getLogger(__name__)

# Executed inside the sandbox container to inspect /work safely before downloading bytes.
# Rejects symlinks, skips /work/.base, and enforces file-count and byte ceilings.
_HARVEST_WORK_SCRIPT = r"""
import json, os, stat, sys

cfg = json.loads(sys.argv[1])
max_file_bytes = int(cfg["max_file_bytes"])
max_total_bytes = int(cfg["max_total_bytes"])
max_files = int(cfg["max_files"])

root = "/work"
base_prefix = "/work/.base"
files = []
total_bytes = 0

def fail(code, detail):
    print(json.dumps({"ok": False, "code": code, "detail": detail}, ensure_ascii=False))
    sys.exit(0)

if not os.path.isdir(root):
    print(json.dumps({"ok": True, "files": []}, ensure_ascii=False))
    sys.exit(0)

for dp, dirnames, filenames in os.walk(root, followlinks=False):
    if dp == root and ".base" in dirnames:
        dirnames.remove(".base")
    for dn in list(dirnames):
        full_d = os.path.join(dp, dn)
        if os.path.islink(full_d):
            fail("symlink_escape", f"Symlink directory forbidden in /work: {full_d}")
    dirnames.sort()
    for fn in sorted(filenames):
        full_p = os.path.join(dp, fn)
        if os.path.islink(full_p):
            fail("symlink_escape", f"Symlink file forbidden in /work: {full_p}")
        st = os.lstat(full_p)
        if not stat.S_ISREG(st.st_mode):
            continue
        real_p = os.path.realpath(full_p)
        if not real_p.startswith(os.path.realpath(root) + os.sep):
            fail("path_escape", f"Path escapes /work: {full_p}")
        if full_p == base_prefix or full_p.startswith(base_prefix + "/"):
            continue
        if st.st_size > max_file_bytes:
            fail("sync_back_file_too_large", f"{full_p} exceeds {max_file_bytes} bytes")
        total_bytes += st.st_size
        if total_bytes > max_total_bytes:
            fail("sync_back_total_too_large", f"Total /work bytes exceed {max_total_bytes}")
        files.append({"path": full_p, "size": st.st_size})
        if len(files) > max_files:
            fail("sync_back_too_many_files", f"File count exceeds {max_files}")

print(json.dumps({"ok": True, "files": files, "total_bytes": total_bytes}, ensure_ascii=False))
"""


@dataclass(frozen=True)
class SandboxExecResult:
    """Bounded result returned from a Tier-2 container Python or bash execution."""

    exit_code: int
    stdout: str
    stderr: str = ""
    timed_out: bool = False


@runtime_checkable
class WorkspaceSandboxBackend(Protocol):
    """Pluggable backend for lazy Tier-2 container lifecycle, hydration, exec, and sync-back."""

    @property
    def is_running(self) -> bool: ...

    @property
    def sandbox_id(self) -> str | None: ...

    async def start(self, *, scope: ExecutionScope | None = None) -> str: ...

    async def hydrate(
        self,
        *,
        work_files: Mapping[str, bytes],
        base_files: Mapping[str, bytes],
        skill_files: Mapping[str, bytes],
        project_files: Mapping[str, bytes],
    ) -> None: ...

    async def exec_python(
        self,
        code: str,
        *,
        timeout_seconds: int,
        max_stdout_chars: int,
    ) -> SandboxExecResult: ...

    async def exec_bash(
        self,
        command: str,
        *,
        timeout_seconds: int,
        max_stdout_chars: int,
    ) -> SandboxExecResult: ...

    async def harvest_work(
        self,
        *,
        max_file_bytes: int,
        max_total_bytes: int,
        max_files: int,
    ) -> dict[str, bytes]: ...

    async def destroy(self) -> None: ...


class OpenSandboxWorkspaceBackend:
    """Hardened OpenSandbox 0.1.16 backend with lazy creation, reuse, and cap-drop compatibility.

    Security boundaries:
    - Outbound internet denied via ``NetworkPolicy(default_action="deny")`` by default.
    - Compatible with ``--cap-drop=ALL`` containers (no ``chown`` or ``runuser`` required).
    - Read-only mounts (``/work/.base``, ``/skills``, ``/project``) uploaded with ``mode=444``.
    - Commands run strictly with ``cwd="/work"``, bounded timeouts, and bounded output.
    - Safe sync-back rejects symlinks, path escapes, and size/count budget violations.
    """

    def __init__(self, config: OpenSandboxConfig) -> None:
        self.config = config
        self._box: Any = None
        self._sandbox_id: str | None = None
        self._hydrated_ro_hashes: dict[str, str] = {}
        self._hydrated_work_hashes: dict[str, str] = {}
        self._known_work_paths: set[str] = set()
        self._locked_ro_dirs: set[str] = set()
        self.killed: bool = False

    @property
    def is_running(self) -> bool:
        return self._box is not None

    @property
    def sandbox_id(self) -> str | None:
        return self._sandbox_id

    async def start(self, *, scope: ExecutionScope | None = None) -> str:
        from opensandbox.sandbox import Sandbox

        if self._box is not None and self._sandbox_id is not None:
            return self._sandbox_id

        metadata: dict[str, str] = {"runtime": "foliorun-workspace"}
        if scope is not None:
            metadata["scope_kind"] = scope.kind.value
            metadata["tenant_id"] = scope.tenant_id
        if self.config.limits.cap_drop_all:
            metadata["cap_drop"] = "ALL"

        create_kwargs: dict[str, Any] = {
            "connection_config": self.config.build_connection_config(),
            "timeout": timedelta(seconds=self.config.limits.container_ttl_seconds),
            "ready_timeout": timedelta(seconds=self.config.limits.ready_timeout_seconds),
            "resource": {
                "cpu": self.config.limits.cpu,
                "memory": self.config.limits.memory,
            },
            "metadata": metadata,
        }
        network_policy = self.config.build_network_policy()
        if network_policy is not None:
            create_kwargs["network_policy"] = network_policy
        if self.config.extensions is not None:
            create_kwargs["extensions"] = dict(self.config.extensions)

        self._box = await Sandbox.create(self.config.image, **create_kwargs)
        self._sandbox_id = str(self._box.id)

        init_res = await self._box.commands.run(f"mkdir -p /project /skills /work {WORK_BASE_ROOT}")
        if init_res.error or init_res.exit_code not in (None, 0):
            raise WorkspaceSandboxError(
                "sandbox_init_failed", "Failed to create /project, /skills, /work directories"
            )
        return self._sandbox_id

    @staticmethod
    def _ro_ancestor_dirs(path: str) -> list[str]:
        """Return RO directories from partition root down to ``path``'s parent."""
        p = PurePosixPath(path)
        if str(p).startswith(f"{WORK_BASE_ROOT}/"):
            root = PurePosixPath(WORK_BASE_ROOT)
        elif str(p).startswith("/skills/"):
            root = PurePosixPath("/skills")
        elif str(p).startswith("/project/"):
            root = PurePosixPath("/project")
        else:
            return []
        dirs: list[str] = []
        cur = p.parent
        while cur != PurePosixPath("/"):
            dirs.append(str(cur))
            if cur == root:
                break
            cur = cur.parent
        dirs.reverse()
        return dirs

    async def hydrate(
        self,
        *,
        work_files: Mapping[str, bytes],
        base_files: Mapping[str, bytes],
        skill_files: Mapping[str, bytes],
        project_files: Mapping[str, bytes],
    ) -> None:
        from opensandbox.models.filesystem import WriteEntry

        if self._box is None:
            raise WorkspaceSandboxError("sandbox_not_running", "Sandbox container is not running")

        write_entries: list[Any] = []
        parent_dirs: set[str] = set()
        ro_paths_to_lock: list[str] = []
        ro_dirs_needed: set[str] = set()
        pending_ro_hashes: dict[str, str] = {}
        pending_work_hashes: dict[str, str] = {}

        # 1. Read-only partitions: /work/.base, /skills, /project (mode=444 + dir mode=555).
        for ro_map in (base_files, skill_files, project_files):
            for raw_path, raw_bytes in sorted(ro_map.items()):
                norm = normalize_vfs_path(raw_path)
                digest = sha256_bytes(raw_bytes)
                if self._hydrated_ro_hashes.get(norm) == digest:
                    continue
                parent = str(PurePosixPath(norm).parent)
                parent_dirs.add(parent)
                ro_dirs_needed.update(self._ro_ancestor_dirs(norm))
                write_entries.append(WriteEntry(path=norm, data=raw_bytes, mode=444))
                ro_paths_to_lock.append(norm)
                pending_ro_hashes[norm] = digest

        # 2. Writable /work/ partition (mode=644, synced whenever host /work changed).
        stale_work = sorted(
            (self._known_work_paths | set(self._hydrated_work_hashes)) - set(work_files)
        )
        work_targets_to_write: list[str] = []
        for raw_path, raw_bytes in sorted(work_files.items()):
            norm = normalize_vfs_path(raw_path)
            if not norm.startswith("/work/") or is_work_base_path(norm):
                raise WorkspaceAccessError("invalid_work_path", f"Cannot hydrate {norm} as RW work")
            digest = sha256_bytes(raw_bytes)
            if self._hydrated_work_hashes.get(norm) == digest:
                continue
            parent = str(PurePosixPath(norm).parent)
            parent_dirs.add(parent)
            work_targets_to_write.append(norm)
            write_entries.append(WriteEntry(path=norm, data=raw_bytes, mode=644))
            pending_work_hashes[norm] = digest

        # Remove stale /work files and any retired directory/file path conflicts before mkdir/write.
        # Invalidate verified upload-skip hashes immediately, while retaining _known_work_paths
        # until rm confirms deletion so a failed rm is retried on the next hydration.
        paths_to_clear: set[str] = set(stale_work)
        for target in work_targets_to_write:
            paths_to_clear.add(target)
        if paths_to_clear:
            for p in paths_to_clear:
                self._hydrated_work_hashes.pop(p, None)
            rm_res = await self._box.commands.run(
                shlex.join(["rm", "-rf", "--", *sorted(paths_to_clear)])
            )
            if rm_res.error or rm_res.exit_code not in (None, 0):
                raise WorkspaceSandboxError("hydrate_failed", "Failed clearing stale /work paths")
            self._known_work_paths.difference_update(stale_work)

        # Temporarily unlock any previously 0555-locked RO ancestor dirs shallowest-first.
        dirs_to_unlock = sorted(
            self._locked_ro_dirs & ro_dirs_needed, key=lambda d: (d.count("/"), d)
        )
        if dirs_to_unlock:
            unlock_res = await self._box.commands.run(
                shlex.join(["chmod", "0755", *dirs_to_unlock])
            )
            if unlock_res.error or unlock_res.exit_code not in (None, 0):
                raise WorkspaceSandboxError("hydrate_failed", "Failed unlocking RO dirs for sync")
            self._locked_ro_dirs.difference_update(dirs_to_unlock)

        if parent_dirs:
            mk_res = await self._box.commands.run(shlex.join(["mkdir", "-p", *sorted(parent_dirs)]))
            if mk_res.error or mk_res.exit_code not in (None, 0):
                raise WorkspaceSandboxError("hydrate_failed", "Failed creating VFS directories")

        if write_entries:
            # Record target work paths as potentially present before upload so partial writes
            # are cleaned up if later removed from host.
            self._known_work_paths.update(work_targets_to_write)
            await self._box.files.write_files(write_entries)

        if ro_paths_to_lock:
            lock_res = await self._box.commands.run(
                shlex.join(["chmod", "0444", *ro_paths_to_lock])
            )
            if lock_res.error or lock_res.exit_code not in (None, 0):
                raise WorkspaceSandboxError("hydrate_failed", "Failed locking RO paths to 0444")

        # Lock RO directories (deepest-first) to 0555 so model code cannot unlink/replace RO files.
        dirs_to_lock = sorted(
            ro_dirs_needed | {WORK_BASE_ROOT, "/skills", "/project"},
            key=lambda d: (-d.count("/"), d),
        )
        if dirs_to_lock and (ro_paths_to_lock or not self._locked_ro_dirs):
            dir_lock_res = await self._box.commands.run(
                shlex.join(["chmod", "0555", *dirs_to_lock])
            )
            if dir_lock_res.error or dir_lock_res.exit_code not in (None, 0):
                raise WorkspaceSandboxError("hydrate_failed", "Failed locking RO dirs to 0555")
            self._locked_ro_dirs.update(dirs_to_lock)

        # Publish hydration cache hashes ONLY after directory setup, writes, and chmod succeed.
        self._hydrated_ro_hashes.update(pending_ro_hashes)
        self._hydrated_work_hashes.update(pending_work_hashes)

    async def _run_command(
        self,
        command: str,
        *,
        timeout_seconds: int,
        max_stdout_chars: int,
    ) -> SandboxExecResult:
        from opensandbox.models.execd import RunCommandOpts

        if self._box is None:
            raise WorkspaceSandboxError("sandbox_not_running", "Sandbox container is not running")
        try:
            async with asyncio.timeout(timeout_seconds + 10):
                res = await self._box.commands.run(
                    command,
                    opts=RunCommandOpts(
                        working_directory="/work",
                        timeout=timedelta(seconds=timeout_seconds),
                    ),
                )
        except TimeoutError:
            return SandboxExecResult(
                exit_code=124,
                stdout="",
                stderr=f"Command timed out after {timeout_seconds}s",
                timed_out=True,
            )
        exit_code = 0 if res.exit_code is None else int(res.exit_code)
        stdout = (res.text or "")[:max_stdout_chars]
        stderr = str(res.error or "")[:max_stdout_chars] if res.error else ""
        if res.error and exit_code == 0:
            exit_code = 1
        return SandboxExecResult(exit_code=exit_code, stdout=stdout, stderr=stderr)

    async def exec_python(
        self,
        code: str,
        *,
        timeout_seconds: int,
        max_stdout_chars: int,
    ) -> SandboxExecResult:
        cmd = shlex.join(["python3", "-c", code])
        return await self._run_command(
            cmd, timeout_seconds=timeout_seconds, max_stdout_chars=max_stdout_chars
        )

    async def exec_bash(
        self,
        command: str,
        *,
        timeout_seconds: int,
        max_stdout_chars: int,
    ) -> SandboxExecResult:
        cmd = shlex.join(["bash", "-c", command])
        return await self._run_command(
            cmd, timeout_seconds=timeout_seconds, max_stdout_chars=max_stdout_chars
        )

    async def _read_bytes_stream(self, path: str, *, max_bytes: int) -> bytes:
        body = bytearray()
        stream = await self._box.files.read_bytes_stream(path)
        async with aclosing(stream):
            async for chunk in stream:
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise WorkspaceAccessError(
                        "sync_back_file_too_large",
                        f"File {path} exceeds sync-back limit ({max_bytes} bytes)",
                    )
        return bytes(body)

    async def harvest_work(
        self,
        *,
        max_file_bytes: int,
        max_total_bytes: int,
        max_files: int,
    ) -> dict[str, bytes]:
        if self._box is None:
            raise WorkspaceSandboxError("sandbox_not_running", "Sandbox container is not running")
        cfg = json.dumps(
            {
                "max_file_bytes": max_file_bytes,
                "max_total_bytes": max_total_bytes,
                "max_files": max_files,
            }
        )
        cmd = shlex.join(["python3", "-I", "-c", _HARVEST_WORK_SCRIPT, cfg])
        res = await self._run_command(
            cmd,
            timeout_seconds=min(30, self.config.limits.command_timeout_seconds),
            max_stdout_chars=256 * 1024,
        )
        if res.exit_code != 0:
            raise WorkspaceSandboxError(
                "harvest_failed", f"Work harvest exited {res.exit_code}: {res.stdout[:200]}"
            )
        try:
            manifest = json.loads(res.stdout.strip().splitlines()[-1])
        except Exception as exc:
            raise WorkspaceSandboxError(
                "harvest_invalid_manifest", f"Invalid harvest JSON: {exc}"
            ) from exc
        if not manifest.get("ok"):
            raise WorkspaceAccessError(
                str(manifest.get("code") or "sync_back_rejected"),
                str(manifest.get("detail") or "Container /work failed security checks"),
            )

        harvested: dict[str, bytes] = {}
        total_downloaded = 0
        for item in manifest.get("files", ()):
            p = normalize_vfs_path(str(item["path"]))
            if not p.startswith("/work/") or is_work_base_path(p):
                raise WorkspaceAccessError(
                    "sync_back_forbidden_path", f"Forbidden harvested path: {p}"
                )
            data = await self._read_bytes_stream(p, max_bytes=max_file_bytes)
            total_downloaded += len(data)
            if total_downloaded > max_total_bytes:
                raise WorkspaceAccessError(
                    "sync_back_total_too_large",
                    f"Harvested bytes exceed {max_total_bytes}",
                )
            harvested[p] = data
            self._hydrated_work_hashes[p] = sha256_bytes(data)

        # Remove hashes/known paths for deleted files so container state tracking stays accurate.
        for deleted in list(set(self._hydrated_work_hashes) - set(harvested)):
            self._hydrated_work_hashes.pop(deleted, None)
        self._known_work_paths = set(harvested)
        return harvested

    async def destroy(self) -> None:
        if self._box is None:
            return
        box = self._box
        self._box = None

        async def _kill_and_close() -> None:
            try:
                await box.kill()
                self.killed = True
            except Exception as exc:
                logger.warning(
                    "foliorun.workspace sandbox kill failed id=%s err=%s",
                    self._sandbox_id,
                    exc,
                )
                raise
            finally:
                try:
                    await box.close()
                except Exception:
                    pass

        await asyncio.shield(_kill_and_close())
