"""Smart multi-term search, lossless paginated read, and bounded ls over WorkspaceVFS."""

from __future__ import annotations

import asyncio
import codecs
import json
import re
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .vfs import MountEntry, WorkspaceVFS, normalize_vfs_path

DEFAULT_MAX_OUTPUT_CHARS = 3_000
MAX_REGEX_QUERY_CHARS = 512
DEFAULT_SEARCH_TIMEOUT_SECONDS = 5.0

# Isolated subprocess regex scanner: can be SIGKILLed immediately on timeout so
# catastrophic backtracking cannot hold the host interpreter GIL.
_SUBPROCESS_REGEX_SCAN_SCRIPT = r"""
import json, re, sys

_TOC_LEADER_RE = re.compile(r"(?:\.{3,}|…{2,}|·{3,}|-{4,})\s*\d+\s*$")
_TOC_TRAILING_PAGE_RE = re.compile(
    r"^(?:第?\s*[\d一二三四五六七八九十百]+[章节条款.]|\d+(?:\.\d+)+)\s+\S.{0,70}\s+\d{1,4}\s*$"
)
_TOC_HEADING_RE = re.compile(r"^(?:#+\s*)?(?:目\s*录|table\s+of\s+contents|contents)\s*$", re.I)

def is_toc_like(line, in_toc):
    s = line.strip()
    if not s:
        return False
    if _TOC_LEADER_RE.search(s) or _TOC_TRAILING_PAGE_RE.match(s):
        return True
    return bool(in_toc and len(s) <= 90 and re.search(r"\b\d{1,4}\s*$", s))

def make_snippet(line, term, max_len=200):
    s = line.strip()
    if len(s) <= max_len:
        return s
    pos = s.lower().find(term.lower())
    if pos == -1:
        return s[: max_len - 1] + "…"
    start = max(0, pos - 40)
    end = min(len(s), start + max_len - 2)
    return ("…" if start > 0 else "") + s[start:end] + ("…" if end < len(s) else "")

payload = json.loads(sys.stdin.buffer.read().decode("ascii"))
pat = re.compile(payload["query"], re.IGNORECASE)
out = []
for entry_path, text in payload["files"]:
    lines = text.splitlines()
    in_toc = False
    rem = 0
    for idx, line in enumerate(lines, start=1):
        s = line.strip()
        if _TOC_HEADING_RE.match(s):
            in_toc = True
            rem = 80
        elif in_toc:
            if s.startswith("#") and not _TOC_HEADING_RE.match(s):
                in_toc = False
                rem = 0
            elif rem > 0:
                rem -= 1
            else:
                in_toc = False
        if not s:
            continue
        m = pat.search(line)
        if m is None:
            continue
        toc = is_toc_like(line, in_toc)
        score = 1000 + (0 if toc else 500)
        out.append([score, entry_path, idx, make_snippet(line, m.group(0)), toc])
sys.stdout.buffer.write(json.dumps(out, ensure_ascii=True).encode("ascii"))
"""

_TOC_LEADER_RE = re.compile(r"(?:\.{3,}|…{2,}|·{3,}|-{4,})\s*\d+\s*$")
_TOC_TRAILING_PAGE_RE = re.compile(
    r"^(?:第?\s*[\d一二三四五六七八九十百]+[章节条款.]|\d+(?:\.\d+)+)\s+\S.{0,70}\s+\d{1,4}\s*$"
)
_TOC_HEADING_RE = re.compile(
    r"^(?:#+\s*)?(?:目\s*录|table\s+of\s+contents|contents)\s*$", re.IGNORECASE
)
_BINARY_EXTENSIONS = frozenset(
    {
        ".docx",
        ".doc",
        ".xlsx",
        ".xls",
        ".pptx",
        ".ppt",
        ".pdf",
        ".zip",
        ".tar",
        ".gz",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".ico",
        ".bin",
        ".exe",
        ".so",
        ".dylib",
        ".pyc",
    }
)


def is_probably_binary(path: str, raw: bytes) -> bool:
    """Detect binary payloads without misclassifying UTF-8 chars straddling the sample boundary."""
    lower = path.lower()
    for ext in _BINARY_EXTENSIONS:
        if lower.endswith(ext):
            return True
    sample = raw[:4096]
    if b"\x00" in sample:
        return True
    decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
    try:
        decoder.decode(sample, final=(len(raw) <= len(sample)))
    except UnicodeDecodeError:
        return True
    return False


def is_toc_like_line(line: str, *, in_toc_section: bool = False) -> bool:
    """Heuristically identify table-of-contents lines so body text ranks higher."""
    stripped = line.strip()
    if not stripped:
        return False
    if _TOC_LEADER_RE.search(stripped):
        return True
    if _TOC_TRAILING_PAGE_RE.match(stripped):
        return True
    if in_toc_section and len(stripped) <= 90 and re.search(r"\b\d{1,4}\s*$", stripped):
        return True
    return False


def _json_len(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


async def vfs_ls(
    vfs: WorkspaceVFS,
    path: str = "/",
    *,
    max_entries: int = 100,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> dict[str, Any]:
    """List immediate/projected entries under a unified VFS path with strict size bounds."""
    norm = normalize_vfs_path(path, allow_root=True)
    raw_entries: tuple[MountEntry, ...] = await vfs.list_entries(norm)

    if norm == "/":
        items = [
            {
                "path": e.path,
                "kind": e.kind,
                "read_only": e.read_only,
                "description": e.description,
            }
            for e in raw_entries
        ]
        return {
            "ok": True,
            "path": "/",
            "total_entries": len(items),
            "truncated": False,
            "entries": items,
        }

    # Build direct children view for directories while preserving direct file stat if file.
    prefix = f"{norm}/"
    dir_counts: dict[str, int] = {}
    dir_readonly: dict[str, bool] = {}
    formatted: list[dict[str, Any]] = []
    for entry in raw_entries:
        if entry.path == norm:
            formatted.append(
                {
                    "path": entry.path,
                    "kind": entry.kind,
                    "size": entry.size,
                    "read_only": entry.read_only,
                    **({"description": entry.description[:140]} if entry.description else {}),
                }
            )
            continue
        if not entry.path.startswith(prefix):
            continue
        rest = entry.path[len(prefix) :]
        if "/" in rest:
            child_dir = f"{norm}/{rest.split('/', 1)[0]}"
            dir_counts[child_dir] = dir_counts.get(child_dir, 0) + 1
            dir_readonly[child_dir] = entry.read_only
        else:
            formatted.append(
                {
                    "path": entry.path,
                    "kind": entry.kind,
                    "size": entry.size,
                    "read_only": entry.read_only,
                    **({"description": entry.description[:140]} if entry.description else {}),
                }
            )

    for child_dir in sorted(dir_counts):
        formatted.append(
            {
                "path": child_dir,
                "kind": "dir",
                "file_count": dir_counts[child_dir],
                "read_only": dir_readonly[child_dir],
            }
        )
    formatted.sort(key=lambda item: (0 if item["kind"] == "dir" else 1, item["path"]))

    total = len(formatted)
    bounded_max = max(1, min(max_entries, 500))
    visible: list[dict[str, Any]] = []
    base_envelope = {
        "ok": True,
        "path": norm,
        "total_entries": total,
        "truncated": False,
        "entries": [],
    }
    used = _json_len(base_envelope) + 64
    for item in formatted[:bounded_max]:
        cost = _json_len(item) + 2
        if visible and used + cost > max_output_chars:
            break
        visible.append(item)
        used += cost

    return {
        "ok": True,
        "path": norm,
        "total_entries": total,
        "truncated": len(visible) < total,
        "entries": visible,
    }


@dataclass(frozen=True)
class _ScoredMatch:
    score: int
    path: str
    line: int
    snippet: str
    matched_terms: tuple[str, ...]
    all_terms_matched: bool
    toc_like: bool


def _make_snippet(line: str, terms: Sequence[str], *, max_len: int = 200) -> str:
    stripped = line.strip()
    if len(stripped) <= max_len:
        return stripped
    lower = stripped.lower()
    first_pos = len(stripped)
    for t in terms:
        idx = lower.find(t.lower())
        if idx != -1 and idx < first_pos:
            first_pos = idx
    if first_pos == len(stripped):
        return stripped[: max_len - 1] + "…"
    start = max(0, first_pos - 40)
    end = min(len(stripped), start + max_len - 2)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(stripped) else ""
    return f"{prefix}{stripped[start:end]}{suffix}"


def _scan_text_lines(
    entry_path: str,
    text: str,
    *,
    pattern: re.Pattern[str] | None,
    tokens: list[str],
    lower_tokens: list[str],
    lower_query: str,
) -> list[_ScoredMatch]:
    """CPU-bound line scanner executed in a worker thread when running regex search."""
    lines = text.splitlines()
    in_toc_section = False
    toc_lines_remaining = 0
    found: list[_ScoredMatch] = []

    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        if _TOC_HEADING_RE.match(stripped):
            in_toc_section = True
            toc_lines_remaining = 80
        elif in_toc_section:
            if stripped.startswith("#") and not _TOC_HEADING_RE.match(stripped):
                in_toc_section = False
                toc_lines_remaining = 0
            elif toc_lines_remaining > 0:
                toc_lines_remaining -= 1
            else:
                in_toc_section = False

        if not stripped:
            continue

        toc_like = is_toc_like_line(line, in_toc_section=in_toc_section)

        if pattern is not None:
            m = pattern.search(line)
            if m is None:
                continue
            score = 1000 + (0 if toc_like else 500)
            snippet = _make_snippet(line, [m.group(0)])
            found.append(
                _ScoredMatch(
                    score=score,
                    path=entry_path,
                    line=idx,
                    snippet=snippet,
                    matched_terms=(m.group(0),),
                    all_terms_matched=True,
                    toc_like=toc_like,
                )
            )
            continue

        lower_line = line.casefold()
        matched = [
            tok for tok, ltok in zip(tokens, lower_tokens, strict=True) if ltok in lower_line
        ]
        if not matched:
            continue

        all_on_line = len(matched) == len(tokens)
        all_in_window = all_on_line
        if not all_on_line and len(tokens) > 1:
            window_parts = [lower_line]
            if idx < len(lines):
                window_parts.append(lines[idx].casefold())
            window_text = " ".join(window_parts)
            all_in_window = all(ltok in window_text for ltok in lower_tokens)

        if all_on_line:
            tier_score = 2000
        elif all_in_window:
            tier_score = 1400
        else:
            tier_score = int(600 * (len(matched) / len(tokens)))

        body_bonus = 0 if toc_like else 500
        exact_bonus = 100 if (len(tokens) > 1 and lower_query in lower_line) else 0
        density_bonus = min(80, sum(lower_line.count(lt) for lt in lower_tokens) * 10)
        total_score = tier_score + body_bonus + exact_bonus + density_bonus

        found.append(
            _ScoredMatch(
                score=total_score,
                path=entry_path,
                line=idx,
                snippet=_make_snippet(line, matched),
                matched_terms=tuple(matched),
                all_terms_matched=all_on_line or all_in_window,
                toc_like=toc_like,
            )
        )
    return found


async def vfs_search(
    vfs: WorkspaceVFS,
    query: str,
    *,
    path: str = "/project",
    offset: int = 0,
    max_matches: int = 12,
    regex: bool = False,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    timeout_seconds: float = DEFAULT_SEARCH_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Smart multi-term (or regex) search with body-over-TOC ranking and exact pagination."""
    if not isinstance(query, str) or not query.strip():
        return {"ok": False, "error": "empty_query", "message": "Search query must be non-empty"}
    norm_path = normalize_vfs_path(path, allow_root=True)
    safe_offset = max(0, int(offset))
    safe_limit = max(1, min(int(max_matches), 50))

    pattern: re.Pattern[str] | None = None
    tokens: list[str] = []
    if regex:
        if len(query) > MAX_REGEX_QUERY_CHARS:
            return {
                "ok": False,
                "error": "query_too_long",
                "message": f"Regex query exceeds {MAX_REGEX_QUERY_CHARS} characters",
            }
        try:
            pattern = re.compile(query, re.IGNORECASE)
        except re.error as exc:
            return {"ok": False, "error": "invalid_regex", "message": str(exc)[:200]}
    else:
        tokens = [tok for tok in re.split(r"\s+", query.strip()) if tok]
        seen_tok: set[str] = set()
        deduped: list[str] = []
        for tok in tokens:
            low = tok.casefold()
            if low not in seen_tok:
                seen_tok.add(low)
                deduped.append(tok)
        tokens = deduped
        if not tokens:
            return {
                "ok": False,
                "error": "empty_query",
                "message": "Search query must be non-empty",
            }

    roots = ("/project", "/skills", "/work") if norm_path == "/" else (norm_path,)
    candidate_entries: list[MountEntry] = []
    for root in roots:
        candidate_entries.extend(await vfs.list_entries(root))

    scored: list[_ScoredMatch] = []
    lower_query = query.strip().casefold()
    lower_tokens = [t.casefold() for t in tokens]

    file_texts: list[tuple[str, str]] = []
    for entry in sorted(candidate_entries, key=lambda e: e.path):
        if entry.kind != "file":
            continue
        try:
            raw = await vfs.read_bytes(entry.path)
        except Exception:
            continue
        if is_probably_binary(entry.path, raw):
            continue
        file_texts.append((entry.path, raw.decode("utf-8", errors="replace")))

    def _scan_all() -> list[_ScoredMatch]:
        out: list[_ScoredMatch] = []
        for entry_path, text in file_texts:
            out.extend(
                _scan_text_lines(
                    entry_path,
                    text,
                    pattern=pattern,
                    tokens=tokens,
                    lower_tokens=lower_tokens,
                    lower_query=lower_query,
                )
            )
        return out

    if pattern is not None:
        # Serialize ASCII-escaped JSON BEFORE spawning so encoding issues never leak a child.
        req_bytes = json.dumps({"query": query, "files": file_texts}, ensure_ascii=True).encode(
            "ascii"
        )
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-c",
            _SUBPROCESS_REGEX_SCAN_SCRIPT,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(timeout_seconds):
                stdout_b, _stderr_b = await proc.communicate(req_bytes)
        except TimeoutError:
            proc.kill()
            await proc.wait()
            return {
                "ok": False,
                "error": "search_timeout",
                "message": "Regex search timed out; simplify the pattern or use keyword search.",
            }
        except BaseException:
            if proc.returncode is None:
                proc.kill()
            try:
                await asyncio.shield(proc.wait())
            except BaseException:
                pass
            raise
        if proc.returncode != 0:
            return {
                "ok": False,
                "error": "regex_search_failed",
                "message": "Isolated regex search failed.",
            }
        raw_hits = json.loads(stdout_b.decode("ascii"))
        scored = [
            _ScoredMatch(
                score=int(item[0]),
                path=str(item[1]),
                line=int(item[2]),
                snippet=str(item[3]),
                matched_terms=(),
                all_terms_matched=True,
                toc_like=bool(item[4]),
            )
            for item in raw_hits
        ]
    else:
        scored = _scan_all()

    scored.sort(key=lambda item: (-item.score, item.path, item.line))
    total_matches = len(scored)

    page_candidates = scored[safe_offset : safe_offset + safe_limit]
    returned: list[dict[str, Any]] = []
    query_display = query if len(query) <= 200 else f"{query[:199]}…"

    def _build_payload(items: list[dict[str, Any]]) -> dict[str, Any]:
        next_off = safe_offset + len(items) if (safe_offset + len(items)) < total_matches else None
        has_more = next_off is not None
        if total_matches == 0:
            hint = "No matches found. Try broader keywords or inspect files with ls()."
        elif has_more:
            regex_note = ", regex=True" if regex else ""
            hint = (
                f"Showing {safe_offset + 1}-{safe_offset + len(items)} of {total_matches} matches. "
                f"Pass offset={next_off}{regex_note} to continue."
            )
        else:
            hint = f"Showing all remaining matches ({len(items)} of {total_matches})."
        return {
            "ok": True,
            "query": query_display,
            "path": norm_path,
            "regex": regex,
            "total_matches": total_matches,
            "offset": safe_offset,
            "returned_count": len(items),
            "next_offset": next_off,
            "has_more": has_more,
            "hint": hint,
            "matches": items,
        }

    for hit in page_candidates:
        entry_dict = {
            "path": hit.path,
            "line": hit.line,
            "snippet": hit.snippet,
            "all_terms_matched": hit.all_terms_matched,
            **({"toc_like": True} if hit.toc_like else {}),
        }
        trial = _build_payload([*returned, entry_dict])
        if _json_len(trial) > max_output_chars:
            if not returned:
                # Dynamically shrink snippet until the single-match payload fits strictly.
                shrunk = dict(entry_dict)
                snip = hit.snippet
                while snip and _json_len(_build_payload([shrunk])) > max_output_chars:
                    snip = snip[: max(0, len(snip) // 2)]
                    shrunk["snippet"] = f"{snip}…" if snip else ""
                if _json_len(_build_payload([shrunk])) <= max_output_chars:
                    returned.append(shrunk)
                else:
                    return {
                        "ok": False,
                        "error": "output_budget_exceeded",
                        "message": "Search result metadata exceeded max_output_chars.",
                    }
            break
        returned.append(entry_dict)

    final_payload = _build_payload(returned)
    if _json_len(final_payload) > max_output_chars:
        return {
            "ok": False,
            "error": "output_budget_exceeded",
            "message": "Search response exceeded max_output_chars.",
        }
    return final_payload


async def vfs_read(
    vfs: WorkspaceVFS,
    path: str,
    *,
    start_line: int = 1,
    end_line: int | None = None,
    char_offset: int = 0,
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
) -> dict[str, Any]:
    """Lossless paginated UTF-8 reader across /project, /skills, and /work (<= 3000 chars)."""
    norm = normalize_vfs_path(path)
    try:
        raw = await vfs.read_bytes(norm)
    except FileNotFoundError:
        return {"ok": False, "error": "file_not_found", "path": norm}

    if is_probably_binary(norm, raw):
        return {
            "ok": False,
            "error": "binary_file",
            "path": norm,
            "byte_size": len(raw),
            "hint": "Binary file cannot be read as UTF-8 text; use run() with a skill or python.",
        }

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines(keepends=True)
    total_lines = len(lines)
    safe_start = max(1, int(start_line))
    safe_end = total_lines if end_line is None else min(total_lines, max(safe_start, int(end_line)))
    safe_char_offset = max(0, int(char_offset))

    if total_lines == 0:
        return {
            "ok": True,
            "path": norm,
            "start_line": 1,
            "end_line": 0,
            "total_lines": 0,
            "char_offset": 0,
            "next_char_offset": None,
            "next_line": None,
            "eof": True,
            "content": "",
        }

    if safe_start > total_lines:
        return {
            "ok": True,
            "path": norm,
            "start_line": safe_start,
            "end_line": total_lines,
            "total_lines": total_lines,
            "char_offset": safe_char_offset,
            "next_char_offset": None,
            "next_line": None,
            "eof": True,
            "content": "",
            "hint": f"start_line ({safe_start}) is past end of file ({total_lines} lines).",
        }

    selected_lines = lines[safe_start - 1 : safe_end]
    joined = "".join(selected_lines)
    if safe_char_offset >= len(joined):
        next_line = safe_end + 1 if safe_end < total_lines else None
        return {
            "ok": True,
            "path": norm,
            "start_line": safe_start,
            "end_line": safe_end,
            "total_lines": total_lines,
            "char_offset": safe_char_offset,
            "next_char_offset": None,
            "next_line": next_line,
            "eof": next_line is None,
            "content": "",
        }

    # Reserve overhead for JSON envelope, metadata, and JSON string escaping.
    overhead_template = {
        "ok": True,
        "path": norm,
        "start_line": safe_start,
        "end_line": safe_end,
        "total_lines": total_lines,
        "char_offset": safe_char_offset,
        "next_char_offset": safe_char_offset + 999999,
        "next_line": safe_end + 1,
        "eof": False,
        "hint": "Call read(path=..., start_line=..., char_offset=...) to continue.",
        "content": "",
    }
    budget = max(200, max_output_chars - _json_len(overhead_template) - 64)
    remaining = joined[safe_char_offset:]

    # Trim content so final serialized JSON string stays <= max_output_chars even with escaping.
    take = min(len(remaining), budget)
    chunk = remaining[:take]
    while take > 16 and _json_len({"content": chunk}) > budget:
        take = max(16, int(take * 0.8))
        chunk = remaining[:take]

    # Prefer snapping cleanly to a newline boundary when we didn't finish and have multiple lines.
    consumed = len(chunk)
    reached_end_of_selection = (safe_char_offset + consumed) >= len(joined)
    if not reached_end_of_selection and "\n" in chunk:
        last_nl = chunk.rfind("\n")
        if last_nl >= len(chunk) // 2:
            chunk = chunk[: last_nl + 1]
            consumed = len(chunk)
            reached_end_of_selection = (safe_char_offset + consumed) >= len(joined)

    # Compute exact line progression for continuation hints.
    consumed_text = joined[: safe_char_offset + consumed]
    lines_covered = consumed_text.count("\n")
    if reached_end_of_selection:
        actual_end_line = safe_end
        next_char_offset: int | None = None
        next_line: int | None = safe_end + 1 if safe_end < total_lines else None
        eof = next_line is None
    else:
        # If we broke cleanly on a newline, next_line is exact and char_offset resets to 0.
        if consumed_text.endswith("\n") and safe_char_offset == 0:
            actual_end_line = safe_start + lines_covered - 1
            next_line = actual_end_line + 1
            next_char_offset = None
        else:
            actual_end_line = min(safe_end, safe_start + lines_covered)
            next_char_offset = safe_char_offset + consumed
            next_line = None
        eof = False

    payload: dict[str, Any] = {
        "ok": True,
        "path": norm,
        "start_line": safe_start,
        "end_line": actual_end_line,
        "total_lines": total_lines,
        "char_offset": safe_char_offset,
        "next_char_offset": next_char_offset,
        "next_line": next_line,
        "eof": eof,
        "content": chunk,
    }
    if not eof:
        if next_char_offset is not None:
            payload["hint"] = (
                f"More content remains; call read(path={norm!r}, start_line={safe_start}, "
                f"char_offset={next_char_offset})."
            )
        elif next_line is not None:
            payload["hint"] = (
                f"More lines remain; call read(path={norm!r}, start_line={next_line})."
            )
    return payload
