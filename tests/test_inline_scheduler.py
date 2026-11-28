"""InlineScheduler and Executor.record_failure lifecycle guarantees."""

import asyncio

import pytest
from conftest import FakeBox

from foliorun import (
    Executor,
    FallbackPolicy,
    Handle,
    InlineScheduler,
    MemoryFS,
    Profile,
    Runtime,
    RuntimeConfig,
    RuntimeFault,
    SafeError,
    Status,
    WaitTimeout,
)
from foliorun.contracts import BlobRef, Checkpoint

PRIVATE = "synthetic-private-scheduler-marker"


def inline_runtime(case, *, unhandled_error_code="adapter_failed"):
    scheduler = InlineScheduler(case.executor, unhandled_error_code=unhandled_error_code)
    runtime = Runtime(
        config=RuntimeConfig(case.profile, scheduler),
        bindings=case.bindings,
        store=case.store,
    )
    return scheduler, runtime


async def test_inline_scheduler_runs_round_and_handles_idempotent_submit(case, tmp_path):
    gate = asyncio.Event()
    entered = asyncio.Event()
    calls = []

    async def gated_run(prompt, gateway, checkpoint):
        calls.append(prompt)
        entered.set()
        await gate.wait()
        await gateway.invoke("submit_result", {"files": ["/output/synthetic.bin"]}, "submit-1")
        return b'[{"synthetic_checkpoint":true}]'

    case.harness.run = gated_run
    scheduler, runtime = inline_runtime(case)
    handle = await runtime.submit(
        prompt="Fictional inline request",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="inline-idempotent",
    )
    await entered.wait()
    # In-flight polling and idempotent re-submission must not start a duplicate task.
    assert (await runtime.get(handle)).status == Status.RUNNING
    assert (
        await runtime.submit(
            prompt="Fictional inline request",
            vfs=case.vfs,
            tools=case.tools,
            idempotency_key="inline-idempotent",
        )
        == handle
    )
    with pytest.raises(WaitTimeout) as timeout_err:
        await runtime.wait(handle, timeout=0.01)
    assert timeout_err.value.handle == handle

    gate.set()
    result = await runtime.wait(handle, timeout=5)
    assert result.status == Status.SUCCEEDED
    assert len(result.artifacts) == 1
    assert calls == ["Fictional inline request"]
    assert scheduler._tasks == {} and scheduler._states == {}

    # Post-completion idempotent submit and wait remain safe no-ops.
    assert (
        await runtime.submit(
            prompt="Fictional inline request",
            vfs=case.vfs,
            tools=case.tools,
            idempotency_key="inline-idempotent",
        )
        == handle
    )
    assert (await runtime.wait(handle, timeout=1)).status == Status.SUCCEEDED
    out = tmp_path / "downloaded.bin"
    await runtime.artifacts.download_to(result.artifacts[0], out, expires_at=result.expires_at)
    assert out.read_bytes() == b"entirely fictional binary\x00\xff\n"


async def test_inline_scheduler_cancellation_fences_destroys_sandbox_and_reopens_session(case):
    entered = asyncio.Event()

    async def blocked_run(prompt, gateway, checkpoint):
        entered.set()
        await asyncio.Event().wait()

    case.harness.run = blocked_run
    _, runtime = inline_runtime(case)
    handle = await runtime.submit(
        prompt="Fictional cancellable run",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="inline-cancel",
        session_id="inline-session",
    )
    waiter = asyncio.create_task(runtime.wait(handle, timeout=5))
    await entered.wait()

    assert await runtime.cancel(handle) is True
    result = await waiter
    assert result.status == Status.CANCELLED
    assert result.error == "cancelled"
    assert case.provider.boxes[0].destroyed is True
    assert runtime.sessions.get("inline-session")["state"] == "open"
    assert runtime.sessions.get("inline-session")["active"] is None
    assert await runtime.cancel(handle) is False


async def test_inline_scheduler_activity_outer_cancellation_pattern(case):
    entered = asyncio.Event()

    async def blocked_run(prompt, gateway, checkpoint):
        entered.set()
        await asyncio.Event().wait()

    case.harness.run = blocked_run
    _, runtime = inline_runtime(case)

    async def host_activity():
        handle = None
        try:
            handle = await runtime.submit(
                prompt="Fictional host activity",
                vfs=case.vfs,
                tools=case.tools,
                idempotency_key="host-activity-cancel",
            )
            return await runtime.wait(handle, timeout=30), handle
        except BaseException:
            if handle is not None:
                await asyncio.shield(runtime.cancel(handle))
            raise

    activity_task = asyncio.create_task(host_activity())
    await entered.wait()
    activity_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await activity_task

    rows = case.store.repository.scan("run/")
    assert len(rows) == 1
    persisted = rows[0][2]
    assert persisted["terminal"] is True
    assert persisted["result"]["status"] == "CANCELLED"
    assert persisted["result"]["error"] == "cancelled"
    assert case.provider.boxes[0].destroyed is True


@pytest.mark.parametrize(
    ("exc", "expected_status", "expected_error", "expected_cause"),
    [
        (
            RuntimeFault(
                "model_output_truncated",
                detail=SafeError(cause="output_truncated", finish_reason="length", truncated=True),
            ),
            Status.FAILED,
            "model_output_truncated",
            "output_truncated",
        ),
        (
            RuntimeError(PRIVATE),
            Status.NEEDS_REVIEW,
            "adapter_failed",
            None,
        ),
    ],
)
async def test_inline_scheduler_records_faults_and_sanitizes_unexpected_executor_errors(
    case, monkeypatch, exc, expected_status, expected_error, expected_cause
):
    async def broken_execute(run_id, job_ref):
        raise exc

    monkeypatch.setattr(case.executor, "execute", broken_execute)
    _, runtime = inline_runtime(case)
    result = await runtime.run(
        prompt="Fictional fault",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key=f"fault-{expected_error}",
    )
    assert result.status == expected_status
    assert result.error == expected_error
    if expected_cause is not None:
        assert result.error_detail is not None
        assert result.error_detail.cause == expected_cause
    assert PRIVATE not in result.model_dump_json()


async def test_inline_scheduler_supports_native_restore_fallback(case):
    case.profile = case.profile.model_copy(update={"fallback": FallbackPolicy(max_attempts=1)})
    case.bindings.install_profile(case.profile)
    _, runtime = inline_runtime(case)

    first = await runtime.run(
        prompt="Round one",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="fallback-r1",
        session_id="fallback-session",
    )
    assert first.status == Status.SUCCEEDED

    attempts = []

    def restore_once_broken(body):
        attempts.append(body)
        if len(attempts) == 1:
            raise ValueError(PRIVATE)
        return body

    case.harness.restore = restore_once_broken
    second = await runtime.run(
        prompt="Round two",
        vfs=MemoryFS({}),
        tools=case.tools,
        idempotency_key="fallback-r2",
        session_id="fallback-session",
        session_revision=1,
    )
    assert second.status == Status.SUCCEEDED
    assert second.attempt_of is not None
    assert len(attempts) == 1
    assert len(runtime.session_versions("fallback-session")) == 2
    assert PRIVATE not in second.model_dump_json()


async def test_inline_scheduler_preserves_recovery_pending_for_collector_recovery(case):
    class FlakyReadBox(FakeBox):
        def __init__(self):
            super().__init__()
            self.fail_once = True

        async def read_output(self, path, size):
            if self.fail_once:
                self.fail_once = False
                raise RuntimeFault("collection_read_failed")
            return await super().read_output(path, size)

    async def create_flaky(*args):
        box = FlakyReadBox()
        case.provider.boxes.append(box)
        return box

    case.provider.create = create_flaky
    _, runtime = inline_runtime(case)
    result = await runtime.run(
        prompt="Fictional collection recovery",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="inline-recovery",
    )
    assert result.status == Status.RECOVERY_PENDING
    assert result.collection_ref is not None
    await case.executor.recover_collection(result.handle.run_id, result.collection_ref.sha256)
    recovered = await runtime.get(result.handle)
    assert recovered.status == Status.SUCCEEDED
    assert len(recovered.artifacts) == 1


async def test_executor_record_failure_public_contract_and_legacy_alias(case):
    async def no_start(*args):
        pass

    case.scheduler.start = no_start
    with pytest.raises(RuntimeFault, match="^run_unavailable$"):
        case.executor.record_failure("missing-run", "adapter_failed")
    with pytest.raises(RuntimeFault, match="^invalid_failure_code$"):
        case.executor.record_failure("missing-run", "")
    with pytest.raises(RuntimeFault, match="^invalid_failure_code$"):
        InlineScheduler(case.executor, unhandled_error_code="bad code")

    first = await case.runtime.submit(
        prompt="Fictional record_failure",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="record-failure-1",
    )
    detail = SafeError(cause="timeout", model_request_index=2)
    prepared = case.executor.record_failure(first.run_id, "unknown_model_window", detail=detail)
    assert prepared == {
        "status": "NEEDS_REVIEW",
        "error": "unknown_model_window",
        "error_detail": detail.model_dump(),
    }
    assert case.executor.finalize(first.run_id) == "NEEDS_REVIEW"
    # Terminal runs ignore late failure writes and return their finalized prepared receipt.
    assert case.executor.record_failure(first.run_id, "cancelled") == prepared

    # Legacy _failure(run_id, code, db=..., *, detail=...) remains compatible.
    second = await case.runtime.submit(
        prompt="Fictional legacy alias",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="record-failure-2",
        session_id="legacy-alias-session",
    )
    with case.store.transaction() as tx:
        legacy_prepared = case.executor._failure(
            second.run_id,
            "model_context_length",
            tx,
            detail={"cause": "context_length", "http_status": 400},
        )
    assert legacy_prepared["status"] == "FAILED"
    assert legacy_prepared["error"] == "model_context_length"
    assert case.executor.finalize(second.run_id) == "FAILED"
    final = await case.runtime.get(second)
    assert final.status == Status.FAILED
    assert final.error == "model_context_length"
    assert final.error_detail.http_status == 400


async def test_inline_scheduler_rejects_unknown_or_mismatched_handles(case):
    scheduler, _ = inline_runtime(case)
    bogus = Handle(run_id="nonexistent", job_sha256="b" * 64)
    fake_blob = BlobRef(scope=case.store.scope, sha256="c" * 64, size=1)
    for coro in (
        scheduler.start(bogus, fake_blob),
        scheduler.status(bogus),
        scheduler.wait(bogus, timeout=1),
        scheduler.cancel(bogus),
    ):
        with pytest.raises(RuntimeFault, match="^run_unavailable$"):
            await coro
    assert Executor is not None and Profile is not None and Checkpoint is not None


async def test_inline_scheduler_immediate_cancel_before_first_step_finalizes_and_reopens(case):
    _, runtime = inline_runtime(case)
    # Submit and cancel back-to-back in the same coroutine without yielding first.
    handle = await runtime.submit(
        prompt="Fictional immediate cancel",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="immediate-cancel",
        session_id="immediate-cancel-session",
    )
    assert await runtime.cancel(handle) is True
    result = await runtime.wait(handle, timeout=2)
    assert result.status == Status.CANCELLED
    assert result.error == "cancelled"
    assert case.provider.boxes == []
    assert runtime.sessions.get("immediate-cancel-session")["state"] == "open"
    assert runtime.sessions.get("immediate-cancel-session")["active"] is None
    # Unclaimed cancelled runs are quiescent and releasable once retention expires.
    case.executor.update_run(handle.run_id, expires_at=0)
    case.store.release_run(handle.run_id)
    assert case.store.get_record("run/" + handle.run_id)[1]["released"] is True
    # Session accepts a new submission immediately after queued cancellation.
    followup = await runtime.run(
        prompt="Fictional follow-up after queued cancel",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="immediate-cancel-followup",
        session_id="immediate-cancel-session",
    )
    assert followup.status == Status.SUCCEEDED


async def test_inline_scheduler_cancelling_recovery_pending_finalizes_and_releases_session(case):
    class FlakyReadBox(FakeBox):
        async def read_output(self, path, size):
            raise RuntimeFault("collection_read_failed")

    async def create_flaky(*args):
        box = FlakyReadBox()
        case.provider.boxes.append(box)
        return box

    case.provider.create = create_flaky
    _, runtime = inline_runtime(case)
    pending = await runtime.run(
        prompt="Fictional recovery cancel",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="recovery-cancel-1",
        session_id="recovery-cancel-session",
    )
    assert pending.status == Status.RECOVERY_PENDING
    assert await runtime.cancel(pending.handle) is True
    cancelled = await runtime.wait(pending.handle, timeout=2)
    assert cancelled.status == Status.CANCELLED
    assert cancelled.error == "cancelled"
    assert runtime.sessions.get("recovery-cancel-session")["state"] == "open"
    assert runtime.sessions.get("recovery-cancel-session")["active"] is None
    assert await runtime.cancel(pending.handle) is False


async def test_duplicate_submit_across_two_inline_schedulers_does_not_abort_owner(case):
    entered = asyncio.Event()
    gate = asyncio.Event()
    executions = []

    async def gated_run(prompt, gateway, checkpoint):
        executions.append(prompt)
        entered.set()
        await gate.wait()
        await gateway.invoke("submit_result", {"files": ["/output/synthetic.bin"]}, "submit-1")
        return b'[{"synthetic_checkpoint":true}]'

    case.harness.run = gated_run
    _, runtime_a = inline_runtime(case)
    executor_b = Executor(
        store=case.store,
        bindings=case.bindings,
        sandbox=case.provider,
        harness=case.harness,
    )
    scheduler_b = InlineScheduler(executor_b)
    runtime_b = Runtime(
        config=RuntimeConfig(case.profile, scheduler_b),
        bindings=case.bindings,
        store=case.store,
    )

    handle_a = await runtime_a.submit(
        prompt="Fictional shared idempotent request",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="cross-scheduler-idempotent",
        session_id="shared-inline-session",
    )
    await entered.wait()

    # Duplicate submit on a second InlineScheduler sharing the store must observe, not re-claim.
    handle_b = await runtime_b.submit(
        prompt="Fictional shared idempotent request",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="cross-scheduler-idempotent",
        session_id="shared-inline-session",
    )
    assert handle_b == handle_a
    assert scheduler_b._tasks == {}

    gate.set()
    res_a, res_b = await asyncio.gather(
        runtime_a.wait(handle_a, timeout=5),
        runtime_b.wait(handle_b, timeout=5),
    )
    assert res_a.status == Status.SUCCEEDED
    assert res_b.status == Status.SUCCEEDED
    assert executions == ["Fictional shared idempotent request"]
    assert len(case.provider.boxes) == 1


async def test_expired_inline_lease_takes_over_unclaimed_and_reconciles_claimed(case):
    with pytest.raises(RuntimeFault, match="^invalid_lease_seconds$"):
        InlineScheduler(case.executor, lease_seconds=0)

    # 1) Simulate a crashed worker that wrote an inline_lease before _claim, then died.
    async def crash_before_start(handle, job_ref):
        rec = case.store.get_record("run/" + handle.run_id)
        case.store.cas(
            "run/" + handle.run_id,
            rec[0],
            {
                **rec[1],
                "inline_lease": {"owner": "dead-worker-1", "fence": 1, "expires_at": 0.0},
            },
        )

    case.scheduler.start = crash_before_start
    orphan_handle = await case.runtime.submit(
        prompt="Fictional unclaimed retry",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="crash-unclaimed-1",
        session_id="crash-unclaimed-session",
    )
    _, recovery_runtime = inline_runtime(case)
    # Retry with same idempotency key takes over cleanly with fence=2 and executes once.
    recovered = await recovery_runtime.run(
        prompt="Fictional unclaimed retry",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="crash-unclaimed-1",
        session_id="crash-unclaimed-session",
    )
    assert recovered.handle == orphan_handle
    assert recovered.status == Status.SUCCEEDED
    assert case.store.get_record("run/" + orphan_handle.run_id)[1]["inline_lease"]["fence"] == 2

    # 2) Simulate a crashed worker that ALREADY claimed the run (unknown model/tool window),
    # then its inline_lease expired: retry reconciles to NEEDS_REVIEW without replaying!
    harness_calls_before = case.harness.calls

    async def crash_after_claim(handle, job_ref):
        rec = case.store.get_record("run/" + handle.run_id)
        case.store.cas(
            "run/" + handle.run_id,
            rec[0],
            {
                **rec[1],
                "claimed": True,
                "lease": {"owner": "dead-exec", "fence": 1, "expires_at": 0.0},
                "inline_lease": {"owner": "dead-worker-2", "fence": 1, "expires_at": 0.0},
            },
        )

    case.scheduler.start = crash_after_claim
    claimed_handle = await case.runtime.submit(
        prompt="Fictional claimed crash",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="crash-claimed-1",
        session_id="crash-claimed-session",
    )
    reconciled = await recovery_runtime.run(
        prompt="Fictional claimed crash",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="crash-claimed-1",
        session_id="crash-claimed-session",
    )
    assert reconciled.handle == claimed_handle
    assert reconciled.status == Status.NEEDS_REVIEW
    assert reconciled.error == "unknown_execution_window"
    assert case.harness.calls == harness_calls_before
    assert recovery_runtime.sessions.get("crash-claimed-session")["state"] == "review"
    assert recovery_runtime.sessions.get("crash-claimed-session")["active"] is None

    # 3) Stale fenced owner cannot claim after takeover increments inline_lease.fence.
    from foliorun.execution import _INLINE_FENCE

    case.scheduler.start = crash_before_start
    fenced_handle = await case.runtime.submit(
        prompt="Fictional fenced attempt",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="fenced-owner-test",
        session_id="fenced-owner-session",
    )
    rec = case.store.get_record("run/" + fenced_handle.run_id)
    job_ref = BlobRef.model_validate(rec[1]["job_ref"])
    case.store.cas(
        "run/" + fenced_handle.run_id,
        rec[0],
        {
            **rec[1],
            "inline_lease": {"owner": "new-owner", "fence": 2, "expires_at": 9999999999.0},
        },
    )
    token = _INLINE_FENCE.set((fenced_handle.run_id, "stale-owner", 1))
    try:
        with pytest.raises(RuntimeFault, match="^publication_fenced$"):
            await case.executor.execute(fenced_handle.run_id, job_ref)
        with pytest.raises(RuntimeFault, match="^publication_fenced$"):
            case.executor.record_failure(fenced_handle.run_id, "adapter_failed")
        with pytest.raises(RuntimeFault, match="^publication_fenced$"):
            case.executor.finalize(fenced_handle.run_id)
    finally:
        _INLINE_FENCE.reset(token)


async def test_fallback_attempt_keeps_renewing_inline_lease_across_periods(case):
    from foliorun.execution import _ACTIVE_INLINE_TASKS

    case.profile = case.profile.model_copy(update={"fallback": FallbackPolicy(max_attempts=1)})
    case.bindings.install_profile(case.profile)
    scheduler_a = InlineScheduler(case.executor, lease_seconds=0.06)
    runtime_a = Runtime(
        config=RuntimeConfig(case.profile, scheduler_a),
        bindings=case.bindings,
        store=case.store,
    )
    first = await runtime_a.run(
        prompt="Round one",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="lease-fb-r1",
        session_id="lease-fb-session",
    )
    assert first.status == Status.SUCCEEDED

    restores = []

    def fail_first_restore(body):
        restores.append(1)
        if len(restores) == 1:
            raise ValueError("corrupt checkpoint")
        return body

    async def slow_fallback_run(prompt, gateway, checkpoint):
        # Sleep across >2 lease periods while running the fallback child attempt.
        await asyncio.sleep(0.16)
        await gateway.invoke("submit_result", {"files": ["/output/synthetic.bin"]}, "submit-1")
        return b'[{"synthetic_checkpoint":true}]'

    case.harness.restore = fail_first_restore
    case.harness.run = slow_fallback_run
    handle = await runtime_a.submit(
        prompt="Round two slow fallback",
        vfs=MemoryFS({}),
        tools=case.tools,
        idempotency_key="lease-fb-r2",
        session_id="lease-fb-session",
        session_revision=1,
    )
    await asyncio.sleep(0.03)
    # Simulate an external process observer with no shared in-process task map.
    saved = dict(_ACTIVE_INLINE_TASKS)
    _ACTIVE_INLINE_TASKS.clear()
    try:
        observer = Runtime(
            config=RuntimeConfig(case.profile, InlineScheduler(case.executor, lease_seconds=0.06)),
            bindings=case.bindings,
            store=case.store,
        )
        observed = await observer.wait(handle, timeout=5)
    finally:
        _ACTIVE_INLINE_TASKS.update(saved)
    assert observed.status == Status.SUCCEEDED
    assert (await runtime_a.wait(handle, timeout=5)).status == Status.SUCCEEDED


async def test_expired_claim_preserves_persisted_prepared_and_allows_cancelled_release(case):
    async def crash_with_prepared_failure(handle, job_ref):
        rec = case.store.get_record("run/" + handle.run_id)
        case.store.cas(
            "run/" + handle.run_id,
            rec[0],
            {
                **rec[1],
                "claimed": True,
                "lease": {"owner": "dead-exec", "fence": 1, "expires_at": 9999999999.0},
                "inline_lease": {"owner": "dead-worker", "fence": 1, "expires_at": 0.0},
                "prepared": {"status": "FAILED", "error": "result_not_submitted"},
            },
        )

    case.scheduler.start = crash_with_prepared_failure
    prepared_handle = await case.runtime.submit(
        prompt="Prepared failure before crash",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="prepared-crash-1",
        session_id="prepared-crash-session",
    )
    _, recovery_runtime = inline_runtime(case)
    recovered = await recovery_runtime.run(
        prompt="Prepared failure before crash",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="prepared-crash-1",
        session_id="prepared-crash-session",
    )
    # Must preserve FAILED/result_not_submitted and reopen session, not overwrite to NEEDS_REVIEW!
    assert recovered.handle == prepared_handle
    assert recovered.status == Status.FAILED
    assert recovered.error == "result_not_submitted"
    assert recovery_runtime.sessions.get("prepared-crash-session")["state"] == "open"

    # Claimed-before-sandbox abandoned run cancelled after lease expiry becomes
    # quiescent and releasable after retention.
    async def crash_claimed_no_sandbox(handle, job_ref):
        rec = case.store.get_record("run/" + handle.run_id)
        case.store.cas(
            "run/" + handle.run_id,
            rec[0],
            {
                **rec[1],
                "claimed": True,
                "lease": {"owner": "dead-exec-2", "fence": 1, "expires_at": 0.0},
                "inline_lease": {"owner": "dead-worker-2", "fence": 1, "expires_at": 0.0},
            },
        )

    case.scheduler.start = crash_claimed_no_sandbox
    abandoned = await case.runtime.submit(
        prompt="Abandoned claimed run",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="abandoned-cancel-1",
        session_id="abandoned-cancel-session",
    )
    assert await recovery_runtime.cancel(abandoned) is True
    cancelled = await recovery_runtime.get(abandoned)
    assert cancelled.status == Status.CANCELLED
    assert recovery_runtime.sessions.get("abandoned-cancel-session")["state"] == "open"
    case.executor.update_run(abandoned.run_id, expires_at=0)
    case.store.release_run(abandoned.run_id)
    assert case.store.get_record("run/" + abandoned.run_id)[1]["released"] is True


async def test_cross_event_loop_wait_and_cancel_use_safe_cross_loop_paths(case):
    import threading

    entered = asyncio.Event()
    gate = asyncio.Event()

    async def blocked_run(prompt, gateway, checkpoint):
        entered.set()
        await gate.wait()
        await gateway.invoke("submit_result", {"files": ["/output/synthetic.bin"]}, "submit-1")
        return b'[{"synthetic_checkpoint":true}]'

    case.harness.run = blocked_run
    _, runtime_main = inline_runtime(case)

    # 1) Cross-loop wait succeeds via store polling without cross-loop Task await errors.
    handle1 = await runtime_main.submit(
        prompt="Cross-loop wait run",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="cross-loop-wait",
        session_id="cross-loop-wait-session",
    )
    await entered.wait()
    thread_outcomes = []

    def observer_thread():
        async def run_observer():
            _, rt_thread = inline_runtime(case)
            dup = await rt_thread.submit(
                prompt="Cross-loop wait run",
                vfs=case.vfs,
                tools=case.tools,
                idempotency_key="cross-loop-wait",
                session_id="cross-loop-wait-session",
            )
            res = await rt_thread.wait(dup, timeout=5)
            thread_outcomes.append(res.status)

        asyncio.run(run_observer())

    t = threading.Thread(target=observer_thread)
    t.start()
    await asyncio.sleep(0.05)
    gate.set()
    while t.is_alive():
        await asyncio.sleep(0.01)
    t.join(timeout=5)
    assert thread_outcomes == [Status.SUCCEEDED]
    assert (await runtime_main.wait(handle1, timeout=5)).status == Status.SUCCEEDED

    # 2) Cross-loop cancel dispatches via call_soon_threadsafe without cross-loop await error.
    entered2 = asyncio.Event()

    async def forever_run(prompt, gateway, checkpoint):
        entered2.set()
        await asyncio.Event().wait()

    case.harness.run = forever_run
    handle2 = await runtime_main.submit(
        prompt="Cross-loop cancel run",
        vfs=case.vfs,
        tools=case.tools,
        idempotency_key="cross-loop-cancel",
        session_id="cross-loop-cancel-session",
    )
    await entered2.wait()
    cancel_outcomes = []

    def canceller_thread():
        async def run_canceller():
            _, rt_thread = inline_runtime(case)
            changed = await rt_thread.cancel(handle2)
            res = await rt_thread.wait(handle2, timeout=5)
            cancel_outcomes.append((changed, res.status))

        asyncio.run(run_canceller())

    t2 = threading.Thread(target=canceller_thread)
    t2.start()
    while t2.is_alive():
        await asyncio.sleep(0.01)
    t2.join(timeout=5)
    assert cancel_outcomes == [(True, Status.CANCELLED)]


async def test_stopped_unclosed_event_loop_reconciles_wait_and_cancel_after_lease_expiry(case):
    import threading

    # Run a manual loop on a helper thread that stops WITHOUT closing after claiming the run.
    def start_and_stop_unclosed_loop(idempotency_key: str, session_id: str):
        holder = {}

        def runner():
            loop = asyncio.new_event_loop()
            holder["loop"] = loop
            entered = asyncio.Event()
            gate = asyncio.Event()
            holder["gate"] = gate

            async def paused_run(prompt, gateway, checkpoint):
                entered.set()
                await gate.wait()
                await gateway.invoke("submit_result", {"files": ["/output/synthetic.bin"]}, "s-1")
                return b'[{"synthetic_checkpoint":true}]'

            case.harness.run = paused_run
            sched = InlineScheduler(case.executor, lease_seconds=0.05)
            rt = Runtime(
                config=RuntimeConfig(case.profile, sched),
                bindings=case.bindings,
                store=case.store,
            )

            async def submit_and_claim():
                h = await rt.submit(
                    prompt="Stopped loop run",
                    vfs=case.vfs,
                    tools=case.tools,
                    idempotency_key=idempotency_key,
                    session_id=session_id,
                )
                await entered.wait()
                return h, sched._tasks[h.run_id]

            holder["handle"], holder["task"] = loop.run_until_complete(submit_and_claim())
            # Deliberately do NOT close loop; leave task pending on stopped loop!

        t = threading.Thread(target=runner)
        t.start()
        t.join(timeout=5)
        return holder

    # 1) Unbounded wait() from an active loop reconciles once the stopped loop's lease expires,
    #    and later resuming the stopped loop is fenced from overwriting the reconciled state.
    h1 = start_and_stop_unclosed_loop("stopped-loop-wait", "stopped-loop-wait-session")
    try:
        assert not h1["loop"].is_running() and not h1["loop"].is_closed()
        assert not h1["task"].done()
        observer = Runtime(
            config=RuntimeConfig(case.profile, InlineScheduler(case.executor, lease_seconds=0.05)),
            bindings=case.bindings,
            store=case.store,
        )
        # Note: timeout=None verifies unbounded wait() does not hang when the owner loop stopped.
        reconciled = await asyncio.wait_for(observer.wait(h1["handle"]), timeout=5)
        assert reconciled.status == Status.NEEDS_REVIEW
        assert reconciled.error == "unknown_execution_window"

        # Resume the stopped loop and verify fencing prevents overwriting NEEDS_REVIEW.
        resume_err = []

        def resume_loop():
            try:
                h1["loop"].call_soon_threadsafe(h1["gate"].set)
                h1["loop"].run_until_complete(h1["task"])
            except BaseException as exc:  # pragma: no cover
                resume_err.append(exc)

        rt_resume = threading.Thread(target=resume_loop)
        rt_resume.start()
        rt_resume.join(timeout=5)
        assert resume_err == []
        after_resume = await observer.get(h1["handle"])
        assert after_resume.status == Status.NEEDS_REVIEW
        assert after_resume.error == "unknown_execution_window"
    finally:
        h1["loop"].close()

    # 2) cancel() from an active loop reconciles a stopped-loop claimed run once its lease expires.
    h2 = start_and_stop_unclosed_loop("stopped-loop-cancel", "stopped-loop-cancel-session")
    try:
        await asyncio.sleep(0.08)
        observer2 = Runtime(
            config=RuntimeConfig(case.profile, InlineScheduler(case.executor, lease_seconds=0.05)),
            bindings=case.bindings,
            store=case.store,
        )
        assert await observer2.cancel(h2["handle"]) is True
        cancelled = await observer2.get(h2["handle"])
        assert cancelled.status == Status.CANCELLED
        assert observer2.sessions.get("stopped-loop-cancel-session")["state"] == "open"

        drain_err = []

        def drain_cancelled():
            try:
                h2["loop"].run_until_complete(h2["task"])
            except BaseException as exc:  # pragma: no cover
                drain_err.append(exc)

        t_drain = threading.Thread(target=drain_cancelled)
        t_drain.start()
        t_drain.join(timeout=5)
        assert drain_err == []
        assert h2["task"].done()
        after_drain = await observer2.get(h2["handle"])
        assert after_drain.status == Status.CANCELLED
        assert after_drain.cleanup == "destroyed"
        case.executor.update_run(h2["handle"].run_id, expires_at=0)
        case.store.release_run(h2["handle"].run_id)
        assert case.store.get_record("run/" + h2["handle"].run_id)[1]["released"] is True
    finally:
        h2["loop"].close()

    # 3) When an unclosed loop stops BEFORE _claim and a takeover scheduler starts a live task,
    #    cancelling via the ORIGINAL scheduler cancels the takeover task and destroys its sandbox.
    stopped_holder = {}
    orig_execute = case.executor.execute

    def submit_unclaimed_and_stop():
        loop_a = asyncio.new_event_loop()
        stopped_holder["loop"] = loop_a

        async def yield_before_claim(run_id, job_ref):
            await asyncio.Event().wait()

        case.executor.execute = yield_before_claim
        sched_a = InlineScheduler(case.executor, lease_seconds=0.05)
        rt_a = Runtime(
            config=RuntimeConfig(case.profile, sched_a),
            bindings=case.bindings,
            store=case.store,
        )
        stopped_holder["runtime"] = rt_a
        stopped_holder["scheduler"] = sched_a
        stopped_holder["handle"] = loop_a.run_until_complete(
            rt_a.submit(
                prompt="Takeover cancel via original scheduler",
                vfs=case.vfs,
                tools=case.tools,
                idempotency_key="takeover-cancel-orig",
                session_id="takeover-cancel-orig-session",
            )
        )
        stopped_holder["task"] = sched_a._tasks[stopped_holder["handle"].run_id]
        # Restore real executor.execute before takeover scheduler starts!
        case.executor.execute = orig_execute

    t_stop = threading.Thread(target=submit_unclaimed_and_stop)
    t_stop.start()
    t_stop.join(timeout=5)
    try:
        assert not case.store.get_record("run/" + stopped_holder["handle"].run_id)[1].get("claimed")
        await asyncio.sleep(0.08)

        takeover_entered = asyncio.Event()

        async def takeover_blocked_run(prompt, gateway, checkpoint):
            takeover_entered.set()
            await asyncio.Event().wait()

        case.harness.run = takeover_blocked_run
        boxes_before = len(case.provider.boxes)
        sched_b = InlineScheduler(case.executor, lease_seconds=30.0)
        rt_b = Runtime(
            config=RuntimeConfig(case.profile, sched_b),
            bindings=case.bindings,
            store=case.store,
        )
        dup_handle = await rt_b.submit(
            prompt="Takeover cancel via original scheduler",
            vfs=case.vfs,
            tools=case.tools,
            idempotency_key="takeover-cancel-orig",
            session_id="takeover-cancel-orig-session",
        )
        assert dup_handle == stopped_holder["handle"]
        await takeover_entered.wait()
        assert len(case.provider.boxes) == boxes_before + 1
        takeover_box = case.provider.boxes[-1]
        takeover_task = sched_b._tasks[dup_handle.run_id]

        # Cancel through the ORIGINAL runtime/scheduler on this active loop!
        assert await stopped_holder["runtime"].cancel(dup_handle) is True
        assert takeover_task.done()
        assert takeover_box.destroyed is True
        final_res = await rt_b.get(dup_handle)
        assert final_res.status == Status.CANCELLED
        assert final_res.cleanup == "destroyed"
    finally:
        cleanup_err = []

        def close_stopped_loop():
            try:
                try:
                    stopped_holder["loop"].run_until_complete(stopped_holder["task"])
                except asyncio.CancelledError:
                    pass
                stopped_holder["loop"].close()
            except BaseException as exc:  # pragma: no cover
                cleanup_err.append(exc)

        t_close = threading.Thread(target=close_stopped_loop)
        t_close.start()
        t_close.join(timeout=5)
        assert cleanup_err == []


async def test_eager_task_factory_cancels_running_model_and_destroys_sandbox(case):
    loop = asyncio.get_running_loop()
    previous_factory = loop.get_task_factory()
    loop.set_task_factory(asyncio.eager_task_factory)
    try:
        entered = asyncio.Event()

        async def blocked_model_run(prompt, gateway, checkpoint):
            entered.set()
            await asyncio.Event().wait()

        case.harness.run = blocked_model_run
        scheduler, runtime = inline_runtime(case)
        handle = await runtime.submit(
            prompt="Eager task factory cancel",
            vfs=case.vfs,
            tools=case.tools,
            idempotency_key="eager-factory-cancel-1",
            session_id="eager-factory-session",
        )
        # With eager_task_factory, _execute reached blocked_model_run before submit() returned!
        assert entered.is_set()
        assert await asyncio.wait_for(runtime.cancel(handle), timeout=1.0) is True
        res = await runtime.get(handle)
        assert res.status == Status.CANCELLED
        assert res.cleanup == "destroyed"
        assert case.provider.boxes[-1].destroyed is True
        assert scheduler._tasks == {} and scheduler._states == {}
    finally:
        loop.set_task_factory(previous_factory)
