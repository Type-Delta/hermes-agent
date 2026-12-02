"""Native Discord references used by backfill and reply context."""

from contextlib import suppress
from typing import Any


class Snowflake:
    """An id-only object for Discord history cursors, including without discord.Object."""

    __slots__ = ("id",)

    def __init__(self, id: int) -> None:
        self.id = id


def reply_target(reference: Any) -> Any | None:
    """Resolve a history cursor when Discord hasn't hydrated the reply target."""
    resolved = getattr(reference, "resolved", None)
    if getattr(resolved, "id", None) is not None:
        return resolved
    message_id = getattr(reference, "message_id", None)
    if message_id is not None:
        with suppress(ValueError, TypeError):
            return Snowflake(int(message_id))
    return None


def reply_fields(reference: Any, channel_id: int, *, is_native_reply: bool) -> tuple[str | None, str | None, str | None]:
    """Reference ID, optional quote, and confirmed native reply channel."""
    message_id = getattr(reference, "message_id", None)
    if message_id is None:
        return None, None, None
    quote = getattr(getattr(reference, "resolved", None), "content", None) or None
    reply_channel = str(channel_id) if is_native_reply and getattr(reference, "channel_id", None) == channel_id else None
    return str(message_id), quote, reply_channel
