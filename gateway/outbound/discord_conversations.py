"""Link Discord messages sent by a Hermes turn to their originating conversation."""

from __future__ import annotations

import json
import logging

from gateway.config import Platform
from gateway.platforms.event import MessageEvent
from gateway.session_context import bound_session_env
from persistence import PersistenceError
from persistence_assembly import open_persistence, profile_scope

logger = logging.getLogger(__name__)


def _message_key(channel_id: str, message_id: str) -> str:
    return f"discord_outbound_origin:{channel_id}:{message_id}"


def record_outbound_message(channel_id: str, message_id: str) -> None:
    """Record a successful Discord send on behalf of the currently bound conversation."""
    session_id = bound_session_env("HERMES_SESSION_ID")
    if not (session_id and channel_id and message_id):
        return
    try:
        with open_persistence(profile_scope()) as store:
            store.state_meta.set(_message_key(channel_id, message_id), session_id)
    except (OSError, PersistenceError, ValueError):
        # The send already succeeded. A bookkeeping failure must not invite a duplicate send.
        logger.warning("Could not record the conversation for a sent Discord message", exc_info=True)


def _read_outbound_origin(channel_id: str, message_id: str) -> str | None:
    try:
        with open_persistence(profile_scope()) as store:
            return store.state_meta.get(_message_key(channel_id, message_id))
    except (OSError, PersistenceError, ValueError):
        logger.debug("Could not read the conversation for a sent Discord message", exc_info=True)
        return None


def outbound_reply_note(event: MessageEvent | None) -> str | None:
    """Resolve a native reply under the receiving turn's profile after admission."""
    source = getattr(event, "source", None)
    if source is None or source.platform != Platform.DISCORD:
        return None
    channel_id = getattr(event, "reply_to_channel_id", None)
    message_id = getattr(event, "reply_to_message_id", None)
    if not (channel_id and message_id and channel_id == (source.thread_id or source.chat_id)):
        return None
    session_id = _read_outbound_origin(channel_id, message_id)
    if not session_id:
        return None
    return (
        f"[Context for this reply to Discord message {json.dumps(message_id)}: "
        f"Hermes sent that message from conversation {json.dumps(session_id)}. "
        "Use the receiving conversation's history. If relevant and authorized, look up the originating "
        "session with session_search and a focused query. Keep the identifier and private context out of Discord.]"
    )
