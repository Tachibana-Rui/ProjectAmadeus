"""Message ingress shared by the web client and future channel adapters."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from .contracts import Principal
from .media import MAX_ATTACHMENTS, MediaService


class ChannelMessage(BaseModel):
    """A message after the adapter has resolved its sender and Amadeus session."""

    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=128)
    text: str = Field(default="", max_length=16000)
    attachment_ids: list[str] = Field(default_factory=list, max_length=MAX_ATTACHMENTS)


async def open_message(
    runtime: Any,
    media: Callable[[], MediaService],
    principal: Principal,
    message: ChannelMessage,
    context_handles: list[str] | None = None,
    **options: Any,
) -> AsyncIterator[dict[str, Any]]:
    await runtime.get_session(principal, message.session_id)
    if message.attachment_ids:
        options["attachments"] = await asyncio.to_thread(
            media().prepare, principal, message.session_id, message.attachment_ids
        )
    return runtime.chat(principal, message.session_id, message.text, context_handles or [], **options)
