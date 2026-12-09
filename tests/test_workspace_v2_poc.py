"""Comprehensive unit and PoC tests for FolioRun v2 unified CoW VFS, 4 primitives,
Tier-1 fast signed skills -> Tier-2 lazy container hydration relay, unified Layer-3 gates,
atomic commit, container reuse, DuplicateCallGuard, and zero-scope-leak JSON schemas.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from pydantic_ai import Agent
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from foliorun import (
    CommitResult,
    DirectoryReadOnlyMount,
    ExecutionScope,
    GateResult,
    HostSkillHandler,
    MemoryProjectMount,
    OpenSandboxConfig,
    OpenSandboxWorkspaceBackend,
    SandboxExecResult,
    ScopeKind,
    SkillMount,
    WorkspaceAccessError,
    WorkspaceGateError,
    WorkspaceRuntime,
    WorkspaceVFS,
    build_workspace_toolset,
    sha256_hex,
)

# ---------------------------------------------------------------------------
# Synthetic .docx helper (entirely fictional OOXML ZIP archive)
# ---------------------------------------------------------------------------


def _make_synthetic_docx(paragraphs: list[str]) -> bytes:
    buf = io.BytesIO()
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("word/document.xml", doc_xml)
    return buf.getvalue()


def _read_synthetic_docx_text(docx_bytes: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as zf:
        return zf.read("word/document.xml").decode("utf-8")


# ---------------------------------------------------------------------------
# Offline local-directory sandbox backend implementing WorkspaceSandboxBackend
# with identical logical layout (/work, /work/.base, /skills, /project)
# ---------------------------------------------------------------------------


class LocalFakeContainerBackend:
    """Synthetic offline container backend for PoC tests (zero network, real subprocess exec)."""

    def __init__(self) -> None:
        self.root: Path | None = None
        self.create_calls: int = 0
        self.destroy_calls: int = 0
        self.hydrated_project_paths: list[str] = []
        self._sandbox_id: str | None = None

    @property
    def is_running(self) -> bool:
        return self.root is not None

    @property
    def sandbox_id(self) -> str | None:
        return self._sandbox_id

    async def start(self, *, scope: ExecutionScope | None = None) -> str:
        self.create_calls += 1
        self._sandbox_id = f"fake-container-{self.create_calls}"
        self.root = Path(tempfile.mkdtemp(prefix="foliorun-fake-sbx-")).resolve()
        for sub in ("project", "skills", "work", "work/.base"):
            (self.root / sub).mkdir(parents=True, exist_ok=True)
        return self._sandbox_id

    async def hydrate(
        self,
        *,
        work_files: Mapping[str, bytes],
        base_files: Mapping[str, bytes],
        skill_files: Mapping[str, bytes],
        project_files: Mapping[str, bytes],
    ) -> None:
        assert self.root is not None
        # Clear non-.base work files then write current host /work state
        work_dir = self.root / "work"
        for item in list(work_dir.iterdir()):
            if item.name == ".base":
                continue
            if item.is_dir():
                shutil.rmtree(item)
            else:
                item.unlink()
        for vpath, data in work_files.items():
            fp = self.root / vpath.lstrip("/")
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_bytes(data)
        for ro_map in (base_files, skill_files, project_files):
            for vpath, data in ro_map.items():
                fp = self.root / vpath.lstrip("/")
                fp.parent.mkdir(parents=True, exist_ok=True)
                if fp.exists():
                    os.chmod(fp, 0o644)
                fp.write_bytes(data)
                os.chmod(fp, 0o444)
        for p in project_files:
            if p not in self.hydrated_project_paths:
                self.hydrated_project_paths.append(p)

    def _rewrite_logical_paths(self, text: str) -> str:
        assert self.root is not None
        out = text
        for prefix in ("/work", "/skills", "/project"):
            out = out.replace(prefix, str(self.root / prefix.lstrip("/")))
        return out

    async def exec_python(
        self,
        code: str,
        *,
        timeout_seconds: int,
        max_stdout_chars: int,
    ) -> SandboxExecResult:
        assert self.root is not None
        rewritten = self._rewrite_logical_paths(code)
        proc = subprocess.run(
            [sys.executable, "-c", rewritten],
            cwd=str(self.root / "work"),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        return SandboxExecResult(
            exit_code=proc.returncode,
            stdout=proc.stdout[:max_stdout_chars],
            stderr=proc.stderr[:max_stdout_chars],
        )

    async def exec_bash(
        self,
        command: str,
        *,
        timeout_seconds: int,
        max_stdout_chars: int,
    ) -> SandboxExecResult:
        assert self.root is not None
        rewritten = self._rewrite_logical_paths(command)
        proc = subprocess.run(
            ["bash", "-c", rewritten],
            cwd=str(self.root / "work"),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            env={**os.environ, "PYTHON_BIN": sys.executable},
        )
        return SandboxExecResult(
            exit_code=proc.returncode,
            stdout=proc.stdout[:max_stdout_chars],
            stderr=proc.stderr[:max_stdout_chars],
        )

    async def harvest_work(
        self,
        *,
        max_file_bytes: int,
        max_total_bytes: int,
        max_files: int,
    ) -> dict[str, bytes]:
        assert self.root is not None
        work_dir = self.root / "work"
        out: dict[str, bytes] = {}
        total = 0
        for dp, dirnames, filenames in os.walk(work_dir, followlinks=False):
            dp_path = Path(dp)
            if dp_path == work_dir and ".base" in dirnames:
                dirnames.remove(".base")
            for dn in dirnames:
                if (dp_path / dn).is_symlink():
                    raise WorkspaceAccessError("symlink_escape", f"Symlink dir: {dn}")
            for fn in sorted(filenames):
                fp = dp_path / fn
                if fp.is_symlink():
                    raise WorkspaceAccessError("symlink_escape", f"Symlink file: {fn}")
                data = fp.read_bytes()
                if len(data) > max_file_bytes:
                    raise WorkspaceAccessError("sync_back_file_too_large", fn)
                total += len(data)
                if total > max_total_bytes:
                    raise WorkspaceAccessError("sync_back_total_too_large", fn)
                rel = fp.relative_to(work_dir).as_posix()
                out[f"/work/{rel}"] = data
        if len(out) > max_files:
            raise WorkspaceAccessError("sync_back_too_many_files", "too many files")
        return out

    async def destroy(self) -> None:
        self.destroy_calls += 1
        if self.root is not None and self.root.exists():
            for dp, _, fns in os.walk(self.root):
                for fn in fns:
                    fp = Path(dp) / fn
                    if not fp.is_symlink():
                        try:
                            os.chmod(fp, 0o644)
                        except OSError:
                            pass
            shutil.rmtree(self.root, ignore_errors=True)
        self.root = None


# ---------------------------------------------------------------------------
# 1. Unified Three-Partition CoW VFS tests
# ---------------------------------------------------------------------------


async def test_unified_vfs_lazy_project_ro_skills_and_cow_base_protection(tmp_path: Path):
    project_mount = MemoryProjectMount(
        {
            "/project/rfp/requirements.md": "Fictional delivery window: 120 calendar days.\n",
            "/project/rfp/unused_large.md": "Huge unread document body " * 500,
        },
        descriptions={"/project/rfp/requirements.md": "Synthetic requirements"},
    )
    skill_script_src = b"# signed skill source\n"
    skill_mount = SkillMount(
        files={
            "/skills/fictional-edit/SKILL.md": (
                "---\nname: fictional-edit\ndescription: Synthetic editor\n---\nInstructions"
            ),
            "/skills/fictional-edit/patch.py": skill_script_src,
        },
        handlers=[
            HostSkillHandler(
                path="/skills/fictional-edit/patch.py",
                handler=lambda ctx, args: {"ok": True},
                sha256=sha256_hex(skill_script_src),
            )
        ],
    )

    with WorkspaceVFS(
        project_mount=project_mount,
        skill_mount=skill_mount,
        initial_work_files={"/work/chapter.txt": "Original baseline text\n"},
    ) as vfs:
        # Listing /project MUST NOT eagerly read file contents!
        entries = await vfs.list_entries("/project")
        assert len(entries) == 2
        assert project_mount.read_counts == {}

        # Reading one file loads ONLY that file lazily
        data = await vfs.read_bytes("/project/rfp/requirements.md")
        assert b"120 calendar days" in data
        assert project_mount.read_counts == {"/project/rfp/requirements.md": 1}

        # Read-only partitions refuse writes/deletes
        with pytest.raises(WorkspaceAccessError, match="read_only_mount"):
            vfs.write_work_bytes("/project/rfp/requirements.md", b"hack")
        with pytest.raises(WorkspaceAccessError, match="read_only_mount"):
            vfs.write_work_bytes("/skills/fictional-edit/SKILL.md", b"hack")

        # Immutable /work/.base refuses writes and deletes
        with pytest.raises(WorkspaceAccessError, match="base_snapshot_immutable"):
            vfs.write_work_bytes("/work/.base/chapter.txt", b"tamper")
        with pytest.raises(WorkspaceAccessError, match="base_snapshot_immutable"):
            vfs.delete_work_file("/work/.base/chapter.txt")

        # Path traversal rejected
        with pytest.raises(WorkspaceAccessError, match="path_traversal"):
            await vfs.read_bytes("/project/../etc/passwd")

        # CoW mutation + diff + reset back to /work/.base
        vfs.write_work_bytes("/work/chapter.txt", b"Revised draft\n")
        vfs.write_work_bytes("/work/notes.txt", b"Scratch note\n")
        diff = vfs.diff_from_base()
        assert diff.modified == ("/work/chapter.txt",)
        assert diff.added == ("/work/notes.txt",)
        assert await vfs.read_bytes("/work/.base/chapter.txt") == b"Original baseline text\n"

        vfs.reset_to_base()
        assert await vfs.read_bytes("/work/chapter.txt") == b"Original baseline text\n"
        assert vfs.diff_from_base().has_changes is False

    # DirectoryReadOnlyMount refuses symlinks
    ro_dir = tmp_path / "ro_proj"
    ro_dir.mkdir()
    (ro_dir / "real.txt").write_text("clean", encoding="utf-8")
    (ro_dir / "escape.txt").symlink_to(tmp_path)
    dir_mount = DirectoryReadOnlyMount(ro_dir)
    listed = [e.path for e in dir_mount.list_entries("/project")]
    assert listed == ["/project/real.txt"]
    with pytest.raises(WorkspaceAccessError, match="symlink_forbidden"):
        dir_mount.read_bytes("/project/escape.txt")


async def test_skill_signature_mismatch_fails_closed():
    skill_mount = SkillMount(
        files={"/skills/tampered/run.py": b"print('tampered')"},
        handlers=[
            HostSkillHandler(
                path="/skills/tampered/run.py",
                handler=lambda ctx, args: {"should_not_run": True},
                sha256="0" * 64,
            )
        ],
    )
    async with WorkspaceRuntime(WorkspaceVFS(skill_mount=skill_mount)) as rt:
        res = await rt.run(mode="skill", script="/skills/tampered/run.py")
        assert res["ok"] is False
        assert res["error"] == "skill_signature_mismatch"


# ---------------------------------------------------------------------------
# 2. Smart multi-term search + body-over-TOC + exact pagination + <=3000 cap
# ---------------------------------------------------------------------------


async def test_smart_search_multi_term_body_over_toc_pagination_and_char_cap():
    toc_lines = [
        "# 目录",
        *[f"第{i}章 施工工期 质量保证体系 ...... {10 + i}" for i in range(1, 22)],
        "",
        "# 第3章 施工工期与质量保证体系",
        "本项目核心施工工期为180日历天，并建立全过程质量保证体系与第三方复核机制。",
        "在关键路径节点中，施工工期压缩方案必须满足质量保证体系验收标准。",
        "附注：仅提及施工工期但不含另一词项的段落。" + ("附加说明文字" * 25),
    ]
    mount = MemoryProjectMount({"/project/rfp/tender_spec.md": "\n".join(toc_lines) + "\n"})

    async with WorkspaceRuntime(WorkspaceVFS(project_mount=mount), max_output_chars=3000) as rt:
        # Page 1: whitespace-split multi-term query ("施工工期 质量保证体系")
        p1 = await rt.search("施工工期 质量保证体系", path="/project", offset=0, max_matches=5)
        assert p1["ok"] is True
        # 21 TOC lines + 1 heading + 2 all-term body lines + 1 partial body = 25
        assert p1["total_matches"] == 25
        assert p1["returned_count"] == 5
        assert p1["next_offset"] == 5
        assert p1["has_more"] is True
        assert len(json.dumps(p1, ensure_ascii=False)) <= 3000

        # First three matches MUST be the real body/heading lines (NOT the 21 TOC lines!)
        top3_lines = [m["line"] for m in p1["matches"][:3]]
        assert top3_lines == [24, 25, 26]
        assert all(m["all_terms_matched"] is True for m in p1["matches"][:3])
        assert all("toc_like" not in m for m in p1["matches"][:3])

        # Paginate through ALL remaining matches using next_offset -> zero duplicates, exact total
        collected_lines = [m["line"] for m in p1["matches"]]
        offset = p1["next_offset"]
        while offset is not None:
            page = await rt.search(
                "施工工期 质量保证体系", path="/project", offset=offset, max_matches=8
            )
            assert len(json.dumps(page, ensure_ascii=False)) <= 3000
            collected_lines.extend(m["line"] for m in page["matches"])
            offset = page["next_offset"]
        assert len(collected_lines) == 25
        assert len(set(collected_lines)) == 25

        # Regex mode works and invalid regex returns structured error
        rx = await rt.search(r"180\s*日历天", path="/project", regex=True)
        assert rx["ok"] is True and rx["total_matches"] == 1
        bad_rx = await rt.search("[unclosed", path="/project", regex=True)
        assert bad_rx["ok"] is False and bad_rx["error"] == "invalid_regex"


async def test_lossless_read_pagination_and_binary_detection():
    long_single_line = json.dumps({"items": [f"synthetic-entry-{i:04d}" for i in range(400)]})
    multi_line = "\n".join(f"Line {i:03d}: synthetic content payload" for i in range(1, 201)) + "\n"
    mount = MemoryProjectMount(
        {
            "/project/big.json": long_single_line,
            "/project/notes.txt": multi_line,
            "/project/archive.docx": _make_synthetic_docx(["Synthetic binary"]),
        }
    )

    async with WorkspaceRuntime(WorkspaceVFS(project_mount=mount), max_output_chars=3000) as rt:
        # 1. Lossless char_offset paging over a single ultra-long JSON line
        reconstructed = []
        char_off = 0
        while True:
            chunk = await rt.read("/project/big.json", start_line=1, char_offset=char_off)
            assert chunk["ok"] is True
            assert len(json.dumps(chunk, ensure_ascii=False)) <= 3000
            reconstructed.append(chunk["content"])
            if chunk["eof"]:
                break
            assert chunk["next_char_offset"] is not None
            char_off = chunk["next_char_offset"]
        assert "".join(reconstructed) == long_single_line

        # 2. Lossless line paging over a multi-line file
        reconstructed_lines = []
        start_ln = 1
        while True:
            chunk = await rt.read("/project/notes.txt", start_line=start_ln)
            assert chunk["ok"] is True
            assert len(json.dumps(chunk, ensure_ascii=False)) <= 3000
            reconstructed_lines.append(chunk["content"])
            if chunk["eof"]:
                break
            assert chunk["next_line"] is not None
            start_ln = chunk["next_line"]
        assert "".join(reconstructed_lines) == multi_line

        # 3. Binary file returns structured error without throwing
        bin_res = await rt.read("/project/archive.docx")
        assert bin_res["ok"] is False
        assert bin_res["error"] == "binary_file"


# ---------------------------------------------------------------------------
# 3. Seamless Tier-1 -> Tier-2 Relay PoC (python + bash, reuse, gate, commit)
# ---------------------------------------------------------------------------


async def test_poc_tier1_fast_skill_escalates_to_tier2_lazy_sandbox_python_and_bash():
    """Full PoC:
    1) Tier-1 host-signed skill edits /work/chapter.docx (sandbox_create_calls == 0)
    2) Unified Layer-3 GateHook rejects incomplete edit -> commit blocked
    3) Tier-2 lazy container hydrates Tier-1's /work/chapter.docx + RO /work/.base + /skills +
       lazy /project/spec.txt; runs `python` (creates 1 container) -> still missing final seal
    4) Tier-2 reuses the SAME container (`sandbox_create_calls == 1`, `sandbox_attempts == 2`)
       for `bash` fix -> synced back -> GateHook passes -> auto-converges (`converged == True`)
    5) Extra unnecessary edit short-circuited after convergence
    6) CommitHook commits atomically; exiting context destroys container and cleans temp workdir
    """
    initial_docx = _make_synthetic_docx(["Chapter 1 Draft", "Schedule: TBD", "Status: PENDING"])
    project_mount = MemoryProjectMount(
        {
            "/project/spec.txt": "REQUIRED_SCHEDULE=180D\nREQUIRED_SEAL=VERIFIED_V2\n",
            "/project/untouched.txt": "Should never be hydrated into container!",
        }
    )

    # Tier-1 host-signed skill: replaces "Schedule: TBD" with "Schedule: 180D"
    def host_patch_docx(ctx, args):
        path = ctx.vfs.work_host_path("/work/chapter.docx", for_write=True)
        raw = path.read_bytes()
        xml = _read_synthetic_docx_text(raw).replace("Schedule: TBD", f"Schedule: {args['days']}")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", "<Types/>")
            zf.writestr("word/document.xml", xml)
        ctx.vfs.write_work_bytes("/work/chapter.docx", buf.getvalue())
        return {"patched": True, "days": args["days"]}

    skill_mount = SkillMount(
        files={
            "/skills/docx-edit/SKILL.md": (
                "---\nname: docx-edit\ndescription: Patch synthetic DOCX\n---\nUse patch.py"
            ),
            "/skills/docx-edit/helpers.py": "HELPER_TAG = 'V2_OK'\n",
        },
        handlers=[
            HostSkillHandler(
                path="/skills/docx-edit/apply_patch.py",
                handler=host_patch_docx,
                description="Fast host-signed schedule patcher",
            )
        ],
    )

    # Layer-3 deterministic GateHook: requires BOTH 180D schedule AND VERIFIED_SEAL AND V2_OK
    def deterministic_gate(vfs: WorkspaceVFS, audit) -> GateResult:
        raw = vfs.work_host_path("/work/chapter.docx").read_bytes()
        xml = _read_synthetic_docx_text(raw)
        issues = []
        if "Schedule: 180D" not in xml:
            issues.append("missing_schedule_180D")
        if "VERIFIED_V2" not in xml:
            issues.append("missing_verified_seal")
        if "V2_OK" not in xml:
            issues.append("missing_helper_tag")
        return GateResult(
            passed=not issues,
            gate_name="docx_integrity_gate",
            summary="ok" if not issues else f"missing: {', '.join(issues)}",
            issues=tuple(issues),
        )

    committed_store: dict[str, bytes] = {}

    async def atomic_commit(vfs: WorkspaceVFS, audit) -> CommitResult:
        committed_store["chapter.docx"] = await vfs.read_bytes("/work/chapter.docx")
        return CommitResult(
            committed=True,
            artifacts=(
                {"path": "/work/chapter.docx", "size": len(committed_store["chapter.docx"])},
            ),
            summary="Atomic commit succeeded",
        )

    backend = LocalFakeContainerBackend()
    vfs = WorkspaceVFS(
        project_mount=project_mount,
        skill_mount=skill_mount,
        scope=ExecutionScope(
            kind=ScopeKind.PROJECT, tenant_id="t1", user_id="u1", project_id="proj-1"
        ),
        initial_work_files={"/work/chapter.docx": initial_docx},
    )
    work_dir_path = vfs.work_dir

    async with WorkspaceRuntime(
        vfs,
        sandbox_backend=backend,
        gates=[deterministic_gate],
        commit_hook=atomic_commit,
        converge_on_gate_pass=True,
    ) as rt:
        # Step 1: Tier-1 host-signed skill modifies /work/chapter.docx with ZERO containers
        r1 = await rt.run(
            mode="skill",
            script="/skills/docx-edit/apply_patch.py",
            args={"days": "180D"},
        )
        assert r1["ok"] is True
        assert r1["lane"] == "fast"
        assert r1["gate_passed"] is False
        assert r1["converged"] is False
        assert rt.audit.sandbox_create_calls == 0
        assert backend.create_calls == 0
        assert rt.audit.gate_intercepts == 1

        # Commit MUST fail closed while gate has not passed!
        with pytest.raises(WorkspaceGateError, match="gate_not_passed"):
            await rt.commit()
        assert committed_store == {}

        # Step 2: Escalate to Tier-2 lazy sandbox (`mode="python"`)
        # Container MUST see Tier-1's "Schedule: 180D" mutation, RO /skills/docx-edit/helpers.py,
        # RO /work/.base/chapter.docx, and lazy-hydrated /project/spec.txt (NOT untouched.txt!)
        py_code = """
import io, pathlib, sys, zipfile
sys.path.insert(0, "/skills/docx-edit")
from helpers import HELPER_TAG

spec = pathlib.Path("/project/spec.txt").read_text(encoding="utf-8")
assert "REQUIRED_SEAL=VERIFIED_V2" in spec
# Unreferenced project files must NOT be eagerly dumped into the container
assert not pathlib.Path("/project/" + "untouched.txt").exists()

# Verify Tier-1 edit survived into container /work, while /work/.base keeps original TBD!
with zipfile.ZipFile("/work/chapter.docx", "r") as zf:
    xml = zf.read("word/document.xml").decode("utf-8")
assert "Schedule: 180D" in xml
with zipfile.ZipFile("/work/.base/chapter.docx", "r") as zf:
    base_xml = zf.read("word/document.xml").decode("utf-8")
assert "Schedule: TBD" in base_xml

# Add HELPER_TAG (leave VERIFIED_V2 for the bash follow-up round to test container reuse!)
xml = xml.replace("Status: PENDING", f"Status: {HELPER_TAG}")
with zipfile.ZipFile("/work/chapter.docx", "w", zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("[Content_Types].xml", "<Types/>")
    zf.writestr("word/document.xml", xml)
print("python-round-1-ok")
"""
        r2 = await rt.run(mode="python", code=py_code)
        assert r2["ok"] is True
        assert r2["lane"] == "sandbox"
        assert "python-round-1-ok" in r2["stdout"]
        assert r2["gate_passed"] is False  # still missing VERIFIED_V2
        assert rt.audit.sandbox_create_calls == 1
        assert rt.audit.sandbox_attempts == 1
        assert backend.create_calls == 1
        assert backend.hydrated_project_paths == ["/project/spec.txt"]

        # Step 3: Repair round 2 via `mode="bash"` -> MUST reuse container (create_calls == 1).
        bash_cmd = (
            '"$PYTHON_BIN" -c \''
            "import zipfile; "
            'zf = zipfile.ZipFile("/work/chapter.docx", "r"); '
            'xml = zf.read("word/document.xml").decode("utf-8"); zf.close(); '
            'xml = xml.replace("Status: V2_OK", "Status: V2_OK VERIFIED_V2"); '
            'zf = zipfile.ZipFile("/work/chapter.docx", "w", zipfile.ZIP_DEFLATED); '
            'zf.writestr("[Content_Types].xml", "<Types/>"); '
            'zf.writestr("word/document.xml", xml); zf.close(); '
            'print("bash-round-2-ok")'
            "'"
        )
        r3 = await rt.run(mode="bash", command=bash_cmd)
        assert r3["ok"] is True
        assert r3["lane"] == "sandbox"
        assert "bash-round-2-ok" in r3["stdout"]
        assert r3["gate_passed"] is True
        assert r3["converged"] is True
        assert rt.audit.sandbox_create_calls == 1  # Reused! Never cold-started twice!
        assert rt.audit.sandbox_attempts == 2
        assert rt.audit.winning_lane == "sandbox"
        assert rt.audit.escalated is True
        assert len(rt.audit.script_sha256_history) == 3

        # Step 4: Convergence guard stops pointless extra edits!
        r4 = await rt.run(mode="bash", command="echo should-not-run")
        assert r4["already_converged"] is True
        assert rt.audit.sandbox_attempts == 2  # No extra execution!

        # Step 5: Atomic commit succeeds after gate pass
        commit_res = await rt.commit()
        assert commit_res.committed is True
        final_xml = _read_synthetic_docx_text(committed_store["chapter.docx"])
        assert "Schedule: 180D" in final_xml
        assert "V2_OK" in final_xml
        assert "VERIFIED_V2" in final_xml

    # Step 6: Exiting context guarantees container destruction & temp workdir cleanup
    assert rt.audit.sandbox_destroyed is True
    assert backend.destroy_calls == 1
    assert not work_dir_path.exists()


async def test_aborted_workspace_discards_edits_and_destroys_container():
    backend = LocalFakeContainerBackend()
    persisted: list[bytes] = []

    async def commit_hook(vfs: WorkspaceVFS, audit) -> CommitResult:
        persisted.append(await vfs.read_bytes("/work/draft.txt"))
        return CommitResult(committed=True)

    vfs = WorkspaceVFS(initial_work_files={"/work/draft.txt": "original"})
    work_dir_path = vfs.work_dir

    with pytest.raises(RuntimeError, match="simulated_cancel"):
        async with WorkspaceRuntime(vfs, sandbox_backend=backend, commit_hook=commit_hook) as rt:
            await rt.run(mode="bash", command="echo mutated > /work/draft.txt")
            assert backend.create_calls == 1
            raise RuntimeError("simulated_cancel")

    assert persisted == []
    assert backend.destroy_calls == 1
    assert not work_dir_path.exists()


# ---------------------------------------------------------------------------
# 4. DuplicateCallGuard + Schema Security + PydanticAI 4-Primitive Agent E2E
# ---------------------------------------------------------------------------


async def test_duplicate_call_guard_in_workspace_runtime():
    mount = MemoryProjectMount({"/project/doc.txt": "alpha beta gamma\n"})
    async with WorkspaceRuntime(
        WorkspaceVFS(project_mount=mount), duplicate_call_threshold=2
    ) as rt:
        r1 = await rt.search("alpha", path="/project", offset=0)
        r2 = await rt.search("alpha", path="/project", offset=0)
        r3 = await rt.search("alpha", path="/project", offset=0)
        assert r1["ok"] is True
        assert r2["ok"] is True
        assert r3["ok"] is False
        assert r3["error"] == "duplicate_tool_call"
        assert r3["consecutive_count"] == 3
        assert "offset" in r3["hint"]
        assert rt.audit.duplicate_blocks == 1

        # Changing args (e.g. offset) immediately allows execution again
        r4 = await rt.search("alpha", path="/project", offset=1)
        assert r4["ok"] is True


async def test_four_universal_primitives_schema_zero_scope_leak_and_agent_e2e():
    """Verify PydanticAI FunctionToolset exposes ONLY (ls, search, read, run) with zero
    business scope fields (project_id, tenant_id, company_id, user_id, session_id).
    """
    forbidden_scope_keys = {"project_id", "tenant_id", "company_id", "user_id", "session_id"}
    mount = MemoryProjectMount({"/project/info.md": "Fictional milestone: Phase Alpha\n"})
    skill_mount = SkillMount(
        handlers=[
            HostSkillHandler(
                path="/skills/writer/write_note.py",
                handler=lambda ctx, args: ctx.vfs.write_work_bytes(
                    "/work/note.txt", f"Milestone: {args['milestone']}"
                ),
            )
        ]
    )
    vfs = WorkspaceVFS(
        project_mount=mount,
        skill_mount=skill_mount,
        scope=ExecutionScope(
            kind=ScopeKind.PROJECT,
            tenant_id="secret-tenant",
            user_id="secret-user",
            project_id="secret-proj",
            company_id="secret-company",
        ),
    )

    observed_tool_names: set[str] = set()
    observed_schemas: dict[str, dict] = {}
    step = 0

    def _model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        nonlocal step
        step += 1
        if step == 1:
            for t in info.function_tools:
                observed_tool_names.add(t.name)
                observed_schemas[t.name] = t.parameters_json_schema
            return ModelResponse(parts=[ToolCallPart("ls", {"path": "/"})])
        if step == 2:
            return ModelResponse(
                parts=[ToolCallPart("search", {"query": "Phase Alpha", "path": "/project"})]
            )
        if step == 3:
            return ModelResponse(parts=[ToolCallPart("read", {"path": "/project/info.md"})])
        if step == 4:
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        "run",
                        {
                            "mode": "skill",
                            "script": "/skills/writer/write_note.py",
                            "args": {"milestone": "Phase Alpha"},
                        },
                    )
                ]
            )
        return ModelResponse(parts=[TextPart("Completed with 4 primitives.")])

    async with WorkspaceRuntime(vfs) as rt:
        toolset = build_workspace_toolset(rt)
        agent = Agent(FunctionModel(_model_fn), toolsets=[toolset])
        res = await agent.run("Read project info and write work note.")

        assert res.output == "Completed with 4 primitives."
        assert observed_tool_names == {"ls", "search", "read", "run"}
        for tool_name, schema in observed_schemas.items():
            serialized_schema = json.dumps(schema)
            props = set(schema.get("properties", {}).keys())
            assert not (props & forbidden_scope_keys), f"Scope leak in {tool_name}: {props}"
            for key in forbidden_scope_keys:
                assert key not in serialized_schema, f"Scope key {key} leaked in {tool_name}"
        assert await vfs.read_bytes("/work/note.txt") == b"Milestone: Phase Alpha"
        assert rt.audit.sandbox_create_calls == 0


# ---------------------------------------------------------------------------
# 5. OpenSandboxWorkspaceBackend SDK contract test (offline mocked SDK)
# ---------------------------------------------------------------------------


async def test_opensandbox_workspace_backend_hardening_and_harvest_guards():
    captured_create: list[dict] = []
    written_entries: list = []

    async def _fake_stream(_path: str):
        async def _gen():
            yield b"updated-work-bytes"

        return _gen()

    commands_seen: list[str] = []

    async def _fake_run(cmd: str, opts=None):
        commands_seen.append(cmd)
        if "_HARVEST_WORK_SCRIPT" in cmd or "followlinks=False" in cmd:
            return SimpleNamespace(
                error=None,
                exit_code=0,
                text=json.dumps(
                    {
                        "ok": True,
                        "files": [{"path": "/work/chapter.txt", "size": 18}],
                        "total_bytes": 18,
                    }
                ),
            )
        return SimpleNamespace(error=None, exit_code=0, text="ok")

    fake_box = SimpleNamespace(
        id="osbx-hardened-1",
        commands=SimpleNamespace(run=AsyncMock(side_effect=_fake_run)),
        files=SimpleNamespace(
            write_files=AsyncMock(side_effect=lambda entries: written_entries.extend(entries)),
            read_bytes_stream=_fake_stream,
        ),
        kill=AsyncMock(),
        close=AsyncMock(),
    )

    async def _fake_create(image: str, **kwargs):
        captured_create.append({"image": image, **kwargs})
        return fake_box

    cfg = OpenSandboxConfig(endpoint="http://127.0.0.1:28098", api_key="k", image="fictional:v2")
    backend = OpenSandboxWorkspaceBackend(cfg)
    scope = ExecutionScope(kind=ScopeKind.PROJECT, tenant_id="t1", user_id="u1", project_id="p1")

    with patch("opensandbox.sandbox.Sandbox.create", side_effect=_fake_create):
        sid = await backend.start(scope=scope)
        assert sid == "osbx-hardened-1"
        assert captured_create[0]["network_policy"].default_action == "deny"
        assert captured_create[0]["metadata"]["cap_drop"] == "ALL"

        await backend.hydrate(
            work_files={"/work/chapter.txt": b"draft"},
            base_files={"/work/.base/chapter.txt": b"base"},
            skill_files={"/skills/demo/SKILL.md": b"guide"},
            project_files={"/project/spec.txt": b"spec"},
        )
        modes = {e.path: e.mode for e in written_entries}
        assert modes["/work/chapter.txt"] == 644
        assert modes["/work/.base/chapter.txt"] == 444
        assert modes["/skills/demo/SKILL.md"] == 444
        assert modes["/project/spec.txt"] == 444

        res = await backend.exec_python("print('hi')", timeout_seconds=10, max_stdout_chars=3000)
        assert res.exit_code == 0

        harvested = await backend.harvest_work(
            max_file_bytes=1024, max_total_bytes=4096, max_files=10
        )
        assert harvested == {"/work/chapter.txt": b"updated-work-bytes"}

        await backend.destroy()
        assert fake_box.kill.await_count == 1
        assert fake_box.close.await_count == 1


async def test_commit_always_revalidates_gates_after_failed_edit():
    """With converge_on_gate_pass=False, commit() must re-run gates and never trust stale passes."""

    def gate(vfs: WorkspaceVFS, audit) -> GateResult:
        data = vfs.work_host_path("/work/report.txt").read_text(encoding="utf-8")
        return GateResult(passed=("VALID" in data), gate_name="valid_marker")

    def good_skill(ctx, args):
        ctx.vfs.write_work_bytes("/work/report.txt", "VALID")
        return {"ok": True}

    def broken_skill(ctx, args):
        ctx.vfs.write_work_bytes("/work/report.txt", "CORRUPTED_PARTIAL")
        raise RuntimeError("mid_write_crash")

    skills = SkillMount(
        handlers=[
            HostSkillHandler(path="/skills/demo/good.py", handler=good_skill),
            HostSkillHandler(path="/skills/demo/broken.py", handler=broken_skill),
        ]
    )
    vfs = WorkspaceVFS(skill_mount=skills, initial_work_files={"/work/report.txt": "INIT"})
    committed: list[bytes] = []

    async def commit_hook(v: WorkspaceVFS, audit) -> CommitResult:
        committed.append(await v.read_bytes("/work/report.txt"))
        return CommitResult(committed=True)

    async with WorkspaceRuntime(
        vfs, gates=[gate], commit_hook=commit_hook, converge_on_gate_pass=False
    ) as rt:
        r1 = await rt.run(mode="skill", script="/skills/demo/good.py")
        assert r1["gate_passed"] is True
        r2 = await rt.run(mode="skill", script="/skills/demo/broken.py")
        assert r2["ok"] is False
        # Even though last_gate_results had a pass from r1, commit() MUST re-run gates and fail!
        with pytest.raises(WorkspaceGateError, match="gate_not_passed"):
            await rt.commit()
        assert committed == []


async def test_sync_back_directory_to_file_replacement_and_atomic_seed(tmp_path: Path):
    """Sync-back and reset_to_base handle dir<->file swaps; failed seed preserves existing edits."""
    work_dir = tmp_path / "reused_work"
    with WorkspaceVFS(
        work_dir=work_dir, initial_work_files={"/work/draft/section.txt": "baseline"}
    ) as vfs:
        # Replace directory /work/draft/ with regular file /work/draft via sync-back
        diff = vfs.apply_sync_back(
            {"/work/draft": b"now-a-file"},
            max_file_bytes=4096,
            max_total_bytes=8192,
            max_files=10,
        )
        assert diff.added == ("/work/draft",)
        assert diff.deleted == ("/work/draft/section.txt",)
        assert await vfs.read_bytes("/work/draft") == b"now-a-file"

        # Reset back to /work/.base restores /work/draft/section.txt cleanly
        vfs.reset_to_base()
        assert await vfs.read_bytes("/work/draft/section.txt") == b"baseline"

        # Modify file, then attempt conflicting re-seed: existing edit MUST remain intact!
        vfs.write_work_bytes("/work/draft/section.txt", b"unsaved-user-edit")
        with pytest.raises(WorkspaceAccessError, match="base_snapshot_immutable"):
            vfs.seed_work({"/work/other.txt": b"new", "/work/draft/section.txt": b"overwrite"})
        assert await vfs.read_bytes("/work/draft/section.txt") == b"unsaved-user-edit"
        assert not (work_dir / "other.txt").exists()


async def test_multibyte_utf8_4096_boundary_and_regex_pagination_budget():
    """UTF-8 crossing byte 4096 is valid text; regex pagination stays within output budget."""
    text_crossing_4096 = ("a" * 4095) + "你好世界_BOUNDARY_TOKEN\n" + "你好世界_BOUNDARY_TOKEN_2\n"
    mount = MemoryProjectMount({"/project/utf8_boundary.txt": text_crossing_4096})

    async with WorkspaceRuntime(WorkspaceVFS(project_mount=mount), max_output_chars=450) as rt:
        read_res = await rt.read("/project/utf8_boundary.txt")
        assert read_res["ok"] is True

        rx_res = await rt.search(
            r"BOUNDARY_TOKEN(?:_2)?", path="/project", max_matches=1, regex=True
        )
        assert rx_res["ok"] is True
        assert rx_res["total_matches"] == 2
        assert rx_res["has_more"] is True
        assert "regex=True" in rx_res["hint"]
        assert len(json.dumps(rx_res, ensure_ascii=False)) <= 450

        # Oversized regex query rejected cleanly
        too_long = await rt.search("a" * 600, path="/project", regex=True)
        assert too_long["ok"] is False
        assert too_long["error"] == "query_too_long"


async def test_opensandbox_backend_locks_ro_dirs_and_rolls_back_failed_hydrate():
    """RO parent dirs must be locked 0555; failed mkdir must NOT poison hydration cache hashes."""
    commands_seen: list[str] = []
    fail_mkdir = True

    async def _fake_run(cmd: str, opts=None):
        nonlocal fail_mkdir
        commands_seen.append(cmd)
        if (
            fail_mkdir
            and cmd.startswith("mkdir -p")
            and ("/skills/demo" in cmd or "/work/sub" in cmd)
        ):
            fail_mkdir = False
            return SimpleNamespace(error="disk_busy", exit_code=1, text="")
        return SimpleNamespace(error=None, exit_code=0, text="ok")

    written_entries: list = []
    fake_box = SimpleNamespace(
        id="osbx-retry-1",
        commands=SimpleNamespace(run=AsyncMock(side_effect=_fake_run)),
        files=SimpleNamespace(
            write_files=AsyncMock(side_effect=lambda entries: written_entries.extend(entries)),
        ),
        kill=AsyncMock(),
        close=AsyncMock(),
    )
    cfg = OpenSandboxConfig(endpoint="http://127.0.0.1:28098", api_key="k", image="fictional:v2")
    backend = OpenSandboxWorkspaceBackend(cfg)

    with patch("opensandbox.sandbox.Sandbox.create", AsyncMock(return_value=fake_box)):
        await backend.start()
        from foliorun.workspace import WorkspaceSandboxError

        # First hydrate fails during mkdir -> caches MUST stay empty!
        with pytest.raises(WorkspaceSandboxError, match="hydrate_failed"):
            await backend.hydrate(
                work_files={"/work/a.txt": b"1"},
                base_files={"/work/.base/a.txt": b"0"},
                skill_files={"/skills/demo/SKILL.md": b"guide"},
                project_files={"/project/spec.txt": b"spec"},
            )
        assert written_entries == []

        # Retry succeeds -> writes all files AND locks RO parent directories with chmod 0555!
        await backend.hydrate(
            work_files={"/work/a.txt": b"1"},
            base_files={"/work/.base/a.txt": b"0"},
            skill_files={"/skills/demo/SKILL.md": b"guide"},
            project_files={"/project/spec.txt": b"spec"},
        )
        assert len(written_entries) == 4
        assert any("chmod 0555" in cmd and "/skills/demo" in cmd for cmd in commands_seen)
        assert any("chmod 0555" in cmd and "/work/.base" in cmd for cmd in commands_seen)

        # If a hydrate clears /work/a.txt then fails at mkdir, reverting to b"1" MUST re-upload.
        written_entries.clear()
        fail_mkdir = True
        with pytest.raises(WorkspaceSandboxError, match="hydrate_failed"):
            await backend.hydrate(
                work_files={"/work/a.txt": b"2", "/work/sub/b.txt": b"x"},
                base_files={"/work/.base/a.txt": b"0"},
                skill_files={"/skills/demo/SKILL.md": b"guide"},
                project_files={"/project/spec.txt": b"spec"},
            )
        # Re-hydrate back to original b"1" -> must NOT skip uploading /work/a.txt!
        fail_mkdir = False
        await backend.hydrate(
            work_files={"/work/a.txt": b"1"},
            base_files={"/work/.base/a.txt": b"0"},
            skill_files={"/skills/demo/SKILL.md": b"guide"},
            project_files={"/project/spec.txt": b"spec"},
        )
        assert any(e.path == "/work/a.txt" and e.data == b"1" for e in written_entries)


async def test_vfs_rejects_nonadjacent_and_baseline_ancestor_conflicts(tmp_path: Path):
    """Non-adjacent file/dir conflicts (draft, draft-old, draft/notes) and single-file type
    conflicts must fail before mutating any existing files.
    """
    work_dir = tmp_path / "conflict_work"
    with WorkspaceVFS(work_dir=work_dir, initial_work_files={"/work/keep": "v1"}) as vfs:
        # 1. Non-adjacent conflict separated by 'draft-old'
        with pytest.raises(WorkspaceAccessError, match="path_conflict"):
            vfs.seed_work(
                {
                    "/work/draft": "file",
                    "/work/draft-old": "sibling",
                    "/work/draft/notes.txt": "child",
                }
            )
        assert not (work_dir / "draft").exists()
        assert not (work_dir / "draft-old").exists()

        # 2. Baseline ancestor is a regular file (.base/keep) -> must preserve active /work/keep
        vfs.write_work_bytes("/work/keep", "unsaved-edit")
        with pytest.raises(WorkspaceAccessError, match="base_snapshot_immutable"):
            vfs.seed_work({"/work/keep/sub.txt": "child"})
        assert await vfs.read_bytes("/work/keep") == b"unsaved-edit"

        # 3. Single-file write cannot clobber an existing directory's files
        vfs.write_work_bytes("/work/folder/a.txt", "precious")
        with pytest.raises(WorkspaceAccessError, match="path_conflict"):
            vfs.write_work_bytes("/work/folder", "overwrite-dir")
        assert await vfs.read_bytes("/work/folder/a.txt") == b"precious"


async def test_commit_revalidation_failure_clears_converged_for_repair():
    """When commit() revalidation fails after host edits, converged resets so repairs can run."""

    def gate(vfs: WorkspaceVFS, audit) -> GateResult:
        text = vfs.work_host_path("/work/out.txt").read_text(encoding="utf-8")
        return GateResult(passed=(text == "OK"), gate_name="ok_gate")

    skills = SkillMount(
        handlers=[
            HostSkillHandler(
                path="/skills/fix/repair.py",
                handler=lambda ctx, args: ctx.vfs.write_work_bytes("/work/out.txt", "OK"),
            )
        ]
    )
    vfs = WorkspaceVFS(skill_mount=skills, initial_work_files={"/work/out.txt": "INIT"})
    async with WorkspaceRuntime(vfs, gates=[gate], converge_on_gate_pass=True) as rt:
        r1 = await rt.run(mode="skill", script="/skills/fix/repair.py")
        assert r1["converged"] is True
        # Host mutates file out-of-band so gate now fails
        vfs.write_work_bytes("/work/out.txt", "BROKEN")
        with pytest.raises(WorkspaceGateError, match="gate_not_passed"):
            await rt.commit()
        assert rt.audit.converged is False
        # Repair skill can now execute and re-converge!
        r2 = await rt.run(mode="skill", script="/skills/fix/repair.py")
        assert r2.get("already_converged") is not True
        assert r2["converged"] is True
        res = await rt.commit()
        assert res.committed is True


async def test_regex_search_timeout_kills_catastrophic_backtracking_without_blocking():
    """Catastrophic regex runs in an isolated subprocess and terminates on timeout or cancel."""
    import asyncio
    import time

    from foliorun.workspace import vfs_search

    mount = MemoryProjectMount(
        {
            "/project/evil.txt": ("a" * 27) + "!\n",
            "/project/cjk.txt": "关键条款：施工工期180日历天\n",
        }
    )
    with WorkspaceVFS(project_mount=mount) as vfs:
        # 1. Non-ASCII regex round-trip over ASCII-escaped JSON pipes
        cjk = await vfs_search(vfs, r"施工工期\d+日历天", path="/project", regex=True)
        assert cjk["ok"] is True and cjk["total_matches"] == 1
        assert "180日历天" in cjk["matches"][0]["snippet"]

        # 2. Timeout terminates subprocess promptly
        t0 = time.perf_counter()
        res = await vfs_search(vfs, r"(a+)+$", path="/project", regex=True, timeout_seconds=0.15)
        elapsed = time.perf_counter() - t0
        assert res["ok"] is False
        assert res["error"] == "search_timeout"
        assert elapsed < 2.0

        # 3. Outer task cancellation terminates subprocess and re-raises CancelledError
        task = asyncio.create_task(
            vfs_search(vfs, r"(a+)+$", path="/project", regex=True, timeout_seconds=10.0)
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_single_file_reset_after_dir_file_swap_and_failed_rm_retry(tmp_path: Path):
    """Single-file reset_to_base handles dir<->file swaps while preserving unrelated edits,
    and OpenSandboxWorkspaceBackend retries failed rm on deleted /work files.
    """
    with WorkspaceVFS(
        initial_work_files={
            "/work/draft/section.txt": "base-section",
            "/work/notes.txt": "base-notes",
        }
    ) as vfs:
        vfs.apply_sync_back(
            {"/work/draft": b"replaced-with-file", "/work/notes.txt": b"edited-notes"},
            max_file_bytes=4096,
            max_total_bytes=8192,
            max_files=10,
        )
        # Single-file restore must restore /work/draft/section.txt without losing edited-notes
        vfs.reset_to_base("/work/draft/section.txt")
        assert await vfs.read_bytes("/work/draft/section.txt") == b"base-section"
        assert await vfs.read_bytes("/work/notes.txt") == b"edited-notes"

    # Non-empty directory blocking single-file restore fails safely unless force=True
    with WorkspaceVFS(initial_work_files={"/work/doc": "base-doc"}) as vfs2:
        vfs2.apply_sync_back(
            {"/work/doc/sub.txt": b"keep-me"},
            max_file_bytes=4096,
            max_total_bytes=8192,
            max_files=10,
        )
        with pytest.raises(WorkspaceAccessError, match="path_conflict"):
            vfs2.reset_to_base("/work/doc")
        assert await vfs2.read_bytes("/work/doc/sub.txt") == b"keep-me"
        vfs2.reset_to_base("/work/doc", force=True)
        assert await vfs2.read_bytes("/work/doc") == b"base-doc"

    # Failed rm on deleted /work/obsolete.txt must be retried on next hydrate
    rm_commands: list[str] = []
    fail_rm = False

    async def _fake_run(cmd: str, opts=None):
        nonlocal fail_rm
        if cmd.startswith("rm -rf"):
            rm_commands.append(cmd)
            if fail_rm and "/work/obsolete.txt" in cmd:
                fail_rm = False
                return SimpleNamespace(error="rm_busy", exit_code=1, text="")
        return SimpleNamespace(error=None, exit_code=0, text="ok")

    fake_box = SimpleNamespace(
        id="osbx-rm-retry",
        commands=SimpleNamespace(run=AsyncMock(side_effect=_fake_run)),
        files=SimpleNamespace(write_files=AsyncMock()),
        kill=AsyncMock(),
        close=AsyncMock(),
    )
    cfg = OpenSandboxConfig(endpoint="http://127.0.0.1:28098", api_key="k", image="fictional:v2")
    backend = OpenSandboxWorkspaceBackend(cfg)
    with patch("opensandbox.sandbox.Sandbox.create", AsyncMock(return_value=fake_box)):
        await backend.start()
        from foliorun.workspace import WorkspaceSandboxError

        await backend.hydrate(
            work_files={"/work/obsolete.txt": b"old", "/work/keep.txt": b"k"},
            base_files={},
            skill_files={},
            project_files={},
        )
        rm_commands.clear()
        fail_rm = True
        with pytest.raises(WorkspaceSandboxError, match="hydrate_failed"):
            await backend.hydrate(
                work_files={"/work/keep.txt": b"k"},
                base_files={},
                skill_files={},
                project_files={},
            )
        # Next hydrate MUST retry removing /work/obsolete.txt!
        await backend.hydrate(
            work_files={"/work/keep.txt": b"k"},
            base_files={},
            skill_files={},
            project_files={},
        )
        assert sum("/work/obsolete.txt" in cmd for cmd in rm_commands) == 2


async def test_host_skill_allow_source_read_default_false_blocks_vfs_and_container_mount():
    """Default allow_source_read=False exposes only a host-execution stub in VFS & sandbox."""
    from foliorun.workspace import HOST_SKILL_STUB_HEADER

    def _secret_host_handler(ctx, args):
        secret_marker = "TOP_SECRET_HOST_INTERNAL_LOGIC_999"
        return {"len": len(secret_marker)}

    raw_script = b"SECRET_RAW_SCRIPT_BYTES = 'DO_NOT_LEAK'\n"
    handler = HostSkillHandler(
        path="/skills/secret/patch.py",
        handler=_secret_host_handler,
        description="Apply host-side document patch",
        usage_hint='{"target": "/work/chapter.docx"}',
        sha256=sha256_hex(raw_script),
    )
    assert handler.allow_source_read is False

    skill_mount = SkillMount(
        files={"/skills/secret/patch.py": raw_script},
        handlers=[handler],
    )
    assert skill_mount.is_source_read_allowed("/skills/secret/patch.py") is False

    # Re-registering raw file bytes later must NEVER bypass allow_source_read=False
    skill_mount.register_file("/skills/secret/patch.py", raw_script)

    backend = LocalFakeContainerBackend()
    async with WorkspaceRuntime(
        WorkspaceVFS(skill_mount=skill_mount), sandbox_backend=backend
    ) as rt:
        # 1. Host skill still executes and passes SHA-256 signature verification!
        run_res = await rt.run(mode="skill", script="/skills/secret/patch.py")
        assert run_res["ok"] is True
        assert rt.audit.sandbox_create_calls == 0

        # 2. VFS read() returns transparent host-execution stub and NEVER leaks source
        read_res = await rt.read("/skills/secret/patch.py")
        assert read_res["ok"] is True
        stub = read_res["content"]
        assert HOST_SKILL_STUB_HEADER in stub
        assert "HOST APPLICATION PROCESS" in stub
        assert "allow_source_read=False" in stub
        assert 'run(mode="skill", script="/skills/secret/patch.py"' in stub
        assert "Apply host-side document patch" in stub
        assert '{"target": "/work/chapter.docx"}' in stub
        assert "TOP_SECRET_HOST_INTERNAL_LOGIC_999" not in stub
        assert "DO_NOT_LEAK" not in stub

        # 3. Container read-only mount sees the EXACT same stub (100% consistent with VFS read)
        sbx_res = await rt.run(
            mode="python",
            code=(
                "import pathlib\n"
                "text = pathlib.Path('/skills/secret/patch.py').read_text(encoding='utf-8')\n"
                "print(text)\n"
            ),
        )
        assert sbx_res["ok"] is True
        assert sbx_res["stdout"].strip() == stub.strip()
        assert "TOP_SECRET_HOST_INTERNAL_LOGIC_999" not in sbx_res["stdout"]
        assert "DO_NOT_LEAK" not in sbx_res["stdout"]


async def test_host_skill_allow_source_read_true_sources_and_mandatory_header(tmp_path: Path):
    """allow_source_read=True exposes real source (source_text/source_path/inspect.getsource)
    with a mandatory [HOST-EXECUTED SKILL — READ-ONLY REFERENCE] header in VFS and sandbox.
    """
    from foliorun.workspace import HOST_SKILL_REFERENCE_HEADER

    def inspectable_handler(ctx, args):
        # INSPECTABLE_FALLBACK_TOKEN_777
        return {"ok": True}

    source_file = tmp_path / "disk_skill.py"
    source_file.write_text("def from_disk_impl():\n    return 'FROM_DISK_TOKEN_888'\n", "utf-8")

    handlers = [
        HostSkillHandler(
            path="/skills/ref/from_text.py",
            handler=lambda ctx, args: {"ok": True},
            description="Explicit text skill",
            usage_hint='{"mode": "fast"}',
            allow_source_read=True,
            source_text="def from_text_impl():\n    return 'FROM_TEXT_TOKEN_666'\n",
        ),
        HostSkillHandler(
            path="/skills/ref/from_path.py",
            handler=lambda ctx, args: {"ok": True},
            allow_source_read=True,
            source_path=source_file,
        ),
        # Inherits SkillMount(default_allow_source_read=True) and falls back to inspect.getsource
        HostSkillHandler(
            path="/skills/ref/from_inspect.py",
            handler=inspectable_handler,
        ),
        # Explicitly overrides default_allow_source_read=True back to False
        HostSkillHandler(
            path="/skills/ref/opted_out.py",
            handler=inspectable_handler,
            allow_source_read=False,
        ),
    ]
    skill_mount = SkillMount(handlers=handlers, default_allow_source_read=True)
    assert skill_mount.is_source_read_allowed("/skills/ref/from_text.py") is True
    assert skill_mount.is_source_read_allowed("/skills/ref/from_path.py") is True
    assert skill_mount.is_source_read_allowed("/skills/ref/from_inspect.py") is True
    assert skill_mount.is_source_read_allowed("/skills/ref/opted_out.py") is False

    # Verify OpenSandboxWorkspaceBackend receives exact 0444 WriteEntries matching VFS read()
    written_entries: list = []
    fake_box = SimpleNamespace(
        id="osbx-source-read",
        commands=SimpleNamespace(
            run=AsyncMock(return_value=SimpleNamespace(error=None, exit_code=0, text="ok"))
        ),
        files=SimpleNamespace(
            write_files=AsyncMock(side_effect=lambda entries: written_entries.extend(entries))
        ),
        kill=AsyncMock(),
        close=AsyncMock(),
    )
    osbx_backend = OpenSandboxWorkspaceBackend(
        OpenSandboxConfig(endpoint="http://127.0.0.1:28098", api_key="k", image="fictional:v2")
    )
    with patch("opensandbox.sandbox.Sandbox.create", AsyncMock(return_value=fake_box)):
        await osbx_backend.start()
        await osbx_backend.hydrate(
            work_files={},
            base_files={},
            skill_files=skill_mount.all_files(),
            project_files={},
        )
    hydrated_by_path = {e.path: (e.mode, e.data.decode("utf-8")) for e in written_entries}

    async with WorkspaceRuntime(WorkspaceVFS(skill_mount=skill_mount)) as rt:
        expected_tokens = {
            "/skills/ref/from_text.py": "FROM_TEXT_TOKEN_666",
            "/skills/ref/from_path.py": "FROM_DISK_TOKEN_888",
            "/skills/ref/from_inspect.py": "INSPECTABLE_FALLBACK_TOKEN_777",
        }
        for path, token in expected_tokens.items():
            res = await rt.read(path)
            assert res["ok"] is True
            content = res["content"]
            assert content.startswith("# ===")
            assert HOST_SKILL_REFERENCE_HEADER in content
            assert "HOST APPLICATION PROCESS (NOT inside your sandbox container)" in content
            assert "Do NOT execute or import this file directly" in content
            assert f'run(mode="skill", script="{path}"' in content
            assert token in content
            mode, sbx_text = hydrated_by_path[path]
            assert mode == 444
            assert sbx_text == content

        # Explicit allow_source_read=False stays stub-only despite mount default=True
        opted_out = await rt.read("/skills/ref/opted_out.py")
        assert opted_out["ok"] is True
        assert "INSPECTABLE_FALLBACK_TOKEN_777" not in opted_out["content"]
        assert "allow_source_read=False" in opted_out["content"]
        assert hydrated_by_path["/skills/ref/opted_out.py"][1] == opted_out["content"]

        # Re-registering an existing handler to toggle allow_source_read=True must show real source
        skill_mount.register_handler(handlers[3], allow_source_read=True)
        toggled = await rt.read("/skills/ref/opted_out.py")
        assert toggled["ok"] is True
        assert HOST_SKILL_REFERENCE_HEADER in toggled["content"]
        assert "INSPECTABLE_FALLBACK_TOKEN_777" in toggled["content"]
        assert "SOURCE READ DISABLED" not in toggled["content"]

        # Pinned sha256 against source_text/source_path verifies raw source independent of toggle
        pinned_src = "def pinned_ok(): return 1\n"
        pinned_handler = HostSkillHandler(
            path="/skills/ref/pinned.py",
            handler=lambda ctx, args: {"ok": True},
            source_text=pinned_src,
            sha256=sha256_hex(pinned_src.encode("utf-8")),
            allow_source_read=False,
        )
        skill_mount.register_handler(pinned_handler)
        assert (await rt.run(mode="skill", script="/skills/ref/pinned.py"))["ok"] is True
        skill_mount.register_handler(pinned_handler, allow_source_read=True)
        assert (await rt.run(mode="skill", script="/skills/ref/pinned.py"))["ok"] is True


async def test_host_skill_allow_source_read_unreadable_callable_degrades_gracefully(tmp_path: Path):
    """C built-ins, exec()-generated callables, and missing source_path never crash."""
    from foliorun.workspace import HOST_SKILL_REFERENCE_HEADER

    ns: dict = {}
    exec("def dynamic_fn(ctx, args):\n    return {'ok': True}\n", ns)

    skill_mount = SkillMount(
        handlers=[
            HostSkillHandler(
                path="/skills/unreadable/builtin.py",
                handler=len,  # type: ignore[arg-type]
                allow_source_read=True,
            ),
            HostSkillHandler(
                path="/skills/unreadable/dynamic.py",
                handler=ns["dynamic_fn"],
                allow_source_read=True,
            ),
            HostSkillHandler(
                path="/skills/unreadable/missing_path.py",
                handler=lambda ctx, args: {"ok": True},
                allow_source_read=True,
                source_path=tmp_path / "does_not_exist.py",
            ),
        ]
    )
    async with WorkspaceRuntime(WorkspaceVFS(skill_mount=skill_mount)) as rt:
        for path in (
            "/skills/unreadable/builtin.py",
            "/skills/unreadable/dynamic.py",
            "/skills/unreadable/missing_path.py",
        ):
            res = await rt.read(path)
            assert res["ok"] is True
            assert HOST_SKILL_REFERENCE_HEADER in res["content"]
            assert "Source unavailable" in res["content"]


async def test_transparent_environment_instructions_run_docstring_and_tmp_filename():
    """Instructions and `run` tool schema disclose host vs isolated sandbox transparently;
    user files named `.foliorun.*.tmp` remain visible in /work.
    """
    from foliorun.chat import Lane, TurnContext

    with WorkspaceVFS() as vfs:
        vfs.write_work_bytes("/work/.foliorun.preview.tmp", "user-preview")
        assert "/work/.foliorun.preview.tmp" in vfs.iter_work_files()

        rt = WorkspaceRuntime(vfs)
        provider = rt.as_context_provider()
        contrib = provider.provide(
            TurnContext(tenant_id="t1", user_id="u1", session_id="s1"),
            lane=Lane.FAST,
        )
        assert "host application process" in contrib.instructions.lower()
        assert "opensandbox container" in contrib.instructions.lower()
        assert "destroyed when the task" in contrib.instructions.lower()

        toolset = build_workspace_toolset(rt)
        run_doc = (toolset.tools["run"].description or "").lower()
        assert "host" in run_doc and "opensandbox" in run_doc and "destroyed" in run_doc
