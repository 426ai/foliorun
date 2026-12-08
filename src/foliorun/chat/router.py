"""Dual-speed ExecutionRouter: zero-container Fast Lane vs on-demand Durable Sandbox Lane."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import PurePosixPath

from .contracts import FileAttachment, Lane, TurnContext
from .plugin import ChatAppPlugin

INLINE_VISION_IMAGE_MEDIA_TYPES: frozenset[str] = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
    }
)

INLINE_VISION_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
    }
)

COMPLEX_FILE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".zip",
        ".tar",
        ".gz",
        ".tgz",
        ".7z",
        ".rar",
        ".pdf",
        ".doc",
        ".docx",
        ".xls",
        ".xlsx",
        ".ppt",
        ".pptx",
        ".csv",
        ".tsv",
        ".json",
        ".xml",
        ".md",
        ".txt",
    }
)


def is_inline_vision_image(attachment: FileAttachment) -> bool:
    """Return True only when an attachment can be handled natively via multimodal vision."""
    media = (attachment.media_type or "").split(";", 1)[0].strip().lower()
    suffix = PurePosixPath(attachment.filename).suffix.lower()
    return media in INLINE_VISION_IMAGE_MEDIA_TYPES and suffix in INLINE_VISION_IMAGE_EXTENSIONS


class ExecutionRouter:
    """Route lightweight text/image turns to Fast Lane and complex file turns to Sandbox Lane."""

    def __init__(self, *, force_sandbox_extensions: Sequence[str] | None = None) -> None:
        self._sandbox_exts = (
            frozenset(ext.lower() for ext in force_sandbox_extensions)
            if force_sandbox_extensions is not None
            else COMPLEX_FILE_EXTENSIONS
        )

    def select_lane(
        self,
        ctx: TurnContext,
        plugin: ChatAppPlugin | None = None,
    ) -> Lane:
        """Select execution lane deterministically without spawning containers on light turns."""
        if plugin is not None:
            override_fn = getattr(plugin, "route_override", None)
            if callable(override_fn):
                override = override_fn(ctx)
                if override is not None:
                    return override

        for att in ctx.attachments:
            suffix = PurePosixPath(att.filename).suffix.lower()
            if suffix in self._sandbox_exts or not is_inline_vision_image(att):
                return Lane.SANDBOX

        return Lane.FAST
