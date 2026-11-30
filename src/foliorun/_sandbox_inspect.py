"""Stdlib-only bounded inspection, also sent as trusted source to the run's sandbox.

The command entrypoint fixes the root to /output or read-only /skills. No model-selected
executable, root, environment access or filesystem service download is used.
"""

import errno
import hashlib
import json
import os
import stat
import sys


class InspectionFault(Exception):
    pass


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def text_page(body, offset, length, budget):
    try:
        text = body.decode("utf-8")
    except UnicodeError:
        raise InspectionFault("file_not_utf8") from None
    if any((ord(c) < 32 and c not in "\t\n\r") or 127 <= ord(c) < 160 for c in text):
        raise InspectionFault("file_not_text")

    def result(count):
        value = text[offset : offset + count]
        return {
            "kind": "json",
            "value": {
                "text": value,
                "next_offset": offset + len(value),
                "eof": offset + len(value) >= len(text),
            },
        }

    # Budget includes the JSON envelope and escaping, not just visible characters.
    low, high = 0, min(length, max(0, len(text) - offset))
    while low < high:
        middle = (low + high + 1) // 2
        if len(encoded(result(middle))) <= budget:
            low = middle
        else:
            high = middle - 1
    page = result(low)
    if len(encoded(page)) > budget or (low == 0 and offset < len(text)):
        raise InspectionFault("file_page_budget")
    return page


def _skill_frontmatter(body):
    header = body[:8192].decode("utf-8", errors="replace").replace("\r\n", "\n")
    name = None
    description = None
    if header.startswith("---\n") and "\n---" in header[4:]:
        for line in header.split("---", 2)[1].splitlines():
            key, sep, value = line.partition(":")
            if sep and key == "name":
                name = value.strip()[:1024]
            elif sep and key == "description":
                description = value.strip()[:1024]
    return name, description


def _read_readonly_regular(dir_fd, leaf_name, limit, *, max_bytes=None):
    try:
        leaf = os.open(leaf_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
    except OSError as exc:
        code = "input_missing" if exc.errno == errno.ENOENT else "input_unavailable"
        raise InspectionFault(code) from None
    with os.fdopen(leaf, "rb") as stream:
        before = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(before.st_mode)
            or before.st_nlink != 1
            or (before.st_mode & 0o222) != 0
        ):
            raise InspectionFault("input_unavailable")
        if before.st_size > limit:
            raise InspectionFault("byte_budget")
        read_len = limit + 1 if max_bytes is None else min(limit, max_bytes)
        body = stream.read(read_len)
        after = os.fstat(stream.fileno())
        expected_len = before.st_size if max_bytes is None else min(before.st_size, read_len)
        if max_bytes is None and len(body) > limit:
            raise InspectionFault("byte_budget")
        if len(body) != expected_len:
            raise InspectionFault("input_changed")
        fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_nlink")
        if any(getattr(before, f) != getattr(after, f) for f in fields):
            raise InspectionFault("input_changed")
        return body


def inspect_skill(
    root, path, limit, *, offset=0, length=1, budget=32768, read=False, exclude=()
):
    parts = path.split("/")
    if (
        len(parts) < 3 or parts[:2] != ["", "skills"]
        or any(p in {"", ".", ".."} for p in parts[2:])
        or "\\" in path or any(ord(c) < 32 for c in path)
        or len(path) > 1024 or len(parts) > 20
    ):
        raise InspectionFault("invalid_path")
    excluded = {str(item) for item in exclude}
    if len(parts) < 4 or parts[2] in excluded:
        raise InspectionFault("input_missing")
    fd = None
    try:
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        for part in [*root.split("/")[1:], *parts[2:-1]]:
            if not part:
                continue
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                code = "input_missing" if exc.errno == errno.ENOENT else "input_unavailable"
                raise InspectionFault(code) from None
            os.close(fd)
            fd = child
        body = _read_readonly_regular(fd, parts[-1], limit)
        if read:
            return text_page(body, offset, length, budget)
        return {
            "kind": "json",
            "value": {
                "path": path,
                "size": len(body),
                "sha256": hashlib.sha256(body).hexdigest(),
            },
        }
    finally:
        if fd is not None:
            os.close(fd)


def discover_skills(root, *, limit, exclude=(), budget=32768):
    excluded = {str(item) for item in exclude}
    fd = None
    try:
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        for part in root.split("/")[1:]:
            if not part:
                continue
            try:
                child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError as exc:
                if exc.errno == errno.ENOENT:
                    return {"kind": "json", "value": []}
                raise InspectionFault("input_unavailable") from None
            os.close(fd)
            fd = child
        found = []
        for entry_name in sorted(os.listdir(fd)):
            if entry_name in excluded:
                continue
            if entry_name in {"", ".", ".."} or "\\" in entry_name or any(
                ord(c) < 32 for c in entry_name
            ):
                raise InspectionFault("input_unavailable")
            skill_fd = None
            try:
                try:
                    skill_fd = os.open(
                        entry_name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd
                    )
                except OSError as exc:
                    if exc.errno == errno.ENOENT:
                        continue
                    if exc.errno == errno.ENOTDIR:
                        st = os.lstat(entry_name, dir_fd=fd)
                        if stat.S_ISLNK(st.st_mode):
                            raise InspectionFault("input_unavailable") from None
                        continue
                    raise InspectionFault("input_unavailable") from None
                try:
                    head = _read_readonly_regular(skill_fd, "SKILL.md", limit, max_bytes=8192)
                except InspectionFault as exc:
                    if str(exc) == "input_missing":
                        continue
                    raise
                skill_name, skill_description = _skill_frontmatter(head)
                found.append(
                    {
                        "path": f"/skills/{entry_name}/SKILL.md",
                        "name": skill_name,
                        "description": skill_description,
                    }
                )
            finally:
                if skill_fd is not None:
                    os.close(skill_fd)
        found.sort(key=lambda item: item["path"])
        response = {"kind": "json", "value": found}
        if len(encoded(response)) > budget:
            raise InspectionFault("tool_result_invalid")
        return response
    finally:
        if fd is not None:
            os.close(fd)


def inspect_output(root, path, limit, *, offset=0, length=1, budget=32768, read=False):
    # Host also validates paths. Repeat here before touching any filesystem entry.
    parts = path.split("/")
    if (
        len(parts) < 3 or parts[:2] != ["", "output"]
        or any(p in {"", ".", ".."} for p in parts[2:])
        or "\\" in path or any(ord(c) < 32 for c in path)
        or len(path) > 1024 or len(parts) > 20
    ):
        raise InspectionFault("invalid_output_path")
    fd = None
    try:
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        # Open every root/parent component without following links, then anchor
        # the leaf read to that directory descriptor (no check/open race).
        for part in [*root.split("/")[1:], *parts[2:-1]]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        leaf = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        with os.fdopen(leaf, "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
                raise InspectionFault("output_unsafe_file")
            if before.st_size > limit:
                raise InspectionFault("file_too_large")
            body = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
            if len(body) > limit:
                raise InspectionFault("file_too_large")
            fields = ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns", "st_nlink")
            if len(body) != before.st_size or any(
                getattr(before, f) != getattr(after, f) for f in fields
            ):
                raise InspectionFault("output_changed")
        if read:
            return text_page(body, offset, length, budget)
        return {"kind": "json", "value": {
            "path": path, "size": len(body), "sha256": hashlib.sha256(body).hexdigest(),
        }}
    except OSError as exc:
        code = "output_missing" if exc.errno == errno.ENOENT else "output_unsafe_file"
        raise InspectionFault(code) from None
    finally:
        if fd is not None:
            os.close(fd)


def main():
    try:
        args = dict(json.loads(sys.argv[1]))
        mode = args.pop("mode", "output")
        if mode == "output":
            result = inspect_output("/output", **args)
        elif mode == "skill_file":
            result = inspect_skill("/skills", **args)
        elif mode == "discover_skills":
            result = discover_skills("/skills", **args)
        else:
            raise InspectionFault("file_inspection_invalid")
    except InspectionFault as exc:
        result = {"error": str(exc)}
    except Exception:
        result = {"error": "file_inspection_failed"}
    print(encoded(result).decode())


if __name__ == "__main__":
    main()
