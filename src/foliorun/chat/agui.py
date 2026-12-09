"""Business-agnostic AG-UI streaming primitives, thinking splitter, and decoupled RunManager."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Literal
from uuid import UUID, uuid4

logger = logging.getLogger(__name__)

SSE_HEADERS: dict[str, str] = {
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
}

_THINK_OPEN_RE = re.compile(r"<think\b[^>]*>", re.IGNORECASE)
_THINK_CLOSE_RE = re.compile(r"</think\s*>", re.IGNORECASE)
_COMPLETE_THINK_RE = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.IGNORECASE | re.DOTALL)


# Lightweight fallback AG-UI event models used only when optional `ag_ui.core` is not installed.
@dataclass(frozen=True)
class _FallbackRunStartedEvent:
    thread_id: str
    run_id: str
    type: str = "RUN_STARTED"


@dataclass(frozen=True)
class _FallbackRunFinishedEvent:
    thread_id: str
    run_id: str
    type: str = "RUN_FINISHED"


@dataclass(frozen=True)
class _FallbackRunErrorEvent:
    message: str
    code: str = "chatrun_error"
    type: str = "RUN_ERROR"


@dataclass(frozen=True)
class _FallbackStepStartedEvent:
    step_name: str
    type: str = "STEP_STARTED"


@dataclass(frozen=True)
class _FallbackStepFinishedEvent:
    step_name: str
    type: str = "STEP_FINISHED"


@dataclass(frozen=True)
class _FallbackReasoningStartEvent:
    message_id: str
    type: str = "REASONING_START"


@dataclass(frozen=True)
class _FallbackReasoningEndEvent:
    message_id: str
    type: str = "REASONING_END"


@dataclass(frozen=True)
class _FallbackReasoningMessageStartEvent:
    message_id: str
    role: str = "reasoning"
    type: str = "REASONING_MESSAGE_START"


@dataclass(frozen=True)
class _FallbackReasoningMessageContentEvent:
    message_id: str
    delta: str
    type: str = "REASONING_MESSAGE_CONTENT"


@dataclass(frozen=True)
class _FallbackReasoningMessageEndEvent:
    message_id: str
    type: str = "REASONING_MESSAGE_END"


@dataclass(frozen=True)
class _FallbackTextMessageStartEvent:
    message_id: str
    role: str = "assistant"
    type: str = "TEXT_MESSAGE_START"


@dataclass(frozen=True)
class _FallbackTextMessageContentEvent:
    message_id: str
    delta: str
    type: str = "TEXT_MESSAGE_CONTENT"


@dataclass(frozen=True)
class _FallbackTextMessageEndEvent:
    message_id: str
    type: str = "TEXT_MESSAGE_END"


@dataclass(frozen=True)
class _FallbackToolCallStartEvent:
    tool_call_id: str
    tool_call_name: str
    type: str = "TOOL_CALL_START"


@dataclass(frozen=True)
class _FallbackToolCallArgsEvent:
    tool_call_id: str
    delta: str
    type: str = "TOOL_CALL_ARGS"


@dataclass(frozen=True)
class _FallbackToolCallEndEvent:
    tool_call_id: str
    type: str = "TOOL_CALL_END"


@dataclass(frozen=True)
class _FallbackToolCallResultEvent:
    message_id: str
    tool_call_id: str
    content: str
    role: str = "tool"
    type: str = "TOOL_CALL_RESULT"


@dataclass(frozen=True)
class _FallbackCustomEvent:
    name: str
    value: Any = None
    type: str = "CUSTOM"


for _cls, _public_name in (
    (_FallbackRunStartedEvent, "RunStartedEvent"),
    (_FallbackRunFinishedEvent, "RunFinishedEvent"),
    (_FallbackRunErrorEvent, "RunErrorEvent"),
    (_FallbackStepStartedEvent, "StepStartedEvent"),
    (_FallbackStepFinishedEvent, "StepFinishedEvent"),
    (_FallbackReasoningStartEvent, "ReasoningStartEvent"),
    (_FallbackReasoningEndEvent, "ReasoningEndEvent"),
    (_FallbackReasoningMessageStartEvent, "ReasoningMessageStartEvent"),
    (_FallbackReasoningMessageContentEvent, "ReasoningMessageContentEvent"),
    (_FallbackReasoningMessageEndEvent, "ReasoningMessageEndEvent"),
    (_FallbackTextMessageStartEvent, "TextMessageStartEvent"),
    (_FallbackTextMessageContentEvent, "TextMessageContentEvent"),
    (_FallbackTextMessageEndEvent, "TextMessageEndEvent"),
    (_FallbackToolCallStartEvent, "ToolCallStartEvent"),
    (_FallbackToolCallArgsEvent, "ToolCallArgsEvent"),
    (_FallbackToolCallEndEvent, "ToolCallEndEvent"),
    (_FallbackToolCallResultEvent, "ToolCallResultEvent"),
    (_FallbackCustomEvent, "CustomEvent"),
):
    _cls.__name__ = _public_name
    _cls.__qualname__ = _public_name

_FALLBACK_AGUI_CORE = SimpleNamespace(
    CustomEvent=_FallbackCustomEvent,
    ReasoningEndEvent=_FallbackReasoningEndEvent,
    ReasoningMessageContentEvent=_FallbackReasoningMessageContentEvent,
    ReasoningMessageEndEvent=_FallbackReasoningMessageEndEvent,
    ReasoningMessageStartEvent=_FallbackReasoningMessageStartEvent,
    ReasoningStartEvent=_FallbackReasoningStartEvent,
    RunErrorEvent=_FallbackRunErrorEvent,
    RunFinishedEvent=_FallbackRunFinishedEvent,
    RunStartedEvent=_FallbackRunStartedEvent,
    StepFinishedEvent=_FallbackStepFinishedEvent,
    StepStartedEvent=_FallbackStepStartedEvent,
    TextMessageContentEvent=_FallbackTextMessageContentEvent,
    TextMessageEndEvent=_FallbackTextMessageEndEvent,
    TextMessageStartEvent=_FallbackTextMessageStartEvent,
    ToolCallArgsEvent=_FallbackToolCallArgsEvent,
    ToolCallEndEvent=_FallbackToolCallEndEvent,
    ToolCallResultEvent=_FallbackToolCallResultEvent,
    ToolCallStartEvent=_FallbackToolCallStartEvent,
)


def _agui_core() -> Any:
    """Return native ``ag_ui.core`` when installed, or compatible fallback event classes."""
    try:
        import ag_ui.core as core

        return core
    except ImportError:
        return _FALLBACK_AGUI_CORE


@dataclass(frozen=True)
class ThinkSegment:
    """One classified segment yielded by ThinkingStreamFilter."""

    kind: Literal["text", "thinking", "thinking_end"]
    text: str = ""


def strip_thinking_tags(text: str) -> str:
    """Remove inline ``<think>...</think>`` blocks from a completed assistant message."""
    if not text:
        return ""
    cleaned = _COMPLETE_THINK_RE.sub("", text)
    return cleaned.strip()


class ThinkingStreamFilter:
    """Incremental parser splitting ``<think>...</think>`` tags from visible assistant text."""

    _MAX_TAG_PREFIX = 16
    _MAX_ATTR_TAG_PREFIX = 256

    def __init__(self) -> None:
        self._in_think = False
        self._buf = ""

    @classmethod
    def _is_incomplete_tag_prefix(cls, tail: str, *, in_think: bool) -> bool:
        if ">" in tail:
            return False
        low = tail.lower()
        target = "</think" if in_think else "<think"
        if len(low) <= len(target):
            return target.startswith(low)
        if not low.startswith(target):
            return False
        # After '<think' / '</think', only whitespace (or attributes for opening tag) before '>'.
        next_ch = low[len(target)]
        if in_think:
            return next_ch.isspace() and len(tail) < cls._MAX_TAG_PREFIX
        return next_ch.isspace() and len(tail) < cls._MAX_ATTR_TAG_PREFIX

    def feed(self, chunk: str) -> list[ThinkSegment]:
        if not chunk:
            return []
        self._buf += chunk
        out: list[ThinkSegment] = []
        while self._buf:
            if not self._in_think:
                m = _THINK_OPEN_RE.search(self._buf)
                if m:
                    before = self._buf[: m.start()]
                    if before:
                        out.append(ThinkSegment("text", before))
                    self._buf = self._buf[m.end() :]
                    self._in_think = True
                    continue
                lt = self._buf.rfind("<")
                if lt != -1 and self._is_incomplete_tag_prefix(self._buf[lt:], in_think=False):
                    emit = self._buf[:lt]
                    if emit:
                        out.append(ThinkSegment("text", emit))
                    self._buf = self._buf[lt:]
                    break
                out.append(ThinkSegment("text", self._buf))
                self._buf = ""
            else:
                m = _THINK_CLOSE_RE.search(self._buf)
                if m:
                    thought = self._buf[: m.start()]
                    if thought:
                        out.append(ThinkSegment("thinking", thought))
                    out.append(ThinkSegment("thinking_end"))
                    self._buf = self._buf[m.end() :]
                    self._in_think = False
                    continue
                lt = self._buf.rfind("<")
                if lt != -1 and self._is_incomplete_tag_prefix(self._buf[lt:], in_think=True):
                    emit = self._buf[:lt]
                    if emit:
                        out.append(ThinkSegment("thinking", emit))
                    self._buf = self._buf[lt:]
                    break
                out.append(ThinkSegment("thinking", self._buf))
                self._buf = ""
        return out

    def flush(self) -> list[ThinkSegment]:
        out: list[ThinkSegment] = []
        if self._buf:
            out.append(ThinkSegment("thinking" if self._in_think else "text", self._buf))
            self._buf = ""
        if self._in_think:
            out.append(ThinkSegment("thinking_end"))
            self._in_think = False
        return out


@dataclass
class ManagedRun:
    """In-process handle for a decoupled background chat run."""

    run_id: UUID
    task: asyncio.Task[None] | None = None
    events: list[Any] = field(default_factory=list)
    terminal_event: Any | None = None
    subscribers: set[asyncio.Queue[Any | None]] = field(default_factory=set)
    done: bool = False
    buffer_truncated: bool = False
    finished_monotonic: float | None = None


_TERMINAL_EVENT_TYPES = frozenset({"RUN_FINISHED", "RUN_ERROR"})


def _is_terminal_event(event: Any) -> bool:
    if isinstance(event, dict):
        return str(event.get("type") or "") in _TERMINAL_EVENT_TYPES
    return str(getattr(event, "type", "") or "") in _TERMINAL_EVENT_TYPES


class DecoupledRunManager:
    """Decouple background chat execution tasks from transient HTTP/SSE observers.

    Browser disconnects unsubscribe only their queue; explicit ``cancel(run_id)``
    cancels the task (and triggers sandbox cleanup via shielded ``finally``).
    """

    def __init__(
        self,
        *,
        max_buffered_events: int = 2000,
        finished_retention_seconds: float = 300.0,
    ) -> None:
        self._runs: dict[UUID, ManagedRun] = {}
        self._max_buffered = max_buffered_events
        self._retention = finished_retention_seconds

    def _prune(self) -> None:
        now = time.monotonic()
        expired = [
            rid
            for rid, entry in self._runs.items()
            if entry.done
            and not entry.subscribers
            and entry.finished_monotonic is not None
            and (now - entry.finished_monotonic) > self._retention
        ]
        for rid in expired:
            self._runs.pop(rid, None)

    def start(
        self,
        run_id: UUID | None,
        runner: Callable[[Callable[[Any], None]], Coroutine[Any, Any, None]],
    ) -> ManagedRun:
        self._prune()
        rid = run_id or uuid4()
        existing = self._runs.get(rid)
        if existing is not None and not existing.done:
            return existing
        entry = ManagedRun(run_id=rid)
        self._runs[rid] = entry

        def _publish(event: Any) -> None:
            if len(entry.events) < self._max_buffered:
                entry.events.append(event)
            else:
                entry.buffer_truncated = True
                if _is_terminal_event(event):
                    # Store terminal event in a dedicated slot so existing replay indices
                    # stay immutable and reconnecting clients at any cursor see completion.
                    entry.terminal_event = event
            for q in tuple(entry.subscribers):
                q.put_nowait(event)

        def _finalize(_task: asyncio.Task[None] | None = None) -> None:
            if entry.done:
                return
            entry.done = True
            entry.finished_monotonic = time.monotonic()
            for q in tuple(entry.subscribers):
                q.put_nowait(None)

        async def _wrapper() -> None:
            try:
                await runner(_publish)
            except asyncio.CancelledError:
                logger.debug("foliorun.chat background run cancelled run_id=%s", rid)
                raise
            finally:
                _finalize()

        entry.task = asyncio.create_task(_wrapper(), name=f"foliorun-chat-{rid.hex[:8]}")
        entry.task.add_done_callback(_finalize)
        return entry

    async def subscribe(self, run_id: UUID, *, after_index: int = 0) -> AsyncIterator[Any]:
        entry = self._runs.get(run_id)
        if entry is None:
            return
        queue: asyncio.Queue[Any | None] = asyncio.Queue()
        start_idx = max(0, after_index)
        snapshot = list(entry.events[start_idx:])
        terminal_snapshot = (
            entry.terminal_event
            if (entry.terminal_event is not None and start_idx <= len(entry.events))
            else None
        )
        done = entry.done
        if not done:
            entry.subscribers.add(queue)
        try:
            for ev in snapshot:
                yield ev
            if terminal_snapshot is not None:
                yield terminal_snapshot
            if done:
                return
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            entry.subscribers.discard(queue)

    def cancel(self, run_id: UUID) -> bool:
        entry = self._runs.get(run_id)
        if entry is None or entry.task is None or entry.done:
            return False
        entry.task.cancel()
        return True


class AGUIEventBridge:
    """Translate serializable wire events into standard ``ag_ui.core`` (or compatible) events.

    Handles incremental ``<think>...</think>`` splitting, native reasoning deltas,
    bounded tool call args/results, step lifecycle events, and custom domain events.
    """

    def __init__(self, *, thread_id: str, run_id: str) -> None:
        self.thread_id = thread_id
        self.run_id = run_id
        self._think_filter = ThinkingStreamFilter()
        self._reasoning_id: str | None = None
        self._text_id: str | None = None
        self._run_started = False
        self._active_steps: list[str] = []

    def _close_open_steps(self) -> list[Any]:
        core = _agui_core()
        out: list[Any] = []
        while self._active_steps:
            out.append(core.StepFinishedEvent(step_name=self._active_steps.pop()))
        return out

    def _open_reasoning(self) -> list[Any]:
        core = _agui_core()
        if self._reasoning_id is not None:
            return []
        self._reasoning_id = str(uuid4())
        return [
            core.ReasoningStartEvent(message_id=self._reasoning_id),
            core.ReasoningMessageStartEvent(message_id=self._reasoning_id, role="reasoning"),
        ]

    def _close_reasoning(self) -> list[Any]:
        core = _agui_core()
        if self._reasoning_id is None:
            return []
        rid = self._reasoning_id
        self._reasoning_id = None
        return [
            core.ReasoningMessageEndEvent(message_id=rid),
            core.ReasoningEndEvent(message_id=rid),
        ]

    def _emit_reasoning_delta(self, delta: str) -> list[Any]:
        core = _agui_core()
        if not delta:
            return []
        out = self._close_text()
        out.extend(self._open_reasoning())
        out.append(
            core.ReasoningMessageContentEvent(message_id=self._reasoning_id or "", delta=delta)
        )
        return out

    def _open_text(self) -> list[Any]:
        core = _agui_core()
        if self._text_id is not None:
            return []
        self._text_id = str(uuid4())
        return [core.TextMessageStartEvent(message_id=self._text_id)]

    def _close_text(self) -> list[Any]:
        core = _agui_core()
        if self._text_id is None:
            return []
        tid = self._text_id
        self._text_id = None
        return [core.TextMessageEndEvent(message_id=tid)]

    def _emit_text_delta(self, delta: str) -> list[Any]:
        core = _agui_core()
        if not delta:
            return []
        out = self._close_reasoning()
        out.extend(self._open_text())
        out.append(core.TextMessageContentEvent(message_id=self._text_id or "", delta=delta))
        return out

    def _flush_think_segments(self, segments: list[ThinkSegment]) -> list[Any]:
        out: list[Any] = []
        for seg in segments:
            if seg.kind == "thinking":
                out.extend(self._emit_reasoning_delta(seg.text))
            elif seg.kind == "thinking_end":
                out.extend(self._close_reasoning())
            elif seg.kind == "text":
                out.extend(self._emit_text_delta(seg.text))
        return out

    def feed(self, wire: dict[str, Any]) -> list[Any]:
        """Convert one serializable event dict into zero or more AG-UI events."""
        core = _agui_core()
        kind = str(wire.get("type") or "")
        if kind == "RUN_STARTED":
            if self._run_started:
                return []
            self._run_started = True
            return [core.RunStartedEvent(thread_id=self.thread_id, run_id=self.run_id)]

        if kind == "STEP_STARTED":
            step_name = str(wire.get("step_name") or "step")
            if step_name in self._active_steps:
                return []
            out = self._flush_think_segments(self._think_filter.flush())
            out.extend(self._close_reasoning())
            out.extend(self._close_text())
            self._active_steps.append(step_name)
            out.append(core.StepStartedEvent(step_name=step_name))
            return out

        if kind == "STEP_FINISHED":
            step_name = str(wire.get("step_name") or "step")
            if step_name not in self._active_steps:
                return []
            self._active_steps.remove(step_name)
            return [core.StepFinishedEvent(step_name=step_name)]

        if kind == "REASONING_DELTA":
            return self._emit_reasoning_delta(str(wire.get("delta") or ""))

        if kind == "TEXT_DELTA":
            segments = self._think_filter.feed(str(wire.get("delta") or ""))
            return self._flush_think_segments(segments)

        if kind == "TOOL_CALL_START":
            out = self._flush_think_segments(self._think_filter.flush())
            out.extend(self._close_reasoning())
            out.extend(self._close_text())
            tc_id = str(wire.get("tool_call_id") or uuid4())
            out.append(
                core.ToolCallStartEvent(
                    tool_call_id=tc_id,
                    tool_call_name=str(wire.get("tool_name") or "tool"),
                )
            )
            args = wire.get("args")
            if isinstance(args, str) and args:
                out.append(core.ToolCallArgsEvent(tool_call_id=tc_id, delta=args))
            out.append(core.ToolCallEndEvent(tool_call_id=tc_id))
            return out

        if kind == "TOOL_CALL_RESULT":
            tc_id = str(wire.get("tool_call_id") or uuid4())
            content = str(wire.get("result") or "")
            return [
                core.ToolCallResultEvent(
                    message_id=str(uuid4()),
                    tool_call_id=tc_id,
                    content=content,
                    role="tool",
                )
            ]

        if kind == "CUSTOM":
            out = self._flush_think_segments(self._think_filter.flush())
            out.extend(self._close_reasoning())
            out.extend(self._close_text())
            out.append(
                core.CustomEvent(
                    name=str(wire.get("name") or "custom"),
                    value=wire.get("value"),
                )
            )
            return out

        if kind == "RUN_ERROR":
            out = self._close_reasoning()
            out.extend(self._close_text())
            out.extend(self._close_open_steps())
            out.append(
                core.RunErrorEvent(
                    message=str(wire.get("message") or "AI service error, please retry."),
                    code=str(wire.get("code") or "chatrun_error"),
                )
            )
            return out

        if kind == "RUN_FINISHED":
            out = self._flush_think_segments(self._think_filter.flush())
            out.extend(self._close_reasoning())
            out.extend(self._close_text())
            out.extend(self._close_open_steps())
            out.append(core.RunFinishedEvent(thread_id=self.thread_id, run_id=self.run_id))
            return out

        return []
