"""On-demand ephemeral OpenSandbox session with Zip Slip / zip-bomb guard and guaranteed kill()."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import shlex
import time
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlsplit

from .contracts import FileAttachment, SandboxLimits, TurnContext
from .errors import InvalidInputError, PayloadTooLargeError, SandboxError, ZipSecurityError
from .storage import StagingStoreProtocol, sanitize_filename

logger = logging.getLogger(__name__)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

# Self-contained safe ZIP extractor executed INSIDE the sandbox container.
# Enforces: Zip Slip path traversal rejection, symlink rejection, entry-count ceiling,
# uncompressed-bytes ceiling, and compression-ratio ceiling (anti-zip-bomb).
_SAFE_UNZIP_SCRIPT = r"""
import json, os, stat, sys, zipfile
from pathlib import PurePosixPath

cfg = json.loads(sys.argv[1])
archive_path = cfg["archive_path"]
dest_dir = cfg["dest_dir"]
max_entries = int(cfg["max_entries"])
max_bytes = int(cfg["max_bytes"])
max_ratio = float(cfg["max_ratio"])

def fail(code, detail):
    print(json.dumps({"ok": False, "code": code, "detail": detail}, ensure_ascii=False))
    sys.exit(0)

dest_real = os.path.realpath(dest_dir)
if not (dest_real == "/workspace/work" or dest_real.startswith("/workspace/work/")):
    fail("zip_invalid_dest", "Extraction destination must be inside /workspace/work")

os.makedirs(dest_real, exist_ok=True)
if not os.path.isfile(archive_path):
    fail("zip_missing", f"Archive not found: {archive_path}")

try:
    zf = zipfile.ZipFile(archive_path, "r")
except zipfile.BadZipFile as exc:
    fail("zip_corrupt", str(exc))

extracted = []
total_uncompressed = 0
with zf:
    infos = zf.infolist()
    if len(infos) > max_entries:
        fail("zip_too_many_entries", f"Archive has {len(infos)} entries > max {max_entries}")
    for info in infos:
        raw_name = info.filename.replace("\\", "/")
        if "\x00" in raw_name or raw_name.startswith("/") or raw_name.startswith("~"):
            fail("zip_slip", f"Unsafe absolute/null member path: {raw_name}")
        p = PurePosixPath(raw_name)
        if ".." in p.parts:
            fail("zip_slip", f"Path traversal detected in member: {raw_name}")
        mode = (info.external_attr >> 16) & 0o170000
        if mode == stat.S_IFLNK:
            fail("zip_symlink", f"Symlink entry forbidden: {raw_name}")
        if info.is_dir():
            continue
        name = raw_name
        if not (info.flag_bits & 0x800):
            try:
                name = raw_name.encode("cp437").decode("utf-8")
            except Exception:
                try:
                    name = raw_name.encode("cp437").decode("gb18030")
                except Exception:
                    name = raw_name
        target = os.path.realpath(os.path.join(dest_real, name))
        if not target.startswith(dest_real + os.sep):
            fail("zip_slip", f"Resolved path escapes destination: {name}")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        written = 0
        with zf.open(info, "r") as src, open(target, "wb") as dst:
            while True:
                chunk = src.read(65536)
                if not chunk:
                    break
                written += len(chunk)
                total_uncompressed += len(chunk)
                if total_uncompressed > max_bytes:
                    fail("zip_bomb_size", f"Uncompressed size exceeds {max_bytes} bytes")
                dst.write(chunk)
        compressed = max(info.compress_size, 1)
        if written > 1024 * 1024 and (written / compressed) > max_ratio:
            fail("zip_bomb_ratio", f"Compression ratio {written / compressed:.1f} > {max_ratio}")
        extracted.append({"path": target, "relative": name, "size": written})

max_stdout = max(int(cfg.get("max_stdout_chars", 12000)), 2048)
budget = max_stdout - 512
listed = []
used = 256
for item in extracted:
    encoded_len = len(json.dumps(item, ensure_ascii=False)) + 2
    if used + encoded_len > budget:
        break
    listed.append(item)
    used += encoded_len

truncated = len(listed) < len(extracted)
out = {
    "ok": True,
    "dest_dir": dest_real,
    "file_count": len(extracted),
    "total_uncompressed_bytes": total_uncompressed,
    "files": listed,
    "truncated": truncated,
}
if truncated:
    import uuid
    manifest_dir = os.path.join(os.path.realpath("/workspace/work"), ".foliorun_manifests")
    try:
        os.makedirs(manifest_dir, exist_ok=True)
        manifest_path = os.path.join(manifest_dir, f"extract_{uuid.uuid4().hex[:12]}.json")
        with open(manifest_path, "w", encoding="utf-8") as mf:
            json.dump(extracted, mf, ensure_ascii=False)
        out["manifest_path"] = manifest_path
    except Exception:
        pass

print(json.dumps(out, ensure_ascii=False))
"""


def validate_workspace_path(path: str, *, allowed_roots: tuple[str, ...] = ("/workspace",)) -> str:
    """Strictly validate a POSIX path inside allowed sandbox roots without traversal."""
    if not path or "\x00" in path:
        raise InvalidInputError("invalid_workspace_path", "Empty or NUL-containing path")
    value = PurePosixPath(path)
    if ".." in value.parts:
        raise InvalidInputError("invalid_workspace_path", "Path traversal '..' is forbidden")
    if not any(value.is_relative_to(root) for root in allowed_roots):
        raise InvalidInputError(
            "invalid_workspace_path",
            f"Path must be inside {', '.join(allowed_roots)}",
        )
    return str(value)


@dataclass(frozen=True)
class OpenSandboxConfig:
    """Connection configuration for OpenSandbox Server.

    Note: ``use_server_proxy=None`` auto-detects from hostname (True for non-loopback).
    When OpenSandbox runs inside a VM behind an SSH port forward to a loopback address,
    pass ``use_server_proxy=True`` explicitly.
    """

    endpoint: str
    api_key: str
    image: str
    use_server_proxy: bool | None = None
    limits: SandboxLimits = field(default_factory=SandboxLimits)
    extensions: dict[str, str] | None = None

    def build_connection_config(self) -> Any:
        from opensandbox.config import ConnectionConfig

        parsed = urlsplit(self.endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise InvalidInputError("invalid_opensandbox_endpoint", "Endpoint must be http(s)")
        host = (parsed.hostname or "").casefold().strip("[]")
        proxy = (
            self.use_server_proxy
            if self.use_server_proxy is not None
            else (host not in _LOOPBACK_HOSTS)
        )
        http_timeout = timedelta(seconds=self.limits.command_timeout_seconds + 30)
        return ConnectionConfig(
            domain=parsed.netloc,
            protocol=parsed.scheme,
            api_key=self.api_key,
            use_server_proxy=proxy,
            request_timeout=http_timeout,
        )

    def build_network_policy(self) -> Any:
        """Build OpenSandbox NetworkPolicy denying outbound egress by default."""
        if self.limits.network_egress:
            return None
        from opensandbox.models.sandboxes import NetworkPolicy

        return NetworkPolicy(default_action="deny")


async def kill_sandbox_by_id(config: OpenSandboxConfig, sandbox_id: str) -> bool:
    """Out-of-band idempotent kill via SandboxManager (used by Temporal compensation)."""
    from opensandbox.manager import SandboxManager

    manager = await SandboxManager.create(connection_config=config.build_connection_config())
    try:
        try:
            await manager.get_sandbox_info(sandbox_id)
        except Exception as exc:
            status_code = getattr(exc, "status_code", None)
            err_obj = getattr(exc, "error", None)
            err_code = str(getattr(err_obj, "code", "") or "")
            if (
                status_code == 404
                or "NOT_FOUND" in err_code.upper()
                or "SANDBOX_NOT_FOUND" in str(exc)
            ):
                return True
            raise
        await manager.kill_sandbox(sandbox_id)
        return True
    finally:
        await manager.close()


class SafeSandboxWorkspace:
    """Manages one ephemeral OpenSandbox container for a single chat turn.

    - Tier 1 (/workspace/work): scratch area, never persisted, burns on kill().
    - Tier 2 (/workspace/input): materialized uploaded attachments.
    - Tier 2 (/workspace/output): ONLY files explicitly exported here are harvested
      and promoted to Tier-2 staging storage.
    """

    def __init__(
        self,
        config: OpenSandboxConfig,
        *,
        store: StagingStoreProtocol,
        ctx: TurnContext,
        on_sandbox_created: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.ctx = ctx
        self._on_sandbox_created = on_sandbox_created
        self._box: Any = None
        self.sandbox_id: str | None = None
        self.cold_start_ms: float = 0.0
        self.upload_ms: float = 0.0
        self.extract_ms: float = 0.0
        self.promote_ms: float = 0.0
        self.cleanup_ms: float = 0.0
        self.killed: bool = False
        self.cleanup_error: str | None = None
        self._exported_outputs: dict[str, FileAttachment] = {}
        self._input_paths: dict[str, str] = {}
        self._input_entries: list[tuple[str, str, str]] = []

    def input_entries(self) -> list[tuple[str, str, str]]:
        """Return ``[(artifact_id, original_filename, sandbox_path), ...]`` in upload order."""
        return list(self._input_entries)

    async def start(self) -> str:
        """Provision container, initialize /workspace/{input,work,output}, upload inputs."""
        from opensandbox.models.filesystem import WriteEntry
        from opensandbox.sandbox import Sandbox

        t0 = time.perf_counter()
        create_kwargs: dict[str, Any] = {
            "connection_config": self.config.build_connection_config(),
            "timeout": timedelta(seconds=self.config.limits.container_ttl_seconds),
            "ready_timeout": timedelta(seconds=self.config.limits.ready_timeout_seconds),
            "resource": {
                "cpu": self.config.limits.cpu,
                "memory": self.config.limits.memory,
            },
            "metadata": {
                "runtime": "foliorun-chat",
                "tenant_id": self.ctx.tenant_id,
                "session_id": self.ctx.session_id,
                "run_id": self.ctx.run_id,
            },
        }
        network_policy = self.config.build_network_policy()
        if network_policy is not None:
            create_kwargs["network_policy"] = network_policy
        if self.config.extensions is not None:
            create_kwargs["extensions"] = dict(self.config.extensions)

        self._box = await Sandbox.create(self.config.image, **create_kwargs)
        self.sandbox_id = str(self._box.id)
        self.cold_start_ms = round((time.perf_counter() - t0) * 1000.0, 1)

        if self._on_sandbox_created is not None:
            await self._on_sandbox_created(self.sandbox_id)

        init_res = await self._box.commands.run(
            "mkdir -p /workspace/input /workspace/work /workspace/output"
        )
        if init_res.error or init_res.exit_code not in (None, 0):
            raise SandboxError("sandbox_init_failed", "Failed to initialize /workspace dirs")

        if self.ctx.attachments:
            if len(self.ctx.attachments) > self.config.limits.max_input_files:
                raise PayloadTooLargeError(
                    "too_many_input_files",
                    f"Attachments exceed limit ({self.config.limits.max_input_files})",
                )
            t_up = time.perf_counter()
            entries = []
            mount_dirs: list[str] = []
            for idx, att in enumerate(self.ctx.attachments, start=1):
                raw = await asyncio.to_thread(self.store.read_staging_bytes, att.artifact_id)
                if len(raw) > self.config.limits.max_input_file_bytes:
                    raise PayloadTooLargeError(
                        "input_file_too_large",
                        f"Attachment {att.filename} exceeds sandbox input limit",
                    )
                mount_dir = f"/workspace/input/{idx:02d}_{att.artifact_id.hex[:8]}"
                mount_dirs.append(mount_dir)
                in_path = f"{mount_dir}/{sanitize_filename(att.filename)}"
                entries.append(WriteEntry(path=in_path, data=raw, mode=444))
                self._input_entries.append((str(att.artifact_id), att.filename, in_path))
                self._input_paths[str(att.artifact_id)] = in_path
            if mount_dirs:
                mk_res = await self._box.commands.run(shlex.join(["mkdir", "-p", *mount_dirs]))
                if mk_res.error or mk_res.exit_code not in (None, 0):
                    raise SandboxError("sandbox_init_failed", "Failed to create input directories")
            await self._box.files.write_files(entries)
            self.upload_ms = round((time.perf_counter() - t_up) * 1000.0, 1)

        return self.sandbox_id

    async def destroy(self) -> None:
        """Guarantee remote container kill() + transport close(), shielded from cancellation."""
        if self._box is None:
            return
        t0 = time.perf_counter()
        box = self._box
        self._box = None

        async def _kill_and_close() -> None:
            try:
                await box.kill()
                self.killed = True
            except Exception as exc:
                self.cleanup_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "foliorun.chat sandbox kill failed id=%s err=%s", self.sandbox_id, exc
                )
                raise
            finally:
                try:
                    await box.close()
                except Exception:
                    pass

        try:
            await asyncio.shield(_kill_and_close())
        finally:
            self.cleanup_ms = round((time.perf_counter() - t0) * 1000.0, 1)

    async def __aenter__(self) -> SafeSandboxWorkspace:
        try:
            await self.start()
        except BaseException:
            await self.destroy()
            raise
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.destroy()

    async def _run_raw(self, command: str, *, cwd: str = "/workspace/work") -> tuple[int, str]:
        from opensandbox.models.execd import RunCommandOpts

        if self._box is None:
            raise SandboxError("sandbox_not_running", "Sandbox container is not active")
        if len(command) > 16_384:
            raise InvalidInputError("command_too_long", "Sandbox command exceeds 16 KiB")
        timeout_s = self.config.limits.command_timeout_seconds
        async with asyncio.timeout(timeout_s + 10):
            res = await self._box.commands.run(
                command,
                opts=RunCommandOpts(
                    working_directory=cwd,
                    timeout=timedelta(seconds=timeout_s),
                ),
            )
        exit_code = 0 if res.exit_code is None else int(res.exit_code)
        stdout = (res.text or "")[: self.config.limits.max_stdout_chars]
        if res.error and exit_code == 0:
            exit_code = 1
        return exit_code, stdout

    async def read_bytes_from_sandbox(self, path: str, *, max_bytes: int) -> bytes:
        """Download binary bytes safely without passing SDK 0.1.16 line-mode offset/limit."""
        if self._box is None:
            raise SandboxError("sandbox_not_running", "Sandbox container is not active")
        validated = validate_workspace_path(path)
        body = bytearray()
        stream = await self._box.files.read_bytes_stream(validated)
        async with aclosing(stream):
            async for chunk in stream:
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise PayloadTooLargeError(
                        "output_file_too_large",
                        f"File {validated} exceeds limit ({max_bytes} bytes)",
                    )
        return bytes(body)

    async def safe_extract_zip(
        self,
        archive_path: str,
        dest_dir: str | None = None,
    ) -> dict[str, Any]:
        """Extract a ZIP archive inside /workspace/work with Zip Slip & zip-bomb guards."""
        t0 = time.perf_counter()
        src = validate_workspace_path(
            archive_path, allowed_roots=("/workspace/input", "/workspace/work")
        )
        raw_dest = (dest_dir or "").strip().rstrip("/")
        if not raw_dest:
            stem = sanitize_filename(PurePosixPath(src).stem or "archive")[:40]
            digest = hashlib.sha256(src.encode("utf-8")).hexdigest()[:8]
            raw_dest = f"/workspace/work/extracted/{stem}_{digest}"
        dst = validate_workspace_path(raw_dest, allowed_roots=("/workspace/work",))
        payload = json.dumps(
            {
                "archive_path": src,
                "dest_dir": dst,
                "max_entries": self.config.limits.max_zip_entries,
                "max_bytes": self.config.limits.max_zip_uncompressed_bytes,
                "max_ratio": self.config.limits.max_zip_compression_ratio,
                "max_stdout_chars": self.config.limits.max_stdout_chars,
            },
            ensure_ascii=False,
        )
        cmd = shlex.join(["python3", "-I", "-c", _SAFE_UNZIP_SCRIPT, payload])
        exit_code, stdout = await self._run_raw(cmd)
        self.extract_ms += round((time.perf_counter() - t0) * 1000.0, 1)
        if exit_code != 0:
            raise SandboxError(
                "zip_extract_failed", f"Extractor exited {exit_code}: {stdout[:300]}"
            )
        try:
            parsed = json.loads(stdout.strip().splitlines()[-1])
        except Exception as exc:
            raise SandboxError(
                "zip_extract_invalid_output", f"Invalid extractor JSON: {exc}"
            ) from exc
        if not parsed.get("ok"):
            raise ZipSecurityError(
                str(parsed.get("code") or "zip_security_violation"),
                str(parsed.get("detail") or "ZIP failed security verification"),
            )
        return parsed

    async def run_python(self, code: str) -> dict[str, Any]:
        """Execute a bounded Python script in /workspace/work."""
        cmd = shlex.join(["python3", "-c", code])
        exit_code, stdout = await self._run_raw(cmd, cwd="/workspace/work")
        return {"exit_code": exit_code, "stdout": stdout}

    async def list_workspace(self, directory: str = "/workspace") -> dict[str, Any]:
        """List files under /workspace/{input,work,output} within stdout budget."""
        target = validate_workspace_path(directory)
        max_chars = self.config.limits.max_stdout_chars
        script = (
            "import json, os, sys\n"
            "root = sys.argv[1]\n"
            "budget = int(sys.argv[2])\n"
            "items = []\n"
            "for dp, _, fns in os.walk(root):\n"
            "    for fn in sorted(fns):\n"
            "        p = os.path.join(dp, fn)\n"
            "        try:\n"
            "            st = os.stat(p)\n"
            "            items.append({'path': p, 'size': st.st_size})\n"
            "        except OSError:\n"
            "            pass\n"
            "items.sort(key=lambda x: x['path'])\n"
            "visible = []\n"
            "used = 128\n"
            "for item in items:\n"
            "    piece = len(json.dumps(item, ensure_ascii=False)) + 2\n"
            "    if used + piece > budget:\n"
            "        break\n"
            "    visible.append(item)\n"
            "    used += piece\n"
            "out = {\n"
            "    'total_files': len(items),\n"
            "    'truncated': len(visible) < len(items),\n"
            "    'files': visible,\n"
            "}\n"
            "print(json.dumps(out, ensure_ascii=False))\n"
        )
        exit_code, stdout = await self._run_raw(
            shlex.join(["python3", "-c", script, target, str(max_chars)])
        )
        if exit_code != 0:
            return {
                "exit_code": exit_code,
                "files": [],
                "total_files": 0,
                "truncated": False,
                "error": stdout,
            }
        try:
            parsed = json.loads(stdout.strip())
        except Exception as exc:
            return {
                "exit_code": 1,
                "files": [],
                "total_files": 0,
                "truncated": True,
                "error": f"Failed to parse listing output: {exc}",
            }
        return {
            "exit_code": 0,
            "files": parsed.get("files", []),
            "total_files": int(parsed.get("total_files", len(parsed.get("files", [])))),
            "truncated": bool(parsed.get("truncated", False)),
        }

    async def export_output(
        self, source_path: str, output_filename: str | None = None
    ) -> dict[str, Any]:
        """Copy a selected file to /workspace/output/ and promote it to Tier-2 staging."""
        t0 = time.perf_counter()
        if len(self.ctx.promoted_artifacts) >= self.config.limits.max_output_files:
            raise PayloadTooLargeError(
                "too_many_outputs",
                f"Cannot export more than {self.config.limits.max_output_files} outputs per turn",
            )
        src = validate_workspace_path(
            source_path,
            allowed_roots=("/workspace/work", "/workspace/input", "/workspace/output"),
        )
        clean_name = sanitize_filename(output_filename or PurePosixPath(src).name)
        dest_path = validate_workspace_path(
            f"/workspace/output/{clean_name}",
            allowed_roots=("/workspace/output",),
        )
        if src != dest_path:
            cp_code, cp_out = await self._run_raw(shlex.join(["cp", "--", src, dest_path]))
            if cp_code != 0:
                raise SandboxError(
                    "export_copy_failed", f"Copy to /workspace/output failed: {cp_out}"
                )

        raw_bytes = await self.read_bytes_from_sandbox(
            dest_path,
            max_bytes=self.config.limits.max_output_file_bytes,
        )
        media_type = mimetypes.guess_type(clean_name)[0] or "application/octet-stream"
        artifact, deduplicated = await asyncio.to_thread(
            self.store.put_staging,
            tenant_id=self.ctx.tenant_id,
            session_id=self.ctx.session_id,
            filename=clean_name,
            data=raw_bytes,
            media_type=media_type,
            source="sandbox_output",
        )
        self._exported_outputs[dest_path] = artifact
        self.ctx.promoted_artifacts.append(artifact)
        self.promote_ms += round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "artifact_id": str(artifact.artifact_id),
            "filename": artifact.filename,
            "media_type": artifact.media_type,
            "byte_size": artifact.byte_size,
            "sha256": artifact.sha256,
            "sandbox_output_path": dest_path,
            "deduplicated": deduplicated,
        }

    async def read_text(self, path: str, *, max_chars: int = 16_000) -> dict[str, Any]:
        """Read a bounded UTF-8 text file under /workspace/{input,work,output}."""
        validated = validate_workspace_path(path)
        raw = await self.read_bytes_from_sandbox(
            validated, max_bytes=min(self.config.limits.max_output_file_bytes, 2 * 1024 * 1024)
        )
        text = raw.decode("utf-8", errors="replace")
        truncated = len(text) > max_chars
        return {
            "path": validated,
            "byte_size": len(raw),
            "truncated": truncated,
            "content": text[:max_chars],
        }

    async def mount_available_staging_file(self, artifact_id: str) -> dict[str, Any]:
        """Mount one additional authorized historical staging file into /workspace/input/."""
        from opensandbox.models.filesystem import WriteEntry

        if self._box is None:
            raise SandboxError("sandbox_not_running", "Sandbox container is not active")
        normalized_id = artifact_id.strip()
        if normalized_id in self._input_paths:
            existing_path = self._input_paths[normalized_id]
            return {
                "artifact_id": normalized_id,
                "sandbox_path": existing_path,
                "already_mounted": True,
            }
        allowed = {str(att.artifact_id): att for att in self.ctx.available_staging_files}
        att = allowed.get(normalized_id)
        if att is None:
            raise SandboxError(
                "unknown_staging_artifact",
                f"Staging artifact {normalized_id} is not available in this session",
            )
        if len(self._input_paths) >= self.config.limits.max_input_files:
            raise PayloadTooLargeError(
                "too_many_input_files",
                f"Mounted inputs exceed limit ({self.config.limits.max_input_files})",
            )
        t_up = time.perf_counter()
        raw = await asyncio.to_thread(self.store.read_staging_bytes, att.artifact_id)
        if len(raw) > self.config.limits.max_input_file_bytes:
            raise PayloadTooLargeError(
                "input_file_too_large",
                f"Attachment {att.filename} exceeds sandbox input limit",
            )
        idx = len(self._input_entries) + 1
        mount_dir = f"/workspace/input/{idx:02d}_{att.artifact_id.hex[:8]}"
        in_path = f"{mount_dir}/{sanitize_filename(att.filename)}"
        mk_res = await self._box.commands.run(shlex.join(["mkdir", "-p", mount_dir]))
        if mk_res.error or mk_res.exit_code not in (None, 0):
            raise SandboxError("sandbox_init_failed", "Failed to create input directory")
        await self._box.files.write_files([WriteEntry(path=in_path, data=raw, mode=444)])
        self._input_entries.append((str(att.artifact_id), att.filename, in_path))
        self._input_paths[str(att.artifact_id)] = in_path
        self.upload_ms += round((time.perf_counter() - t_up) * 1000.0, 1)
        return {
            "artifact_id": str(att.artifact_id),
            "filename": att.filename,
            "sandbox_path": in_path,
            "byte_size": len(raw),
            "already_mounted": False,
        }

    def build_toolset(self) -> Any:
        """Build a PydanticAI FunctionToolset exposing safe sandbox inspection & export tools."""
        from pydantic_ai.toolsets import FunctionToolset

        workspace = self

        async def list_sandbox_files(directory: str = "/workspace") -> dict[str, Any]:
            """List input, work, or output files under /workspace with paths and byte sizes."""
            return await workspace.list_workspace(directory)

        async def read_sandbox_text(path: str, max_chars: int = 12_000) -> dict[str, Any]:
            """Read a bounded UTF-8 text file under /workspace."""
            return await workspace.read_text(path, max_chars=max(256, min(max_chars, 24_000)))

        async def safe_extract_zip(
            archive_path: str,
            dest_dir: str = "",
        ) -> dict[str, Any]:
            """Safely extract a ZIP archive inside /workspace/work with Zip Slip and bomb guards."""
            return await workspace.safe_extract_zip(archive_path, dest_dir or None)

        async def run_sandbox_python(code: str) -> dict[str, Any]:
            """Run a bounded Python script inside /workspace/work."""
            return await workspace.run_python(code)

        async def export_sandbox_output(
            source_path: str,
            output_filename: str | None = None,
        ) -> dict[str, Any]:
            """Explicitly export a file to /workspace/output and promote it to staging storage."""
            return await workspace.export_output(source_path, output_filename)

        tools: list[Any] = [
            list_sandbox_files,
            read_sandbox_text,
            safe_extract_zip,
            run_sandbox_python,
            export_sandbox_output,
        ]
        if workspace.ctx.available_staging_files:

            async def mount_staging_attachment(artifact_id: str) -> dict[str, Any]:
                """Mount an authorized historical staging artifact under /workspace/input."""
                try:
                    return await workspace.mount_available_staging_file(artifact_id)
                except (PayloadTooLargeError, SandboxError) as exc:
                    return {
                        "ok": False,
                        "error": exc.code,
                        "message": str(exc),
                        "mounted_count": len(workspace._input_paths),
                        "max_input_files": workspace.config.limits.max_input_files,
                    }

            tools.append(mount_staging_attachment)

        return FunctionToolset(tools, sequential=True)
