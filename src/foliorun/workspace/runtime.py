"""WorkspaceRuntime: 4 universal primitives, Tier-1 fast skills, Tier-2 lazy sandbox hydration,
unified Layer-3 deterministic GateHooks, atomic CommitHook, and DuplicateCallGuard.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..chat.contracts import ExecutionScope, Lane, SandboxLimits, TurnContext
from ..chat.plugin import ContextContribution, ContextProvider
from ..chat.runtime import (
    DEFAULT_DUPLICATE_CALL_THRESHOLD,
    DEFAULT_REQUEST_LIMIT,
    DEFAULT_TOOL_CALLS_LIMIT,
    DuplicateCallGuard,
)
from ..chat.sandbox import OpenSandboxConfig
from .errors import WorkspaceAccessError, WorkspaceGateError, WorkspaceSandboxError
from .sandbox_backend import OpenSandboxWorkspaceBackend, WorkspaceSandboxBackend
from .search import DEFAULT_MAX_OUTPUT_CHARS, vfs_ls, vfs_read, vfs_search
from .vfs import WorkspaceVFS, normalize_vfs_path, sha256_bytes

_PROJECT_PATH_REF_RE = re.compile(r"/project/[A-Za-z0-9_.\-/]+")


class GateResult(BaseModel):
    """Structured diagnostic output returned by a Layer-3 deterministic GateHook."""

    model_config = ConfigDict(frozen=True)

    passed: bool
    gate_name: str = ""
    summary: str = ""
    issues: tuple[Any, ...] = ()
    metrics: dict[str, Any] = Field(default_factory=dict)


class CommitResult(BaseModel):
    """Atomic commit receipt returned by a host CommitHook after Layer-3 gates pass."""

    model_config = ConfigDict(frozen=True)

    committed: bool
    artifacts: tuple[dict[str, Any], ...] = ()
    summary: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


@dataclass
class WorkspaceAudit:
    """Observable execution and governance audit trail for a workspace task."""

    winning_lane: Literal["fast", "sandbox"] | None = None
    escalated: bool = False
    escalation_reasons: list[str] = field(default_factory=list)
    sandbox_create_calls: int = 0
    sandbox_attempts: int = 0
    gate_intercepts: int = 0
    script_sha256_history: list[str] = field(default_factory=list)
    tool_trace: list[dict[str, Any]] = field(default_factory=list)
    converged: bool = False
    committed: bool = False
    sandbox_destroyed: bool = False
    duplicate_blocks: int = 0
    last_gate_results: list[GateResult] = field(default_factory=list)


@dataclass
class WorkspaceSkillContext:
    """Context object passed to host-signed Tier-1 built-in skill handlers."""

    vfs: WorkspaceVFS
    scope: ExecutionScope | None
    work_dir: Path
    audit: WorkspaceAudit


GateHook = Callable[[WorkspaceVFS, WorkspaceAudit], GateResult | Awaitable[GateResult]]
CommitHook = Callable[[WorkspaceVFS, WorkspaceAudit], CommitResult | Awaitable[CommitResult]]


async def _call_maybe_async(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    res = fn(*args, **kwargs)
    if inspect.isawaitable(res):
        return await res
    return res


class WorkspaceRuntime:
    """Unified agent workspace runtime exposing 4 universal primitives (ls/search/read/run).

    Execution tiers:
    - Tier 1 (Fast Lane, 0 ``Sandbox.create``): host-signed built-in skill handlers registered
      under ``/skills/...`` execute directly in-process against ``/work/``.
    - Tier 2 (Lazy Sandbox Lane): custom ``python`` or ``bash`` execution lazily creates ONE
      hardened OpenSandbox container, reuses it across repair rounds in the same task, hydrates
      host ``/work/`` (preserving Tier-1 edits), ``/work/.base/`` (RO), ``/skills/`` (RO), and
      on-demand ``/project/`` files, executes, syncs back ``/work/`` safely, and runs the exact
      same Layer-3 ``GateHook`` suite.
    """

    def __init__(
        self,
        vfs: WorkspaceVFS,
        *,
        sandbox_backend: WorkspaceSandboxBackend | None = None,
        sandbox_config: OpenSandboxConfig | None = None,
        sandbox_limits: SandboxLimits | None = None,
        gates: Sequence[GateHook] = (),
        commit_hook: CommitHook | None = None,
        converge_on_gate_pass: bool = True,
        max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
        duplicate_call_threshold: int = DEFAULT_DUPLICATE_CALL_THRESHOLD,
        default_request_limit: int = DEFAULT_REQUEST_LIMIT,
        default_tool_calls_limit: int = DEFAULT_TOOL_CALLS_LIMIT,
    ) -> None:
        self.vfs = vfs
        if sandbox_backend is not None:
            self._sandbox: WorkspaceSandboxBackend | None = sandbox_backend
            self.limits = sandbox_limits or (
                sandbox_config.limits if sandbox_config is not None else SandboxLimits()
            )
        elif sandbox_config is not None:
            self._sandbox = OpenSandboxWorkspaceBackend(sandbox_config)
            self.limits = sandbox_limits or sandbox_config.limits
        else:
            self._sandbox = None
            self.limits = sandbox_limits or SandboxLimits()

        self.gates: list[GateHook] = list(gates)
        self.commit_hook = commit_hook
        self.converge_on_gate_pass = converge_on_gate_pass
        self.max_output_chars = max_output_chars
        self.default_request_limit = default_request_limit
        self.default_tool_calls_limit = default_tool_calls_limit
        self.duplicate_guard = DuplicateCallGuard(threshold=duplicate_call_threshold)
        self.audit = WorkspaceAudit()
        self._closed = False

    def register_gate(self, gate: GateHook) -> None:
        self.gates.append(gate)

    def _record_trace(self, tool_name: str, args: dict[str, Any], outcome: dict[str, Any]) -> None:
        self.audit.tool_trace.append(
            {
                "tool": tool_name,
                "args": args,
                "ok": bool(outcome.get("ok", True)),
                **({"error": outcome["error"]} if "error" in outcome else {}),
                **({"lane": outcome["lane"]} if "lane" in outcome else {}),
            }
        )

    def _check_duplicate(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any] | None:
        block = self.duplicate_guard.check_and_record(tool_name, args)
        if block is None:
            return None
        self.audit.duplicate_blocks += 1
        resp = block.to_tool_response()
        self._record_trace(tool_name, args, resp)
        return resp

    async def ls(self, path: str = "/", max_entries: int = 100) -> dict[str, Any]:
        """Primitive 1: list entries under '/', '/project', '/skills', or '/work'."""
        call_args = {"path": path, "max_entries": max_entries}
        blocked = self._check_duplicate("ls", call_args)
        if blocked is not None:
            return blocked
        try:
            result = await vfs_ls(
                self.vfs,
                path,
                max_entries=max_entries,
                max_output_chars=self.max_output_chars,
            )
        except WorkspaceAccessError as exc:
            result = {"ok": False, "error": exc.code, "message": exc.message}
        self._record_trace("ls", call_args, result)
        return result

    async def search(
        self,
        query: str,
        path: str = "/project",
        offset: int = 0,
        max_matches: int = 12,
        regex: bool = False,
    ) -> dict[str, Any]:
        """Primitive 2: smart multi-term/regex search with pagination and body-over-TOC ranking."""
        call_args = {
            "query": query,
            "path": path,
            "offset": offset,
            "max_matches": max_matches,
            "regex": regex,
        }
        blocked = self._check_duplicate("search", call_args)
        if blocked is not None:
            return blocked
        try:
            result = await vfs_search(
                self.vfs,
                query,
                path=path,
                offset=offset,
                max_matches=max_matches,
                regex=regex,
                max_output_chars=self.max_output_chars,
            )
        except WorkspaceAccessError as exc:
            result = {"ok": False, "error": exc.code, "message": exc.message}
        self._record_trace("search", call_args, result)
        return result

    async def read(
        self,
        path: str,
        start_line: int = 1,
        end_line: int | None = None,
        char_offset: int = 0,
    ) -> dict[str, Any]:
        """Primitive 3: lossless paginated text read across /project, /skills, and /work."""
        call_args = {
            "path": path,
            "start_line": start_line,
            "end_line": end_line,
            "char_offset": char_offset,
        }
        blocked = self._check_duplicate("read", call_args)
        if blocked is not None:
            return blocked
        try:
            result = await vfs_read(
                self.vfs,
                path,
                start_line=start_line,
                end_line=end_line,
                char_offset=char_offset,
                max_output_chars=self.max_output_chars,
            )
        except WorkspaceAccessError as exc:
            result = {"ok": False, "error": exc.code, "message": exc.message}
        self._record_trace("read", call_args, result)
        return result

    async def evaluate_gates(self) -> list[GateResult]:
        """Run all registered Layer-3 deterministic GateHooks against current host /work/."""
        results: list[GateResult] = []
        for idx, hook in enumerate(self.gates):
            raw = await _call_maybe_async(hook, self.vfs, self.audit)
            if isinstance(raw, GateResult):
                res = raw
            elif isinstance(raw, dict):
                res = GateResult.model_validate(raw)
            else:
                res = GateResult(passed=bool(raw), gate_name=f"gate_{idx}")
            results.append(res)
        self.audit.last_gate_results = results
        return results

    async def _run_gates_after_mutation(
        self,
        *,
        lane: Literal["fast", "sandbox"],
    ) -> dict[str, Any]:
        if not self.gates:
            self.audit.winning_lane = lane
            return {"gates_ran": False, "gate_passed": True, "converged": False, "gates": []}

        results = await self.evaluate_gates()
        all_passed = all(r.passed for r in results)
        serialized = [r.model_dump(mode="json") for r in results]
        if all_passed:
            self.audit.winning_lane = lane
            if self.converge_on_gate_pass:
                self.audit.converged = True
            return {
                "gates_ran": True,
                "gate_passed": True,
                "converged": self.audit.converged,
                "gates": serialized,
                **(
                    {
                        "hint": (
                            "All deterministic gates passed. Workspace has converged; "
                            "stop editing and report completion."
                        )
                    }
                    if self.audit.converged
                    else {}
                ),
            }

        self.audit.gate_intercepts += 1
        failed_reasons = [
            f"{r.gate_name or 'gate'}: {r.summary or 'failed'}" for r in results if not r.passed
        ]
        self.audit.escalation_reasons.extend(failed_reasons)
        return {
            "gates_ran": True,
            "gate_passed": False,
            "converged": False,
            "gates": serialized,
            "hint": (
                "Deterministic gate check failed. Fix the reported issues via a skill "
                "or escalate to run(mode='python' | 'bash') to repair /work/."
            ),
        }

    async def _collect_project_files_for_hydration(
        self,
        explicit_paths: Sequence[str] | None,
        source_text: str,
    ) -> dict[str, bytes]:
        """Lazily resolve ONLY explicitly requested or referenced /project/... files."""
        requested: set[str] = set()
        for p in explicit_paths or ():
            norm = normalize_vfs_path(p)
            if not norm.startswith("/project/"):
                raise WorkspaceAccessError(
                    "invalid_project_sync_path",
                    f"sync_project_paths entries must be under /project/: {p}",
                )
            requested.add(norm)

        # Auto-detect referenced /project/... paths only if they exist in the project catalog.
        matches = set(_PROJECT_PATH_REF_RE.findall(source_text or ""))
        if matches:
            catalog_paths = {
                e.path for e in await self.vfs.list_entries("/project") if e.kind == "file"
            }
            for candidate in matches:
                cleaned = candidate.rstrip(".,;:\"'`)")
                if cleaned in catalog_paths:
                    requested.add(cleaned)

        hydrated: dict[str, bytes] = {}
        for p in sorted(requested):
            hydrated[p] = await self.vfs.read_bytes(p)
        return hydrated

    async def _ensure_sandbox_started(self, *, reason: str) -> WorkspaceSandboxBackend:
        if self._sandbox is None:
            raise WorkspaceSandboxError(
                "sandbox_unconfigured",
                "Tier-2 sandbox execution requires sandbox_backend or sandbox_config",
            )
        if not self._sandbox.is_running:
            await self._sandbox.start(scope=self.vfs.scope)
            self.audit.sandbox_create_calls += 1
            self.audit.escalated = True
            if reason and reason not in self.audit.escalation_reasons:
                self.audit.escalation_reasons.append(reason)
        else:
            self.audit.escalated = True
        return self._sandbox

    async def run(
        self,
        mode: Literal["skill", "python", "bash"] = "skill",
        script: str | None = None,
        code: str | None = None,
        command: str | None = None,
        args: dict[str, Any] | None = None,
        sync_project_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Primitive 4: Tier-1 host-signed skill (0 containers) or Tier-2 lazy hydrated sandbox."""
        call_args = {
            "mode": mode,
            "script": script,
            "code": code,
            "command": command,
            "args": args or {},
            "sync_project_paths": list(sync_project_paths or ()),
        }
        blocked = self._check_duplicate("run", call_args)
        if blocked is not None:
            return blocked

        if self.audit.converged and self.converge_on_gate_pass:
            resp = {
                "ok": True,
                "converged": True,
                "already_converged": True,
                "winning_lane": self.audit.winning_lane,
                "hint": (
                    "Workspace already passed all deterministic gates and converged. Stop editing."
                ),
            }
            self._record_trace("run", call_args, resp)
            return resp

        if mode == "skill":
            if not script:
                resp = {
                    "ok": False,
                    "error": "missing_script",
                    "message": "mode='skill' requires a canonical script path under /skills/...",
                }
                self._record_trace("run", call_args, resp)
                return resp
            try:
                norm_script = normalize_vfs_path(script)
            except WorkspaceAccessError as exc:
                resp = {"ok": False, "error": exc.code, "message": exc.message}
                self._record_trace("run", call_args, resp)
                return resp
            if not norm_script.startswith("/skills/"):
                resp = {
                    "ok": False,
                    "error": "invalid_skill_path",
                    "message": "mode='skill' script must reside under /skills/...",
                }
                self._record_trace("run", call_args, resp)
                return resp

            handler = self.vfs.skill_mount.get_handler(norm_script)
            if handler is not None:
                # Tier 1 — Host-signed built-in skill handler (0 Sandbox.create calls!).
                try:
                    sig = self.vfs.skill_mount.verify_handler_signature(handler)
                except WorkspaceAccessError as exc:
                    resp = {"ok": False, "error": exc.code, "message": exc.message}
                    self._record_trace("run", call_args, resp)
                    return resp
                self.audit.script_sha256_history.append(sig)
                before_hashes = self.vfs.work_snapshot_hashes()
                skill_ctx = WorkspaceSkillContext(
                    vfs=self.vfs,
                    scope=self.vfs.scope,
                    work_dir=self.vfs.work_dir,
                    audit=self.audit,
                )
                try:
                    raw_out = await _call_maybe_async(handler.handler, skill_ctx, dict(args or {}))
                except WorkspaceAccessError as exc:
                    resp = {"ok": False, "lane": "fast", "error": exc.code, "message": exc.message}
                    self._record_trace("run", call_args, resp)
                    return resp
                except Exception as exc:
                    resp = {
                        "ok": False,
                        "lane": "fast",
                        "error": "skill_execution_failed",
                        "message": f"{type(exc).__name__}: {exc}",
                    }
                    self._record_trace("run", call_args, resp)
                    return resp

                after_hashes = self.vfs.work_snapshot_hashes()
                mutated = handler.mutates_work or (before_hashes != after_hashes)
                gate_info = (
                    await self._run_gates_after_mutation(lane="fast")
                    if mutated
                    else {"gates_ran": False, "gate_passed": True, "converged": False, "gates": []}
                )
                resp = {
                    "ok": True,
                    "lane": "fast",
                    "script": norm_script,
                    "output": raw_out,
                    "mutated_work": before_hashes != after_hashes,
                    **gate_info,
                }
                self._record_trace("run", call_args, resp)
                return resp

            # Not a host-signed handler: escalate existing .py skill scripts safely to Tier 2.
            if not self.vfs.skill_mount.has_file(norm_script):
                resp = {
                    "ok": False,
                    "error": "skill_not_found",
                    "message": f"No skill script or handler found at {norm_script}",
                }
                self._record_trace("run", call_args, resp)
                return resp

            script_bytes = self.vfs.skill_mount.read_bytes(norm_script)
            self.audit.script_sha256_history.append(sha256_bytes(script_bytes))
            import json as _json
            import shlex as _shlex

            payload_arg = _json.dumps(args or {}, ensure_ascii=False)
            escalated_cmd = _shlex.join(["python3", norm_script, payload_arg])
            return await self._run_in_sandbox(
                exec_mode="bash",
                payload=escalated_cmd,
                call_args=call_args,
                sync_project_paths=sync_project_paths,
                reason=f"unsigned_skill_script:{norm_script}",
            )

        if mode == "python":
            if not code or not code.strip():
                resp = {
                    "ok": False,
                    "error": "missing_code",
                    "message": "mode='python' requires code",
                }
                self._record_trace("run", call_args, resp)
                return resp
            self.audit.script_sha256_history.append(sha256_bytes(code.encode("utf-8")))
            return await self._run_in_sandbox(
                exec_mode="python",
                payload=code,
                call_args=call_args,
                sync_project_paths=sync_project_paths,
                reason="custom_python",
            )

        if mode == "bash":
            if not command or not command.strip():
                resp = {
                    "ok": False,
                    "error": "missing_command",
                    "message": "mode='bash' requires command",
                }
                self._record_trace("run", call_args, resp)
                return resp
            self.audit.script_sha256_history.append(sha256_bytes(command.encode("utf-8")))
            return await self._run_in_sandbox(
                exec_mode="bash",
                payload=command,
                call_args=call_args,
                sync_project_paths=sync_project_paths,
                reason="custom_bash",
            )

        resp = {
            "ok": False,
            "error": "invalid_mode",
            "message": f"Unsupported mode {mode!r}; expected 'skill', 'python', or 'bash'",
        }
        self._record_trace("run", call_args, resp)
        return resp

    async def _run_in_sandbox(
        self,
        *,
        exec_mode: Literal["python", "bash"],
        payload: str,
        call_args: dict[str, Any],
        sync_project_paths: Sequence[str] | None,
        reason: str,
    ) -> dict[str, Any]:
        try:
            backend = await self._ensure_sandbox_started(reason=reason)
            project_files = await self._collect_project_files_for_hydration(
                sync_project_paths, payload
            )
            before_hashes = self.vfs.work_snapshot_hashes()
            await backend.hydrate(
                work_files=self.vfs.iter_work_files(include_base=False),
                base_files=self.vfs.iter_base_files(),
                skill_files=self.vfs.skill_mount.all_files(),
                project_files=project_files,
            )
            self.audit.sandbox_attempts += 1
            stdout_budget = min(self.max_output_chars, self.limits.max_stdout_chars)
            if exec_mode == "python":
                exec_res = await backend.exec_python(
                    payload,
                    timeout_seconds=self.limits.command_timeout_seconds,
                    max_stdout_chars=stdout_budget,
                )
            else:
                exec_res = await backend.exec_bash(
                    payload,
                    timeout_seconds=self.limits.command_timeout_seconds,
                    max_stdout_chars=stdout_budget,
                )

            harvested = await backend.harvest_work(
                max_file_bytes=self.limits.max_output_file_bytes,
                max_total_bytes=self.limits.max_sync_back_total_bytes,
                max_files=max(self.limits.max_output_files, 100),
            )
            self.vfs.apply_sync_back(
                harvested,
                max_file_bytes=self.limits.max_output_file_bytes,
                max_total_bytes=self.limits.max_sync_back_total_bytes,
                max_files=max(self.limits.max_output_files, 100),
            )
            after_hashes = self.vfs.work_snapshot_hashes()
        except (WorkspaceAccessError, WorkspaceSandboxError) as exc:
            resp = {"ok": False, "lane": "sandbox", "error": exc.code, "message": exc.message}
            self._record_trace("run", call_args, resp)
            return resp

        mutated = before_hashes != after_hashes
        exec_ok = exec_res.exit_code == 0 and not exec_res.timed_out
        gate_info = (
            await self._run_gates_after_mutation(lane="sandbox")
            if (mutated and exec_ok)
            else {"gates_ran": False, "gate_passed": exec_ok, "converged": False, "gates": []}
        )
        # Bound stdout + stderr so total returned dict stays compact.
        stdout_clip = exec_res.stdout[: max(256, self.max_output_chars - 600)]
        stderr_clip = exec_res.stderr[:500] if exec_res.stderr else ""
        resp = {
            "ok": exec_ok,
            "lane": "sandbox",
            "mode": exec_mode,
            "exit_code": exec_res.exit_code,
            "timed_out": exec_res.timed_out,
            "stdout": stdout_clip,
            **({"stderr": stderr_clip} if stderr_clip else {}),
            "mutated_work": mutated,
            "sandbox_id": backend.sandbox_id,
            **gate_info,
        }
        self._record_trace("run", call_args, resp)
        return resp

    async def commit(self) -> CommitResult:
        """Atomically commit validated /work/ outputs via CommitHook (fail closed)."""
        self.vfs.verify_base_integrity()
        if self.gates:
            # Always re-evaluate all registered gates against the live /work/ tree
            # so failed sandbox commands, direct host edits, or newly added gates
            # can never slip past stale cached gate results.
            results = await self.evaluate_gates()
            if not all(r.passed for r in results):
                # Invalidate stale convergence so callers can run repairs after a failed commit.
                self.audit.converged = False
                raise WorkspaceGateError(
                    "gate_not_passed",
                    "Cannot commit workspace: one or more deterministic GateHooks failed",
                )
        if self.commit_hook is None:
            diff = self.vfs.diff_from_base()
            self.audit.committed = True
            return CommitResult(
                committed=True,
                summary="Workspace verified (no CommitHook configured)",
                metadata={
                    "added": list(diff.added),
                    "modified": list(diff.modified),
                    "deleted": list(diff.deleted),
                },
            )
        raw = await _call_maybe_async(self.commit_hook, self.vfs, self.audit)
        res = raw if isinstance(raw, CommitResult) else CommitResult.model_validate(raw)
        if res.committed:
            self.audit.committed = True
        return res

    async def close(self) -> None:
        """Guarantee sandbox destruction and temporary /work/ cleanup (shielded in finally)."""
        if self._closed:
            return
        self._closed = True
        try:
            if self._sandbox is not None and self._sandbox.is_running:
                await self._sandbox.destroy()
                self.audit.sandbox_destroyed = True
        finally:
            self.vfs.close()

    async def __aenter__(self) -> WorkspaceRuntime:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    def build_toolset(self) -> Any:
        """Build a PydanticAI FunctionToolset exposing the 4 universal primitives."""
        return build_workspace_toolset(self)

    def as_context_provider(
        self,
        *,
        name: str = "foliorun-workspace",
        instructions: str | None = None,
    ) -> ContextProvider:
        """Adapt this WorkspaceRuntime into a ChatRuntime ContextProvider."""
        runtime = self
        default_instr = (
            instructions
            if instructions is not None
            else (
                "## Unified CoW Workspace & Transparent Execution Environment\n"
                "You operate over a unified three-partition POSIX workspace via 4 tools "
                "(`ls`, `search`, `read`, `run`):\n"
                "- `/project/...` (read-only): lazy project data projection.\n"
                "- `/skills/...` (read-only): skill guides, shared helpers, and official "
                "host-signed skill entries.\n"
                "- `/work/...` (read-write copy-on-write): isolated working copy paired with "
                "immutable `/work/.base/...` snapshots.\n"
                "\n"
                "### Execution Environment & Lifecycle\n"
                "- **Host-executed official skills** (`run(mode='skill', script='/skills/...')`): "
                "execute directly inside the **host application process** (zero container startup) "
                "against `/work/`. Do NOT try to run or import host-executed skills inside "
                "sandbox `python`/`bash`.\n"
                "- **Isolated sandbox execution** (`run(mode='python' | 'bash', ...)`): "
                "lazily provisions an **egress-denied OpenSandbox container** (no outbound "
                "internet, privilege-dropped, `/project`, `/skills`, `/work/.base` read-only), "
                "hydrates `/work/` + requested `/project/` files, and syncs `/work/` changes "
                "back to the host after execution.\n"
                "- **Deterministic gates & atomic commit**: every `/work/` mutation (host skill "
                "or sandbox) is validated by Layer-3 deterministic gates; outputs commit "
                "atomically only after gates pass, and the container is destroyed when the task "
                "ends.\n"
                "- Paginate `search` via `offset` and `read` via `start_line`/`char_offset`.\n"
            )
        )

        class _WorkspaceContextProvider:
            @property
            def name(self) -> str:
                return name

            def provide(self, ctx: TurnContext, *, lane: Lane) -> ContextContribution:
                return ContextContribution(
                    instructions=default_instr,
                    toolsets=(runtime.build_toolset(),),
                )

        return _WorkspaceContextProvider()


def build_workspace_toolset(runtime: WorkspaceRuntime) -> Any:
    """Build a PydanticAI FunctionToolset exposing ONLY the 4 universal primitives:
    ``ls``, ``search``, ``read``, and ``run``.

    Tool JSON schemas strictly omit all server-bound scope fields (no ``project_id``,
    ``tenant_id``, or ``company_id``).
    """
    from pydantic_ai.toolsets import FunctionToolset

    async def ls(path: str = "/", max_entries: int = 100) -> dict[str, Any]:
        """List files and directories under '/', '/project', '/skills', or '/work'."""
        return await runtime.ls(path=path, max_entries=max_entries)

    async def search(
        query: str,
        path: str = "/project",
        offset: int = 0,
        max_matches: int = 12,
        regex: bool = False,
    ) -> dict[str, Any]:
        """Search text with multi-term matching, body-over-TOC ranking, and pagination."""
        return await runtime.search(
            query=query,
            path=path,
            offset=offset,
            max_matches=max_matches,
            regex=regex,
        )

    async def read(
        path: str,
        start_line: int = 1,
        end_line: int | None = None,
        char_offset: int = 0,
    ) -> dict[str, Any]:
        """Read a bounded UTF-8 slice of a file under /project, /skills, or /work."""
        return await runtime.read(
            path=path,
            start_line=start_line,
            end_line=end_line,
            char_offset=char_offset,
        )

    async def run(
        mode: Literal["skill", "python", "bash"] = "skill",
        script: str | None = None,
        code: str | None = None,
        command: str | None = None,
        args: dict[str, Any] | None = None,
        sync_project_paths: list[str] | None = None,
    ) -> dict[str, Any]:
        """Execute a host-signed skill or custom code in an isolated OpenSandbox container.

        - ``mode="skill"``: runs a registered `/skills/...` handler inside the **host
          application process** directly against `/work/` (zero container startup).
        - ``mode="python"`` / ``mode="bash"``: lazily runs inside an **egress-denied isolated
          OpenSandbox container** (no outbound internet, `/work` synced back to host, verified
          by Layer-3 gates before atomic commit, container destroyed when the task finishes).
        """
        return await runtime.run(
            mode=mode,
            script=script,
            code=code,
            command=command,
            args=args,
            sync_project_paths=sync_project_paths,
        )

    return FunctionToolset([ls, search, read, run], sequential=True)
