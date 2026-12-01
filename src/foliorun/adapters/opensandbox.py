"""OpenSandbox 0.1.16 adapter for trusted, caller-configured tool images."""

from __future__ import annotations

import json
import mimetypes
import shlex
import time
from collections.abc import Awaitable, Callable
from contextlib import aclosing, suppress
from dataclasses import dataclass
from datetime import timedelta
from importlib.resources import files
from pathlib import PurePosixPath
from typing import Literal

from opensandbox.config import ConnectionConfig
from opensandbox.manager import SandboxManager
from opensandbox.models.execd import RunCommandOpts
from opensandbox.models.filesystem import WriteEntry
from opensandbox.sandbox import Sandbox

from ..contracts import (
    AdapterDescriptor,
    Profile,
    RuntimeFault,
    canonical,
    digest,
    path_checked,
    skill_script_checked,
)

UserIsolation = Literal["runuser", "none", "auto"]
_USER_ISOLATION_MODES = {"runuser", "none", "auto"}

# Stay well below Linux's 128 KiB single-argument limit (MAX_ARG_STRLEN) on 4 KiB pages.
_MAX_SHELL_COMMAND_BYTES = 64 * 1024

# Linux CapEff bits needed for chown app:app, DAC override on 0555 dirs, and runuser -u app:
# CAP_CHOWN (0) | CAP_DAC_OVERRIDE (1) | CAP_SETGID (6) | CAP_SETUID (7) == 0xC3.
_CAP_PROBE_SCRIPT = (
    "import os\n"
    "cap = 0\n"
    "try:\n"
    "    with open('/proc/self/status', encoding='utf-8') as f:\n"
    "        for line in f:\n"
    "            if line.startswith('CapEff:'):\n"
    "                cap = int(line.split()[1], 16)\n"
    "                break\n"
    "except OSError:\n"
    "    pass\n"
    "print('runuser' if (os.geteuid() == 0 and (cap & 0xC3) == 0xC3) else 'none')\n"
)


def _chunk_shell_argv(
    prefix: list[str],
    items: list[str],
    *,
    max_bytes: int = _MAX_SHELL_COMMAND_BYTES,
) -> list[str]:
    """Pack `shlex.join(prefix + chunk)` commands within `max_bytes` UTF-8 bytes each."""
    if not items:
        return []
    commands: list[str] = []
    base = shlex.join(prefix)
    base_len = len(base.encode("utf-8"))
    current: list[str] = []
    current_len = base_len
    for item in items:
        quoted = shlex.quote(item)
        added = 1 + len(quoted.encode("utf-8"))
        if current and current_len + added > max_bytes:
            commands.append(f"{base} {' '.join(current)}")
            current = [quoted]
            current_len = base_len + added
        else:
            current.append(quoted)
            current_len += added
    if current:
        commands.append(f"{base} {' '.join(current)}")
    return commands


def _chunk_shell_loop(
    items: list[str],
    body: str,
    *,
    var: str = "_p",
    max_bytes: int = _MAX_SHELL_COMMAND_BYTES,
) -> list[str]:
    """Pack POSIX `for <var> in ...; do <body>; done` loops within `max_bytes` UTF-8 bytes."""
    if not items:
        return []
    head = f"for {var} in "
    tail = f"; do {body}; done"
    overhead = len(head.encode("utf-8")) + len(tail.encode("utf-8"))
    commands: list[str] = []
    current: list[str] = []
    current_len = overhead
    for item in items:
        quoted = shlex.quote(item)
        qlen = len(quoted.encode("utf-8"))
        added = qlen + (1 if current else 0)
        if current and current_len + added > max_bytes:
            commands.append(f"{head}{' '.join(current)}{tail}")
            current = [quoted]
            current_len = overhead + qlen
        else:
            current.append(quoted)
            current_len += added
    if current:
        commands.append(f"{head}{' '.join(current)}{tail}")
    return commands


def _pack_shell_steps(
    steps: list[str],
    *,
    max_bytes: int = _MAX_SHELL_COMMAND_BYTES,
) -> list[str]:
    """Combine `&&`-chained steps into as few commands as possible within `max_bytes`."""
    if not steps:
        return []
    packed: list[str] = []
    current = steps[0]
    current_len = len(current.encode("utf-8"))
    for step in steps[1:]:
        step_len = len(step.encode("utf-8"))
        if current_len + 4 + step_len <= max_bytes:
            current = f"{current} && {step}"
            current_len += 4 + step_len
        else:
            packed.append(current)
            current = step
            current_len = step_len
    packed.append(current)
    return packed


@dataclass(frozen=True)
class PreinstalledTool:
    """Trusted fixed argv prefix; payload and call id are appended as quoted arguments."""

    argv: tuple[str, ...]

    def __post_init__(self):
        if not self.argv or any(not v or "\x00" in v for v in self.argv):
            raise RuntimeFault("invalid_tool_binding")


async def download_binary(box, path, limit):
    if not isinstance(limit, int) or not 0 <= limit <= 128 * 1024 * 1024:
        raise RuntimeFault("byte_budget")
    body = bytearray()
    # offset/limit in SDK 0.1.16 select a line-based route: NEVER pass them here.
    stream = await box.files.read_bytes_stream(path)
    async with aclosing(stream):
        async for chunk in stream:
            body.extend(chunk)
            if len(body) > limit:
                raise RuntimeFault("byte_budget")
    return bytes(body)


class OpenSandboxProvider:
    descriptor = AdapterDescriptor(name="opensandbox", version="0.1.16")

    def __init__(
        self,
        *,
        connection: ConnectionConfig,
        owner: str,
        seal_argv: tuple[str, ...],
        tools: dict[str, PreinstalledTool] | None = None,
        verify_image: Callable[[OpenSandboxSession, Profile], Awaitable[None]] | None = None,
        resource: dict[str, str] | None = None,
        entrypoint: tuple[str, ...] | None = None,
        skills_mode: Literal["merge", "replace"] = "merge",
        user_isolation: UserIsolation = "runuser",
    ):
        if not connection.api_key or any(character.isspace() for character in connection.api_key):
            raise RuntimeFault("opensandbox_key_required")
        if not connection.domain or not connection.domain.strip():
            raise RuntimeFault("opensandbox_endpoint_required")
        if not owner.strip():
            raise RuntimeFault("opensandbox_owner_required")
        if skills_mode not in {"merge", "replace"}:
            raise RuntimeFault("invalid_skills_mode")
        if user_isolation not in _USER_ISOLATION_MODES:
            raise RuntimeFault("invalid_user_isolation")
        self.connection = connection
        self.owner = owner
        self.tools = dict(tools or {})
        self.seal_argv = PreinstalledTool(seal_argv).argv
        self.verify_image = verify_image
        self.resource = dict(resource) if resource is not None else {"cpu": "1", "memory": "2Gi"}
        self.entrypoint = PreinstalledTool(entrypoint).argv if entrypoint is not None else None
        self.skills_mode = skills_mode
        self.user_isolation = user_isolation

    async def create(self, profile, run_id, scope):
        box = await Sandbox.create(
            profile.image,
            connection_config=self.connection,
            timeout=timedelta(
                seconds=profile.limits.deadline_seconds + profile.collection_seconds + 120
            ),
            ready_timeout=timedelta(seconds=60),
            resource=self.resource,
            entrypoint=list(self.entrypoint) if self.entrypoint is not None else None,
            metadata={"owner": self.owner, "scope": scope, "run_id": run_id},
        )
        session = OpenSandboxSession(
            box,
            tools=self.tools,
            seal_argv=self.seal_argv,
            skills_mode=self.skills_mode,
            user_isolation=self.user_isolation,
        )
        try:
            await session.verify_retention(
                int(time.time()) + profile.limits.deadline_seconds + profile.collection_seconds
            )
            if self.verify_image is not None:
                await self.verify_image(session, profile)
        except BaseException:
            await session.destroy()
            raise
        return session

    async def attach_owned(self, sandbox_id, run_id, scope):
        try:
            box = await Sandbox.connect(sandbox_id, connection_config=self.connection)
        except Exception as exc:
            code = (
                "output_source_lost"
                if getattr(exc, "status_code", None) == 404
                else "collection_source_unavailable"
            )
            raise RuntimeFault(code) from None
        try:
            info = await box.get_info()
            if any(
                (info.metadata or {}).get(k) != v
                for k, v in {"owner": self.owner, "scope": scope, "run_id": run_id}.items()
            ):
                raise RuntimeFault("source_ownership_mismatch")
            return OpenSandboxSession(
                box,
                tools=self.tools,
                seal_argv=self.seal_argv,
                sealed=True,
                skills_mode=self.skills_mode,
                user_isolation=self.user_isolation,
            )
        except BaseException:
            await box.close()
            raise

    async def destroy_owned(self, sandbox_id, run_id, scope):
        manager = await SandboxManager.create(connection_config=self.connection)
        try:
            try:
                info = await manager.get_sandbox_info(sandbox_id)
            except Exception as exc:
                if getattr(exc, "status_code", None) == 404:
                    return
                raise RuntimeFault("cleanup_unavailable") from None
            meta = info.metadata or {}
            if any(
                meta.get(k) != v
                for k, v in {"owner": self.owner, "scope": scope, "run_id": run_id}.items()
            ):
                raise RuntimeFault("cleanup_ownership_mismatch")
            await manager.kill_sandbox(sandbox_id)
        finally:
            await manager.close()


class OpenSandboxSession:
    def __init__(
        self,
        box,
        *,
        tools=None,
        seal_argv=None,
        sealed=False,
        skills_mode: Literal["merge", "replace"] = "merge",
        user_isolation: UserIsolation = "runuser",
    ):
        if skills_mode not in {"merge", "replace"}:
            raise RuntimeFault("invalid_skills_mode")
        if user_isolation not in _USER_ISOLATION_MODES:
            raise RuntimeFault("invalid_user_isolation")
        self.box = box
        self.id = str(box.id)
        self.sealed = sealed
        self.tools = dict(tools or {})
        self.seal_argv = seal_argv
        self.skills_mode = skills_mode
        self.user_isolation = user_isolation
        self._drop_privileges: bool | None = (
            True if user_isolation == "runuser" else False if user_isolation == "none" else None
        )
        self.retain_until = 0
        self._materialized: set[str] = set()

    @property
    def effective_user_isolation(self) -> Literal["runuser", "none"] | None:
        if self._drop_privileges is None:
            return None
        return "runuser" if self._drop_privileges else "none"

    async def verify_retention(self, retain_until):
        info = await self.box.get_info()
        if info.expires_at is None or info.expires_at.timestamp() < retain_until:
            raise RuntimeFault("sandbox_retention_unavailable")
        self.retain_until = retain_until

    async def _run_shell(self, command: str, *, timeout=90) -> str:
        result = await self.box.commands.run(
            command,
            opts=RunCommandOpts(timeout=timedelta(seconds=timeout), working_directory="/workspace"),
        )
        if result.error or result.exit_code != 0:
            raise RuntimeFault("sandbox_command_failed")
        if len(result.text.encode()) > 131072:
            raise RuntimeFault("command_output_budget")
        return result.text

    async def _detect_user_isolation(self) -> bool:
        if self._drop_privileges is not None:
            return self._drop_privileges
        text = await self._run_shell(shlex.join(["python", "-I", "-c", _CAP_PROBE_SCRIPT]))
        mode = text.strip()
        if mode not in {"runuser", "none"}:
            raise RuntimeFault("sandbox_command_failed")
        self._drop_privileges = mode == "runuser"
        return self._drop_privileges

    async def command(self, argv, *, app=False, timeout=90):
        drop = self._drop_privileges
        if app and drop is None:
            drop = await self._detect_user_isolation()
        prefix = ["runuser", "-u", "app", "--"] if (app and drop) else []
        return await self._run_shell(shlex.join(prefix + list(argv)), timeout=timeout)

    @staticmethod
    def _validate_materialize_path(path: str) -> str:
        if path.startswith("/previous/"):
            path_checked("/output/" + path.removeprefix("/previous/"), output=True)
        else:
            path_checked(path)
        return path

    def _prepare_shell_commands(self, files, *, drop_privileges: bool) -> list[str]:
        for path in files:
            self._validate_materialize_path(path)
        skill_roots = sorted(
            {
                path_checked("/skills/" + PurePosixPath(p).parts[2])
                for p in files
                if p.startswith("/skills/")
            }
        )
        # Empty input roots are visible; file bodies are uploaded only on demand.
        roots = sorted({"/" + PurePosixPath(p).parts[1] for p in files})
        steps: list[str] = [
            shlex.join(["mkdir", "-p", "/output", "/workspace", "/previous"]),
        ]
        if drop_privileges:
            steps.append(shlex.join(["chown", "app:app", "/output", "/workspace"]))
            if self.skills_mode == "replace":
                steps.append(shlex.join(["rm", "-rf", "/skills"]))
            elif skill_roots:
                # Merge by top-level Skill directory so unoverridden image Skills remain readable.
                steps.extend(_chunk_shell_argv(["rm", "-rf"], skill_roots))
        else:
            # Ensure /output and /workspace are writable by the effective UID without CAP_FOWNER:
            # chmod when owned by euid; if owned by another UID (e.g. image built with chown app)
            # and not writable, replace the empty directory under writable '/'.
            steps.append(
                'for _d in /output /workspace; do '
                'if [ -O "$_d" ] && [ ! -L "$_d" ]; then chmod 0755 "$_d" || exit 1; '
                'elif [ ! -w "$_d" ]; then '
                '(cd / && rmdir "$_d" && mkdir -m 0755 "$_d") || exit 1; '
                "fi; done"
            )
            if self.skills_mode == "replace":
                steps.extend(
                    _chunk_shell_loop(
                        ["/skills"],
                        'if [ -d "$_p" ] && [ ! -L "$_p" ]; then chmod -R u+w "$_p" || exit 1; fi',
                    )
                )
                steps.append(shlex.join(["rm", "-rf", "/skills"]))
            elif skill_roots:
                steps.extend(
                    _chunk_shell_loop(
                        ["/skills"],
                        'if [ -d "$_p" ] && [ ! -L "$_p" ]; then chmod u+w "$_p" || exit 1; fi',
                    )
                )
                steps.extend(
                    _chunk_shell_loop(
                        skill_roots,
                        'if [ -d "$_p" ] && [ ! -L "$_p" ]; then chmod -R u+w "$_p" || exit 1; fi',
                    )
                )
                steps.extend(_chunk_shell_argv(["rm", "-rf"], skill_roots))
        if roots:
            steps.extend(_chunk_shell_argv(["mkdir", "-p"], roots))
            steps.extend(_chunk_shell_argv(["chmod", "0555"], roots))
        return _pack_shell_steps(steps)

    async def prepare(self, files, store, profile):
        if self._drop_privileges is not None:
            for cmd in self._prepare_shell_commands(files, drop_privileges=self._drop_privileges):
                await self._run_shell(cmd)
            return
        runuser_cmds = self._prepare_shell_commands(files, drop_privileges=True)
        capdrop_cmds = self._prepare_shell_commands(files, drop_privileges=False)
        if len(runuser_cmds) == 1 and len(capdrop_cmds) == 1:
            probe = shlex.join(["python", "-I", "-c", _CAP_PROBE_SCRIPT])
            combined = (
                f"_foliorun_mode=$({probe}) || exit 1; "
                f'if [ "$_foliorun_mode" = "runuser" ]; then {runuser_cmds[0]}; '
                f'elif [ "$_foliorun_mode" = "none" ]; then {capdrop_cmds[0]}; '
                f"else exit 1; fi && printf '%s\\n' \"$_foliorun_mode\""
            )
            if len(combined.encode("utf-8")) <= _MAX_SHELL_COMMAND_BYTES:
                text = await self._run_shell(combined)
                mode = text.strip()
                if mode not in {"runuser", "none"}:
                    raise RuntimeFault("sandbox_command_failed")
                self._drop_privileges = mode == "runuser"
                return
        drop = await self._detect_user_isolation()
        for cmd in runuser_cmds if drop else capdrop_cmds:
            await self._run_shell(cmd)

    async def materialize(self, path, body, file):
        await self.materialize_many([(path, body, file)])

    async def materialize_many(self, items):
        batch = list(items)
        if not batch:
            return
        seen: set[str] = set()
        for path, _body, _file in batch:
            self._validate_materialize_path(path)
            if path in seen:
                raise RuntimeFault("invalid_path")
            seen.add(path)

        drop = self._drop_privileges
        if drop is None:
            drop = await self._detect_user_isolation()

        parents = sorted({str(PurePosixPath(path).parent) for path, _, _ in batch})
        roots = sorted({"/" + PurePosixPath(path).parts[1] for path, _, _ in batch})
        ancestors: list[str] = []

        if drop:
            for cmd in _chunk_shell_argv(["mkdir", "-p"], parents):
                await self._run_shell(cmd)
        else:
            ancestors = sorted(
                {
                    str(parent)
                    for path, _, _ in batch
                    for parent in PurePosixPath(path).parents
                    if len(parent.parts) >= 2
                },
                key=lambda p: (len(PurePosixPath(p).parts), p),
            )
            steps = [
                *_chunk_shell_loop(
                    ancestors,
                    'if [ -d "$_p" ] && [ ! -L "$_p" ]; then chmod u+w "$_p" || exit 1; fi',
                ),
                *_chunk_shell_argv(["mkdir", "-p"], parents),
                *_chunk_shell_argv(["rm", "-f"], [path for path, _, _ in batch]),
            ]
            for cmd in _pack_shell_steps(steps):
                await self._run_shell(cmd)

        owner_kwargs = {"owner": "root", "group": "root"} if drop else {}
        entries = [
            WriteEntry(path=path, data=body, mode=444, **owner_kwargs) for path, body, _ in batch
        ]
        verified = False
        try:
            await self.box.files.write_files(entries)
            for path, _, file in batch:
                actual = await download_binary(self.box, path, file.blob.size)
                if digest(actual) != file.blob.sha256 or len(actual) != file.blob.size:
                    raise RuntimeFault("materialization_integrity")
            verified = True
        finally:
            if verified:
                if drop:
                    for cmd in _chunk_shell_argv(["chmod", "-R", "a-w"], roots):
                        await self._run_shell(cmd)
                else:
                    # Re-lock only uploaded files and unlocked/created ancestors (deepest-first)
                    # so unoverridden preinstalled image Skills owned by another UID are untouched.
                    lock_targets = [*(path for path, _, _ in batch), *reversed(ancestors)]
                    for cmd in _chunk_shell_argv(["chmod", "a-w"], lock_targets):
                        await self._run_shell(cmd)
            elif not drop:
                lock_targets = [*(path for path, _, _ in batch), *reversed(ancestors)]
                cleanup_cmds = _chunk_shell_loop(
                    lock_targets,
                    'if [ -e "$_p" ] && [ ! -L "$_p" ]; then chmod a-w "$_p"; fi',
                )
                with suppress(Exception):
                    for cmd in cleanup_cmds:
                        await self._run_shell(cmd)
        self._materialized.update(path for path, _, _ in batch)

    async def execute(self, mapping, args, call_id, limits):
        if self.sealed:
            raise RuntimeFault("output_sealed")
        script_target = getattr(mapping, "script", None)
        entrypoint_target = getattr(mapping, "entrypoint", None)
        if (script_target is None) == (entrypoint_target is None):
            raise RuntimeFault("invalid_tool_binding")
        if script_target is not None:
            script = skill_script_checked(script_target)
            if script not in self._materialized:
                raise RuntimeFault("skill_script_missing")
            argv = ("python", script)
        else:
            binding = self.tools.get(entrypoint_target)
            if binding is None:
                raise RuntimeFault("sandbox_binding_unavailable")
            argv = binding.argv
        call = digest(call_id.encode())[:32]
        text = await self.command(
            [
                *argv,
                canonical(args).decode(),
                "--call",
                call,
            ],
            app=True,
            timeout=limits.command_seconds,
        )
        try:
            result = json.loads(text)
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("files"), list)
                or any(not isinstance(path, str) for path in result["files"])
            ):
                raise ValueError("invalid_receipt")
            for path in result["files"]:
                path_checked(path, output=True)
        except Exception:
            raise RuntimeFault("command_receipt_invalid") from None
        return {"kind": "json", "value": result}

    async def seal(self, paths, limits):
        if self.seal_argv is None:
            raise RuntimeFault("sandbox_seal_binding_required")
        if not 0 < len(paths) <= limits.files or len(set(paths)) != len(paths):
            raise RuntimeFault("file_budget")
        for p in paths:
            path_checked(p, output=True)
        text = await self.command(
            [*self.seal_argv, canonical(paths).decode()],
            timeout=limits.command_seconds,
        )
        self.sealed = True
        info = json.loads(text)
        if [f["path"] for f in info] != paths:
            raise RuntimeFault("output_manifest_invalid")
        if sum(f["size"] for f in info) > limits.output_bytes:
            raise RuntimeFault("byte_budget")
        for entry in info:
            entry["media_type"] = (
                mimetypes.guess_type(entry["path"])[0] or "application/octet-stream"
            )
        return info

    async def read_output(self, path, size):
        if not self.sealed:
            raise RuntimeFault("output_not_sealed")
        path_checked(path, output=True)
        return await download_binary(self.box, path, size)

    async def inspect_file(self, path, limits, *, read=False, offset=0, length=1):
        """Read only this session's output via a fixed, isolated sandbox command.

        This is an observation before submission, not a seal or a collector read.
        Never use the SDK's general file download for model-selected paths.
        """
        path_checked(path, output=True)
        if self.sealed:
            raise RuntimeFault("output_sealed")
        source = files("foliorun").joinpath("_sandbox_inspect.py").read_text()
        payload = {
            "path": path, "limit": limits.output_bytes, "read": read,
            "offset": offset, "length": length, "budget": min(limits.text_bytes, 131071),
        }
        fault = None
        result = None
        try:
            text = await self.command(
                ["python", "-I", "-c", source, canonical(payload).decode()],
                app=True, timeout=limits.command_seconds,
            )
            result = json.loads(text)
            errors = {
                "invalid_output_path", "output_missing", "output_unsafe_file",
                "output_changed", "file_too_large", "file_not_utf8", "file_not_text",
                "file_page_budget", "file_inspection_failed",
            }
            if isinstance(result, dict) and set(result) == {"error"}:
                code = result["error"]
                fault = code if isinstance(code, str) and code in errors else (
                    "file_inspection_invalid"
                )
            elif not self._valid_inspection(result, path, limits, read, offset, length):
                fault = "file_inspection_invalid"
        except Exception:
            # No raw command/SDK exception, stdout, path or arguments cross the boundary.
            fault = "file_inspection_failed"
        if fault is not None:
            raise RuntimeFault(fault)
        return result

    async def discover_skills(self, limits, *, exclude=()):
        if self.sealed:
            raise RuntimeFault("output_sealed")
        if self.skills_mode == "replace":
            return {"kind": "json", "value": []}
        source = files("foliorun").joinpath("_sandbox_inspect.py").read_text()
        payload = {
            "mode": "discover_skills",
            "limit": limits.input_bytes,
            "exclude": list(exclude),
            "budget": min(limits.text_bytes, 131071),
        }
        fault = None
        result = None
        try:
            text = await self.command(
                ["python", "-I", "-c", source, canonical(payload).decode()],
                app=True,
                timeout=limits.command_seconds,
            )
            result = json.loads(text)
            errors = {
                "input_unavailable",
                "input_changed",
                "byte_budget",
                "tool_result_invalid",
                "file_inspection_failed",
            }
            if isinstance(result, dict) and set(result) == {"error"}:
                code = result["error"]
                fault = (
                    code if isinstance(code, str) and code in errors else "file_inspection_invalid"
                )
            elif not self._valid_skill_discovery(result, limits, exclude):
                fault = "file_inspection_invalid"
        except Exception:
            fault = "file_inspection_failed"
        if fault is not None:
            raise RuntimeFault(fault)
        return result

    async def inspect_skill_file(
        self, path, limits, *, read=False, offset=0, length=1, exclude=()
    ):
        path_checked(path)
        if not path.startswith("/skills/"):
            raise RuntimeFault("invalid_path")
        if self.sealed:
            raise RuntimeFault("output_sealed")
        if self.skills_mode == "replace":
            raise RuntimeFault("input_missing")
        source = files("foliorun").joinpath("_sandbox_inspect.py").read_text()
        payload = {
            "mode": "skill_file",
            "path": path,
            "limit": limits.input_bytes,
            "read": read,
            "offset": offset,
            "length": length,
            "budget": min(limits.text_bytes, 131071),
            "exclude": list(exclude),
        }
        fault = None
        result = None
        try:
            text = await self.command(
                ["python", "-I", "-c", source, canonical(payload).decode()],
                app=True,
                timeout=limits.command_seconds,
            )
            result = json.loads(text)
            errors = {
                "invalid_path",
                "input_missing",
                "input_unavailable",
                "input_changed",
                "byte_budget",
                "file_not_utf8",
                "file_not_text",
                "file_page_budget",
                "file_inspection_failed",
            }
            if isinstance(result, dict) and set(result) == {"error"}:
                code = result["error"]
                fault = (
                    code if isinstance(code, str) and code in errors else "file_inspection_invalid"
                )
            elif not self._valid_inspection(
                result,
                path,
                limits,
                read,
                offset,
                length,
                size_limit=limits.input_bytes,
            ):
                fault = "file_inspection_invalid"
        except Exception:
            fault = "file_inspection_failed"
        if fault is not None:
            raise RuntimeFault(fault)
        return result

    @staticmethod
    def _valid_skill_discovery(result, limits, exclude):
        if (
            not isinstance(result, dict)
            or set(result) != {"kind", "value"}
            or result["kind"] != "json"
            or not isinstance(result["value"], list)
            or len(canonical(result)) > limits.text_bytes
        ):
            return False
        excluded = {str(item) for item in exclude}
        seen = []
        for item in result["value"]:
            if not isinstance(item, dict) or set(item) != {"path", "name", "description"}:
                return False
            path = item["path"]
            if not isinstance(path, str):
                return False
            try:
                path_checked(path)
            except RuntimeFault:
                return False
            parts = PurePosixPath(path).parts
            if (
                len(parts) != 4
                or parts[1] != "skills"
                or parts[3] != "SKILL.md"
                or parts[2] in excluded
            ):
                return False
            for field in ("name", "description"):
                val = item[field]
                if val is not None and (not isinstance(val, str) or len(val) > 1024):
                    return False
            seen.append(path)
        return seen == sorted(set(seen))

    @staticmethod
    def _valid_inspection(result, path, limits, read, offset, length, *, size_limit=None):
        max_size = limits.output_bytes if size_limit is None else size_limit
        if (
            not isinstance(result, dict) or set(result) != {"kind", "value"}
            or result["kind"] != "json" or not isinstance(result["value"], dict)
            or len(canonical(result)) > limits.text_bytes
        ):
            return False
        value = result["value"]
        if read:
            return (
                set(value) == {"text", "next_offset", "eof"}
                and isinstance(value["text"], str) and len(value["text"]) <= length
                and type(value["next_offset"]) is int
                and value["next_offset"] == offset + len(value["text"])
                and type(value["eof"]) is bool
                and (bool(value["text"]) or value["eof"])
            )
        return (
            set(value) == {"path", "size", "sha256"} and value["path"] == path
            and type(value["size"]) is int and 0 <= value["size"] <= max_size
            and isinstance(value["sha256"], str) and len(value["sha256"]) == 64
            and all(c in "0123456789abcdef" for c in value["sha256"])
        )

    async def close(self):
        await self.box.close()

    async def destroy(self):
        try:
            await self.box.kill()
        finally:
            await self.box.close()
