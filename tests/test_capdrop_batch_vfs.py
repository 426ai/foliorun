"""Synthetic tests for --cap-drop=ALL (CapEff=0) compatibility and batch VFS materialization."""

import json
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from opensandbox.adapters.filesystem_adapter import FilesystemAdapter
from opensandbox.config import ConnectionConfig
from opensandbox.models.sandboxes import SandboxEndpoint
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel
from test_vfs_skill_scripts import (
    BASE_DOCX_SKILL,
    CUSTOM_FILL_SKILL,
    FILL_SCRIPT,
    HELPER_MODULE,
    PREINSTALLED_DOCX_MOCK,
    PosixSandboxHarness,
    _closed_object_schema,
    _restore_writable_tree,
)

from foliorun import (
    Limits,
    LocalArtifactStore,
    MemoryFS,
    Profile,
    Runtime,
    RuntimeConfig,
    RuntimeFault,
    SandboxCommand,
    ToolRegistry,
    ToolSpec,
    WorkerBindings,
)
from foliorun.adapters import opensandbox as adapter
from foliorun.adapters.pydantic_ai import PydanticHarness
from foliorun.contracts import AdapterDescriptor, BlobRef, InputFile, digest
from foliorun.execution import Executor, InlineScheduler
from foliorun.vfs import LazyFiles


def _input_file(scope: str, path: str, body: bytes) -> InputFile:
    return InputFile(
        path=path,
        blob=BlobRef(scope=scope, sha256=digest(body), size=len(body)),
    )


def test_user_isolation_validation_and_adapter_descriptor_unchanged():
    assert adapter.OpenSandboxProvider.descriptor == AdapterDescriptor(
        name="opensandbox", version="0.1.16"
    )
    assert adapter.OpenSandboxProvider.descriptor.model_dump() == {
        "name": "opensandbox",
        "version": "0.1.16",
        "native_format": None,
        "wire_versions": ("0.3",),
    }

    conn = ConnectionConfig(api_key="fictional-token", domain="sandbox.example.test")
    default_provider = adapter.OpenSandboxProvider(
        connection=conn, owner="fictional-owner", seal_argv=("/seal",)
    )
    assert default_provider.user_isolation == "runuser"

    for mode in ("runuser", "none", "auto"):
        p = adapter.OpenSandboxProvider(
            connection=conn, owner="fictional-owner", seal_argv=("/seal",), user_isolation=mode
        )
        assert p.user_isolation == mode
        s = adapter.OpenSandboxSession(SimpleNamespace(id="box"), user_isolation=mode)
        assert s.user_isolation == mode
        assert s.effective_user_isolation == (None if mode == "auto" else mode)

    with pytest.raises(RuntimeFault, match="^invalid_user_isolation$"):
        adapter.OpenSandboxProvider(
            connection=conn,
            owner="fictional-owner",
            seal_argv=("/seal",),
            user_isolation="bogus",
        )
    with pytest.raises(RuntimeFault, match="^invalid_user_isolation$"):
        adapter.OpenSandboxSession(SimpleNamespace(id="box"), user_isolation="bogus")


@pytest.mark.parametrize(
    ("euid", "status_text", "expected"),
    [
        (0, "Name:\tpython\nCapEff:\t00000000a80425fb\n", "runuser"),
        (0, "Name:\tpython\nCapEff:\t00000000000000c3\n", "runuser"),
        (0, "Name:\tpython\nCapEff:\t0000000000000000\n", "none"),
        # Missing CAP_CHOWN (bit 0)
        (0, "CapEff:\t00000000000000c2\n", "none"),
        # Missing CAP_DAC_OVERRIDE (bit 1)
        (0, "CapEff:\t00000000000000c1\n", "none"),
        # Missing CAP_SETGID (bit 6)
        (0, "CapEff:\t0000000000000083\n", "none"),
        # Missing CAP_SETUID (bit 7)
        (0, "CapEff:\t0000000000000043\n", "none"),
        # Non-root UID even with full CapEff
        (1000, "CapEff:\t00000000a80425fb\n", "none"),
        # Missing / unreadable /proc/self/status
        (0, None, "none"),
    ],
)
def test_cap_probe_script_evaluates_linux_capabilities(tmp_path, euid, status_text, expected):
    status_file = tmp_path / "proc_status"
    if status_text is not None:
        status_file.write_text(status_text, encoding="utf-8")
    patched = adapter._CAP_PROBE_SCRIPT.replace("'/proc/self/status'", repr(str(status_file)))
    wrapper = f"import os\nos.geteuid = lambda: {euid}\n{patched}"
    proc = subprocess.run(
        [sys.executable, "-I", "-c", wrapper],
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == expected


async def test_batch_prepare_and_materialize_reduce_round_trips_in_default_mode(case, tmp_path):
    harness = PosixSandboxHarness(tmp_path / "box", cap_drop=False)
    try:
        session = adapter.OpenSandboxSession(harness.sdk_box("batch-default"))
        raw_files = {
            "/skills/synthetic-batch/SKILL.md": CUSTOM_FILL_SKILL,
            "/skills/synthetic-batch/scripts/a.py": b"print('a')\n",
            "/skills/synthetic-batch/scripts/b.py": b"print('b')\n",
            "/documents/doc1.txt": b"Synthetic doc 1",
            "/inputs/meta.json": b'{"k":"v"}',
        }
        input_refs = {p: _input_file(case.store.scope, p, b) for p, b in raw_files.items()}

        await session.prepare(input_refs, case.store, case.profile)
        # Merged into a single execd command round trip.
        assert len(harness.raw_commands) == 1
        assert any(cmd[:2] == ["chown", "app:app"] for _, cmd in harness.commands)

        vfs = MemoryFS(raw_files)
        rev = await vfs.freeze()
        for p, fref in input_refs.items():
            case.store.put(raw_files[p])
        lazy = LazyFiles(case.store, case.bindings, input_refs, Limits())

        cmds_before = len(harness.raw_commands)
        await lazy.materialize(session, list(raw_files))

        # 5 files materialized in 1 write_files batch + 2 shell commands (mkdir -p & chmod -R a-w).
        assert len(harness.write_batches) == 1
        assert len(harness.write_batches[0]) == 5
        assert len(harness.raw_commands) - cmds_before == 2
        assert all(
            (e.mode, e.owner, e.group) == (444, "root", "root") for e in harness.write_entries
        )
        assert set(session._materialized) == set(raw_files)
        for p, body in raw_files.items():
            local = harness.map_path(p)
            assert local.read_bytes() == body
            assert (local.stat().st_mode & 0o222) == 0
        # Calling lazy.materialize again for already-materialized paths is a no-op (0 RPCs).
        cmds_after = len(harness.raw_commands)
        await lazy.materialize(session, list(raw_files))
        assert len(harness.raw_commands) == cmds_after
        assert len(harness.write_batches) == 1
        assert rev.revision
    finally:
        _restore_writable_tree(tmp_path / "box")


@pytest.mark.parametrize("mode", ["none", "auto"])
async def test_capdrop_end_to_end_runtime_preserves_readonly_boundaries_and_batching(
    tmp_path, monkeypatch, mode
):
    """Full Runtime.run under simulated --cap-drop=ALL (CapEff=0) without chown or runuser."""
    store = LocalArtifactStore(tmp_path / "store", "fictional-capdrop-scope")
    posix_box = PosixSandboxHarness(
        tmp_path / "sandbox",
        preinstalled_skills={
            "docx/SKILL.md": BASE_DOCX_SKILL,
            "synthetic-slot-fill/SKILL.md": b"---\nname: stale\n---\nStale preinstalled skill.\n",
            "synthetic-slot-fill/stale.txt": b"must be removed on override\n",
        },
        cap_drop=True,
    )

    async def create_sdk_box(image, **kwargs):
        posix_box.metadata = kwargs["metadata"]
        return posix_box.sdk_box(f"synthetic-capdrop-{mode}")

    monkeypatch.setattr(adapter.Sandbox, "create", create_sdk_box)

    provider = adapter.OpenSandboxProvider(
        connection=ConnectionConfig(
            api_key="fictional-sandbox-token", domain="sandbox.example.test"
        ),
        owner="fictional-worker",
        seal_argv=("seal-output",),
        tools={"docx": adapter.PreinstalledTool(("python", "-c", PREINSTALLED_DOCX_MOCK))},
        user_isolation=mode,
    )

    tools = ToolRegistry("capdrop-tools", "1", release="fictional-capdrop-1")
    tools.register(
        ToolSpec(
            name="fill_slots",
            description="Fill fictional slots via frozen VFS Skill script.",
            execution_location="sandbox",
            effect="workspace_write",
            input_paths=("template", "payload_file"),
            input_schema=_closed_object_schema(
                {
                    "template": {"type": "string", "maxLength": 256},
                    "payload_file": {"type": "string", "maxLength": 256},
                    "title": {"type": "string", "maxLength": 128},
                },
                required=("template", "payload_file", "title"),
            ),
        ),
        SandboxCommand(script="/skills/synthetic-slot-fill/scripts/fill_slots.py"),
    )
    tools.register(
        ToolSpec(
            name="docx_tool",
            description="Summarize output using preinstalled tool.",
            execution_location="sandbox",
            effect="workspace_write",
            input_schema=_closed_object_schema(
                {"source": {"type": "string", "maxLength": 256}},
                required=("source",),
            ),
        ),
        SandboxCommand(entrypoint="docx"),
    )

    profile = Profile(
        name="fictional-capdrop",
        version="1",
        model="fictional-capdrop-model",
        image="registry.example.test/tools@sha256:" + "e" * 64,
        allowed_tools=("fill_slots", "docx_tool"),
        retention_seconds=3600,
    )
    bindings = WorkerBindings()
    bindings.install_profile(profile)
    bindings.install_tools(tools)

    vfs = MemoryFS(
        {
            "/skills/synthetic-slot-fill/SKILL.md": CUSTOM_FILL_SKILL,
            "/skills/synthetic-slot-fill/scripts/fill_slots.py": FILL_SCRIPT.encode("utf-8"),
            "/skills/synthetic-slot-fill/scripts/slot_helpers.py": HELPER_MODULE.encode("utf-8"),
            "/skills/synthetic-slot-fill/assets/header.txt": b"SYNTHETIC-CAPDROP\n",
            "/documents/template.txt": b"Specimen={item}; Code={code}\n",
            "/inputs/fields.json": b'{"item":"Pine","code":"C-0"}',
        }
    )

    seen_returns: list[tuple[str, dict]] = []
    state: dict[str, str] = {}

    def respond(messages, _info):
        for part in messages[-1].parts:
            if isinstance(part, ToolReturnPart):
                seen_returns.append((part.tool_call_id, part.content))
        step = len(seen_returns)
        if step == 0:
            return ModelResponse([ToolCallPart("discover_skills", {}, "c1-discover")])
        if step == 1:
            skills = seen_returns[-1][1]["value"]
            assert [s["path"] for s in skills] == [
                "/skills/docx/SKILL.md",
                "/skills/synthetic-slot-fill/SKILL.md",
            ]
            return ModelResponse(
                [ToolCallPart("read_file", {"path": "/skills/docx/SKILL.md"}, "c2-read-docx")]
            )
        if step == 2:
            assert "Preinstalled synthetic DOCX guide." in seen_returns[-1][1]["value"]["text"]
            return ModelResponse(
                [
                    ToolCallPart(
                        "fill_slots",
                        {
                            "template": "/documents/template.txt",
                            "payload_file": "/inputs/fields.json",
                            "title": "CapDrop Run",
                        },
                        "c3-fill",
                    )
                ]
            )
        if step == 3:
            fill_receipt = seen_returns[-1][1]["value"]
            assert fill_receipt["tamper_blocked"] is True
            state["filled"] = fill_receipt["files"][0]
            return ModelResponse(
                [ToolCallPart("docx_tool", {"source": state["filled"]}, "c4-docx")]
            )
        if step == 4:
            state["summary"] = seen_returns[-1][1]["value"]["files"][0]
            return ModelResponse(
                [ToolCallPart("read_file", {"path": state["summary"]}, "c5-read-out")]
            )
        if step == 5:
            assert "[SYNTHETIC-CAPDROP] :: CapDrop Run" in seen_returns[-1][1]["value"]["text"]
            return ModelResponse(
                [
                    ToolCallPart(
                        "submit_result",
                        {"files": [state["filled"], state["summary"]]},
                        "c6-submit",
                    )
                ]
            )
        return ModelResponse([TextPart("Completed under cap-drop.")])

    harness = PydanticHarness(model=FunctionModel(respond, model_name=profile.model))
    executor = Executor(store=store, bindings=bindings, sandbox=provider, harness=harness)
    scheduler = InlineScheduler(executor)
    runtime = Runtime(config=RuntimeConfig(profile, scheduler), bindings=bindings, store=store)

    try:
        result = await runtime.run(
            prompt="Run synthetic workflow under --cap-drop=ALL.",
            vfs=vfs,
            tools=tools,
            idempotency_key=f"capdrop-e2e-{mode}",
            session_id=f"capdrop-session-{mode}",
        )
        assert result.status == "SUCCEEDED", result.error
        assert posix_box.killed and posix_box.closed

        # No chown or runuser was ever invoked.
        assert all(not is_app for is_app, _ in posix_box.commands)
        assert all(cmd[0] != "chown" for _, cmd in posix_box.commands)

        # All 6 VFS files (4 skill + 2 input_paths) uploaded in ONE batch without owner/group.
        assert len(posix_box.write_batches) == 1
        assert len(posix_box.write_batches[0]) == 6
        assert all(
            (e.mode, e.owner, e.group) == (444, None, None) for e in posix_box.write_entries
        )

        # Stale overridden skill file was deleted; unoverridden skill remained read-only.
        assert not posix_box.map_path("/skills/synthetic-slot-fill/stale.txt").exists()
        assert (posix_box.map_path("/skills/docx/SKILL.md").stat().st_mode & 0o222) == 0

        out_filled = tmp_path / f"filled-{mode}.txt"
        await runtime.artifacts.download_to(result.artifacts[0], out_filled)
        assert out_filled.read_text(encoding="utf-8") == (
            "[SYNTHETIC-CAPDROP] :: CapDrop Run\nSpecimen=Pine; Code=C-0\n"
        )
    finally:
        _restore_writable_tree(tmp_path / "sandbox")


async def test_capdrop_default_runuser_mode_fails_without_capabilities(case, tmp_path):
    """Default user_isolation='runuser' stays strict and fails fast when CapEff=0 denies chown."""
    harness = PosixSandboxHarness(tmp_path / "box", cap_drop=True)
    try:
        session = adapter.OpenSandboxSession(harness.sdk_box("strict-default"))
        with pytest.raises(RuntimeFault, match="^sandbox_command_failed$"):
            await session.prepare({"/documents/a.txt": None}, case.store, case.profile)
    finally:
        _restore_writable_tree(tmp_path / "box")


async def test_capdrop_repeated_batch_materialization_and_corrupt_retry(case, tmp_path):
    """Repeated batch writes to 0555 root and retry after integrity failure under CapEff=0."""
    harness = PosixSandboxHarness(tmp_path / "box", cap_drop=True)
    try:
        session = adapter.OpenSandboxSession(
            harness.sdk_box("capdrop-repeat"), user_isolation="none"
        )
        first_body = b"first synthetic file"
        second_body = b"second synthetic file in subdir"
        script_path = "/skills/synthetic-retry/scripts/run.py"
        script_body = b'import json\nprint(json.dumps({"files": []}))\n'

        files_map = {
            "/documents/first.txt": _input_file(
                case.store.scope, "/documents/first.txt", first_body
            ),
            "/documents/nested/second.txt": _input_file(
                case.store.scope, "/documents/nested/second.txt", second_body
            ),
            script_path: _input_file(case.store.scope, script_path, script_body),
        }
        await session.prepare(files_map, case.store, case.profile)
        assert (harness.map_path("/documents").stat().st_mode & 0o222) == 0

        # Batch 1: writes /documents/first.txt and locks /documents back to 0555.
        await session.materialize_many(
            [("/documents/first.txt", first_body, files_map["/documents/first.txt"])]
        )
        assert (harness.map_path("/documents").stat().st_mode & 0o222) == 0
        assert (harness.map_path("/documents/first.txt").stat().st_mode & 0o222) == 0

        # Batch 2: writes nested file into already-0555 /documents without CAP_DAC_OVERRIDE.
        await session.materialize_many(
            [
                (
                    "/documents/nested/second.txt",
                    second_body,
                    files_map["/documents/nested/second.txt"],
                )
            ]
        )
        assert harness.map_path("/documents/nested/second.txt").read_bytes() == second_body
        assert (harness.map_path("/documents/nested").stat().st_mode & 0o222) == 0
        assert (harness.map_path("/documents/nested/second.txt").stat().st_mode & 0o222) == 0

        # Corrupt read-back triggers materialization_integrity, re-locks root, blocks execution.
        original_read = harness.read_bytes_stream

        async def bad_read(_path: str):
            async def stream():
                yield b"tampered"

            return stream()

        harness.read_bytes_stream = bad_read
        with pytest.raises(RuntimeFault, match="^materialization_integrity$"):
            await session.materialize_many([(script_path, script_body, files_map[script_path])])
        assert script_path not in session._materialized
        assert (harness.map_path("/skills").stat().st_mode & 0o222) == 0
        with pytest.raises(RuntimeFault, match="^skill_script_missing$"):
            await session.execute(SandboxCommand(script=script_path), {}, "call-1", Limits())

        # Retry succeeds even though the 0444 file already existed from the failed attempt.
        harness.read_bytes_stream = original_read
        await session.materialize_many([(script_path, script_body, files_map[script_path])])
        assert script_path in session._materialized
        res = await session.execute(SandboxCommand(script=script_path), {}, "call-2", Limits())
        assert res == {"kind": "json", "value": {"files": []}}
    finally:
        _restore_writable_tree(tmp_path / "box")


@pytest.mark.parametrize("user_isolation", ["runuser", "none"])
async def test_edge_cases_empty_special_chars_zero_bytes_previous_and_traversal(
    case, tmp_path, user_isolation
):
    cap_drop = user_isolation == "none"
    harness = PosixSandboxHarness(tmp_path / f"edge-{user_isolation}", cap_drop=cap_drop)
    try:
        session = adapter.OpenSandboxSession(
            harness.sdk_box(f"edge-{user_isolation}"),
            user_isolation=user_isolation,
            skills_mode="replace",
        )
        # Empty catalog prepare succeeds in 1 command.
        await session.prepare({}, case.store, case.profile)
        assert len(harness.raw_commands) == 1

        # Empty batch is a 0-RPC no-op.
        await session.materialize_many([])
        assert len(harness.raw_commands) == 1
        assert len(harness.write_batches) == 0

        # Invalid/traversal/duplicate paths are rejected before touching the sandbox.
        dummy_ref = _input_file(case.store.scope, "/documents/ok.txt", b"ok")
        for bad_path in (
            "/documents/../etc/passwd",
            "/workspace/escape.txt",
            "/output/direct.txt",
            "/documents/bad\\slash.txt",
            "/documents/ctrl\x01.txt",
        ):
            with pytest.raises(RuntimeFault):
                await session.materialize_many([(bad_path, b"x", dummy_ref)])
        with pytest.raises(RuntimeFault, match="^invalid_path$"):
            await session.materialize_many(
                [("/documents/ok.txt", b"ok", dummy_ref), ("/documents/ok.txt", b"ok", dummy_ref)]
            )
        assert len(harness.raw_commands) == 1
        assert len(harness.write_batches) == 0

        # Special chars (spaces, Chinese, parens, quotes, $, ;) + 0-byte file + /previous/.
        special_files = {
            "/documents/folder with spaces/中文 模板 (1) 'quoted' $HOME;id.txt": (
                "合成测试内容".encode()
            ),
            "/documents/empty.bin": b"",
            "/previous/prior report (v1).txt": b"previous round synthetic output",
        }
        refs = {
            p: (
                InputFile(
                    path="/output/" + p.removeprefix("/previous/"),
                    blob=BlobRef(scope=case.store.scope, sha256=digest(b), size=len(b)),
                )
                if p.startswith("/previous/")
                else _input_file(case.store.scope, p, b)
            )
            for p, b in special_files.items()
        }
        await session.prepare(refs, case.store, case.profile)
        cmds_before = len(harness.raw_commands)
        await session.materialize_many([(p, special_files[p], refs[p]) for p in special_files])
        assert len(harness.raw_commands) - cmds_before == 2
        assert len(harness.write_batches) == 1
        assert len(harness.write_batches[0]) == 3
        for p, body in special_files.items():
            local = harness.map_path(p)
            assert local.read_bytes() == body
            assert (local.stat().st_mode & 0o222) == 0
    finally:
        _restore_writable_tree(tmp_path / f"edge-{user_isolation}")


async def test_chmod_lock_failure_prevents_marking_materialized(case, tmp_path):
    harness = PosixSandboxHarness(tmp_path / "box", cap_drop=True)
    original_run = harness.run_command

    async def fail_on_readonly_lock(text: str, opts):
        if "a-w" in text:
            return SimpleNamespace(error=None, exit_code=1, text="")
        return await original_run(text, opts)

    harness.run_command = fail_on_readonly_lock
    try:
        session = adapter.OpenSandboxSession(harness.sdk_box("chmod-fail"), user_isolation="none")
        script_path = "/skills/synthetic-lock/scripts/run.py"
        body = b'print("{}")\n'
        ref = _input_file(case.store.scope, script_path, body)
        await session.prepare({script_path: ref}, case.store, case.profile)
        with pytest.raises(RuntimeFault, match="^sandbox_command_failed$"):
            await session.materialize_many([(script_path, body, ref)])
        assert script_path not in session._materialized
    finally:
        _restore_writable_tree(tmp_path / "box")


async def test_auto_mode_detects_runuser_when_capabilities_present_and_lazy_probes(case, tmp_path):
    harness_priv = PosixSandboxHarness(tmp_path / "priv", cap_drop=False)
    harness_lazy = PosixSandboxHarness(tmp_path / "lazy", cap_drop=True)
    try:
        sess_priv = adapter.OpenSandboxSession(
            harness_priv.sdk_box("auto-priv"), user_isolation="auto"
        )
        assert sess_priv.effective_user_isolation is None
        await sess_priv.prepare({"/documents/a.txt": None}, case.store, case.profile)
        assert sess_priv.effective_user_isolation == "runuser"
        assert len(harness_priv.raw_commands) == 1
        assert any(cmd[:2] == ["chown", "app:app"] for _, cmd in harness_priv.commands)

        # Calling materialize before prepare in auto mode triggers one lazy capability probe.
        sess_lazy = adapter.OpenSandboxSession(
            harness_lazy.sdk_box("auto-lazy"), user_isolation="auto"
        )
        (harness_lazy.base / "documents").mkdir(parents=True, exist_ok=True)
        body = b"lazy probe body"
        ref = _input_file(case.store.scope, "/documents/lazy.txt", body)
        await sess_lazy.materialize("/documents/lazy.txt", body, ref)
        assert sess_lazy.effective_user_isolation == "none"
        assert harness_lazy.write_entries[-1].owner is None
        assert harness_lazy.write_entries[-1].group is None
    finally:
        _restore_writable_tree(tmp_path / "priv")
        _restore_writable_tree(tmp_path / "lazy")


async def test_lazy_files_cancellation_aborts_before_batch_materialize(case, tmp_path):
    harness = PosixSandboxHarness(tmp_path / "cancel-batch", cap_drop=True)
    try:
        session = adapter.OpenSandboxSession(harness.sdk_box("cancel"), user_isolation="none")
        raw = {
            "/documents/a.txt": b"alpha",
            "/documents/b.txt": b"beta",
        }
        refs = {}
        for p, b in raw.items():
            case.store.put(b)
            refs[p] = _input_file(case.store.scope, p, b)

        checks = 0

        def cancel_on_second_check():
            nonlocal checks
            checks += 1
            if checks >= 2:
                raise RuntimeFault("cancelled")

        lazy = LazyFiles(case.store, case.bindings, refs, Limits(), check=cancel_on_second_check)
        with pytest.raises(RuntimeFault, match="^cancelled$"):
            await lazy.materialize(session, ["/documents/a.txt", "/documents/b.txt"])
        assert harness.raw_commands == []
        assert harness.write_batches == []
        assert lazy.materialized == set()
    finally:
        _restore_writable_tree(tmp_path / "cancel-batch")


@pytest.mark.parametrize(
    ("user_isolation", "expected_owner", "expected_group"),
    [("runuser", "root", "root"), ("none", None, None)],
)
async def test_sdk_filesystem_adapter_batch_upload_single_http_request(
    case, monkeypatch, user_isolation, expected_owner, expected_group
):
    """Real OpenSandbox FilesystemAdapter sends all files in one multipart HTTP POST."""
    stored: dict[str, bytes] = {}
    upload_requests = 0
    seen_metadata: list[dict] = []

    def serve(request: httpx.Request) -> httpx.Response:
        nonlocal upload_requests
        if request.method == "POST" and request.url.path == "/files/upload":
            upload_requests += 1
            body = request.content.decode("latin1")
            ct = request.headers["content-type"]
            boundary = ct.split("boundary=")[1]
            parts = [p for p in body.split(f"--{boundary}") if p.strip() and p.strip() != "--"]
            current_meta = None
            for part in parts:
                header_block, _, payload = part.partition("\r\n\r\n")
                payload = payload.removesuffix("\r\n")
                if 'name="metadata"' in header_block:
                    current_meta = json.loads(payload)
                    seen_metadata.append(current_meta)
                elif 'name="file"' in header_block:
                    assert current_meta is not None
                    stored[current_meta["path"]] = payload.encode("latin1")
                    current_meta = None
            return httpx.Response(200)
        if request.method == "GET" and request.url.path == "/files/download":
            path = request.url.params["path"]
            return httpx.Response(200, content=stored[path])
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    fs_adapter = FilesystemAdapter(
        ConnectionConfig(domain="example.test", protocol="http", use_server_proxy=True),
        SandboxEndpoint(endpoint="execd.example.test:44772", headers={}),
    )
    commands_seen: list[str] = []

    async def fake_run(text, opts):
        commands_seen.append(text)
        return SimpleNamespace(error=None, exit_code=0, text="")

    async with httpx.AsyncClient(transport=httpx.MockTransport(serve)) as client:
        async def http_client():
            return client

        monkeypatch.setattr(fs_adapter, "_get_httpx_client", http_client)
        box = SimpleNamespace(
            id="sdk-batch-http",
            files=fs_adapter,
            commands=SimpleNamespace(run=fake_run),
        )
        session = adapter.OpenSandboxSession(box, user_isolation=user_isolation)
        items = [
            (
                f"/skills/s/scripts/f{i}.py",
                f"print({i})\n".encode(),
                _input_file(
                    case.store.scope, f"/skills/s/scripts/f{i}.py", f"print({i})\n".encode()
                ),
            )
            for i in range(5)
        ]
        await session.materialize_many(items)

    assert upload_requests == 1
    assert len(commands_seen) == 2
    assert len(seen_metadata) == 5
    for meta in seen_metadata:
        assert meta["mode"] == 444
        assert meta["owner"] == expected_owner
        assert meta["group"] == expected_group
    if user_isolation == "none":
        assert all("chown" not in c and "runuser" not in c for c in commands_seen)


async def test_capdrop_mixed_ownership_preinstalled_skill_untouched_and_new_skill_executes(
    case, tmp_path
):
    """Foreign-owned preinstalled skills must not block single-UID VFS skill execution."""
    harness = PosixSandboxHarness(
        tmp_path / "mixed-owner",
        preinstalled_skills={"docx/SKILL.md": BASE_DOCX_SKILL},
        cap_drop=True,
        foreign_owned={"/skills/docx", "/skills/docx/SKILL.md"},
    )
    try:
        session = adapter.OpenSandboxSession(
            harness.sdk_box("mixed-owner-box"), user_isolation="none", skills_mode="merge"
        )
        script_path = "/skills/custom-skill/scripts/run.py"
        script_body = b'import json\nprint(json.dumps({"files": []}))\n'
        skill_md = b"---\nname: custom-skill\ndescription: Synthetic.\n---\nBody.\n"
        refs = {
            "/skills/custom-skill/SKILL.md": _input_file(
                case.store.scope, "/skills/custom-skill/SKILL.md", skill_md
            ),
            script_path: _input_file(case.store.scope, script_path, script_body),
        }
        await session.prepare(refs, case.store, case.profile)
        await session.materialize_many(
            [
                ("/skills/custom-skill/SKILL.md", skill_md, refs["/skills/custom-skill/SKILL.md"]),
                (script_path, script_body, refs[script_path]),
            ]
        )
        # Preinstalled foreign-owned skill stayed read-only and untouched; new skill executes.
        assert harness.map_path("/skills/docx/SKILL.md").read_bytes() == BASE_DOCX_SKILL
        assert (harness.map_path("/skills/docx/SKILL.md").stat().st_mode & 0o222) == 0
        assert (harness.map_path(script_path).stat().st_mode & 0o222) == 0
        assert (harness.map_path("/skills/custom-skill/scripts").stat().st_mode & 0o222) == 0
        assert (harness.map_path("/skills").stat().st_mode & 0o222) == 0
        res = await session.execute(SandboxCommand(script=script_path), {}, "mixed-call", Limits())
        assert res == {"kind": "json", "value": {"files": []}}
    finally:
        _restore_writable_tree(tmp_path / "mixed-owner")


async def test_capdrop_replaces_foreign_owned_empty_output_and_workspace_dirs(case, tmp_path):
    """Images built with `chown app:app /output /workspace` work under CapEff=0 if empty."""
    box_dir = tmp_path / "foreign-work"
    (box_dir / "output").mkdir(parents=True)
    (box_dir / "workspace").mkdir(parents=True)
    harness = PosixSandboxHarness(
        box_dir,
        cap_drop=True,
        foreign_owned={"/output", "/workspace"},
    )
    try:
        session = adapter.OpenSandboxSession(harness.sdk_box("foreign-dirs"), user_isolation="none")
        await session.prepare({"/documents/doc.txt": None}, case.store, case.profile)
        assert "/output" not in harness.foreign_owned
        assert "/workspace" not in harness.foreign_owned
        assert ["rmdir", "/output"] in [cmd for _, cmd in harness.commands]
        assert ["rmdir", "/workspace"] in [cmd for _, cmd in harness.commands]

        # Non-empty foreign-owned /output fails closed rather than proceeding unwritable.
        (box_dir / "output" / "stale.txt").write_bytes(b"occupied")
        harness.foreign_owned.add("/output")
        with pytest.raises(RuntimeFault, match="^sandbox_command_failed$"):
            await session.prepare({"/documents/doc.txt": None}, case.store, case.profile)
    finally:
        _restore_writable_tree(box_dir)


@pytest.mark.parametrize("user_isolation", ["runuser", "none", "auto"])
async def test_deep_nested_batch_chunks_shell_commands_below_arg_limit(
    case, tmp_path, user_isolation
):
    """Deeply nested 60+ file batches stay under _MAX_SHELL_COMMAND_BYTES and upload in 1 batch."""
    cap_drop = user_isolation in {"none", "auto"}
    harness = PosixSandboxHarness(tmp_path / f"deep-{user_isolation}", cap_drop=cap_drop)
    try:
        session = adapter.OpenSandboxSession(
            harness.sdk_box(f"deep-{user_isolation}"), user_isolation=user_isolation
        )
        # 60 deeply nested ~264-char paths (within default Limits.files=64) plus 100 skill roots.
        seg = "segment_" + "a" * 30
        deep_files = {}
        for i in range(60):
            p = (
                f"/skills/deep-nested-skill/assets/{seg}_{i:02d}/"
                f"{seg}_l2/{seg}_l3/{seg}_l4/{seg}_l5/item_{i:02d}.txt"
            )
            assert len(p) > 220
            deep_files[p] = f"synthetic-{i}".encode()
        refs = {p: _input_file(case.store.scope, p, b) for p, b in deep_files.items()}
        # Also test prepare() with many long top-level skill names to exercise prepare chunking.
        prepare_catalog = dict(refs)
        for j in range(400):
            sk = f"/skills/synthetic-long-skill-directory-name-{j:04d}-{'x' * 80}/SKILL.md"
            prepare_catalog[sk] = None

        await session.prepare(prepare_catalog, case.store, case.profile)
        await session.materialize_many([(p, deep_files[p], refs[p]) for p in deep_files])

        # Every shell command sent to execd stays safely below 64 KiB (Linux E2BIG is 128 KiB).
        assert harness.raw_commands
        max_seen = max(len(cmd.encode("utf-8")) for cmd in harness.raw_commands)
        assert max_seen <= adapter._MAX_SHELL_COMMAND_BYTES
        # All 60 files still uploaded in a SINGLE multipart write_files batch!
        assert len(harness.write_batches) == 1
        assert len(harness.write_batches[0]) == 60
        for p, body in deep_files.items():
            assert harness.map_path(p).read_bytes() == body
            assert (harness.map_path(p).stat().st_mode & 0o222) == 0
    finally:
        _restore_writable_tree(tmp_path / f"deep-{user_isolation}")

