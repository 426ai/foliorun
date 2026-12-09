"""Plugin and context provider protocols decoupling chat runtime from host domains."""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from .contracts import BusinessAssetRef, FileAttachment, Lane, TurnContext


@dataclass(frozen=True)
class ContextContribution:
    """Structured prompt/toolset/metadata contribution returned by a ContextProvider."""

    instructions: str = ""
    toolsets: tuple[Any, ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ContextProvider(Protocol):
    """Composable host-supplied provider injecting instructions, toolsets, or metadata."""

    @property
    def name(self) -> str:
        """Stable identifier for this context provider."""
        ...

    def provide(
        self,
        ctx: TurnContext,
        *,
        lane: Lane,
    ) -> ContextContribution | str | None | Awaitable[ContextContribution | str | None]:
        """Return instructions/toolsets/metadata for the current turn (sync or async)."""
        ...


@runtime_checkable
class PromotionHook(Protocol):
    """Explicit bridge from Tier-2 session staging to Tier-3 permanent business storage."""

    async def on_promote(
        self,
        artifact: FileAttachment,
        raw_bytes: bytes,
        ctx: TurnContext,
    ) -> BusinessAssetRef | None:
        """Optionally persist/register a promoted artifact as a permanent business asset."""
        ...


@runtime_checkable
class ChatAppPlugin(Protocol):
    """Domain plugin contract implemented by host chat applications."""

    @property
    def app_id(self) -> str:
        """Stable machine identifier for the host chat app."""
        ...

    def build_instructions(self, ctx: TurnContext, *, lane: Lane) -> str:
        """Build domain-specific system instructions for the current turn."""
        ...

    def build_toolsets(self, ctx: TurnContext, *, lane: Lane) -> Sequence[Any]:
        """Return PydanticAI toolsets (e.g. FunctionToolset) for this turn."""
        ...

    def route_override(self, ctx: TurnContext) -> Lane | None:
        """Optionally force FAST or SANDBOX lane; return None to defer to ExecutionRouter."""
        return None

    async def on_turn_complete(
        self,
        raw_reply: str,
        ctx: TurnContext,
    ) -> tuple[str, Any, Sequence[BusinessAssetRef]]:
        """Commit domain side-effects after the agent completes; return (reply, payload, assets)."""
        ...
