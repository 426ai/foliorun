"""Business-agnostic error hierarchy for foliorun.chat."""

from __future__ import annotations


class ChatRuntimeError(Exception):
    """Base error with a safe machine-readable code (never leaks raw secrets)."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


class InvalidInputError(ChatRuntimeError):
    """Raised when user or plugin inputs fail validation."""


class ScopeViolationError(ChatRuntimeError):
    """Raised when an execution scope is missing required bindings or violated."""


class PayloadTooLargeError(ChatRuntimeError):
    """Raised when an attachment or output exceeds configured byte budgets."""


class ZipSecurityError(ChatRuntimeError):
    """Raised on Zip Slip path traversal, symlink entries, or zip-bomb expansion."""


class SandboxError(ChatRuntimeError):
    """Raised when OpenSandbox provisioning, execution, or harvest fails."""


class PromotionError(ChatRuntimeError):
    """Raised when explicit promotion from /workspace/output to Tier 2/3 fails."""
