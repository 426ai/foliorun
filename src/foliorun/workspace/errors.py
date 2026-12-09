"""Error hierarchy for foliorun.workspace unified VFS and lazy sandbox runtime."""

from __future__ import annotations


class WorkspaceError(Exception):
    """Base error for unified workspace operations with a stable machine-readable code."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class WorkspaceAccessError(WorkspaceError):
    """Raised on path traversal, symlink escape, or writes to read-only partitions."""


class WorkspaceGateError(WorkspaceError):
    """Raised when a commit is attempted without passing required Layer 3 gates."""


class WorkspaceSandboxError(WorkspaceError):
    """Raised on Tier-2 lazy sandbox provisioning, execution, or sync-back failures."""
