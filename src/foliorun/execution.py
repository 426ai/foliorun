"""Single-use agent attempts, collector-only recovery and fenced revision publication."""

import asyncio
import logging
import time
from contextlib import suppress
from contextvars import ContextVar
from uuid import uuid4
from weakref import WeakKeyDictionary

from .collection import Collector
from .contracts import (
    BlobRef,
    Checkpoint,
    FileRef,
    Handle,
    InputFile,
    JobSpec,
    RunResult,
    RuntimeFault,
    SafeError,
    SessionVersion,
    Snapshot,
    Status,
    canonical,
    digest,
)
from .tools import Gateway
from .vfs import MATERIALIZED, LazyFiles, validate_catalog

logger = logging.getLogger(__name__)
_INLINE_FENCE: ContextVar[tuple[str, str, int] | None] = ContextVar("_INLINE_FENCE", default=None)
_ACTIVE_INLINE_TASKS: dict[tuple[object, str, str], asyncio.Task[str]] = {}
_TASK_STATES: WeakKeyDictionary[asyncio.Task[str], str] = WeakKeyDictionary()


class Executor:
    def __init__(self, *, store, bindings, sandbox, harness):
        self.store, self.bindings, self.sandbox, self.harness = store, bindings, sandbox, harness

    def _check_inline_fence(self, db, run_id, record=None):
        fence_ctx = _INLINE_FENCE.get()
        if fence_ctx is None:
            return
        if record is None:
            rec = self.store.get_record("run/" + run_id, db)
            record = rec[1] if rec else None
        target_root = (record.get("attempt_of") if record else None) or run_id
        if fence_ctx[0] != target_root:
            return
        root_rec = (
            (None, record)
            if target_root == run_id and record is not None
            else self.store.get_record("run/" + fence_ctx[0], db)
        )
        inline_lease = (root_rec[1].get("inline_lease") if root_rec and root_rec[1] else None) or {}
        if inline_lease.get("owner") != fence_ctx[1] or inline_lease.get("fence") != fence_ctx[2]:
            raise RuntimeFault("publication_fenced")

    def update_run(self, run_id, *, db=None, **values):
        if db is None:
            with self.store.transaction() as tx:
                return self.update_run(run_id, db=tx, **values)
        old = self.store.get_record("run/" + run_id, db)
        self._check_inline_fence(db, run_id, old[1] if old else None)
        updated = {**old[1], **values}
        if updated.get("result") and "cleanup" in values:
            updated["result"] = {**updated["result"], "cleanup": values["cleanup"]}
        self.store.cas("run/" + run_id, old[0], updated, db)

    def cancel_fence(self, run_id):
        with self.store.transaction() as db:
            old = self.store.get_record("run/" + run_id, db)
            if old is None:
                raise RuntimeFault("run_unavailable")
            while old[1].get("next_attempt"):
                run_id = old[1]["next_attempt"]
                old = self.store.get_record("run/" + run_id, db)
            if old[1]["terminal"]:
                return False
            self.store.cas("run/" + run_id, old[0], {**old[1], "cancelled": True}, db)
            return True

    def job(self, state):
        return JobSpec.model_validate(
            self.store.read_json(BlobRef.model_validate(state["job_ref"]))
        )

    def _claim(self, run_id, job, profile):
        with self.store.transaction() as db:
            current = self.store.get_record("run/" + run_id, db)
            self._check_inline_fence(db, run_id, current[1] if current else None)
            if current[1]["cancelled"]:
                return self.record_failure(run_id, "cancelled", db=db)
            if current[1].get("claimed"):
                return self.record_failure(run_id, "unknown_execution_window", db=db)
            sess = self.store.get_record("session/" + job.session_id, db)
            if sess[1]["active"] != run_id or sess[1]["revision"] != job.session_revision:
                raise RuntimeFault("session_conflict")
            fence = sess[1].get("fence", 0) + 1
            lease = {
                "owner": uuid4().hex,
                "fence": fence,
                "expires_at": time.time()
                + job.limits.deadline_seconds
                + profile.collection_seconds,
            }
            self.store.cas("session/" + job.session_id, sess[0], {**sess[1], "fence": fence}, db)
            self.store.cas(
                "run/" + run_id,
                current[0],
                {
                    **current[1],
                    "claimed": True,
                    "lease": lease,
                },
                db,
            )
        return None

    async def execute(self, run_id, job_ref):
        rec = self.store.get_record("run/" + run_id)
        if rec is None:
            raise RuntimeFault("run_unavailable")
        record = rec[1]
        if record["job_ref"] != job_ref.model_dump():
            raise RuntimeFault("job_mismatch")
        if record["terminal"] or record["prepared"]:
            return record["prepared"]
        job = self.job(record)
        if job.scope != self.store.scope:
            raise RuntimeFault("scope_mismatch")
        profile, registry = self.bindings.require(job)
        self.harness.validate_profile(profile)
        descriptor = self.sandbox.descriptor
        if descriptor.name != profile.sandbox or descriptor.version != profile.sdk_version:
            raise RuntimeFault("sandbox_incompatible")
        failed = self._claim(run_id, job, profile)
        if failed:
            return failed
        box, prepared, error, error_detail = None, None, None, None
        try:
            snapshot = Snapshot.model_validate(self.store.read_json(job.effective_input_ref))
            if snapshot.scope != job.scope:
                raise RuntimeFault("scope_mismatch")
            files = {f.path: f for f in snapshot.files}
            validate_catalog(tuple(files.values()), job.limits)
            if any(f.blob.scope != job.scope for f in files.values()):
                raise RuntimeFault("scope_mismatch")
            registry.validate_inputs(files)
            checkpoint = None
            if job.session_revision:
                session = self.store.get_record("session/" + job.session_id)[1]
                previous = SessionVersion.model_validate(
                    session["versions"][job.session_revision - 1]
                )
                if (
                    previous.profile_ref != job.runtime_profile_ref
                    or previous.tools_ref != job.tools_registry_ref
                ):
                    raise RuntimeFault("session_binding_mismatch")
                old_files = Snapshot.model_validate(
                    self.store.read_json(previous.output_snapshot_ref)
                )
                for file in old_files.files:
                    files["/previous/" + file.path.removeprefix("/output/")] = file
                if not record.get("skip_native"):
                    self.harness.validate_checkpoint(previous.checkpoint)
                    checkpoint = self.store.read(previous.checkpoint.checkpoint_ref)
                    try:
                        self.harness.restore(checkpoint)
                    except Exception:
                        raise RuntimeFault("native_restore_failed") from None
            if (
                len(files) > job.limits.files
                or sum(f.blob.size for f in files.values()) > job.limits.input_bytes
            ):
                raise RuntimeFault("restore_budget")
            async with asyncio.timeout(job.limits.deadline_seconds):
                box = await self.sandbox.create(profile, run_id, job.scope)
                self.update_run(
                    run_id, sandbox_id=box.id, cleanup="pending", retain_until=box.retain_until
                )
                await box.prepare(files, self.store, profile)
                lazy = LazyFiles(self.store, self.bindings, files, job.limits)
                gateway = Gateway(self.store, run_id, job, profile, registry, box, files, lazy=lazy)
                lazy.check = gateway.check
                gateway.check()
                checkpoint_bytes = await self.harness.run(
                    self.store.read(job.prompt_ref).decode(), gateway, checkpoint
                )
                gateway.check()
                if not gateway.submitted:
                    raise RuntimeFault("result_not_submitted")
                native = self.store.put(checkpoint_bytes)
                # Export must complete durably before a collector can publish a session.
                metadata = self.harness.checkpoint(native, native).model_dump(
                    exclude={"checkpoint_ref", "file_snapshot_ref"}
                )
                self.update_run(
                    run_id,
                    native_ref=native.model_dump(),
                    checkpoint_metadata=metadata,
                    agent_finished=True,
                )
            state = Collector(self.store).state(run_id)
            artifacts = await Collector(self.store).collect(
                run_id, state["seal_ref"]["sha256"], box
            )
            prepared = self._prepare(run_id, artifacts)
        except RuntimeFault as exc:
            error = exc.code
            error_detail = exc.detail
        except asyncio.CancelledError:
            error = "unknown_execution_window"
        except Exception:
            error = "adapter_failed"
            error_detail = SafeError()
        finally:
            state = Collector(self.store).state(run_id)
            try:
                if prepared is None:
                    if (
                        state
                        and state["seal_ref"]
                        and self.store.get_record("run/" + run_id)[1].get("agent_finished")
                        and error != "cancelled"
                    ):
                        prepared = {
                            "status": "RECOVERY_PENDING",
                            "error": error or "collection_failed",
                            "collection_ref": state["seal_ref"],
                        }
                        if error_detail is not None:
                            prepared["error_detail"] = error_detail.model_dump()
                        self.update_run(run_id, prepared=prepared)
                    else:
                        prepared = self.record_failure(
                            run_id, error or "unknown_execution_window", detail=error_detail
                        )
                self.update_run(run_id, quiescent=True)
            finally:
                if box:
                    keep = state and state["phase"] != "complete"
                    if keep:
                        # Close the SDK transport, not the service resource; deadline is persisted.
                        with suppress(Exception):
                            await box.close()
                    else:
                        await self._destroy(run_id, box)
        return prepared

    def _prepare(self, run_id, artifacts):
        record = self.store.get_record("run/" + run_id)[1]
        job = self.job(record)
        state = Collector(self.store).state(run_id)
        if state["phase"] != "complete":
            raise RuntimeFault("collection_incomplete")
        output = self.store.put_json(
            Snapshot(
                provider=MATERIALIZED,
                revision=state["seal_ref"]["sha256"],
                scope=job.scope,
                files=tuple(InputFile.model_validate(f.model_dump()) for f in artifacts),
            )
        )
        native = BlobRef.model_validate(record["native_ref"])
        self.store.read(native)
        checkpoint = Checkpoint(
            **record["checkpoint_metadata"], checkpoint_ref=native, file_snapshot_ref=output
        )
        parent = None
        if job.session_revision:
            session = self.store.get_record("session/" + job.session_id)[1]
            parent = SessionVersion.model_validate(
                session["versions"][job.session_revision - 1]
            ).manifest_ref
        manifest = self.store.put_json(
            {
                "schema_version": "0.3",
                "run_id": run_id,
                "seal_ref": state["seal_ref"],
                "files": [f.model_dump() for f in artifacts],
                "submitted_input_ref": job.vfs_snapshot_ref.model_dump(),
                "effective_input_ref": job.effective_input_ref.model_dump(),
                "native": checkpoint.model_dump(),
                "output_snapshot_ref": output.model_dump(),
                "profile_ref": job.runtime_profile_ref.model_dump(),
                "tools_ref": job.tools_registry_ref.model_dump(),
                "parent": parent.model_dump() if parent else None,
            }
        )
        version = SessionVersion(
            session_id=job.session_id,
            revision=job.session_revision + 1,
            run_id=run_id,
            manifest_ref=manifest,
            checkpoint=checkpoint,
            submitted_input_ref=job.vfs_snapshot_ref,
            effective_input_ref=job.effective_input_ref,
            output_snapshot_ref=output,
            profile_ref=job.runtime_profile_ref,
            tools_ref=job.tools_registry_ref,
            parent_manifest_ref=parent,
        )
        prepared = {
            "status": "SUCCEEDED",
            "manifest_ref": manifest.model_dump(),
            "artifacts": [f.model_dump() for f in artifacts],
            "session_version": version.model_dump(),
            "collection_ref": state["seal_ref"],
        }
        self.update_run(run_id, prepared=prepared)
        return prepared

    def _record_sandbox_destroyed(self, run_id, sandbox_id):
        if not sandbox_id:
            return
        with self.store.transaction() as db:
            old = self.store.get_record("run/" + run_id, db)
            if (
                old is None
                or old[1].get("released")
                or old[1].get("sandbox_id") != sandbox_id
                or old[1].get("cleanup") == "destroyed"
            ):
                return
            updated = {**old[1], "cleanup": "destroyed"}
            if updated.get("result"):
                updated["result"] = {**updated["result"], "cleanup": "destroyed"}
            self.store.cas("run/" + run_id, old[0], updated, db)

    async def _destroy(self, run_id, box):
        try:
            await asyncio.shield(box.destroy())
        except Exception:
            with suppress(RuntimeFault):
                self.update_run(run_id, cleanup="pending")
            logger.warning("foliorun_cleanup_pending", extra={"run_id": run_id})
            return
        self._record_sandbox_destroyed(run_id, box.id)

    async def recover_collection(self, run_id, expected_manifest_hash):
        """Bounded collector-only recovery, with durable per-item receipts and no model replay."""
        record = self.store.get_record("run/" + run_id)[1]
        state = Collector(self.store).state(run_id)
        if not state or not state["seal_ref"]:
            raise RuntimeFault("seal_unavailable")
        if state["seal_ref"]["sha256"] != expected_manifest_hash:
            raise RuntimeFault("manifest_mismatch")
        if record["terminal"]:
            return record["result"]
        if not record.get("quiescent"):
            raise RuntimeFault("agent_not_quiescent")
        if record["cancelled"]:
            self.record_failure(run_id, "cancelled")
            return self.finalize(run_id)
        if time.time() >= state["retain_until"] and state["phase"] != "complete":
            self.record_failure(run_id, "output_source_lost")
            self.finalize(run_id)
            await self.cleanup(run_id, expired=True)
            return self.store.get_record("run/" + run_id)[1]["result"]
        box = None
        try:
            if state["phase"] == "complete":
                seal = self.store.read_json(BlobRef.model_validate(state["seal_ref"]))
                artifacts = tuple(
                    FileRef.model_validate(state["receipts"][f["path"]]) for f in seal["files"]
                )
                for file in artifacts:
                    self.store.read(file.blob)
            else:
                box = await self.sandbox.attach_owned(
                    record["sandbox_id"], run_id, self.store.scope
                )
                await box.verify_retention(state["retain_until"])
                artifacts = await Collector(self.store).collect(run_id, expected_manifest_hash, box)
            if record.get("native_ref") is None:
                raise RuntimeFault("checkpoint_unavailable")
            self._renew_publication(run_id)
            prepared = self._prepare(run_id, artifacts)
            if box:
                await self._destroy(run_id, box)
            self.finalize(run_id)
            return prepared
        except RuntimeFault as exc:
            if exc.code in {"output_source_lost", "source_ownership_mismatch"}:
                self.record_failure(run_id, exc.code)
                self.finalize(run_id)
            raise
        finally:
            if box:
                await box.close()

    def _renew_publication(self, run_id):
        # The agent is quiescent; only the original active run can renew its commit lease.
        with self.store.transaction() as db:
            old = self.store.get_record("run/" + run_id, db)
            job = self.job(old[1])
            sess = self.store.get_record("session/" + job.session_id, db)
            if (
                old[1]["terminal"]
                or old[1]["cancelled"]
                or not old[1].get("quiescent")
                or sess[1]["active"] != run_id
                or sess[1]["fence"] != old[1]["lease"]["fence"]
            ):
                raise RuntimeFault("publication_fenced")
            self.store.cas(
                "run/" + run_id,
                old[0],
                {
                    **old[1],
                    "lease": {**old[1]["lease"], "expires_at": time.time() + 600},
                },
                db,
            )

    async def cleanup(self, run_id, *, expired=False):
        record = self.store.get_record("run/" + run_id)
        if record is None:
            raise RuntimeFault("run_unavailable")
        state = record[1]
        if state["cleanup"] != "pending":
            return state["cleanup"]
        collection = Collector(self.store).state(run_id)
        if collection and collection["phase"] != "complete":
            if not expired or time.time() < collection["retain_until"]:
                raise RuntimeFault("source_still_required")
            if not state["terminal"]:
                raise RuntimeFault("run_not_terminal")
        for _ in range(2):
            try:
                await self.sandbox.destroy_owned(state["sandbox_id"], run_id, self.store.scope)
                self.update_run(run_id, cleanup="destroyed")
                return "destroyed"
            except Exception:
                continue
        return "pending"

    async def expire_collections(self):
        """Explicit maintenance sweep; never model/tools. Service TTL is an independent backstop."""
        outcomes = {}
        for key, _, state in self.store.repository.scan("collection/"):
            if state["phase"] == "complete" or time.time() < state["retain_until"]:
                continue
            run_id = key.removeprefix("collection/")
            run = self.store.get_record("run/" + run_id)[1]
            if not run.get("quiescent"):
                continue
            if not run["terminal"]:
                self.record_failure(run_id, "output_source_lost")
                self.finalize(run_id)
            outcomes[run_id] = await self.cleanup(run_id, expired=True)
        return outcomes

    def record_failure(self, run_id, code, *, detail=None, db=None):
        """Persist a safe pre-finalization failure receipt without exposing private methods."""
        if not isinstance(code, str) or not code or any(ch.isspace() for ch in code):
            raise RuntimeFault("invalid_failure_code")
        if db is None:
            with self.store.transaction() as tx:
                return self.record_failure(run_id, code, detail=detail, db=tx)
        old = self.store.get_record("run/" + run_id, db)
        if old is None:
            raise RuntimeFault("run_unavailable")
        self._check_inline_fence(db, run_id, old[1])
        status = (
            "CANCELLED"
            if code == "cancelled"
            else "NEEDS_REVIEW"
            if code.startswith("unknown_")
            or code
            in {
                "adapter_failed",
                "output_source_lost",
                "checkpoint_unavailable",
                "source_ownership_mismatch",
            }
            else "FAILED"
        )
        prepared = {"status": status, "error": code}
        if detail is not None:
            prepared["error_detail"] = SafeError.model_validate(detail).model_dump()
        if old[1]["terminal"]:
            return old[1]["prepared"]
        self.store.cas("run/" + run_id, old[0], {**old[1], "prepared": prepared}, db)
        return prepared

    def _failure(self, run_id, code, db=None, *, detail=None):
        return self.record_failure(run_id, code, detail=detail, db=db)

    def reserve_fallback(self, run_id):
        """Explicit whole-round retry only for known native restore failure before any model I/O."""
        with self.store.transaction() as db:
            old = self.store.get_record("run/" + run_id, db)
            self._check_inline_fence(db, run_id, old[1] if old else None)
            state = old[1]
            if state.get("next_attempt"):
                child = self.store.get_record("run/" + state["next_attempt"], db)[1]
                return {"run_id": state["next_attempt"], "job_ref": child["job_ref"]}
            if state["terminal"] or state["cancelled"] or not state.get("quiescent"):
                return None
            if (state.get("prepared") or {}).get("error") != "native_restore_failed":
                return None
            job = self.job(state)
            profile, tools = self.bindings.require(job)
            index = state.get("attempt_index", 0)
            if index >= profile.fallback.max_attempts:
                return None
            if (
                any(
                    spec.effect == "external_side_effect"
                    and spec.retry_class != "idempotency_required"
                    for spec, _ in tools.entries.values()
                )
                and not profile.fallback.allow_external_repetition
            ):
                return None
            sess = self.store.get_record("session/" + job.session_id, db)
            if sess[1]["active"] != run_id or sess[1]["revision"] != job.session_revision:
                raise RuntimeFault("session_conflict")
            handle = Handle(run_id=uuid4().hex, job_sha256=state["handle"]["job_sha256"])
            child = {
                "handle": handle.model_dump(),
                "job_ref": state["job_ref"],
                "cancelled": False,
                "terminal": False,
                "prepared": None,
                "cleanup": "not_created",
                "sandbox_id": None,
                "expires_at": state["expires_at"],
                "attempt_of": state.get("attempt_of", run_id),
                "attempt_index": index + 1,
                "skip_native": True,
            }
            result = RunResult(
                handle=Handle.model_validate(state["handle"]),
                status=Status.FAILED,
                error="native_restore_failed",
                cleanup=state["cleanup"],
                expires_at=state["expires_at"],
                attempt_of=state.get("attempt_of"),
            )
            self.store.cas("run/" + handle.run_id, 0, child, db)
            self.store.cas(
                "run/" + run_id,
                old[0],
                {
                    **state,
                    "next_attempt": handle.run_id,
                    "terminal": True,
                    "result": result.model_dump(),
                },
                db,
            )
            self.store.cas(
                "session/" + job.session_id,
                sess[0],
                {
                    **sess[1],
                    "active": handle.run_id,
                },
                db,
            )
            return {"run_id": handle.run_id, "job_ref": state["job_ref"]}

    def finalize(self, run_id, *, db=None):
        if db is None:
            with self.store.transaction() as tx:
                return self.finalize(run_id, db=tx)
        rec = self.store.get_record("run/" + run_id, db)
        self._check_inline_fence(db, run_id, rec[1] if rec else None)
        record = rec[1]
        if record["terminal"]:
            return record["result"]["status"]
        job = self.job(record)
        prepared = record["prepared"] or {
            "status": "NEEDS_REVIEW",
            "error": "unknown_execution_window",
        }
        if prepared["status"] == "RECOVERY_PENDING" and not record["cancelled"]:
            return "RECOVERY_PENDING"
        if record["cancelled"]:
            prepared = {"status": "CANCELLED", "error": "cancelled"}
        sess = self.store.get_record("session/" + job.session_id, db)
        state = sess[1]
        lease = record.get("lease")
        if state["active"] != run_id or state["revision"] != job.session_revision:
            prepared = {"status": "FAILED", "error": "session_conflict"}
        elif prepared["status"] == "SUCCEEDED" and (
            not lease or lease["expires_at"] <= time.time() or lease["fence"] != state["fence"]
        ):
            prepared = {"status": "NEEDS_REVIEW", "error": "publication_fenced"}
        result = RunResult(
            handle=Handle.model_validate(record["handle"]),
            cleanup=record["cleanup"],
            expires_at=record["expires_at"],
            attempt_of=record.get("attempt_of"),
            **prepared,
        )
        if state["active"] == run_id:
            next_state = {
                **state,
                "active": None,
                "state": "review" if result.status == Status.NEEDS_REVIEW else "open",
            }
            if result.status == Status.SUCCEEDED:
                next_state.update(
                    revision=job.session_revision + 1,
                    versions=[*state["versions"], result.session_version.model_dump()],
                )
                for file in result.artifacts:
                    key = "artifact/" + digest(canonical(file))
                    old = self.store.get_record(key, db)
                    self.store.cas(
                        key,
                        old[0] if old else 0,
                        {
                            "file": file.model_dump(),
                            "expires_at": max(
                                record["expires_at"], old[1]["expires_at"] if old else 0
                            ),
                        },
                        db,
                    )
            self.store.cas("session/" + job.session_id, sess[0], next_state, db)
        self.store.cas(
            "run/" + run_id,
            rec[0],
            {
                **record,
                "quiescent": bool(record.get("quiescent") or not record.get("claimed")),
                "terminal": True,
                "result": result.model_dump(),
            },
            db,
        )
        return result.status.value


class InlineScheduler:
    """In-process scheduler for hosts that drive Executor inside their own coroutine or activity."""

    def __init__(
        self,
        executor: Executor,
        *,
        unhandled_error_code: str = "adapter_failed",
        lease_seconds: float = 30.0,
    ):
        if (
            not isinstance(unhandled_error_code, str)
            or not unhandled_error_code
            or any(ch.isspace() for ch in unhandled_error_code)
        ):
            raise RuntimeFault("invalid_failure_code")
        if (
            isinstance(lease_seconds, bool)
            or not isinstance(lease_seconds, (int, float))
            or lease_seconds <= 0
        ):
            raise RuntimeFault("invalid_lease_seconds")
        self.executor = executor
        self.unhandled_error_code = unhandled_error_code
        self.lease_seconds = float(lease_seconds)
        self._tasks: dict[str, asyncio.Task[str]] = {}
        self._states: dict[str, str] = {}

    def _task_key(self, run_id: str) -> tuple[object, str, str]:
        repo = self.executor.store.repository
        root = getattr(repo, "root", None)
        identity = str(root) if root is not None else id(repo)
        return (identity, self.executor.store.scope, run_id)

    def _registered_task(self, run_id: str) -> asyncio.Task[str] | None:
        key = self._task_key(run_id)
        shared = _ACTIVE_INLINE_TASKS.get(key)
        if shared is not None and (shared.done() or shared.get_loop().is_closed()):
            _ACTIVE_INLINE_TASKS.pop(key, None)
            shared = None
        local = self._tasks.get(run_id)
        if local is not None and (local.done() or local.get_loop().is_closed()):
            self._tasks.pop(run_id, None)
            self._states.pop(run_id, None)
            local = None
        if shared is not None:
            return shared
        return local

    def _live_task(self, run_id: str) -> asyncio.Task[str] | None:
        task = self._registered_task(run_id)
        if task is None or not task.get_loop().is_running():
            return None
        return task

    def _same_loop_task(self, run_id: str) -> asyncio.Task[str] | None:
        task = self._live_task(run_id)
        if task is None:
            return None
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            return None
        return task if task.get_loop() is current_loop else None

    @staticmethod
    def _lease_active(root_state: dict, now: float | None = None) -> bool:
        lease = root_state.get("inline_lease")
        if not isinstance(lease, dict):
            return False
        return float(lease.get("expires_at", 0)) > (time.time() if now is None else now)

    def _owns_lease(self, root_run_id: str, owner: str, fence: int) -> bool:
        rec = self.executor.store.get_record("run/" + root_run_id)
        if rec is None:
            return False
        lease = rec[1].get("inline_lease") or {}
        return lease.get("owner") == owner and lease.get("fence") == fence

    def _resolve_in_tx(self, handle: Handle, db) -> tuple[int, dict, str, dict]:
        rec = self.executor.store.get_record("run/" + handle.run_id, db)
        if rec is None or rec[1]["handle"] != handle.model_dump():
            raise RuntimeFault("run_unavailable")
        version, root_state = rec
        active_run_id, active_state = handle.run_id, root_state
        while active_state.get("next_attempt"):
            active_run_id = active_state["next_attempt"]
            child = self.executor.store.get_record("run/" + active_run_id, db)
            if child is None:
                raise RuntimeFault("run_unavailable")
            active_state = child[1]
        return version, root_state, active_run_id, active_state

    def _reconcile_expired_claim_in_tx(
        self,
        handle: Handle,
        db,
        *,
        force_cancelled: bool = False,
    ) -> bool:
        version, root_state, active_run_id, active_state = self._resolve_in_tx(handle, db)
        if active_state["terminal"]:
            return True
        if self._is_settled(active_state) and not (force_cancelled and active_state["cancelled"]):
            return True
        if self._lease_active(root_state):
            return False
        prior = root_state.get("inline_lease") or {}
        next_fence = int(prior.get("fence", 0)) + 1
        self.executor.store.cas(
            "run/" + handle.run_id,
            version,
            {
                **root_state,
                "inline_lease": {
                    "owner": uuid4().hex,
                    "fence": next_fence,
                    "expires_at": 0.0,
                },
            },
            db,
        )
        # Re-read active_state in case handle.run_id == active_run_id was just updated above.
        active_rec = self.executor.store.get_record("run/" + active_run_id, db)
        active_state = active_rec[1]
        if force_cancelled or active_state["cancelled"]:
            self.executor.update_run(active_run_id, db=db, quiescent=True)
            self.executor.record_failure(active_run_id, "cancelled", db=db)
            self.executor.finalize(active_run_id, db=db)
            return True
        if active_state.get("prepared") is not None:
            self.executor.update_run(active_run_id, db=db, quiescent=True)
            if active_state["prepared"].get("status") != "RECOVERY_PENDING":
                self.executor.finalize(active_run_id, db=db)
            return True
        col_rec = self.executor.store.get_record("collection/" + active_run_id, db)
        col = col_rec[1] if col_rec is not None else None
        if col and col.get("seal_ref") and active_state.get("agent_finished"):
            self.executor.update_run(
                active_run_id,
                db=db,
                prepared={
                    "status": "RECOVERY_PENDING",
                    "error": "collection_failed",
                    "collection_ref": col["seal_ref"],
                },
                quiescent=True,
            )
            return True
        self.executor.update_run(active_run_id, db=db, quiescent=True)
        self.executor.record_failure(active_run_id, "unknown_execution_window", db=db)
        self.executor.finalize(active_run_id, db=db)
        return True

    def _resolved_attempt(self, handle: Handle) -> tuple[str, dict]:
        record = self.executor.store.get_record("run/" + handle.run_id)
        if record is None or record[1]["handle"] != handle.model_dump():
            raise RuntimeFault("run_unavailable")
        run_id, state = handle.run_id, record[1]
        while state.get("next_attempt"):
            run_id = state["next_attempt"]
            child = self.executor.store.get_record("run/" + run_id)
            if child is None:
                raise RuntimeFault("run_unavailable")
            state = child[1]
        return run_id, state

    def _resolved_record(self, handle: Handle) -> dict:
        return self._resolved_attempt(handle)[1]

    @staticmethod
    def _is_settled(state: dict) -> bool:
        return bool(state["terminal"]) or (
            (state.get("prepared") or {}).get("status") == "RECOVERY_PENDING"
        )

    async def start(self, handle: Handle, job_ref: BlobRef) -> None:
        if self._live_task(handle.run_id) is not None:
            return
        owner = uuid4().hex
        fence = 0
        with self.executor.store.transaction() as db:
            version, root_state, _, active_state = self._resolve_in_tx(handle, db)
            if self._is_settled(active_state) or self._lease_active(root_state):
                return
            if active_state.get("claimed"):
                self._reconcile_expired_claim_in_tx(handle, db)
                return
            prior = root_state.get("inline_lease") or {}
            fence = int(prior.get("fence", 0)) + 1
            lease = {
                "owner": owner,
                "fence": fence,
                "expires_at": time.time() + self.lease_seconds,
            }
            self.executor.store.cas(
                "run/" + handle.run_id,
                version,
                {**root_state, "inline_lease": lease},
                db,
            )
        self._states[handle.run_id] = Status.QUEUED.value
        task = asyncio.create_task(self._execute(handle.run_id, job_ref, owner=owner, fence=fence))
        if task.done():
            self._states.pop(handle.run_id, None)
            return
        _TASK_STATES.setdefault(task, Status.QUEUED.value)
        self._tasks[handle.run_id] = task
        _ACTIVE_INLINE_TASKS[self._task_key(handle.run_id)] = task

    async def _renew_lease(self, root_run_id: str, owner: str, fence: int) -> None:
        interval = min(self.lease_seconds / 3.0, 5.0)
        while True:
            await asyncio.sleep(interval)
            with self.executor.store.transaction() as db:
                rec = self.executor.store.get_record("run/" + root_run_id, db)
                if rec is None:
                    return
                lease = rec[1].get("inline_lease") or {}
                if lease.get("owner") != owner or lease.get("fence") != fence:
                    return
                active_state = rec[1]
                while active_state.get("next_attempt"):
                    child = self.executor.store.get_record(
                        "run/" + active_state["next_attempt"], db
                    )
                    if child is None:
                        return
                    active_state = child[1]
                if self._is_settled(active_state):
                    return
                self.executor.store.cas(
                    "run/" + root_run_id,
                    rec[0],
                    {
                        **rec[1],
                        "inline_lease": {**lease, "expires_at": time.time() + self.lease_seconds},
                    },
                    db,
                )

    async def _execute(self, root_run_id: str, job_ref: BlobRef, *, owner: str, fence: int) -> str:
        current_task = asyncio.current_task()
        if current_task is not None:
            _TASK_STATES[current_task] = Status.RUNNING.value
        self._states[root_run_id] = Status.RUNNING.value
        run_id, current_ref = root_run_id, job_ref
        fence_token = _INLINE_FENCE.set((root_run_id, owner, fence))
        renewer = asyncio.create_task(self._renew_lease(root_run_id, owner, fence))
        key = self._task_key(root_run_id)
        try:
            for _ in range(6):
                try:
                    await self.executor.execute(run_id, current_ref)
                    child = self.executor.reserve_fallback(run_id)
                except RuntimeFault as exc:
                    if not self._owns_lease(root_run_id, owner, fence):
                        return Status.FAILED.value
                    try:
                        self.executor.record_failure(run_id, exc.code, detail=exc.detail)
                    except RuntimeFault:
                        if not self._owns_lease(root_run_id, owner, fence):
                            return Status.FAILED.value
                        raise
                    break
                except asyncio.CancelledError:
                    if not self._owns_lease(root_run_id, owner, fence):
                        return Status.CANCELLED.value
                    current = self.executor.store.get_record("run/" + run_id)
                    if current is not None and not current[1]["terminal"]:
                        code = (
                            "cancelled" if current[1]["cancelled"] else "unknown_execution_window"
                        )
                        with suppress(RuntimeFault):
                            self.executor.record_failure(run_id, code)
                    break
                except Exception:
                    if not self._owns_lease(root_run_id, owner, fence):
                        return Status.NEEDS_REVIEW.value
                    with suppress(RuntimeFault):
                        self.executor.record_failure(run_id, self.unhandled_error_code)
                    break
                if child is None:
                    break
                run_id = child["run_id"]
                current_ref = BlobRef.model_validate(child["job_ref"])
            if not self._owns_lease(root_run_id, owner, fence):
                return Status.FAILED.value
            if current_task is not None:
                _TASK_STATES[current_task] = Status.COLLECTING.value
            self._states[root_run_id] = Status.COLLECTING.value
            try:
                terminal = self.executor.finalize(run_id)
            except RuntimeFault:
                if not self._owns_lease(root_run_id, owner, fence):
                    return Status.FAILED.value
                raise
            if current_task is not None:
                _TASK_STATES[current_task] = terminal
            self._states[root_run_id] = terminal
            return terminal
        finally:
            renewer.cancel()
            with suppress(asyncio.CancelledError):
                await renewer
            _INLINE_FENCE.reset(fence_token)
            if current_task is not None:
                _TASK_STATES.pop(current_task, None)
            if self._tasks.get(root_run_id) is current_task:
                self._tasks.pop(root_run_id, None)
                self._states.pop(root_run_id, None)
            if _ACTIVE_INLINE_TASKS.get(key) is current_task:
                _ACTIVE_INLINE_TASKS.pop(key, None)

    async def status(self, handle: Handle) -> str:
        state = self._resolved_record(handle)
        if state["terminal"]:
            return state["result"]["status"]
        if (state.get("prepared") or {}).get("status") == "RECOVERY_PENDING":
            return Status.RECOVERY_PENDING.value
        live = self._live_task(handle.run_id)
        if live is not None:
            task_state = _TASK_STATES.get(live)
            if task_state is not None:
                return task_state
        return Status.RUNNING.value if state.get("claimed") else Status.QUEUED.value

    async def wait(self, handle: Handle, timeout: float | None = None) -> None:
        task = self._same_loop_task(handle.run_id)
        if task is not None:
            await asyncio.wait_for(asyncio.shield(task), timeout)
            return
        root = self.executor.store.get_record("run/" + handle.run_id)
        if root is None or root[1]["handle"] != handle.model_dump():
            raise RuntimeFault("run_unavailable")
        _, state = self._resolved_attempt(handle)
        if self._is_settled(state):
            return
        if not state.get("claimed") and not root[1].get("inline_lease"):
            raise RuntimeFault("run_unavailable")
        async with asyncio.timeout(timeout):
            while True:
                _, state = self._resolved_attempt(handle)
                if self._is_settled(state):
                    return
                if self._live_task(handle.run_id) is None:
                    with self.executor.store.transaction() as db:
                        _, root_state, _, active_state = self._resolve_in_tx(handle, db)
                        if self._is_settled(active_state):
                            return
                        if not self._lease_active(root_state):
                            if active_state.get("claimed"):
                                self._reconcile_expired_claim_in_tx(handle, db)
                                return
                            raise RuntimeFault("run_unavailable")
                await asyncio.sleep(0.02)

    async def cancel(self, handle: Handle) -> bool:
        self._resolved_record(handle)
        changed = self.executor.cancel_fence(handle.run_id)
        key = self._task_key(handle.run_id)
        local_task = self._same_loop_task(handle.run_id)
        reg_task = self._registered_task(handle.run_id)
        stale_local = self._tasks.get(handle.run_id)
        if stale_local is not None and stale_local is not reg_task:
            stale_loop = stale_local.get_loop()
            if not stale_local.done() and not stale_loop.is_closed():
                with suppress(RuntimeError):
                    stale_loop.call_soon_threadsafe(stale_local.cancel)
            self._tasks.pop(handle.run_id, None)
            self._states.pop(handle.run_id, None)
        if local_task is not None:
            if not local_task.done() and _TASK_STATES.get(local_task) != Status.QUEUED.value:
                local_task.cancel()
            with suppress(asyncio.CancelledError):
                await local_task
            _TASK_STATES.pop(local_task, None)
            if self._tasks.get(handle.run_id) is local_task:
                self._tasks.pop(handle.run_id, None)
                self._states.pop(handle.run_id, None)
            if _ACTIVE_INLINE_TASKS.get(key) is local_task:
                _ACTIVE_INLINE_TASKS.pop(key, None)
        elif reg_task is not None:
            loop = reg_task.get_loop()
            if not loop.is_closed():
                with suppress(RuntimeError):
                    loop.call_soon_threadsafe(reg_task.cancel)
                while loop.is_running() and not reg_task.done():
                    await asyncio.sleep(0.01)
        with self.executor.store.transaction() as db:
            _, root_state, active_run_id, active_state = self._resolve_in_tx(handle, db)
            if not active_state["terminal"] and active_state["cancelled"]:
                if self._live_task(handle.run_id) is None and not self._lease_active(root_state):
                    self._reconcile_expired_claim_in_tx(handle, db, force_cancelled=True)
                elif active_state.get("quiescent") or not active_state.get("claimed"):
                    self.executor.record_failure(active_run_id, "cancelled", db=db)
                    self.executor.finalize(active_run_id, db=db)
        return changed
