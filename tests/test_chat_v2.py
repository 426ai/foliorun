"""Unit and integration tests for foliorun.chat (absorbed chatrun + v2 enhancements)."""

from __future__ import annotations

import ast
import asyncio
import io
import json
import subprocess
import sys
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError
from pydantic_ai import ToolReturn
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models.function import AgentInfo, DeltaToolCall, FunctionModel
from pydantic_ai.toolsets import FunctionToolset

from foliorun.chat import (
    DEFAULT_REQUEST_LIMIT,
    DEFAULT_TOOL_CALLS_LIMIT,
    AGUIEventBridge,
    ArtifactGC,
    ChatAppPlugin,
    ChatRuntime,
    ContextContribution,
    DecoupledRunManager,
    DuplicateCallGuard,
    ExecutionRouter,
    ExecutionScope,
    FileAttachment,
    InvalidInputError,
    Lane,
    MemoryBlobBackend,
    MemoryStagingStore,
    OpenSandboxConfig,
    PayloadTooLargeError,
    SafeSandboxWorkspace,
    SandboxLimits,
    ScopeKind,
    ThinkingStreamFilter,
    ThreeTierArtifactStore,
    TurnContext,
    sha256_hex,
    strip_thinking_tags,
    validate_workspace_path,
)
from foliorun.chat.sandbox import _SAFE_UNZIP_SCRIPT


def test_zero_tender_saas_references_in_foliorun_source():
    """Verify src/foliorun has zero tender_saas imports or string references."""
    src_root = Path(__file__).resolve().parents[1] / "src" / "foliorun"
    for py_file in sorted(src_root.rglob("*.py")):
        source = py_file.read_text(encoding="utf-8")
        assert "tender_saas" not in source, f"Found forbidden business reference in {py_file}"
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("tender_saas")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("tender_saas")


def test_execution_scope_kinds_immutability_and_validation():
    proj = ExecutionScope(
        kind=ScopeKind.PROJECT,
        tenant_id="tenant-alpha",
        user_id="user-1",
        project_id="proj-42",
        company_id="comp-9",
    )
    assert proj.scope_key == "project:tenant-alpha:proj-42"
    with pytest.raises(ValidationError):
        proj.project_id = "mutated"  # type: ignore[misc]

    # PROJECT scope requires project_id
    with pytest.raises(ValidationError):
        ExecutionScope(kind=ScopeKind.PROJECT, tenant_id="tenant-alpha", user_id="user-1")

    user_scope = ExecutionScope(kind=ScopeKind.USER, tenant_id="tenant-alpha", user_id="user-1")
    assert user_scope.scope_key == "user:tenant-alpha:user-1"

    admin_scope = ExecutionScope(kind=ScopeKind.ADMIN, tenant_id="tenant-alpha", user_id="admin-1")
    assert admin_scope.scope_key == "admin:tenant-alpha:admin-1"

    ctx = TurnContext(tenant_id="tenant-alpha", user_id="user-1", session_id="sess-1")
    assert ctx.effective_scope.kind == ScopeKind.USER
    assert ctx.effective_scope.session_id == "sess-1"


def test_execution_router_fast_vs_sandbox_and_override():
    router = ExecutionRouter()
    base = TurnContext(tenant_id="t1", user_id="u1", session_id="s1", message="Adjust schedule")
    assert router.select_lane(base) == Lane.FAST

    png_att = FileAttachment(
        filename="diagram.png",
        media_type="image/png",
        sha256="a" * 64,
        byte_size=1024,
        object_key="staging/t1/blobs/" + "a" * 64,
    )
    img_ctx = TurnContext(
        tenant_id="t1",
        user_id="u1",
        session_id="s1",
        message="Inspect image",
        attachments=[png_att],
    )
    assert router.select_lane(img_ctx) == Lane.FAST

    for name, mtype in [
        ("bundle.zip", "application/zip"),
        ("spec.pdf", "application/pdf"),
        ("table.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        ("draft.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ]:
        att = FileAttachment(
            filename=name,
            media_type=mtype,
            sha256="b" * 64,
            byte_size=2048,
            object_key="staging/t1/blobs/" + "b" * 64,
        )
        ctx = TurnContext(
            tenant_id="t1", user_id="u1", session_id="s1", message="Extract", attachments=[att]
        )
        assert router.select_lane(ctx) == Lane.SANDBOX

    class _ForceSandboxPlugin(ChatAppPlugin):
        app_id = "forced"

        def build_instructions(self, ctx: TurnContext, *, lane: Lane) -> str:
            return ""

        def build_toolsets(self, ctx: TurnContext, *, lane: Lane):
            return ()

        def route_override(self, ctx: TurnContext) -> Lane | None:
            return Lane.SANDBOX

        async def on_turn_complete(self, raw_reply: str, ctx: TurnContext):
            return raw_reply, None, ()

    assert router.select_lane(base, _ForceSandboxPlugin()) == Lane.SANDBOX


def test_three_tier_storage_memory_staging_dedup_and_gc_isolation():
    store = MemoryStagingStore(default_ttl_seconds=3600)
    gc = ArtifactGC(store)

    payload = b"PK\x03\x04synthetic-zip-bytes-for-dedup-test"
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    att1, dedup1 = store.put_staging(
        tenant_id="tenant-a",
        session_id="sess-1",
        filename="pack_v1.zip",
        data=payload,
        now=t0,
        ttl_seconds=60,
    )
    att2, dedup2 = store.put_staging(
        tenant_id="tenant-a",
        session_id="sess-2",
        filename="pack_copy.zip",
        data=payload,
        now=t0,
        ttl_seconds=3600,
    )
    assert dedup1 is False
    assert dedup2 is True
    assert att1.object_key == att2.object_key
    assert store.physical_uploads == 1
    assert store.dedup_hits == 1

    chapter_bytes = b"synthetic-permanent-asset"
    biz_ref = store.put_business_asset(
        tenant_id="tenant-a",
        asset_kind="document_revision",
        asset_id="doc-001",
        data=chapter_bytes,
        content_type="application/octet-stream",
        suffix=".docx",
    )

    report1 = gc.sweep(now=t0 + timedelta(seconds=120))
    assert report1.expired_records_deleted == 1
    assert report1.physical_blobs_deleted == 0
    assert report1.physical_blobs_retained_by_live_refs == 1
    assert store.backend.exists(att1.object_key)

    report2 = gc.sweep(now=t0 + timedelta(seconds=7200))
    assert report2.expired_records_deleted == 1
    assert report2.physical_blobs_deleted == 1
    assert not store.backend.exists(att1.object_key)
    assert store.backend.exists(biz_ref.object_key)
    assert store.read_business_bytes("doc-001") == chapter_bytes
    assert sha256_hex(store.read_business_bytes("doc-001")) == biz_ref.sha256


def test_workspace_path_validation_and_safe_unzip_security(tmp_path: Path):
    assert validate_workspace_path("/workspace/work/a.txt") == "/workspace/work/a.txt"
    for bad in ("/workspace/work/../../etc/passwd", "/etc/passwd", "/workspace/work/bad\x00name"):
        with pytest.raises(InvalidInputError):
            validate_workspace_path(bad)

    local_script = _SAFE_UNZIP_SCRIPT.replace('"/workspace/work"', repr(str(tmp_path)))
    local_script = local_script.replace('"/workspace/work/"', repr(str(tmp_path) + "/"))

    def run_extractor(zip_bytes: bytes, *, max_bytes: int = 1024 * 1024, max_entries: int = 10):
        zpath = tmp_path / f"{uuid4().hex}.zip"
        zpath.write_bytes(zip_bytes)
        dest = tmp_path / f"out_{uuid4().hex}"
        cfg = json.dumps(
            {
                "archive_path": str(zpath),
                "dest_dir": str(dest),
                "max_entries": max_entries,
                "max_bytes": max_bytes,
                "max_ratio": 50.0,
            }
        )
        proc = subprocess.run(
            [sys.executable, "-I", "-c", local_script, cfg],
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(proc.stdout.strip())

    # 1. Zip Slip
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.txt", "blocked")
    assert run_extractor(buf.getvalue())["code"] == "zip_slip"

    # 2. Size bomb
    buf2 = io.BytesIO()
    with zipfile.ZipFile(buf2, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big.txt", "A" * 50_000)
    assert run_extractor(buf2.getvalue(), max_bytes=4096)["code"] == "zip_bomb_size"

    # 3. Symlink entry
    buf3 = io.BytesIO()
    with zipfile.ZipFile(buf3, "w") as zf:
        info = zipfile.ZipInfo("link.txt")
        info.external_attr = 0o120777 << 16
        zf.writestr(info, "/etc/passwd")
    assert run_extractor(buf3.getvalue())["code"] == "zip_symlink"

    # 4. Clean archive
    buf4 = io.BytesIO()
    with zipfile.ZipFile(buf4, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("sub/doc.txt", "fictional-ok")
    res_ok = run_extractor(buf4.getvalue())
    assert res_ok["ok"] is True
    assert res_ok["file_count"] == 1


def test_thinking_filter_strip_and_agui_bridge():
    assert strip_thinking_tags("<think>hidden</think>Visible reply") == "Visible reply"

    flt = ThinkingStreamFilter()
    segments = []
    for chunk in ["<thi", "nk>internal", " thought</th", "ink>final answer"]:
        segments.extend(flt.feed(chunk))
    segments.extend(flt.flush())
    assert "".join(s.text for s in segments if s.kind == "thinking") == "internal thought"
    assert "".join(s.text for s in segments if s.kind == "text") == "final answer"

    bridge = AGUIEventBridge(thread_id="t1", run_id="r1")
    wires = [
        {"type": "RUN_STARTED"},
        {"type": "STEP_FINISHED", "step_name": "never_started"},
        {"type": "STEP_STARTED", "step_name": "sandbox_provision"},
        {"type": "STEP_FINISHED", "step_name": "sandbox_provision"},
        {
            "type": "TOOL_CALL_START",
            "tool_call_id": "tc1",
            "tool_name": "read",
            "args": '{"path":"/project/spec.md"}',
        },
        {"type": "TOOL_CALL_RESULT", "tool_call_id": "tc1", "result": '{"ok":true}'},
        {"type": "TEXT_DELTA", "delta": "<think>reason</think>Final output"},
        {"type": "CUSTOM", "name": "artifact_ready", "value": {"id": "a1"}},
        {"type": "STEP_STARTED", "step_name": "unclosed_step"},
        {"type": "RUN_FINISHED"},
    ]
    emitted = [ev for w in wires for ev in bridge.feed(w)]
    names = [type(ev).__name__ for ev in emitted]
    assert "RunStartedEvent" in names
    assert "ToolCallStartEvent" in names
    assert "ToolCallArgsEvent" in names
    assert "ToolCallResultEvent" in names
    assert "ReasoningMessageContentEvent" in names
    assert "TextMessageContentEvent" in names
    assert "CustomEvent" in names
    assert names[-2:] == ["StepFinishedEvent", "RunFinishedEvent"]
    text = "".join(ev.delta for ev in emitted if type(ev).__name__ == "TextMessageContentEvent")
    assert text == "Final output"


async def test_decoupled_run_manager_disconnect_and_cancel():
    mgr = DecoupledRunManager()
    rid = uuid4()
    cancelled = asyncio.Event()

    async def runner(publish):
        try:
            publish({"type": "START"})
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    mgr.start(rid, runner)
    sub = mgr.subscribe(rid)
    assert (await anext(sub))["type"] == "START"
    await sub.aclose()
    await asyncio.sleep(0.05)
    assert not cancelled.is_set()
    assert mgr.cancel(rid) is True
    await asyncio.wait_for(cancelled.wait(), timeout=2.0)


async def test_chat_runtime_providers_custom_events_thinking_and_limits():
    """Verify base_providers, ToolReturn CustomEvent passthrough, strip_thinking_tags, and fuses."""
    seen_instructions: list[str] = []

    class _BaseProvider:
        name = "base-policy"

        async def provide(self, ctx: TurnContext, *, lane: Lane) -> ContextContribution:
            async def emit_custom(label: str) -> ToolReturn:
                """Synthetic tool emitting a ToolReturn with CustomEvent metadata."""
                return ToolReturn(
                    return_value={"status": "updated", "label": label},
                    metadata={
                        "custom_events": [
                            {"name": "chapter_patch_applied", "value": {"label": label}}
                        ]
                    },
                )

            return ContextContribution(
                instructions="BASE_PROVIDER_POLICY",
                toolsets=(FunctionToolset([emit_custom]),),
                metadata={"provider_injected": True},
            )

    class _StubPlugin(ChatAppPlugin):
        app_id = "fictional-app"

        def __init__(self) -> None:
            self.committed_reply: str | None = None

        def build_instructions(self, ctx: TurnContext, *, lane: Lane) -> str:
            return "PLUGIN_BASE_INSTR"

        def build_toolsets(self, ctx: TurnContext, *, lane: Lane):
            return ()

        async def on_turn_complete(self, raw_reply: str, ctx: TurnContext):
            self.committed_reply = raw_reply
            return raw_reply, {"committed": True}, ()

    calls = 0

    async def _stream_fn(messages: list[ModelMessage], info: AgentInfo):
        nonlocal calls
        calls += 1
        seen_instructions.append(str(info.instructions or ""))
        if calls == 1:
            yield {0: DeltaToolCall("emit_custom", '{"label": "sec-1"}')}
        else:
            yield "<think>checking</think>All updated."

    runtime = ChatRuntime(base_providers=[_BaseProvider()])
    assert runtime.default_request_limit == DEFAULT_REQUEST_LIMIT == 60
    assert runtime.default_tool_calls_limit == DEFAULT_TOOL_CALLS_LIMIT == 120

    ctx = TurnContext(
        tenant_id="t1",
        user_id="u1",
        session_id="s1",
        message="Apply update",
        scope=ExecutionScope(
            kind=ScopeKind.PROJECT, tenant_id="t1", user_id="u1", project_id="p-99"
        ),
    )
    plugin = _StubPlugin()
    events: list[dict] = []
    res = await runtime.run_turn(
        ctx,
        plugin,
        FunctionModel(stream_function=_stream_fn),
        model_settings={"temperature": 0.0},
        retries=2,
        timeout=15.0,
        on_event=events.append,
    )

    assert res.lane == Lane.FAST
    assert res.reply == "All updated."
    assert plugin.committed_reply == "All updated."
    assert ctx.metadata["provider_injected"] is True
    assert "BASE_PROVIDER_POLICY" in seen_instructions[0]
    assert "PLUGIN_BASE_INSTR" in seen_instructions[0]

    custom_events = [e for e in events if e["type"] == "CUSTOM"]
    assert len(custom_events) == 1
    assert custom_events[0]["name"] == "chapter_patch_applied"
    assert custom_events[0]["value"] == {"label": "sec-1"}

    # Bridge the emitted wire events through AGUIEventBridge -> native/fallback CustomEvent
    bridge = AGUIEventBridge(thread_id="s1", run_id=res.run_id)
    bridged = [ev for w in events for ev in bridge.feed(w)]
    assert any(
        type(ev).__name__ == "CustomEvent" and ev.name == "chapter_patch_applied" for ev in bridged
    )


async def test_chat_runtime_sandbox_lane_denies_egress_and_kills_container():
    """Sandbox lane passes deny-egress NetworkPolicy and guarantees kill() in finally."""
    store = MemoryStagingStore()
    att, _ = store.put_staging(
        tenant_id="t1", session_id="s1", filename="report.docx", data=b"PK\x03\x04fictional"
    )
    ctx = TurnContext(
        tenant_id="t1", user_id="u1", session_id="s1", message="Analyze", attachments=[att]
    )

    captured_create_kwargs: list[dict] = []
    fake_box = SimpleNamespace(
        id="sbx-chat-1",
        commands=SimpleNamespace(
            run=AsyncMock(return_value=SimpleNamespace(error=None, exit_code=0, text=""))
        ),
        files=SimpleNamespace(write_files=AsyncMock()),
        kill=AsyncMock(),
        close=AsyncMock(),
    )

    async def _fake_create(image: str, **kwargs):
        captured_create_kwargs.append({"image": image, **kwargs})
        return fake_box

    class _StubPlugin(ChatAppPlugin):
        app_id = "sandbox-demo"

        def build_instructions(self, ctx: TurnContext, *, lane: Lane) -> str:
            return "analyze"

        def build_toolsets(self, ctx: TurnContext, *, lane: Lane):
            return ()

        async def on_turn_complete(self, raw_reply: str, ctx: TurnContext):
            return raw_reply, None, ()

    async def _reply(messages: list[ModelMessage], info: AgentInfo):
        yield "Done analyzing."

    cfg = OpenSandboxConfig(endpoint="http://127.0.0.1:28098", api_key="k", image="fictional:1")
    runtime = ChatRuntime(store=store, sandbox_config=cfg)

    with patch("opensandbox.sandbox.Sandbox.create", side_effect=_fake_create):
        res = await runtime.run_turn(ctx, _StubPlugin(), FunctionModel(stream_function=_reply))

    assert res.lane == Lane.SANDBOX
    assert res.telemetry.sandbox_created is True
    assert res.telemetry.sandbox_killed is True
    assert fake_box.kill.await_count == 1
    assert fake_box.close.await_count == 1
    assert captured_create_kwargs[0]["network_policy"].default_action == "deny"


async def test_safe_sandbox_workspace_export_and_mount_caps():
    store = ThreeTierArtifactStore(backend=MemoryBlobBackend())
    att_a, _ = store.put_staging(tenant_id="t1", session_id="s1", filename="a.txt", data=b"A")
    att_b, _ = store.put_staging(tenant_id="t1", session_id="s1", filename="b.txt", data=b"B")
    ctx = TurnContext(
        tenant_id="t1",
        user_id="u1",
        session_id="s1",
        message="export",
        attachments=[att_a],
        available_staging_files=[att_b],
    )
    cfg = OpenSandboxConfig(
        endpoint="http://127.0.0.1:28098",
        api_key="k",
        image="fictional:1",
        limits=SandboxLimits(max_output_files=1, max_input_files=1),
    )
    ws = SafeSandboxWorkspace(cfg, store=store, ctx=ctx)

    async def _read_stream(_p: str):
        async def _gen():
            yield b"payload"

        return _gen()

    ws._box = SimpleNamespace(
        id="box-cap",
        commands=SimpleNamespace(
            run=AsyncMock(return_value=SimpleNamespace(error=None, exit_code=0, text=""))
        ),
        files=SimpleNamespace(read_bytes_stream=_read_stream, write_files=AsyncMock()),
    )
    ws._input_paths[str(att_a.artifact_id)] = "/workspace/input/01_aaaaaaaa/a.txt"

    first = await ws.export_output("/workspace/work/out.txt", "out.txt")
    assert first["filename"] == "out.txt"
    with pytest.raises(PayloadTooLargeError):
        await ws.export_output("/workspace/work/out.txt", "out.txt")
    with pytest.raises(PayloadTooLargeError):
        await ws.mount_available_staging_file(str(att_b.artifact_id))


def test_duplicate_call_guard_unit_and_temporal_symbols():
    guard = DuplicateCallGuard(threshold=2)
    assert guard.check_and_record("search", {"query": "alpha", "offset": 0}) is None
    assert guard.check_and_record("search", {"offset": 0, "query": "alpha"}) is None
    block = guard.check_and_record("search", {"query": "alpha", "offset": 0})
    assert block is not None
    assert block.consecutive_count == 3
    assert "offset" in block.hint
    # Different offset resets consecutive count
    assert guard.check_and_record("search", {"query": "alpha", "offset": 12}) is None

    from foliorun.chat.temporal import (
        CHATRUN_STREAM_TOPIC,
        DurableSandboxActivities,
        DurableSandboxTurnReceipt,
        DurableSandboxTurnRequest,
        DurableSandboxTurnWorkflow,
    )

    assert CHATRUN_STREAM_TOPIC == "agui"
    assert DurableSandboxTurnRequest is not None
    assert DurableSandboxTurnReceipt is not None
    assert DurableSandboxActivities is not None
    assert DurableSandboxTurnWorkflow is not None


async def test_fast_lane_sends_inline_vision_image_attachments_as_binary_content():
    """Fast Lane must load inline vision PNG/JPEG/WEBP bytes into BinaryContent prompts."""
    from pydantic_ai import BinaryContent

    store = MemoryStagingStore()
    img_bytes = b"\x89PNG\r\n\x1a\nsynthetic-png-bytes"
    att, _ = store.put_staging(
        tenant_id="t1",
        session_id="s1",
        filename="diagram.png",
        data=img_bytes,
        media_type="image/png",
    )
    ctx = TurnContext(
        tenant_id="t1",
        user_id="u1",
        session_id="s1",
        message="How many boxes?",
        attachments=[att],
    )
    observed_user_parts: list = []

    async def _vision_stream(messages: list[ModelMessage], info: AgentInfo):
        for msg in messages:
            for part in getattr(msg, "parts", ()):
                if getattr(part, "part_kind", None) == "user-prompt":
                    observed_user_parts.append(part.content)
        yield "I see 3 synthetic boxes."

    class _Plugin(ChatAppPlugin):
        app_id = "vision-app"

        def build_instructions(self, ctx: TurnContext, *, lane: Lane) -> str:
            return "vision"

        def build_toolsets(self, ctx: TurnContext, *, lane: Lane):
            return ()

        async def on_turn_complete(self, raw_reply: str, ctx: TurnContext):
            return raw_reply, None, ()

    rt = ChatRuntime(store=store)
    res = await rt.run_turn(ctx, _Plugin(), FunctionModel(stream_function=_vision_stream))
    assert res.lane == Lane.FAST
    assert res.reply == "I see 3 synthetic boxes."
    assert len(observed_user_parts) == 1
    content = observed_user_parts[0]
    assert isinstance(content, (list, tuple))
    binaries = [item for item in content if isinstance(item, BinaryContent)]
    assert len(binaries) == 1
    assert binaries[0].data == img_bytes
    assert binaries[0].media_type == "image/png"


def test_thinking_filter_handles_long_attributed_think_tag_across_chunks():
    flt = ThinkingStreamFilter()
    segments = []
    for chunk in ['<think mode="analysis_deep_v2', '">internal thought</think>Visible answer']:
        segments.extend(flt.feed(chunk))
    segments.extend(flt.flush())
    assert "".join(s.text for s in segments if s.kind == "thinking") == "internal thought"
    assert "".join(s.text for s in segments if s.kind == "text") == "Visible answer"


async def test_decoupled_run_manager_immediate_cancel_and_terminal_event_preservation():
    # 1. Cancel immediately after start() before event loop yields -> entry.done must become True
    mgr = DecoupledRunManager(max_buffered_events=3)
    rid = uuid4()

    async def never_runs(publish):
        publish({"type": "SHOULD_NOT_RUN"})

    entry = mgr.start(rid, never_runs)
    assert mgr.cancel(rid) is True
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert entry.done is True
    assert entry.finished_monotonic is not None

    # 2. Buffer overflow must still preserve terminal RUN_FINISHED event for reconnecting clients
    rid2 = uuid4()

    async def noisy_runner(publish):
        for idx in range(5):
            publish({"type": "TEXT_DELTA", "delta": f"c{idx}"})
        publish({"type": "RUN_FINISHED"})

    entry2 = mgr.start(rid2, noisy_runner)
    assert entry2.task is not None
    await entry2.task
    assert entry2.buffer_truncated is True
    # Existing replay indices remain immutable AND terminal event is delivered at every cursor
    replayed_all = [ev async for ev in mgr.subscribe(rid2)]
    assert [e["type"] for e in replayed_all] == [
        "TEXT_DELTA",
        "TEXT_DELTA",
        "TEXT_DELTA",
        "RUN_FINISHED",
    ]
    replayed_from_2 = [ev async for ev in mgr.subscribe(rid2, after_index=2)]
    assert [e.get("delta", e["type"]) for e in replayed_from_2] == ["c2", "RUN_FINISHED"]
    replayed_from_3 = [ev async for ev in mgr.subscribe(rid2, after_index=3)]
    assert [e["type"] for e in replayed_from_3] == ["RUN_FINISHED"]


def test_artifact_gc_retries_failed_blob_deletion_on_next_sweep():
    class _FlakyBackend(MemoryBlobBackend):
        def __init__(self) -> None:
            super().__init__()
            self.fail_next_delete = True

        def delete(self, key: str) -> None:
            if self.fail_next_delete:
                self.fail_next_delete = False
                raise RuntimeError("transient_s3_error")
            super().delete(key)

    backend = _FlakyBackend()
    store = ThreeTierArtifactStore(backend=backend, default_ttl_seconds=60)
    gc = ArtifactGC(store)
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    att, _ = store.put_staging(
        tenant_id="t1", session_id="s1", filename="doc.txt", data=b"retry-me", now=t0
    )

    with pytest.raises(RuntimeError, match="transient_s3_error"):
        gc.sweep(now=t0 + timedelta(seconds=120))
    assert backend.exists(att.object_key)
    assert att.object_key in store.pending_blob_deletions

    report = gc.sweep(now=t0 + timedelta(seconds=180))
    assert report.physical_blobs_deleted == 1
    assert not backend.exists(att.object_key)
    assert store.pending_blob_deletions == set()


def test_sanitize_filename_bounds_utf8_byte_length_and_preserves_suffix():
    from foliorun.chat import sanitize_filename

    long_a = ("招" * 83) + "甲.docx"
    long_b = ("招" * 83) + "乙.docx"
    clean_a = sanitize_filename(long_a)
    clean_b = sanitize_filename(long_b)
    assert len(clean_a.encode("utf-8")) <= 255
    assert len(clean_b.encode("utf-8")) <= 255
    assert clean_a.endswith(".docx") and clean_b.endswith(".docx")
    assert clean_a != clean_b
    assert clean_a != ("招" * 83) + ".docx"
