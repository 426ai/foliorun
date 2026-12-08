"""Unified dual-lane ChatRuntime orchestrator with ContextProviders, CustomEvent passthrough,
relaxed safety fuses, and consecutive duplicate-call detection.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .agui import strip_thinking_tags
from .contracts import Lane, SandboxTelemetry, TurnContext, TurnResult
from .errors import SandboxError
from .plugin import ChatAppPlugin, ContextContribution, ContextProvider
from .router import ExecutionRouter, is_inline_vision_image
from .sandbox import OpenSandboxConfig, SafeSandboxWorkspace
from .storage import MemoryStagingStore, StagingStoreProtocol

EventCallback = Callable[[dict[str, Any]], None]

DEFAULT_REQUEST_LIMIT = 60
DEFAULT_TOOL_CALLS_LIMIT = 120
DEFAULT_DUPLICATE_CALL_THRESHOLD = 2

_SANDBOX_LANE_INSTRUCTIONS = (
    "\n## On-Demand Isolated Sandbox Workspace Rules\n"
    "You are running inside an ephemeral isolated sandbox container. "
    "Uploaded non-image files are mounted under `/workspace/input/`:\n"
    "1. For `.zip` archives, call `safe_extract_zip(archive_path)` (omit `dest_dir` to use "
    "an isolated directory with Zip Slip and zip-bomb protection).\n"
    "2. `/workspace/work/` is ephemeral scratch storage destroyed when the turn ends.\n"
    "3. Call `export_sandbox_output` ONLY for final artifacts that should be promoted to "
    "session staging and returned with an `artifact_id`.\n"
    "4. Never fabricate figures, dates, or identifiers that do not exist in the files.\n"
)


@dataclass(frozen=True)
class DuplicateCallBlock:
    """Structured guidance returned when consecutive identical tool calls exceed threshold."""

    tool_name: str
    canonical_args: str
    consecutive_count: int
    threshold: int
    hint: str

    def to_tool_response(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "duplicate_tool_call",
            "tool_name": self.tool_name,
            "consecutive_count": self.consecutive_count,
            "threshold": self.threshold,
            "hint": self.hint,
        }


class DuplicateCallGuard:
    """Detect and intercept consecutive identical ``(tool_name, canonical_args)`` tool calls.

    Allows up to ``threshold`` consecutive identical calls (default: 2). On the next
    consecutive identical call (``count > threshold``), returns a ``DuplicateCallBlock``
    guiding the model to change query terms, paginate with ``offset``, or switch strategy.
    """

    def __init__(self, *, threshold: int = DEFAULT_DUPLICATE_CALL_THRESHOLD) -> None:
        if threshold < 1:
            raise ValueError("threshold must be >= 1")
        self.threshold = threshold
        self._last_key: tuple[str, str] | None = None
        self._consecutive_count: int = 0
        self.blocked_count: int = 0

    @staticmethod
    def canonicalize_args(args: Any) -> str:
        """Normalize tool arguments into a deterministic canonical JSON string."""
        if args is None:
            return "{}"
        if isinstance(args, str):
            try:
                parsed = json.loads(args)
                return json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            except Exception:
                return json.dumps(args, ensure_ascii=False)
        try:
            return json.dumps(
                args, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
            )
        except Exception:
            return repr(args)

    def check_and_record(self, tool_name: str, args: Any) -> DuplicateCallBlock | None:
        """Record a call and block when consecutive duplicates exceed threshold."""
        canonical = self.canonicalize_args(args)
        key = (tool_name, canonical)
        if key == self._last_key:
            self._consecutive_count += 1
        else:
            self._last_key = key
            self._consecutive_count = 1

        if self._consecutive_count > self.threshold:
            self.blocked_count += 1
            hint = (
                f"Blocked repeated identical call to `{tool_name}` "
                f"({self._consecutive_count} consecutive calls with the same arguments). "
                "Do not repeat the exact same call: try different search keywords, pass a "
                "larger `offset` to paginate, read a specific file range, or change approach."
            )
            return DuplicateCallBlock(
                tool_name=tool_name,
                canonical_args=canonical,
                consecutive_count=self._consecutive_count,
                threshold=self.threshold,
                hint=hint,
            )
        return None

    def reset(self) -> None:
        self._last_key = None
        self._consecutive_count = 0


def _extract_custom_events(metadata: Any) -> list[tuple[str, Any]]:
    """Extract ``(name, value)`` custom events from PydanticAI ``ToolReturn.metadata``."""
    if metadata is None:
        return []

    found: list[tuple[str, Any]] = []

    def _visit(item: Any) -> None:
        if item is None:
            return
        if isinstance(item, Mapping):
            if "custom_events" in item and isinstance(item["custom_events"], Sequence):
                if not isinstance(item["custom_events"], (str, bytes)):
                    for sub in item["custom_events"]:
                        _visit(sub)
            if "ag_ui_events" in item and isinstance(item["ag_ui_events"], Sequence):
                if not isinstance(item["ag_ui_events"], (str, bytes)):
                    for sub in item["ag_ui_events"]:
                        _visit(sub)
            if "custom_event" in item:
                _visit(item["custom_event"])
            if "name" in item and (
                str(item.get("type") or "").upper() in {"", "CUSTOM"}
                and "custom_events" not in item
                and "custom_event" not in item
                and "ag_ui_events" not in item
            ):
                found.append((str(item["name"]), item.get("value")))
            return

        if isinstance(item, (list, tuple)):
            for sub in item:
                _visit(sub)
            return

        cls_name = type(item).__name__
        ev_type = str(getattr(item, "type", "") or "").upper()
        if (cls_name == "CustomEvent" or ev_type == "CUSTOM") and hasattr(item, "name"):
            found.append((str(item.name), getattr(item, "value", None)))

    _visit(metadata)
    return found


def _wrap_toolset_with_duplicate_guard(toolset: Any, guard: DuplicateCallGuard) -> Any:
    """Wrap a PydanticAI toolset so consecutive duplicate tool calls are intercepted safely."""
    from pydantic_ai.toolsets import WrapperToolset

    class _DuplicateGuardedToolset(WrapperToolset[Any]):
        async def call_tool(
            self,
            name: str,
            tool_args: dict[str, Any],
            ctx: Any,
            tool: Any,
        ) -> Any:
            block = guard.check_and_record(name, tool_args)
            if block is not None:
                return block.to_tool_response()
            return await super().call_tool(name, tool_args, ctx, tool)

    return _DuplicateGuardedToolset(toolset)


class ChatRuntime:
    """Plugin-based dual-speed AI chat runtime.

    - Light text/image turns take the zero-container Fast Lane.
    - Complex file turns lazily provision an ephemeral OpenSandbox container, merge
      sandbox + provider + plugin toolsets, promote ONLY explicit ``/workspace/output/``
      files, and guarantee container destruction.
    - Supports composable ``base_providers`` / per-turn ``providers`` (``ContextProvider``),
      ``ToolReturn`` custom ``CustomEvent`` passthrough, ``model_settings`` / ``retries`` /
      ``timeout``, relaxed safety fuses (60 requests / 120 tool calls), and consecutive
      duplicate tool-call interception.
    """

    def __init__(
        self,
        *,
        store: StagingStoreProtocol | None = None,
        router: ExecutionRouter | None = None,
        sandbox_config: OpenSandboxConfig | None = None,
        base_providers: Sequence[ContextProvider] = (),
        default_request_limit: int = DEFAULT_REQUEST_LIMIT,
        default_tool_calls_limit: int = DEFAULT_TOOL_CALLS_LIMIT,
        duplicate_call_threshold: int | None = DEFAULT_DUPLICATE_CALL_THRESHOLD,
    ) -> None:
        self.store: StagingStoreProtocol = store if store is not None else MemoryStagingStore()
        self.router = router or ExecutionRouter()
        self.sandbox_config = sandbox_config
        self.base_providers: tuple[ContextProvider, ...] = tuple(base_providers)
        self.default_request_limit = default_request_limit
        self.default_tool_calls_limit = default_tool_calls_limit
        self.duplicate_call_threshold = duplicate_call_threshold

    async def _collect_provider_contributions(
        self,
        ctx: TurnContext,
        *,
        lane: Lane,
        extra_providers: Sequence[ContextProvider],
    ) -> tuple[list[str], list[Any]]:
        instructions_parts: list[str] = []
        toolsets: list[Any] = []
        for provider in (*self.base_providers, *extra_providers):
            raw = provider.provide(ctx, lane=lane)
            if inspect.isawaitable(raw):
                raw = await raw
            if raw is None:
                continue
            if isinstance(raw, str):
                if raw.strip():
                    instructions_parts.append(raw)
            elif isinstance(raw, ContextContribution):
                if raw.instructions.strip():
                    instructions_parts.append(raw.instructions)
                if raw.toolsets:
                    toolsets.extend(raw.toolsets)
                if raw.metadata:
                    ctx.metadata.update(raw.metadata)
            else:
                instr = getattr(raw, "instructions", "")
                if isinstance(instr, str) and instr.strip():
                    instructions_parts.append(instr)
                tsets = getattr(raw, "toolsets", ())
                if tsets:
                    toolsets.extend(tsets)
                meta = getattr(raw, "metadata", None)
                if isinstance(meta, Mapping):
                    ctx.metadata.update(meta)
        return instructions_parts, toolsets

    async def _build_fast_lane_prompt(self, ctx: TurnContext) -> Any:
        """Build multimodal prompt for Fast Lane inline vision images when user_prompt is None."""
        inline_images = [att for att in ctx.attachments if is_inline_vision_image(att)]
        if not inline_images:
            return ctx.message
        from pydantic_ai import BinaryContent

        parts: list[Any] = []
        if ctx.message:
            parts.append(ctx.message)
        for att in inline_images:
            raw = await asyncio.to_thread(self.store.read_staging_bytes, att.artifact_id)
            media = (att.media_type or "image/png").split(";", 1)[0].strip().lower()
            parts.append(BinaryContent(data=raw, media_type=media))
        return parts

    async def run_turn(
        self,
        ctx: TurnContext,
        plugin: ChatAppPlugin,
        model: Any,
        *,
        user_prompt: Any = None,
        message_history: Sequence[Any] | None = None,
        providers: Sequence[ContextProvider] = (),
        request_limit: int | None = None,
        tool_calls_limit: int | None = None,
        model_settings: Any = None,
        retries: int = 1,
        timeout: float | None = None,
        duplicate_call_threshold: int | None = None,
        on_event: EventCallback | None = None,
        on_sandbox_created: Callable[[str], Awaitable[None]] | None = None,
        result_validator: Callable[[Any], None] | None = None,
    ) -> TurnResult:
        """Execute one chat turn via Fast Lane or On-Demand Sandbox Lane."""
        t_start = time.perf_counter()
        lane = self.router.select_lane(ctx, plugin)
        events: list[dict[str, Any]] = []

        effective_req_limit = self.default_request_limit if request_limit is None else request_limit
        effective_tool_limit = (
            self.default_tool_calls_limit if tool_calls_limit is None else tool_calls_limit
        )
        effective_dup_threshold = (
            self.duplicate_call_threshold
            if duplicate_call_threshold is None
            else duplicate_call_threshold
        )

        def emit(kind: str, **payload: Any) -> None:
            ev = {"type": kind, "run_id": ctx.run_id, "lane": lane.value, **payload}
            events.append(ev)
            if on_event is not None:
                on_event(ev)

        emit("RUN_STARTED", app_id=plugin.app_id, session_id=ctx.session_id)

        provider_instructions, provider_toolsets = await self._collect_provider_contributions(
            ctx, lane=lane, extra_providers=providers
        )

        telemetry = SandboxTelemetry(lane=lane)
        captured_messages: tuple[Any, ...] = ()
        if lane == Lane.FAST:
            effective_prompt = (
                await self._build_fast_lane_prompt(ctx) if user_prompt is None else user_prompt
            )
            raw_reply, agent_ms, captured_messages = await self._run_agent(
                ctx=ctx,
                plugin=plugin,
                model=model,
                lane=Lane.FAST,
                user_prompt=effective_prompt,
                message_history=message_history,
                extra_instructions="\n\n".join(provider_instructions),
                extra_toolsets=tuple(provider_toolsets),
                request_limit=effective_req_limit,
                tool_calls_limit=effective_tool_limit,
                model_settings=model_settings,
                retries=retries,
                timeout=timeout,
                duplicate_call_threshold=effective_dup_threshold,
                emit=emit,
                result_validator=result_validator,
            )
            telemetry.agent_ms = agent_ms
        else:
            if self.sandbox_config is None:
                raise SandboxError(
                    "sandbox_unconfigured",
                    "Sandbox lane selected but OpenSandboxConfig is not provided",
                )
            emit("STEP_STARTED", step_name="sandbox_provision")
            workspace = SafeSandboxWorkspace(
                self.sandbox_config,
                store=self.store,
                ctx=ctx,
                on_sandbox_created=on_sandbox_created,
            )
            provision_finished = False
            cleanup_started = False
            try:
                async with workspace:
                    telemetry.sandbox_created = True
                    telemetry.sandbox_id = workspace.sandbox_id
                    telemetry.cold_start_ms = workspace.cold_start_ms
                    telemetry.upload_ms = workspace.upload_ms
                    emit(
                        "STEP_FINISHED",
                        step_name="sandbox_provision",
                        sandbox_id=workspace.sandbox_id,
                        cold_start_ms=workspace.cold_start_ms,
                    )
                    provision_finished = True

                    entries = (
                        workspace.input_entries()
                        if hasattr(workspace, "input_entries")
                        else [
                            ("", name, path)
                            for name, path in sorted(workspace._input_paths.items())
                        ]
                    )
                    input_manifest = "\n".join(
                        f"- {name} (id={aid}) -> {path}" if aid else f"- {name} -> {path}"
                        for aid, name, path in entries
                    )
                    sandbox_prompt_parts = list(provider_instructions)
                    sandbox_block = _SANDBOX_LANE_INSTRUCTIONS
                    if input_manifest:
                        sandbox_block += f"\nMounted input files:\n{input_manifest}\n"
                    sandbox_prompt_parts.append(sandbox_block)

                    try:
                        raw_reply, agent_ms, captured_messages = await self._run_agent(
                            ctx=ctx,
                            plugin=plugin,
                            model=model,
                            lane=Lane.SANDBOX,
                            user_prompt=user_prompt,
                            message_history=message_history,
                            extra_instructions="\n\n".join(sandbox_prompt_parts),
                            extra_toolsets=(workspace.build_toolset(), *provider_toolsets),
                            request_limit=effective_req_limit,
                            tool_calls_limit=effective_tool_limit,
                            model_settings=model_settings,
                            retries=retries,
                            timeout=timeout,
                            duplicate_call_threshold=effective_dup_threshold,
                            emit=emit,
                            result_validator=result_validator,
                        )
                        telemetry.agent_ms = agent_ms
                        telemetry.extract_ms = workspace.extract_ms
                        telemetry.promote_ms = workspace.promote_ms
                        telemetry.promoted_output_count = len(ctx.promoted_artifacts)
                    finally:
                        emit("STEP_STARTED", step_name="sandbox_cleanup")
                        cleanup_started = True
            finally:
                if not provision_finished:
                    emit(
                        "STEP_FINISHED",
                        step_name="sandbox_provision",
                        sandbox_id=workspace.sandbox_id,
                    )
                telemetry.sandbox_killed = workspace.killed
                telemetry.cleanup_ms = workspace.cleanup_ms
                telemetry.cleanup_error = workspace.cleanup_error
                if not cleanup_started:
                    emit("STEP_STARTED", step_name="sandbox_cleanup")
                emit(
                    "STEP_FINISHED",
                    step_name="sandbox_cleanup",
                    sandbox_id=workspace.sandbox_id,
                    killed=workspace.killed,
                    cleanup_ms=workspace.cleanup_ms,
                )

        emit("STEP_STARTED", step_name="plugin_commit")
        final_reply, plugin_payload, business_assets = await plugin.on_turn_complete(
            strip_thinking_tags(raw_reply),
            ctx,
        )
        ctx.business_assets.extend(business_assets)
        emit(
            "STEP_FINISHED",
            step_name="plugin_commit",
            business_asset_count=len(business_assets),
        )

        telemetry.total_ms = round((time.perf_counter() - t_start) * 1000.0, 1)
        emit("RUN_FINISHED", total_ms=telemetry.total_ms)
        return TurnResult(
            run_id=ctx.run_id,
            lane=lane,
            reply=final_reply,
            telemetry=telemetry,
            promoted_artifacts=tuple(ctx.promoted_artifacts),
            business_assets=tuple(ctx.business_assets),
            plugin_result=plugin_payload,
            events=tuple(events),
            messages=captured_messages,
        )

    async def _run_agent(
        self,
        *,
        ctx: TurnContext,
        plugin: ChatAppPlugin,
        model: Any,
        lane: Lane,
        user_prompt: Any,
        message_history: Sequence[Any] | None,
        extra_instructions: str,
        extra_toolsets: tuple[Any, ...],
        request_limit: int,
        tool_calls_limit: int,
        model_settings: Any,
        retries: int,
        timeout: float | None,
        duplicate_call_threshold: int | None,
        emit: Callable[..., None],
        result_validator: Callable[[Any], None] | None = None,
    ) -> tuple[str, float, tuple[Any, ...]]:
        from pydantic_ai import Agent
        from pydantic_ai.messages import (
            FunctionToolCallEvent,
            FunctionToolResultEvent,
            PartDeltaEvent,
            PartStartEvent,
            TextPart,
            TextPartDelta,
            ThinkingPart,
            ThinkingPartDelta,
        )
        from pydantic_ai.usage import UsageLimits

        instructions = plugin.build_instructions(ctx, lane=lane)
        if extra_instructions:
            instructions = f"{instructions}\n\n{extra_instructions}"

        raw_toolsets = [*extra_toolsets, *plugin.build_toolsets(ctx, lane=lane)]
        if duplicate_call_threshold is not None and duplicate_call_threshold >= 1:
            guard = DuplicateCallGuard(threshold=duplicate_call_threshold)
            toolsets = [_wrap_toolset_with_duplicate_guard(ts, guard) for ts in raw_toolsets]
        else:
            toolsets = raw_toolsets

        agent_kwargs: dict[str, Any] = {
            "instructions": instructions,
            "toolsets": toolsets,
            "retries": retries,
            "name": f"foliorun_chat_{plugin.app_id}_{lane.value}",
        }
        if model_settings is not None:
            agent_kwargs["model_settings"] = model_settings
        agent = Agent(model, **agent_kwargs)

        def _clip_tool_payload(value: Any, limit: int = 1200) -> str:
            if value is None:
                return ""
            if isinstance(value, str):
                text = value
            else:
                try:
                    text = json.dumps(value, ensure_ascii=False)
                except Exception:
                    text = str(value)
            return text if len(text) <= limit else f"{text[:limit]}…"

        async def _event_handler(_run_ctx: Any, event_stream: Any) -> None:
            async for ev in event_stream:
                if isinstance(ev, PartStartEvent):
                    if isinstance(ev.part, ThinkingPart) and ev.part.content:
                        emit("REASONING_DELTA", delta=ev.part.content)
                    elif isinstance(ev.part, TextPart) and ev.part.content:
                        emit("TEXT_DELTA", delta=ev.part.content)
                elif isinstance(ev, PartDeltaEvent):
                    if isinstance(ev.delta, ThinkingPartDelta) and ev.delta.content_delta:
                        emit("REASONING_DELTA", delta=ev.delta.content_delta)
                    elif isinstance(ev.delta, TextPartDelta) and ev.delta.content_delta:
                        emit("TEXT_DELTA", delta=ev.delta.content_delta)
                elif isinstance(ev, FunctionToolCallEvent):
                    try:
                        args_json = ev.part.args_as_json_str()
                    except Exception:
                        args_json = ""
                    emit(
                        "TOOL_CALL_START",
                        tool_name=ev.part.tool_name,
                        tool_call_id=ev.part.tool_call_id,
                        args=_clip_tool_payload(args_json, 1600),
                    )
                elif isinstance(ev, FunctionToolResultEvent):
                    part = getattr(ev, "part", None) or getattr(ev, "result", None)
                    emit(
                        "TOOL_CALL_RESULT",
                        tool_name=getattr(part, "tool_name", ""),
                        tool_call_id=getattr(ev, "tool_call_id", getattr(part, "tool_call_id", "")),
                        result=_clip_tool_payload(getattr(part, "content", ""), 1200),
                    )
                    for custom_name, custom_value in _extract_custom_events(
                        getattr(part, "metadata", None)
                    ):
                        emit("CUSTOM", name=custom_name, value=custom_value)

        t0 = time.perf_counter()
        run_coro = agent.run(
            ctx.message if user_prompt is None else user_prompt,
            message_history=list(message_history) if message_history else None,
            usage_limits=UsageLimits(
                request_limit=request_limit,
                tool_calls_limit=tool_calls_limit,
            ),
            model_settings=model_settings,
            event_stream_handler=_event_handler,
        )
        if timeout is not None:
            async with asyncio.timeout(timeout):
                result = await run_coro
        else:
            result = await run_coro
        agent_ms = round((time.perf_counter() - t0) * 1000.0, 1)
        if result_validator is not None:
            result_validator(result)
        all_msgs = tuple(result.all_messages()) if hasattr(result, "all_messages") else ()
        return str(result.output or ""), agent_ms, all_msgs
