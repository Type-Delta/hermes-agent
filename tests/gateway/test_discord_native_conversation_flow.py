"""A Discord reply can recall the conversation that sent its anchor after /new."""

import asyncio
import base64
import hashlib
import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agent.image_routing import _file_to_data_url
from agent.turn_context import build_api_messages
from gateway.config import GatewayConfig, Platform, PlatformConfig
from gateway.outbound.send import prepare_send_message_platforms
from gateway.platform_registry import platform_registry
from gateway.run import GatewayRunner
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionSource, SessionStore
from gateway.session_context import clear_session_vars, set_session_vars
from gateway.session_ingress_media import native_inputs_root
from gateway.turn_context import TurnContext
from plugins.platforms.discord import adapter as discord_adapter
from session_rules.turns import _durable_content
from tests.agent.test_api_content_sidecar import _FakeAgent, _build
from tests.fakes.platforms.discord_standin import BOT_ID, TOKEN, DiscordStandin
from tests.fixtures.storage_seed import seed_messages, seed_session
from tools import discord_tool
from tools.registry import registry
from tools.session_search_tool import session_search


@pytest.mark.asyncio
@pytest.mark.parametrize(("with_image", "different_channel"), [(False, False), (True, False), (False, True)])
async def test_discord_reply_can_recall_its_origin_in_a_different_session(
    tmp_path, monkeypatch, with_image, different_channel,
):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("DISCORD_BOT_TOKEN", TOKEN)
    monkeypatch.setenv("DISCORD_ALLOWED_USERS", "200000000000000111")
    standin = DiscordStandin().start()
    try:
        await _check_conversation_flow(tmp_path, monkeypatch, standin, with_image, different_channel)
    finally:
        standin.stop()


async def _check_conversation_flow(home, monkeypatch, standin, with_image, different_channel):
    monkeypatch.setattr(discord_tool, "DISCORD_API_BASE", standin.api_base)
    prepare_send_message_platforms()
    sender = platform_registry.get("discord").standalone_sender_fn
    monkeypatch.setitem(sender.__globals__, "_rest_url", lambda path: f"{standin.api_base}/{path.lstrip('/')}")
    channel_id = "1300000000000000001"
    user_id = "200000000000000111"
    standin.add_text_channel(channel_id, "ops")
    config = GatewayConfig(group_sessions_per_user=False)
    source = SessionSource(platform=Platform.DISCORD, chat_id=channel_id, chat_type="group", user_id=user_id)
    origin = SessionSource(platform=Platform.DISCORD, chat_id="1300000000000000002", chat_type="group", user_id=user_id)
    if not different_channel:
        origin = source
    store = SessionStore(sessions_dir=home / "sessions", config=config)
    old = store.get_or_create_session(origin)
    seed_session(store.persistence, old.session_id, "discord", user_id=user_id)
    seed_messages(store.persistence, old.session_id, {"role": "user", "content": "The rollout window is Tuesday."})

    tokens = set_session_vars(platform="discord", chat_id=origin.chat_id, user_id=user_id, session_id=old.session_id)
    try:
        sent = json.loads(await asyncio.to_thread(registry.dispatch, "discord", {
            "action": "send_message", "channel_id": channel_id, "message": "What time can we start?",
        }))
    finally:
        clear_session_vars(tokens)
    assert sent.get("success") is True, sent
    sent_message = standin.messages[sent["message_id"]]
    assert sent_message["content"] == "What time can we start?"
    assert standin.calls_of("create_message")[0].params["allowed_mentions"]["parse"] == ["users"]
    history = json.loads(await asyncio.to_thread(registry.dispatch, "discord", {
        "action": "fetch_messages", "channel_id": channel_id,
    }))
    assert any(message["id"] == sent["message_id"] for message in history["messages"])

    current = store.get_or_create_session(source) if different_channel else store.reset_session(old.session_key)
    assert current.session_id != old.session_id
    assert store.get_or_create_session(source).session_id == current.session_id
    assert store.load_transcript(current.session_id) == []
    seed_session(store.persistence, current.session_id, "discord", user_id=user_id)
    seed_messages(store.persistence, current.session_id,
                  {"role": "user", "content": "Times in this session are UTC."},
                  {"role": "assistant", "content": "Understood."})
    current_history = store.load_transcript(current.session_id)

    platform = discord_adapter.DiscordAdapter(PlatformConfig(
        enabled=True, token=TOKEN, extra={"auto_thread": False, "history_backfill": False},
    ))
    bot = SimpleNamespace(id=int(BOT_ID), bot=True)
    guild = SimpleNamespace(name="Test guild", id=1234)
    channel = SimpleNamespace(id=int(channel_id), name="ops", guild=guild, topic=None)
    platform._client = SimpleNamespace(user=bot)
    platform._text_batch_delay_seconds = 0
    platform.handle_message = AsyncMock()
    reference = SimpleNamespace(message_id=int(sent_message["id"]), channel_id=int(channel_id),
                                resolved=SimpleNamespace(content=sent_message["content"], author=bot),
                                type=discord_adapter.discord.MessageReferenceType.default)
    raw = standin.inbound_message(channel_id, user_id, "We can start at noon.", dispatch=False)
    reply = SimpleNamespace(id=int(raw["id"]), content=raw["content"], mentions=[bot],
                            attachments=[], reference=reference,
                            created_at=datetime.fromisoformat(raw["timestamp"]), channel=channel,
                            guild=guild, type=discord_adapter.discord.MessageType.reply,
                            author=SimpleNamespace(id=int(user_id), name="ops_user", bot=False))
    await platform._handle_message(reply)
    event = platform.handle_message.await_args.args[0]
    runner = object.__new__(GatewayRunner)
    runner.config = config
    runner.adapters = {}
    model_text = await runner._prepare_inbound_message_text(event=event, source=event.source, history=current_history)
    model_text, persisted, _ = runner._hmwa_apply_message_timestamp(event, model_text)
    turn = object.__new__(TurnRunner)
    turn._ctx = TurnContext(message=model_text, source=event.source, session_key=current.session_key,
                            session_id=current.session_id)
    native_content = model_text
    if with_image:
        native_content = _image_input(model_text)
        monkeypatch.setattr("agent.image_replay._turn_replay_window", lambda _: 3)
    monkeypatch.setattr(turn, "_native_image_run_message", lambda: native_content)
    monkeypatch.setattr("hermes_cli.plugins.invoke_hook", lambda *args, **kwargs: [])
    monkeypatch.setattr("agent.auxiliary_client.set_runtime_main", lambda *args, **kwargs: None)
    agent = _WireAgent()
    agent.session_id = current.session_id
    tokens = set_session_vars(platform="discord", chat_id=channel_id, session_id=current.session_id, turn_event=event)
    try:
        turn._run_conversation_with_approval(agent, current_history, None, persisted, None)
    finally:
        clear_session_vars(tokens)
    first_wire = agent.wire[-1]["content"]
    row = agent.context.messages[agent.context.current_turn_user_idx]
    assert old.session_id in str(first_wire)
    assert sent["message_id"] in str(first_wire)
    assert "We can start at noon." in str(first_wire)
    assert "The rollout window is Tuesday." not in str(first_wire)
    assert any(message.get("content") == "Times in this session are UTC." for message in agent.wire)
    assert old.session_id not in str(row["content"])
    if with_image:
        assert native_content[1] in first_wire and native_content[1] in row["content"]

    history = [{"role": "user", "content": _durable_content(row["content"]), "api_content": row["api_content"]},
               {"role": "assistant", "content": "Noon works."}]
    agent.run_conversation("An unrelated question", conversation_history=history)
    assert agent.wire[-3]["content"] == first_wire
    assert agent.wire[-1]["content"] == "An unrelated question"
    recalled = session_search(session_id=old.session_id, current_session_id=current.session_id)
    assert "The rollout window is Tuesday." in recalled


def _image_input(text):
    png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMB/6VwmlAAAAAASUVORK5CYII=")
    path = native_inputs_root() / hashlib.sha256(png).hexdigest() / "reply.png"
    path.parent.mkdir(parents=True)
    path.write_bytes(png)
    return [{"type": "text", "text": f"{text}\n\n[Image attached at: {path}]"},
            {"type": "image_url", "image_url": {"url": _file_to_data_url(path)}}]


class _WireAgent(_FakeAgent):
    ephemeral_system_prompt = ""

    def _copy_reasoning_content_for_api(self, _source, _destination):
        pass

    def _should_sanitize_tool_calls(self, _model=None):
        return False

    def run_conversation(self, message, **kwargs):
        self.context = _build(
            self, user_message=message, conversation_history=kwargs.get("conversation_history"),
            persist_user_message=kwargs.get("persist_user_message"),
            summarize_user_message_for_log=str,
        )
        ctx = self.context
        self.wire, _ = build_api_messages(
            self, ctx.messages, current_turn_user_idx=ctx.current_turn_user_idx,
            ext_prefetch_cache=ctx.ext_prefetch_cache, plugin_user_context=ctx.plugin_user_context,
            active_system_prompt=ctx.active_system_prompt, moa_config=None,
        )
        return {}
