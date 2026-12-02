"""A tracked Discord reply carries a conversation link only in its owning profile."""

from dataclasses import replace

from agent.runtime_scope import bind_profile_scope
from gateway.config import Platform
from gateway.outbound.discord_conversations import outbound_reply_note, record_outbound_message
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from gateway.session_context import scoped_current_session_id


def test_outbound_origin_is_durable_and_requires_an_exact_native_reply(tmp_path, monkeypatch):
    owner = tmp_path / "owner"
    event = MessageEvent(
        text="Follow-up about message 987", source=SessionSource(
            platform=Platform.DISCORD, chat_id="123", user_id="42",
        ),
        reply_to_message_id="987", reply_to_channel_id="123",
    )

    monkeypatch.setenv("HERMES_SESSION_ID", "ambient-session")
    with bind_profile_scope(owner, hydrate_secrets=False):
        record_outbound_message("123", "986")
        with scoped_current_session_id("outbound-origin"):
            record_outbound_message("123", "987")

    # Each operation opens and releases its handle. Read the stored link in a fresh scope.
    with bind_profile_scope(owner, hydrate_secrets=False):
        assert (owner / "state.db").is_file()
        note = outbound_reply_note(event)
        assert '"outbound-origin"' in note
        assert "session_search" in note
        assert outbound_reply_note(replace(event, reply_to_message_id="986")) is None
        assert outbound_reply_note(replace(event, reply_to_channel_id=None)) is None
        wrong_channel = replace(event.source, chat_id="124")
        assert outbound_reply_note(replace(event, source=wrong_channel, reply_to_channel_id="124")) is None

    with bind_profile_scope(tmp_path / "other", hydrate_secrets=False):
        assert outbound_reply_note(event) is None
        with scoped_current_session_id("other-origin"):
            record_outbound_message("123", "987")
        assert '"other-origin"' in outbound_reply_note(event)

    with bind_profile_scope(owner, hydrate_secrets=False):
        assert outbound_reply_note(event) == note


def test_unresolved_native_reply_survives_batched_input(tmp_path):
    source = SessionSource(platform=Platform.DISCORD, chat_id="123", user_id="42")
    first = MessageEvent(text="Follow up", source=source)
    reply = MessageEvent(text="What time?", source=source, reply_to_message_id="987", reply_to_channel_id="123")
    other = replace(reply, reply_to_message_id="988")

    # Discord can omit the original message body. The reference still supplies context
    # and should not be merged with a reply pointing at a different message.
    first.absorb_debounced_text(reply)
    assert first.reply_context_conflicts(other)

    with bind_profile_scope(tmp_path, hydrate_secrets=False):
        with scoped_current_session_id("outbound-origin"):
            record_outbound_message("123", "987")
        assert '"outbound-origin"' in outbound_reply_note(first)
