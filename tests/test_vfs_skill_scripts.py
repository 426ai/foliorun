"""Synthetic tests for host-frozen read-only VFS Skill scripts and /skills coexistence."""

import asyncio
import hashlib
import json
import os
import shlex
import shutil
import sys
from datetime import UTC, datetime, timedelta
from importlib.resources import files
from pathlib import Path
from types import SimpleNamespace

import pytest
from opensandbox.config import ConnectionConfig
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from foliorun import (
    FilesFS,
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
from foliorun._sandbox_inspect import InspectionFault, discover_skills, inspect_skill
from foliorun.adapters import opensandbox as adapter
from foliorun.adapters.pydantic_ai import PydanticHarness
from foliorun.contracts import BlobRef, InputFile, JobSpec, canonical, digest
from foliorun.execution import Executor, InlineScheduler

BASE_DOCX_SKILL = (
    b"---\n"
    b"name: synthetic-docx\n"
    b"version: 1.0.0\n"
    b"description: Preinstalled synthetic DOCX guide.\n"
    b"---\n"
    b"Use docx_tool for entirely fictional documents.\n"
)

CUSTOM_FILL_SKILL = (
    b"---\n"
    b"name: synthetic-slot-fill\n"
    b"description: Fill fictional slots from structured inputs.\n"
    b"---\n"
    b"Invoke fill_slots with closed schema parameters.\n"
)

HELPER_MODULE = """\
def render_banner(label: str, header: str) -> str:
    return f"[{header.strip()}] :: {label}"
"""

FILL_SCRIPT = """\
import argparse
import json
import os
from pathlib import Path

from slot_helpers import render_banner


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("payload")
    parser.add_argument("--call", required=True)
    ns = parser.parse_args()
    args = json.loads(ns.payload)

    # Working directory is /workspace; /skills and inputs must be read-only.
    assert Path.cwd().name == "workspace"
    script_file = Path(__file__).resolve()
    try:
        script_file.write_text("tampered", encoding="utf-8")
    except PermissionError:
        tamper_blocked = True
    else:
        raise AssertionError("Skill script was writable by sandbox command")

    template = Path(args["template"]).read_text(encoding="utf-8")
    fields = json.loads(Path(args["payload_file"]).read_text(encoding="utf-8"))
    header = (script_file.parents[1] / "assets" / "header.txt").read_text(encoding="utf-8")

    # Temporary scratch in /workspace is allowed, never submitted directly.
    (Path.cwd() / "scratch.tmp").write_text("ephemeral", encoding="utf-8")

    out_dir = Path("/output") / ns.call
    out_dir.mkdir(parents=True, exist_ok=False)
    rendered = (
        render_banner(args["title"], header)
        + "\\n"
        + template.format(item=fields["item"], code=fields["code"])
    )
    target = out_dir / "filled.txt"
    target.write_text(rendered, encoding="utf-8")
    print(json.dumps({
        "files": [f"/output/{ns.call}/filled.txt"],
        "tamper_blocked": tamper_blocked,
        "pid_present": os.getpid() > 0,
    }))


if __name__ == "__main__":
    main()
"""

PREINSTALLED_DOCX_MOCK = """\
import argparse
import json
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("payload")
parser.add_argument("--call", required=True)
ns = parser.parse_args()
args = json.loads(ns.payload)
source_text = Path(args["source"]).read_text(encoding="utf-8")
out_dir = Path("/output") / ns.call
out_dir.mkdir(parents=True, exist_ok=False)
target = out_dir / "summary.txt"
target.write_text("DOCX-SUMMARY:\\n" + source_text, encoding="utf-8")
print(json.dumps({"files": [f"/output/{ns.call}/summary.txt"]}))
"""


def _closed_object_schema(properties: dict, required: list[str] | tuple[str, ...] = ()) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def _restore_writable_tree(root: Path) -> None:
    if not root.exists():
        return
    for item in [root, *sorted(root.rglob("*"))]:
        if not item.is_symlink():
            mode = item.stat().st_mode
            os.chmod(item, mode | (0o700 if item.is_dir() else 0o600))


class PosixSandboxHarness:
    """Controlled offline POSIX filesystem + subprocess transport for OpenSandboxSession."""

    ROOT_NAMES = ("output", "workspace", "previous", "documents", "materials", "inputs", "skills")

    def __init__(
        self,
        base: Path,
        *,
        preinstalled_skills: dict[str, bytes] | None = None,
        cap_drop: bool = False,
        foreign_owned: set[str] | None = None,
    ):
        self.base = base.resolve()
        self.base.mkdir(parents=True, exist_ok=True)
        self.cap_drop = cap_drop
        self.foreign_owned: set[str] = set(foreign_owned or ())
        self.commands: list[tuple[bool, list[str]]] = []
        self.raw_commands: list[str] = []
        self.write_entries: list[adapter.WriteEntry] = []
        self.write_batches: list[list[adapter.WriteEntry]] = []
        self.killed = False
        self.closed = False
        if preinstalled_skills:
            opt = self.base / "opt" / "document-tools"
            opt.mkdir(parents=True, exist_ok=True)
            manifest_files = {}
            for rel, body in preinstalled_skills.items():
                dest = self.base / "skills" / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
                os.chmod(dest, 0o444)
                manifest_files[rel] = digest(body)
            manifest = json.dumps({"files": manifest_files, "version": "1.0.0"}).encode()
            self.manifest_sha256 = digest(manifest)
            manifest_path = opt / "skills-manifest.json"
            manifest_path.write_bytes(manifest)
            os.chmod(manifest_path, 0o444)
            for d in [self.base / "skills", *sorted((self.base / "skills").rglob("*"))]:
                if d.is_dir():
                    os.chmod(d, 0o555)

    def map_path(self, virtual: str) -> Path:
        if virtual.startswith("/opt/"):
            return self.base / virtual.removeprefix("/")
        for root in self.ROOT_NAMES:
            if virtual == "/" + root or virtual.startswith("/" + root + "/"):
                return self.base / virtual.removeprefix("/")
        raise AssertionError(f"Unexpected virtual path: {virtual}")

    def rewrite_arg(self, arg: str) -> str:
        for root in self.ROOT_NAMES:
            prefix = "/" + root
            if arg == prefix or arg.startswith(prefix + "/"):
                return str(self.map_path(arg))
        return arg

    async def write_files(self, entries):
        batch = list(entries)
        self.write_batches.append(batch)
        for entry in batch:
            self.write_entries.append(entry)
            if self.cap_drop and (entry.owner is not None or entry.group is not None):
                raise PermissionError("EPERM: CAP_CHOWN not permitted")
            target = self.map_path(entry.path)
            if self.cap_drop:
                if not target.parent.is_dir():
                    raise FileNotFoundError(target.parent)
                if (target.parent.stat().st_mode & 0o200) == 0:
                    raise PermissionError(f"EACCES: {target.parent} not writable")
                if target.exists() and (target.stat().st_mode & 0o200) == 0:
                    raise PermissionError(f"EACCES: {target} not writable")
            else:
                _restore_writable_tree(target.parent)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.exists():
                    os.chmod(target, 0o600)
            target.write_bytes(entry.data)
            # WriteEntry.mode uses decimal-encoded octal (444 -> 0o444).
            octal_mode = int(str(entry.mode), 8)
            os.chmod(target, octal_mode)

    async def read_bytes_stream(self, path: str):
        target = self.map_path(path)
        data = target.read_bytes()

        async def stream():
            yield data

        return stream()

    @staticmethod
    def _split_top_level_and(text: str) -> list[list[str]]:
        lexer = shlex.shlex(text, posix=True, punctuation_chars=";&")
        lexer.whitespace_split = True
        tokens = list(lexer)
        segments: list[list[str]] = [[]]
        depth = 0
        for tok in tokens:
            if tok in {"if", "for"}:
                depth += 1
            elif tok in {"fi", "done"} and depth > 0:
                depth -= 1
            if tok == "&&" and depth == 0:
                segments.append([])
            else:
                segments[-1].append(tok)
        return [seg for seg in segments if seg]

    def _is_foreign_owned(self, vpath: str) -> bool:
        return vpath in self.foreign_owned

    def _run_root_step(self, inner: list[str]):
        # Handle POSIX `for <var> in <items...>; do <body>; done`.
        if inner and inner[0] == "for":
            var = inner[1]
            assert inner[2] == "in"
            do_idx = inner.index("do")
            done_idx = len(inner) - 1 - inner[::-1].index("done")
            items = [t for t in inner[3:do_idx] if t != ";"]
            body_text = " ".join(inner[do_idx + 1 : done_idx])
            if var == "_d" and "/output" in items and "/workspace" in items:
                for vpath in items:
                    local = self.map_path(vpath)
                    if self._is_foreign_owned(vpath):
                        # Foreign-owned dir (e.g. app:app 0755 under root CapEff=0):
                        # not owned (-O is false) and not writable (-w is false) -> rmdir & mkdir.
                        try:
                            local.rmdir()
                        except OSError:
                            return SimpleNamespace(error=None, exit_code=1, text="")
                        local.mkdir(mode=0o755)
                        self.foreign_owned.discard(vpath)
                        self.commands.append((False, ["rmdir", vpath]))
                        self.commands.append((False, ["mkdir", "-m", "0755", vpath]))
                    else:
                        res = self._run_root_step(["chmod", "0755", vpath])
                        if res.exit_code != 0:
                            return res
                return SimpleNamespace(error=None, exit_code=0, text="")
            for vpath in items:
                local = self.map_path(vpath)
                if "chmod -R u+w" in body_text:
                    if local.is_dir() and not local.is_symlink():
                        res = self._run_root_step(["chmod", "-R", "u+w", vpath])
                        if res.exit_code != 0:
                            return res
                elif "chmod u+w" in body_text:
                    if local.is_dir() and not local.is_symlink():
                        res = self._run_root_step(["chmod", "u+w", vpath])
                        if res.exit_code != 0:
                            return res
                elif "chmod a-w" in body_text:
                    if local.exists() and not local.is_symlink():
                        res = self._run_root_step(["chmod", "a-w", vpath])
                        if res.exit_code != 0:
                            return res
                else:
                    raise AssertionError(f"Unexpected for-loop body: {body_text}")
            return SimpleNamespace(error=None, exit_code=0, text="")

        # Handle conditional unlock guard:
        # if [ -d <path> ] && [ ! -L <path> ]; then chmod [-R] u+w <path>; fi
        if inner and inner[0] == "if":
            then_idx = inner.index("then")
            fi_idx = inner.index("fi")
            cond_tokens = inner[1:then_idx]
            body_tokens = [t for t in inner[then_idx + 1 : fi_idx] if t != ";"]
            assert cond_tokens[0] == "[" and cond_tokens[1] == "-d"
            target_vpath = cond_tokens[2]
            local = self.map_path(target_vpath)
            if local.is_dir() and not local.is_symlink():
                return self._run_root_step(body_tokens)
            return SimpleNamespace(error=None, exit_code=0, text="")

        self.commands.append((False, inner))
        cmd = inner[0]
        if cmd == "mkdir":
            assert inner[1] == "-p"
            for vpath in inner[2:]:
                local = self.map_path(vpath)
                if self.cap_drop:
                    # Without CAP_DAC_OVERRIDE, creating inside a 0555 directory fails with EACCES.
                    try:
                        local.mkdir(parents=True, exist_ok=True)
                    except PermissionError:
                        return SimpleNamespace(error=None, exit_code=1, text="")
                else:
                    for ancestor in reversed([local, *local.parents]):
                        if ancestor == self.base or not ancestor.is_relative_to(self.base):
                            continue
                        if ancestor.exists() and not ancestor.is_symlink():
                            os.chmod(ancestor, ancestor.stat().st_mode | 0o700)
                    local.mkdir(parents=True, exist_ok=True)
            return SimpleNamespace(error=None, exit_code=0, text="")
        if cmd == "chown":
            if self.cap_drop:
                return SimpleNamespace(error=None, exit_code=1, text="")
            return SimpleNamespace(error=None, exit_code=0, text="")
        if cmd == "rm":
            assert inner[1] in {"-rf", "-f"}
            recursive = inner[1] == "-rf"
            for vpath in inner[2:]:
                local = self.map_path(vpath)
                if local.exists() or local.is_symlink():
                    if self.cap_drop:
                        try:
                            if local.is_symlink() or local.is_file():
                                local.unlink()
                            elif recursive:
                                shutil.rmtree(local)
                            else:
                                return SimpleNamespace(error=None, exit_code=1, text="")
                        except PermissionError:
                            return SimpleNamespace(error=None, exit_code=1, text="")
                    else:
                        parent = local.parent
                        old_parent_mode = parent.stat().st_mode
                        os.chmod(parent, old_parent_mode | 0o700)
                        try:
                            if local.is_symlink() or local.is_file():
                                os.chmod(local, 0o600) if not local.is_symlink() else None
                                local.unlink()
                            elif recursive:
                                _restore_writable_tree(local)
                                shutil.rmtree(local)
                            else:
                                return SimpleNamespace(error=None, exit_code=1, text="")
                        finally:
                            os.chmod(parent, old_parent_mode)
            return SimpleNamespace(error=None, exit_code=0, text="")
        if cmd == "chmod":
            if inner[1] == "-R" and inner[2] == "a-w":
                for vpath in inner[3:]:
                    local = self.map_path(vpath)
                    if local.exists():
                        items = [*sorted(local.rglob("*"), reverse=True), local]
                        for item in items:
                            rel_vpath = "/" + item.relative_to(self.base).as_posix()
                            if self.cap_drop and self._is_foreign_owned(rel_vpath):
                                return SimpleNamespace(error=None, exit_code=1, text="")
                            if not item.is_symlink():
                                os.chmod(item, item.stat().st_mode & ~0o222)
                return SimpleNamespace(error=None, exit_code=0, text="")
            if inner[1] == "a-w":
                for vpath in inner[2:]:
                    if self.cap_drop and self._is_foreign_owned(vpath):
                        return SimpleNamespace(error=None, exit_code=1, text="")
                    local = self.map_path(vpath)
                    if not local.exists():
                        return SimpleNamespace(error=None, exit_code=1, text="")
                    if not local.is_symlink():
                        os.chmod(local, local.stat().st_mode & ~0o222)
                return SimpleNamespace(error=None, exit_code=0, text="")
            if inner[1] == "-R" and inner[2] == "u+w":
                for vpath in inner[3:]:
                    local = self.map_path(vpath)
                    if local.exists():
                        for item in [local, *sorted(local.rglob("*"))]:
                            rel_vpath = "/" + item.relative_to(self.base).as_posix()
                            if self.cap_drop and self._is_foreign_owned(rel_vpath):
                                return SimpleNamespace(error=None, exit_code=1, text="")
                            if not item.is_symlink():
                                os.chmod(item, item.stat().st_mode | 0o200)
                return SimpleNamespace(error=None, exit_code=0, text="")
            if inner[1] == "u+w":
                for vpath in inner[2:]:
                    if self.cap_drop and self._is_foreign_owned(vpath):
                        return SimpleNamespace(error=None, exit_code=1, text="")
                    local = self.map_path(vpath)
                    if local.exists() and not local.is_symlink():
                        os.chmod(local, local.stat().st_mode | 0o200)
                return SimpleNamespace(error=None, exit_code=0, text="")
            mode = int(inner[1], 8)
            for vpath in inner[2:]:
                if self.cap_drop and self._is_foreign_owned(vpath):
                    return SimpleNamespace(error=None, exit_code=1, text="")
                local = self.map_path(vpath)
                os.chmod(local, mode)
            return SimpleNamespace(error=None, exit_code=0, text="")
        if cmd == "seal-output":
            paths = json.loads(inner[1])
            output_root = self.map_path("/output")
            for item in sorted(output_root.rglob("*"), reverse=True):
                assert not item.is_symlink()
                os.chmod(item, 0o555 if item.is_dir() else 0o444)
            os.chmod(output_root, 0o555)
            sealed = []
            for vpath in paths:
                local = self.map_path(vpath)
                raw = local.read_bytes()
                sealed.append({
                    "path": vpath,
                    "size": len(raw),
                    "sha256": hashlib.sha256(raw).hexdigest(),
                })
            return SimpleNamespace(error=None, exit_code=0, text=json.dumps(sealed))
        raise AssertionError(f"Unexpected root command: {inner}")

    async def run_command(self, text: str, opts):
        assert opts.working_directory == "/workspace"
        self.raw_commands.append(text)

        # Handle auto user-isolation capability probe (standalone or combined with prepare).
        if text.startswith("_foliorun_mode=$("):
            mode = "none" if self.cap_drop else "runuser"
            marker = (
                'elif [ "$_foliorun_mode" = "none" ]; then '
                if mode == "none"
                else 'if [ "$_foliorun_mode" = "runuser" ]; then '
            )
            start = text.index(marker) + len(marker)
            end_marker = (
                "; else exit 1; fi" if mode == "none" else '; elif [ "$_foliorun_mode" = "none" ]'
            )
            branch_cmd = text[start : text.index(end_marker, start)]
            for seg in self._split_top_level_and(branch_cmd):
                res = self._run_root_step(seg)
                if res.exit_code != 0:
                    return res
            return SimpleNamespace(error=None, exit_code=0, text=mode + "\n")

        if text == shlex.join(["python", "-I", "-c", adapter._CAP_PROBE_SCRIPT]):
            mode = "none" if self.cap_drop else "runuser"
            self.commands.append((False, ["python", "-I", "-c", adapter._CAP_PROBE_SCRIPT]))
            return SimpleNamespace(error=None, exit_code=0, text=mode + "\n")

        segments = self._split_top_level_and(text)
        if len(segments) > 1 or (
            segments
            and segments[0][0] in {"mkdir", "chown", "rm", "chmod", "seal-output", "if", "for"}
        ):
            res = SimpleNamespace(error=None, exit_code=0, text="")
            for seg in segments:
                res = self._run_root_step(seg)
                if res.exit_code != 0:
                    return res
            return res

        argv = shlex.split(text)
        is_app = argv[:4] == ["runuser", "-u", "app", "--"]
        if is_app and self.cap_drop:
            self.commands.append((True, argv[4:]))
            return SimpleNamespace(error=None, exit_code=1, text="")
        inner = argv[4:] if is_app else argv
        self.commands.append((is_app, inner))

        # Low-privilege app execution (`runuser -u app -- ...`) or direct cap-drop execution.
        inspector_src = files("foliorun").joinpath("_sandbox_inspect.py").read_text()
        if inner[:3] == ["python", "-I", "-c"] and inner[3] == inspector_src:
            patched = (
                inspector_src.replace(
                    'inspect_output("/output", **args)',
                    f"inspect_output({str(self.map_path('/output'))!r}, **args)",
                )
                .replace(
                    'inspect_skill("/skills", **args)',
                    f"inspect_skill({str(self.map_path('/skills'))!r}, **args)",
                )
                .replace(
                    'discover_skills("/skills", **args)',
                    f"discover_skills({str(self.map_path('/skills'))!r}, **args)",
                )
            )
            exec_argv = [sys.executable, "-I", "-c", patched, inner[4]]
        elif inner[0] == "python" and inner[1].startswith("/skills/"):
            script_local = self.map_path(inner[1])
            payload = json.loads(inner[2])
            rewritten_payload = {
                k: (self.rewrite_arg(v) if isinstance(v, str) else v)
                for k, v in payload.items()
            }
            wrapper = (
                "import pathlib, runpy, sys\n"
                f"_real_out = {str(self.map_path('/output'))!r}\n"
                "_orig_init = pathlib.PurePath.__init__\n"
                "def _mapped_init(self, *args):\n"
                "    mapped = tuple(\n"
                "        (_real_out + a.removeprefix('/output'))\n"
                "        if isinstance(a, str) and (a == '/output' or a.startswith('/output/'))\n"
                "        else a\n"
                "        for a in args\n"
                "    )\n"
                "    _orig_init(self, *mapped)\n"
                "pathlib.PurePath.__init__ = _mapped_init\n"
                f"sys.path.insert(0, {str(script_local.parent)!r})\n"
                f"sys.argv = [{str(script_local)!r}, *sys.argv[1:]]\n"
                f"runpy.run_path({str(script_local)!r}, run_name='__main__')\n"
            )
            exec_argv = [
                sys.executable,
                "-c",
                wrapper,
                json.dumps(rewritten_payload, sort_keys=True, separators=(",", ":")),
                *inner[3:],
            ]
        elif inner[:2] == ["python", "-c"]:
            payload = json.loads(inner[3])
            rewritten_payload = {
                k: (self.rewrite_arg(v) if isinstance(v, str) else v)
                for k, v in payload.items()
            }
            out_literal = f"Path({str(self.map_path('/output'))!r})"
            patched_tool = inner[2].replace('Path("/output")', out_literal)
            exec_argv = [
                sys.executable,
                "-c",
                patched_tool,
                json.dumps(rewritten_payload, sort_keys=True, separators=(",", ":")),
                *inner[4:],
            ]
        else:
            raise AssertionError(f"Unexpected app command: {inner}")

        workspace_local = self.map_path("/workspace")
        workspace_local.mkdir(parents=True, exist_ok=True)
        timeout_sec = opts.timeout.total_seconds()
        proc = await asyncio.create_subprocess_exec(
            *exec_argv,
            cwd=str(workspace_local),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={"PYTHONDONTWRITEBYTECODE": "1"},
        )
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
        except TimeoutError:
            proc.kill()
            await proc.communicate()
            return SimpleNamespace(error="timeout", exit_code=124, text="")
        return SimpleNamespace(
            error=None,
            exit_code=proc.returncode,
            text=out.decode("utf-8", errors="replace"),
            stderr=err.decode("utf-8", errors="replace"),
        )

    def sdk_box(self, box_id: str = "synthetic-posix-box"):
        async def get_info():
            return SimpleNamespace(
                expires_at=datetime.now(UTC) + timedelta(hours=2),
                metadata=self.metadata,
            )

        async def kill():
            self.killed = True

        async def close():
            self.closed = True

        async def write_files_proxy(entries):
            return await self.write_files(entries)

        async def read_bytes_proxy(path: str):
            return await self.read_bytes_stream(path)

        return SimpleNamespace(
            id=box_id,
            commands=SimpleNamespace(run=self.run_command),
            files=SimpleNamespace(
                write_files=write_files_proxy,
                read_bytes_stream=read_bytes_proxy,
            ),
            get_info=get_info,
            kill=kill,
            close=close,
        )


def test_sandbox_command_validation_and_backward_compatible_seal():
    legacy = ToolRegistry("legacy", "1", release="legacy-1")
    spec = ToolSpec(
        name="docx_tool",
        description="Synthetic preinstalled DOCX tool.",
        execution_location="sandbox",
        effect="workspace_write",
        input_schema=_closed_object_schema({"text": {"type": "string"}}, ["text"]),
    )
    cmd_preinstalled = SandboxCommand(entrypoint="docx")
    assert cmd_preinstalled.entrypoint == "docx"
    assert cmd_preinstalled.script is None
    assert cmd_preinstalled.skill_name is None
    assert cmd_preinstalled.skill_root is None
    legacy.register(spec, cmd_preinstalled)
    legacy_ref = legacy.seal()
    parsed_legacy = json.loads(legacy.descriptor)
    assert parsed_legacy["tools"][0]["mapping"] == {"entrypoint": "docx"}
    assert legacy_ref.sha256 == digest(
        canonical(
            {
                "name": "legacy",
                "version": "1",
                "release": "legacy-1",
                "tools": [
                    {"spec": spec.model_dump(mode="json"), "mapping": {"entrypoint": "docx"}}
                ],
            }
        )
    )

    # Valid VFS Skill script bindings (top-level scripts/ and nested packages under scripts/).
    for valid in (
        "/skills/synthetic-fill/scripts/fill_slots.py",
        "/skills/synthetic_v1.2/scripts/pkg/fill_slots.py",
        "/skills/synthetic/scripts/_entry.py",
    ):
        bound = SandboxCommand(script=valid)
        assert bound.script == valid
        assert bound.entrypoint is None

    script_reg_a = ToolRegistry("scripted", "1", release="script-1")
    script_reg_a.register(
        spec.model_copy(update={"name": "fill_slots"}),
        SandboxCommand(script="/skills/synthetic-fill/scripts/fill_slots.py"),
    )
    ref_a = script_reg_a.seal()
    assert json.loads(script_reg_a.descriptor)["tools"][0]["mapping"] == {
        "script": "/skills/synthetic-fill/scripts/fill_slots.py"
    }
    assert script_reg_a.bound_skill_scripts() == ("/skills/synthetic-fill/scripts/fill_slots.py",)

    script_reg_b = ToolRegistry("scripted", "1", release="script-1")
    script_reg_b.register(
        spec.model_copy(update={"name": "fill_slots"}),
        SandboxCommand(script="/skills/synthetic-fill/scripts/other_slots.py"),
    )
    assert script_reg_b.seal().sha256 != ref_a.sha256


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        ({}, "invalid_tool_binding"),
        (
            {"entrypoint": "docx", "script": "/skills/synthetic/scripts/run.py"},
            "invalid_tool_binding",
        ),
        ({"entrypoint": ""}, "invalid_tool_binding"),
        ({"entrypoint": "docx --shell"}, "invalid_tool_binding"),
        ({"entrypoint": 123}, "invalid_tool_binding"),
        ({"script": 123}, "invalid_skill_script_path"),
        ({"script": "skills/synthetic/scripts/run.py"}, "invalid_path"),
        ({"script": "/skills/../etc/passwd"}, "invalid_path"),
        ({"script": "/skills/synthetic/scripts/../run.py"}, "invalid_path"),
        ({"script": "/skills/synthetic//scripts/run.py"}, "invalid_path"),
        ({"script": "/skills/synthetic/scripts/run.py/"}, "invalid_path"),
        ({"script": "/workspace/evil.py"}, "reserved_input_path"),
        ({"script": "/output/evil.py"}, "reserved_input_path"),
        ({"script": "/opt/document-tools/tool.py"}, "reserved_input_path"),
        ({"script": "/documents/synthetic/scripts/run.py"}, "invalid_skill_script_path"),
        ({"script": "/inputs/synthetic/scripts/run.py"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/SKILL.md"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/run.py"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/scripts"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/scripts/.py"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/scripts/.hidden.py"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/scripts/-flag.py"}, "invalid_skill_script_path"),
        ({"script": "/skills/-flag/scripts/run.py"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/scripts/run.sh"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/scripts/run.pyc"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/scripts/bad name.py"}, "invalid_skill_script_path"),
        ({"script": "/skills/synthetic/scripts/bad;sh.py"}, "invalid_skill_script_path"),
    ],
)
def test_sandbox_command_rejects_unsafe_or_ambiguous_bindings(kwargs, expected_code):
    with pytest.raises(RuntimeFault) as exc:
        SandboxCommand(**kwargs)
    assert exc.value.code == expected_code


async def test_missing_skill_script_fails_fast_on_submit_continuation_and_execute(case):
    script_path = "/skills/synthetic-fill/scripts/fill.py"
    tools = ToolRegistry("fill", "1", release="1")
    tools.register(
        ToolSpec(
            name="fill_slots",
            description="Fill fictional slots.",
            execution_location="sandbox",
            effect="workspace_write",
            input_schema=_closed_object_schema({"title": {"type": "string"}}, ["title"]),
        ),
        SandboxCommand(script=script_path),
    )
    case.bindings.install_tools(tools)
    profile = case.profile.model_copy(update={"allowed_tools": ("fill_slots",)})
    case.bindings.install_profile(profile)
    case.runtime.config = RuntimeConfig(profile, case.scheduler)

    # 1. Missing script at initial submit fails fast before creating a run or sandbox.
    with pytest.raises(RuntimeFault) as raised:
        await case.runtime.submit(
            prompt="Run fictional fill",
            vfs=MemoryFS({"/documents/template.txt": b"Fictional"}),
            tools=tools,
            idempotency_key="missing-script",
            session_id="missing-session",
        )
    assert raised.value.code == "skill_script_missing"
    assert case.store.get_record("session/missing-session") is None
    assert not case.provider.boxes

    # 2. Succeeds when frozen VFS includes the bound script; changing script bytes changes job hash.
    vfs_v1 = MemoryFS({script_path: b"print('{\"files\":[]}')\n"})
    vfs_v2 = MemoryFS({script_path: b"print('{\"files\":[]}')  # v2\n"})
    first = await case.runtime.run(
        prompt="Submit fictional output",
        vfs=vfs_v1,
        tools=tools,
        idempotency_key="present-v1",
        session_id="inherit-session",
    )
    assert first.status == "SUCCEEDED"
    with pytest.raises(RuntimeFault, match="^idempotency_conflict$"):
        await case.runtime.submit(
            prompt="Submit fictional output",
            vfs=vfs_v2,
            tools=tools,
            idempotency_key="present-v1",
            session_id="other-session",
        )

    # 3. Round 2 empty delta inherits the frozen script; tombstoning or replacing without it fails.
    second = await case.runtime.run(
        prompt="Continue fictional session",
        vfs=MemoryFS({}),
        tools=tools,
        idempotency_key="round-2-inherit",
        session_id="inherit-session",
        session_revision=1,
    )
    assert second.status == "SUCCEEDED"

    with pytest.raises(RuntimeFault, match="^skill_script_missing$"):
        await case.runtime.submit(
            prompt="Tombstone bound script",
            vfs=MemoryFS({}),
            tools=tools,
            idempotency_key="round-3-tombstone",
            session_id="inherit-session",
            session_revision=2,
            tombstones={script_path: digest(b"print('{\"files\":[]}')\n")},
        )
    with pytest.raises(RuntimeFault, match="^skill_script_missing$"):
        await case.runtime.submit(
            prompt="Replace without bound script",
            vfs=MemoryFS({"/documents/only.txt": b"No script"}),
            tools=tools,
            idempotency_key="round-3-replace",
            session_id="inherit-session",
            session_revision=2,
            input_mode="replace",
        )

    # 4. Executor also enforces skill_script_missing if effective_input_ref bypassed submit checks.
    empty_snap = await case.runtime.submit(
        prompt="Plain run",
        vfs=MemoryFS({"/documents/plain.txt": b"Plain"}),
        tools=case.tools,
        idempotency_key="plain-base",
    )
    await case.runtime.wait(empty_snap)
    base_job = JobSpec.model_validate(
        case.store.read_json(
            BlobRef.model_validate(case.store.get_record("run/" + empty_snap.run_id)[1]["job_ref"])
        )
    )
    crafted_job = base_job.model_copy(
        update={
            "session_id": "crafted-session",
            "session_revision": 0,
            "tools_registry_ref": tools.seal(),
            "runtime_profile_ref": profile.ref(),
        }
    )
    crafted_ref = case.store.put_json(crafted_job)
    case.runtime.sessions.create("crafted-session")
    sess = case.store.get_record("session/crafted-session")
    case.store.cas(
        "session/crafted-session",
        sess[0],
        {**sess[1], "active": "crafted-run", "state": "busy"},
    )
    case.store.cas(
        "run/crafted-run",
        0,
        {
            "handle": {
                "run_id": "crafted-run",
                "job_sha256": crafted_ref.sha256,
                "protocol_version": "0.3",
            },
            "job_ref": crafted_ref.model_dump(),
            "cancelled": False,
            "terminal": False,
            "prepared": None,
            "cleanup": "not_created",
            "sandbox_id": None,
            "expires_at": int(datetime.now(UTC).timestamp()) + 3600,
        },
    )
    boxes_before = len(case.provider.boxes)
    prepared = await case.executor.execute("crafted-run", crafted_ref)
    assert prepared == {"status": "FAILED", "error": "skill_script_missing"}
    assert len(case.provider.boxes) == boxes_before


def test_skill_symlink_rejected_in_files_fs_and_run_files(tmp_path):
    real = tmp_path / "real.py"
    real.write_text("print('{}')\n", encoding="utf-8")
    skills_root = tmp_path / "skills" / "synthetic" / "scripts"
    skills_root.mkdir(parents=True)
    link = skills_root / "linked.py"
    link.symlink_to(real)
    with pytest.raises(RuntimeFault, match="^symlink_input$"):
        FilesFS({"/skills/synthetic/scripts/linked.py": link})


async def test_materialization_integrity_and_unmaterialized_script_guard(case, tmp_path):
    script_path = "/skills/synthetic-fill/scripts/fill.py"
    script_bytes = b'import json\nprint(json.dumps({"files": []}))\n'
    harness = PosixSandboxHarness(tmp_path / "box")
    try:
        harness.metadata = {"owner": "fictional-owner", "scope": case.store.scope, "run_id": "r1"}
        session = adapter.OpenSandboxSession(harness.sdk_box())
        await session.prepare({script_path: None}, case.store, case.profile)

        # Cannot execute a bound script before verified materialization.
        with pytest.raises(RuntimeFault, match="^skill_script_missing$"):
            await session.execute(
                SandboxCommand(script=script_path), {}, "call-unmaterialized", Limits()
            )

        # Corrupt read-back triggers materialization_integrity and leaves script unmaterialized.
        file_ref = InputFile(
            path=script_path,
            blob=BlobRef(
                scope=case.store.scope,
                sha256=digest(script_bytes),
                size=len(script_bytes),
            ),
        )
        original_read = harness.read_bytes_stream

        async def corrupted_read(path: str):
            async def bad_stream():
                yield b"corrupted-" + script_bytes[:10]

            return bad_stream()

        harness.read_bytes_stream = corrupted_read
        with pytest.raises(RuntimeFault, match="^materialization_integrity$"):
            await session.materialize(script_path, script_bytes, file_ref)
        assert script_path not in session._materialized
        with pytest.raises(RuntimeFault, match="^skill_script_missing$"):
            await session.execute(
                SandboxCommand(script=script_path), {}, "call-after-corrupt", Limits()
            )

        # Valid materialization verifies root:root mode=444 and SHA-256.
        harness.read_bytes_stream = original_read
        await session.materialize(script_path, script_bytes, file_ref)
        entry = harness.write_entries[-1]
        assert (entry.path, entry.mode, entry.owner, entry.group) == (
            script_path,
            444,
            "root",
            "root",
        )
        assert script_path in session._materialized
    finally:
        _restore_writable_tree(tmp_path / "box")


async def test_end_to_end_runtime_executes_vfs_skill_script_coexists_with_docx_and_seals(
    tmp_path, monkeypatch
):
    store = LocalArtifactStore(tmp_path / "store", "fictional-scope")
    posix_box = PosixSandboxHarness(
        tmp_path / "sandbox",
        preinstalled_skills={"docx/SKILL.md": BASE_DOCX_SKILL},
    )

    async def create_sdk_box(image, **kwargs):
        posix_box.metadata = kwargs["metadata"]
        return posix_box.sdk_box("synthetic-e2e-box")

    monkeypatch.setattr(adapter.Sandbox, "create", create_sdk_box)

    verified_boot = []

    async def verify_image(session, profile):
        manifest_raw = await adapter.download_binary(
            session.box, "/opt/document-tools/skills-manifest.json", 65536
        )
        assert digest(manifest_raw) == posix_box.manifest_sha256
        for rel, expected_sha in json.loads(manifest_raw)["files"].items():
            skill_raw = await adapter.download_binary(session.box, f"/skills/{rel}", 131072)
            assert digest(skill_raw) == expected_sha
        verified_boot.append(True)

    provider = adapter.OpenSandboxProvider(
        connection=ConnectionConfig(
            api_key="fictional-sandbox-token", domain="sandbox.example.test"
        ),
        owner="fictional-worker",
        seal_argv=("seal-output",),
        tools={
            "docx": adapter.PreinstalledTool(("python", "-c", PREINSTALLED_DOCX_MOCK)),
        },
        verify_image=verify_image,
    )

    tools = ToolRegistry("hybrid-tools", "1", release="fictional-hybrid-1")
    tools.register(
        ToolSpec(
            name="fill_slots",
            description="Fill fictional document slots via frozen VFS Skill script.",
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
            description="Summarize an output using the preinstalled docx binding.",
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
        name="fictional-hybrid",
        version="1",
        model="fictional-hybrid-model",
        image="registry.example.test/tools@sha256:" + "d" * 64,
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
            "/skills/synthetic-slot-fill/assets/header.txt": b"SYNTHETIC-HEADER\n",
            "/skills/unrelated-skill/SKILL.md": (
                b"---\nname: unrelated\ndescription: Unrelated fictional skill\n---\nUnused.\n"
            ),
            "/skills/unrelated-skill/large.txt": b"should-not-materialize",
            "/documents/template.txt": b"Specimen={item}; Code={code}\n",
            "/inputs/fields.json": b'{"item":"Cedar","code":"F-42"}',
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
                "/skills/unrelated-skill/SKILL.md",
            ]
            assert skills[0]["name"] == "synthetic-docx"
            assert skills[1]["name"] == "synthetic-slot-fill"
            return ModelResponse([
                ToolCallPart("read_file", {"path": "/skills/docx/SKILL.md"}, "c2-read-docx")
            ])
        if step == 2:
            assert "Preinstalled synthetic DOCX guide." in seen_returns[-1][1]["value"]["text"]
            return ModelResponse([
                ToolCallPart(
                    "read_file",
                    {"path": "/skills/synthetic-slot-fill/SKILL.md"},
                    "c3-read-custom",
                )
            ])
        if step == 3:
            assert "Invoke fill_slots" in seen_returns[-1][1]["value"]["text"]
            return ModelResponse([
                ToolCallPart(
                    "fill_slots",
                    {
                        "template": "/documents/template.txt",
                        "payload_file": "/inputs/fields.json",
                        "title": "Fictional Run",
                    },
                    "c4-fill",
                )
            ])
        if step == 4:
            fill_receipt = seen_returns[-1][1]["value"]
            assert fill_receipt["tamper_blocked"] is True
            filled_path = fill_receipt["files"][0]
            state["filled"] = filled_path
            return ModelResponse([
                ToolCallPart("docx_tool", {"source": filled_path}, "c5-docx")
            ])
        if step == 5:
            summary_path = seen_returns[-1][1]["value"]["files"][0]
            state["summary"] = summary_path
            return ModelResponse([
                ToolCallPart("read_file", {"path": summary_path}, "c6-inspect-out")
            ])
        if step == 6:
            assert "[SYNTHETIC-HEADER] :: Fictional Run" in seen_returns[-1][1]["value"]["text"]
            return ModelResponse([
                ToolCallPart(
                    "submit_result",
                    {"files": [state["filled"], state["summary"]]},
                    "c7-submit",
                )
            ])
        return ModelResponse([TextPart("Completed fictional workflow.")])

    harness = PydanticHarness(model=FunctionModel(respond, model_name=profile.model))
    executor = Executor(store=store, bindings=bindings, sandbox=provider, harness=harness)
    scheduler = InlineScheduler(executor)
    runtime = Runtime(config=RuntimeConfig(profile, scheduler), bindings=bindings, store=store)

    try:
        result = await runtime.run(
            prompt="Execute synthetic slot fill and summarize with docx_tool.",
            vfs=vfs,
            tools=tools,
            idempotency_key="fictional-e2e-hybrid",
            session_id="hybrid-session",
        )
        assert result.status == "SUCCEEDED", result.error
        assert verified_boot == [True]
        assert posix_box.killed and posix_box.closed
        assert len(result.artifacts) == 2

        # Only the bound Skill's files and declared input_paths materialized, not unrelated skills.
        written_paths = [entry.path for entry in posix_box.write_entries]
        assert written_paths == [
            "/skills/synthetic-slot-fill/SKILL.md",
            "/skills/synthetic-slot-fill/assets/header.txt",
            "/skills/synthetic-slot-fill/scripts/fill_slots.py",
            "/skills/synthetic-slot-fill/scripts/slot_helpers.py",
            "/documents/template.txt",
            "/inputs/fields.json",
        ]
        assert all(
            (e.mode, e.owner, e.group) == (444, "root", "root") for e in posix_box.write_entries
        )
        assert "/skills/unrelated-skill/large.txt" not in written_paths

        # Verify command shape: runuser -u app -- python <script_path> <canonical_json> --call <id>
        app_commands = [cmd for is_app, cmd in posix_box.commands if is_app]
        script_invocations = [
            cmd
            for cmd in app_commands
            if cmd[:2] == ["python", "/skills/synthetic-slot-fill/scripts/fill_slots.py"]
        ]
        assert len(script_invocations) == 1
        assert script_invocations[0][2] == canonical(
            {
                "payload_file": "/inputs/fields.json",
                "template": "/documents/template.txt",
                "title": "Fictional Run",
            }
        ).decode()
        assert script_invocations[0][3] == "--call"
        assert script_invocations[0][4] == digest(b"c4-fill")[:32]

        out_filled = tmp_path / "downloaded-filled.txt"
        out_summary = tmp_path / "downloaded-summary.txt"
        await runtime.artifacts.download_to(result.artifacts[0], out_filled)
        await runtime.artifacts.download_to(result.artifacts[1], out_summary)
        expected_filled = "[SYNTHETIC-HEADER] :: Fictional Run\nSpecimen=Cedar; Code=F-42\n"
        assert out_filled.read_text(encoding="utf-8") == expected_filled
        assert out_summary.read_text(encoding="utf-8") == "DOCX-SUMMARY:\n" + expected_filled
    finally:
        _restore_writable_tree(tmp_path / "sandbox")


async def test_skill_override_shadows_image_skill_and_blocks_stale_image_files(
    case, tmp_path, monkeypatch
):
    posix_box = PosixSandboxHarness(
        tmp_path / "override-box",
        preinstalled_skills={
            "docx/SKILL.md": BASE_DOCX_SKILL,
            "docx/stale.txt": b"Stale preinstalled file that must be removed on override\n",
            "other-base/SKILL.md": (
                b"---\nname: other-base\ndescription: Retained preinstalled skill\n---\nRetained.\n"
            ),
        },
    )

    async def create_sdk_box(image, **kwargs):
        posix_box.metadata = kwargs["metadata"]
        return posix_box.sdk_box("synthetic-override-box")

    monkeypatch.setattr(adapter.Sandbox, "create", create_sdk_box)
    provider = adapter.OpenSandboxProvider(
        connection=ConnectionConfig(api_key="fictional-token", domain="sandbox.example.test"),
        owner="fictional-worker",
        seal_argv=("seal-output",),
        tools={"docx": adapter.PreinstalledTool(("python", "-c", PREINSTALLED_DOCX_MOCK))},
    )
    case.executor.sandbox = provider
    tools = ToolRegistry("override-tools", "1", release="1")
    tools.register(
        ToolSpec(
            name="docx_tool",
            description="Preinstalled docx.",
            execution_location="sandbox",
            effect="workspace_write",
            input_schema=_closed_object_schema({"source": {"type": "string"}}, ["source"]),
            input_paths=("source",),
        ),
        SandboxCommand(entrypoint="docx"),
    )
    case.bindings.install_tools(tools)
    profile = case.profile.model_copy(update={"allowed_tools": ("docx_tool",)})
    case.bindings.install_profile(profile)
    case.runtime.config = RuntimeConfig(profile, case.scheduler)

    overridden_docx = (
        b"---\nname: overridden-docx\ndescription: Host VFS replacement\n---\nOverridden body.\n"
    )
    vfs = MemoryFS(
        {
            "/skills/docx/SKILL.md": overridden_docx,
            "/documents/in.txt": b"Fictional input\n",
        }
    )

    async def inspect_override(_prompt, gateway, _checkpoint):
        found = await gateway.invoke("discover_skills", {}, "d1")
        assert found["value"] == [
            {
                "path": "/skills/docx/SKILL.md",
                "name": "overridden-docx",
                "description": "Host VFS replacement",
            },
            {
                "path": "/skills/other-base/SKILL.md",
                "name": "other-base",
                "description": "Retained preinstalled skill",
            },
        ]
        docx_page = await gateway.invoke("read_file", {"path": "/skills/docx/SKILL.md"}, "r1")
        assert "Overridden body." in docx_page["value"]["text"]

        other_page = await gateway.invoke(
            "read_file", {"path": "/skills/other-base/SKILL.md"}, "r2"
        )
        assert "Retained." in other_page["value"]["text"]
        other_stat = await gateway.invoke(
            "stat_file", {"path": "/skills/other-base/SKILL.md"}, "s2"
        )
        assert other_stat["value"]["size"] > 0

        # Stale image file inside overridden /skills/docx must not be readable.
        with pytest.raises(RuntimeFault, match="^input_missing$"):
            await gateway.invoke("read_file", {"path": "/skills/docx/stale.txt"}, "r-stale")

        out = await gateway.invoke("docx_tool", {"source": "/documents/in.txt"}, "run-docx")
        await gateway.invoke("submit_result", {"files": out["value"]["files"]}, "sub")
        return b"[]"

    case.harness.run = inspect_override
    try:
        result = await case.runtime.run(
            prompt="Check skill override.",
            vfs=vfs,
            tools=tools,
            idempotency_key="override-check",
        )
        assert result.status == "SUCCEEDED", result.error
    finally:
        _restore_writable_tree(tmp_path / "override-box")


async def test_script_receipt_guards_timeout_output_budget_and_closed_schema(
    case, tmp_path
):
    bad_outside_script = b'import json\nprint(json.dumps({"files": ["/workspace/escape.txt"]}))\n'
    loud_script = b'print("x" * 140000)\n'
    slow_script = b'import time\ntime.sleep(5)\n'

    for idx, (script_body, limits_override, expected_code) in enumerate(
        [
            (bad_outside_script, {}, "command_receipt_invalid"),
            (loud_script, {}, "command_output_budget"),
            (slow_script, {"command_seconds": 1}, "sandbox_command_failed"),
        ]
    ):
        box_dir = tmp_path / f"guard-{idx}"
        posix_box = PosixSandboxHarness(box_dir)
        try:
            posix_box.metadata = {
                "owner": "fictional",
                "scope": case.store.scope,
                "run_id": f"r-{idx}",
            }
            session = adapter.OpenSandboxSession(posix_box.sdk_box(f"guard-{idx}"))
            script_path = "/skills/synthetic-guard/scripts/check.py"
            await session.prepare({script_path: None}, case.store, case.profile)
            await session.materialize(
                script_path,
                script_body,
                InputFile(
                    path=script_path,
                    blob=BlobRef(
                        scope=case.store.scope,
                        sha256=digest(script_body),
                        size=len(script_body),
                    ),
                ),
            )
            limits = Limits(**limits_override)
            with pytest.raises(RuntimeFault) as exc:
                await session.execute(SandboxCommand(script=script_path), {}, f"c-{idx}", limits)
            assert exc.value.code == expected_code
        finally:
            _restore_writable_tree(box_dir)


def test_sandbox_skill_inspector_rejects_writable_or_symlink_entries(tmp_path):
    skills_root = tmp_path / "skills"
    (skills_root / "writable").mkdir(parents=True)
    writable_md = skills_root / "writable" / "SKILL.md"
    writable_md.write_bytes(b"---\nname: bad\n---\n")
    os.chmod(writable_md, 0o644)

    try:
        # Writable file under /skills is refused as unsafe/unavailable.
        with pytest.raises(InspectionFault, match="^input_unavailable$"):
            inspect_skill(str(skills_root), "/skills/writable/SKILL.md", 65536, read=True)
        with pytest.raises(InspectionFault, match="^input_unavailable$"):
            discover_skills(str(skills_root), limit=65536)

        os.chmod(writable_md, 0o444)
        outside = tmp_path / "outside.md"
        outside.write_bytes(b"secret")
        (skills_root / "linked").symlink_to(tmp_path, target_is_directory=True)
        with pytest.raises(InspectionFault, match="^input_unavailable$"):
            discover_skills(str(skills_root), limit=65536)
        with pytest.raises(InspectionFault, match="^input_unavailable$"):
            inspect_skill(str(skills_root), "/skills/linked/outside.md", 65536, read=True)
    finally:
        _restore_writable_tree(skills_root)


async def test_discover_skills_sorts_by_full_path_for_hyphenated_skill_prefixes(tmp_path):
    """Ensure full-path sorting matches host check for 'docx' vs 'docx-review'."""
    posix_box = PosixSandboxHarness(
        tmp_path / "prefix-sort-box",
        preinstalled_skills={
            "docx/SKILL.md": BASE_DOCX_SKILL,
            "docx-review/SKILL.md": (
                b"---\nname: synthetic-docx-review\ndescription: Fictional review guide.\n---\n"
            ),
        },
    )
    try:
        posix_box.metadata = {"owner": "fictional", "scope": "fictional-scope", "run_id": "sort-1"}
        session = adapter.OpenSandboxSession(posix_box.sdk_box("sort-box"))
        discovered = await session.discover_skills(Limits())
        assert [item["path"] for item in discovered["value"]] == [
            "/skills/docx-review/SKILL.md",
            "/skills/docx/SKILL.md",
        ]
    finally:
        _restore_writable_tree(tmp_path / "prefix-sort-box")


async def test_cancellation_during_skill_materialization_prevents_script_execution(case):
    script_path = "/skills/synthetic-cancel/scripts/fill.py"
    tools = ToolRegistry("cancel-guard", "1", release="1")
    tools.register(
        ToolSpec(
            name="fill_slots",
            description="Synthetic cancel-checked script tool.",
            execution_location="sandbox",
            effect="workspace_write",
            input_schema=_closed_object_schema({}, ()),
        ),
        SandboxCommand(script=script_path),
    )
    case.bindings.install_tools(tools)
    profile = case.profile.model_copy(update={"allowed_tools": ("fill_slots",)})
    case.bindings.install_profile(profile)
    case.runtime.config = RuntimeConfig(profile, case.scheduler)

    executed = []
    materialized = []
    original_create = case.provider.create

    async def create_cancelling_box(*args):
        box = await original_create(*args)
        original_mat = box.materialize

        async def cancel_on_first_materialize(path, body, file):
            materialized.append(path)
            await original_mat(path, body, file)
            case.executor.cancel_fence(active_run["id"])

        async def should_not_execute(*_args, **_kwargs):
            executed.append(True)
            return {"kind": "json", "value": {"files": []}}

        box.materialize = cancel_on_first_materialize
        box.execute = should_not_execute
        return box

    case.provider.create = create_cancelling_box
    active_run: dict[str, str] = {}

    async def run_and_expect_cancel(_prompt, gateway, _checkpoint):
        active_run["id"] = gateway.run_id
        await gateway.invoke("fill_slots", {}, "cancel-mid-upload")
        pytest.fail("Cancelled materialization must not return from invoke")

    case.harness.run = run_and_expect_cancel
    vfs = MemoryFS(
        {
            "/skills/synthetic-cancel/a_first.txt": b"first",
            script_path: b'print("{\\"files\\":[]}")\n',
            "/skills/synthetic-cancel/z_last.txt": b"last",
        }
    )
    result = await case.runtime.run(
        prompt="Cancel while uploading skill files.",
        vfs=vfs,
        tools=tools,
        idempotency_key="cancel-skill-mat",
    )
    assert result.status == "CANCELLED"
    assert executed == []
    # Stopped immediately after the first materialized file once cancel_fence took effect.
    assert materialized == ["/skills/synthetic-cancel/a_first.txt"]

