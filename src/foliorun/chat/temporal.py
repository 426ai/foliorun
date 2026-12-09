"""Temporal durable execution adapter for foliorun.chat's Sandbox Lane.

Provides:
1. Real-time AG-UI wire event streaming across Worker -> API via Temporal's built-in
   ``WorkflowStream`` / ``WorkflowStreamClient`` (100ms delta batching, immediate flush
   for steps, tool calls, and terminal events).
2. Two-layer zombie-container prevention:
   - Layer 1 (in-Activity): shielded ``SafeSandboxWorkspace.__aexit__`` kills the
     container on normal exit, exception, or activity cancellation.
   - Layer 2 (Workflow-level): shielded ``chatrun_sandbox_kill_compensation`` calls
     idempotent ``kill_sandbox_by_id`` even on ``ActivityError(cause=CancelledError)``
     or abrupt worker loss.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.contrib.workflow_streams import WorkflowStream, WorkflowStreamClient
from temporalio.exceptions import ActivityError
from temporalio.exceptions import CancelledError as TemporalCancelledError

with workflow.unsafe.imports_passed_through():
    from .sandbox import OpenSandboxConfig, kill_sandbox_by_id

CHATRUN_STREAM_TOPIC = "agui"
_IMMEDIATE_FLUSH_TYPES = frozenset(
    {
        "RUN_STARTED",
        "STEP_STARTED",
        "STEP_FINISHED",
        "TOOL_CALL_START",
        "TOOL_CALL_RESULT",
        "CUSTOM",
        "RUN_ERROR",
        "RUN_FINISHED",
    }
)


@dataclass
class DurableSandboxTurnRequest:
    """Serializable input to DurableSandboxTurnWorkflow."""

    run_id: str
    tenant_id: str
    session_id: str
    payload: dict[str, Any]
    drain_timeout_seconds: float = 0.0


@dataclass
class DurableSandboxTurnReceipt:
    """Serializable terminal receipt returned by DurableSandboxTurnWorkflow."""

    run_id: str
    status: str
    sandbox_id: str | None = None
    compensation_killed: bool = False
    result: dict[str, Any] | None = None
    error: str | None = None


EventEmitter = Callable[[dict[str, Any]], None]
SandboxCreatedCallback = Callable[[str], Awaitable[None]]


class DurableSandboxActivities:
    """Host-wired Temporal Activities for durable sandbox turns and compensation cleanup."""

    def __init__(
        self,
        *,
        sandbox_config: OpenSandboxConfig | Callable[[], OpenSandboxConfig],
        turn_executor: Callable[..., Awaitable[dict[str, Any]]],
        temporal_client: Any = None,
    ) -> None:
        self._sandbox_config = sandbox_config
        self.turn_executor = turn_executor
        self.temporal_client = temporal_client

    def _resolve_sandbox_config(self) -> OpenSandboxConfig:
        if callable(self._sandbox_config):
            return self._sandbox_config()
        return self._sandbox_config

    @activity.defn(name="chatrun_sandbox_execute_turn")
    async def execute_turn(self, req: DurableSandboxTurnRequest) -> dict[str, Any]:
        """Run the sandbox turn with Temporal heartbeats, sandbox signaling, and live streaming."""
        info = activity.info()
        recorded_sandbox_id: list[str] = []

        async def _on_sandbox_created(sandbox_id: str) -> None:
            recorded_sandbox_id.append(sandbox_id)
            activity.heartbeat({"phase": "sandbox_created", "sandbox_id": sandbox_id})
            if self.temporal_client is not None:
                handle = self.temporal_client.get_workflow_handle(info.workflow_id)
                with suppress(Exception):
                    await handle.signal(DurableSandboxTurnWorkflow.register_sandbox, sandbox_id)

        async def _heartbeat_loop() -> None:
            while True:
                activity.heartbeat(
                    {
                        "phase": "running",
                        "sandbox_id": recorded_sandbox_id[-1] if recorded_sandbox_id else None,
                    }
                )
                await asyncio.sleep(2.0)

        stream_client: WorkflowStreamClient | None = None
        topic_handle: Any = None
        if self.temporal_client is not None:
            stream_client = WorkflowStreamClient.create(
                self.temporal_client,
                info.workflow_id,
                batch_interval=timedelta(milliseconds=100),
            )
            topic_handle = stream_client.topic(CHATRUN_STREAM_TOPIC)

        def _publish_event(event: dict[str, Any]) -> None:
            if topic_handle is None:
                return
            force = str(event.get("type") or "") in _IMMEDIATE_FLUSH_TYPES
            with suppress(Exception):
                topic_handle.publish(event, force_flush=force)

        hb_task = asyncio.create_task(_heartbeat_loop())
        try:
            if stream_client is not None:
                async with stream_client:
                    result = await self._invoke_executor(req, _on_sandbox_created, _publish_event)
            else:
                result = await self._invoke_executor(req, _on_sandbox_created, _publish_event)
            return {
                "sandbox_id": recorded_sandbox_id[-1] if recorded_sandbox_id else None,
                "result": result,
            }
        finally:
            hb_task.cancel()
            with suppress(asyncio.CancelledError):
                await hb_task

    async def _invoke_executor(
        self,
        req: DurableSandboxTurnRequest,
        on_sandbox_created: SandboxCreatedCallback,
        on_event: EventEmitter,
    ) -> dict[str, Any]:
        import inspect

        params = inspect.signature(self.turn_executor).parameters
        if len(params) >= 3:
            return await self.turn_executor(req, on_sandbox_created, on_event)
        return await self.turn_executor(req, on_sandbox_created)

    @activity.defn(name="chatrun_sandbox_kill_compensation")
    async def kill_compensation(self, sandbox_id: str) -> bool:
        """Idempotent out-of-band kill via OpenSandbox SandboxManager."""
        return await kill_sandbox_by_id(self._resolve_sandbox_config(), sandbox_id)


@workflow.defn(name="ChatRunDurableSandboxTurnWorkflow")
class DurableSandboxTurnWorkflow:
    """Durable workflow supervising one on-demand OpenSandbox chat turn and its event stream."""

    @workflow.init
    def __init__(self, req: DurableSandboxTurnRequest) -> None:
        self._sandbox_id: str | None = None
        self._drained: bool = False
        self.stream = WorkflowStream()

    @workflow.signal
    def register_sandbox(self, sandbox_id: str) -> None:
        self._sandbox_id = sandbox_id

    @workflow.signal
    def ack_stream_drained(self) -> None:
        self._drained = True

    @workflow.query
    def active_sandbox_id(self) -> str | None:
        return self._sandbox_id

    async def _drain_stream(self, timeout_seconds: float) -> None:
        if timeout_seconds > 0 and not self._drained:
            with suppress(TimeoutError):
                await workflow.wait_condition(
                    lambda: self._drained,
                    timeout=timedelta(seconds=timeout_seconds),
                )
        self.stream.detach_pollers()

    @workflow.run
    async def run(self, req: DurableSandboxTurnRequest) -> DurableSandboxTurnReceipt:
        try:
            outcome = await workflow.execute_activity(
                "chatrun_sandbox_execute_turn",
                req,
                start_to_close_timeout=timedelta(minutes=5),
                heartbeat_timeout=timedelta(seconds=20),
                cancellation_type=workflow.ActivityCancellationType.WAIT_CANCELLATION_COMPLETED,
                retry_policy=RetryPolicy(maximum_attempts=1),
            )
            await self._drain_stream(req.drain_timeout_seconds)
            return DurableSandboxTurnReceipt(
                run_id=req.run_id,
                status="succeeded",
                sandbox_id=outcome.get("sandbox_id") or self._sandbox_id,
                compensation_killed=False,
                result=outcome.get("result"),
            )
        except (Exception, asyncio.CancelledError) as exc:
            cancelled = isinstance(exc, (asyncio.CancelledError, TemporalCancelledError)) or (
                isinstance(exc, ActivityError)
                and isinstance(exc.cause, (asyncio.CancelledError, TemporalCancelledError))
            )
            # Recover heartbeated sandbox_id when worker loss/timeout happened without signaling.
            target_sandbox_id = self._sandbox_id
            if not target_sandbox_id and isinstance(exc, ActivityError):
                cause = exc.cause
                hb_details = getattr(cause, "last_heartbeat_details", None) or ()
                for detail in reversed(tuple(hb_details)):
                    if isinstance(detail, dict) and detail.get("sandbox_id"):
                        target_sandbox_id = str(detail["sandbox_id"])
                        self._sandbox_id = target_sandbox_id
                        break
            comp_killed = False
            if target_sandbox_id:
                comp = workflow.start_activity(
                    "chatrun_sandbox_kill_compensation",
                    target_sandbox_id,
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(
                        maximum_attempts=3,
                        initial_interval=timedelta(seconds=1),
                    ),
                    cancellation_type=workflow.ActivityCancellationType.ABANDON,
                )
                comp_killed = bool(await asyncio.shield(comp))
            self.stream.detach_pollers()
            if cancelled:
                return DurableSandboxTurnReceipt(
                    run_id=req.run_id,
                    status="cancelled",
                    sandbox_id=self._sandbox_id,
                    compensation_killed=comp_killed,
                )
            return DurableSandboxTurnReceipt(
                run_id=req.run_id,
                status="failed",
                sandbox_id=self._sandbox_id,
                compensation_killed=comp_killed,
                error=type(exc).__name__,
            )


async def stream_durable_sandbox_events(
    temporal_client: Any,
    workflow_id: str,
    *,
    topic: str = CHATRUN_STREAM_TOPIC,
    poll_cooldown_ms: int = 100,
) -> AsyncIterator[dict[str, Any]]:
    """Subscribe to live wire events emitted by a running DurableSandboxTurnWorkflow."""
    stream_client = WorkflowStreamClient.create(temporal_client, workflow_id)
    handle = temporal_client.get_workflow_handle(workflow_id)
    try:
        async for item in stream_client.subscribe(
            [topic],
            poll_cooldown=timedelta(milliseconds=poll_cooldown_ms),
        ):
            data = item.data
            if not isinstance(data, dict):
                continue
            yield data
            if str(data.get("type") or "") in {"RUN_FINISHED", "RUN_ERROR"}:
                with suppress(Exception):
                    await handle.signal(DurableSandboxTurnWorkflow.ack_stream_drained)
                break
    except Exception:
        return
