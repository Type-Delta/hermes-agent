"""Conversation discovery and sends through the registered Discord tool."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from tools import discord_tool
from tools.registry import registry


@pytest.fixture
def discord_request(monkeypatch):
    monkeypatch.setenv("DISCORD_BOT_TOKEN", "test-bot")
    request = Mock()
    monkeypatch.setattr(discord_tool, "_discord_request", request)
    return request


def test_discord_lists_visible_channels_and_active_threads(discord_request):
    responses = {
        "/users/@me/guilds": [{"id": "100", "name": "Community"}],
        "/guilds/100/channels": [
            {"id": "300", "type": 4, "name": "Team"},
            {"id": "302", "type": 0, "name": "Common channel"},
            {"id": "303", "type": 0, "name": "Team channel", "parent_id": "300"},
            {"id": "304", "type": 0, "name": "___hidden___", "flags": 1 << 17},
        ],
        "/guilds/100/threads/active": {"threads": [{"id": "400", "type": 11, "name": "Thread", "parent_id": "302"}]},
    }
    discord_request.side_effect = lambda method, path, token: responses[path]

    guilds = json.loads(registry.dispatch("discord", {"action": "list_guilds"}))
    assert [guild["id"] for guild in guilds["guilds"]] == ["100"]
    channels = json.loads(registry.dispatch("discord", {"action": "list_channels", "guild_id": "100"}))
    assert len(channels["channel_groups"]) == 2
    assert channels["channel_groups"][0]["category"] is None
    assert {channel["id"] for group in channels["channel_groups"] for channel in group["channels"]} == {"302", "303"}
    assert [(thread["id"], thread["parent_id"]) for thread in channels["active_threads"]] == [("400", "302")]


def test_discord_discovers_only_accessible_known_dms(discord_request, monkeypatch, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "channel_directory.json").write_text(json.dumps({"platforms": {"discord": [
        {"id": "301", "name": "Known", "type": "dm"},
        {"id": "302", "name": "Gone", "type": "dm"},
        {"id": "303", "name": "Not a DM", "type": "dm"},
        {"id": "305", "name": "Guild channel", "type": "channel"},
    ]}}), encoding="utf-8")
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    (sessions / "sessions.json").write_text(json.dumps({"session": {"chat_type": "dm", "origin": {
        "platform": "discord", "chat_id": "304", "chat_name": "New DM",
    }}}), encoding="utf-8")

    def request(method, path, token, **kwargs):
        if path == "/channels/302":
            raise discord_tool.DiscordAPIError(403, "Missing Access")
        return {
            "/channels/301": {"id": "301", "type": 1},
            "/channels/303": {"id": "303", "type": 0},
            "/channels/304": {"id": "304", "type": 1},
            "/channels/304/messages": [{"id": "500", "content": "hello"}],
        }[path]

    discord_request.side_effect = request
    result = json.loads(registry.dispatch("discord", {"action": "list_dms"}))
    assert [(dm["id"], dm["name"]) for dm in result["dms"]] == [("301", "Known"), ("304", "New DM")]
    history = json.loads(registry.dispatch("discord", {"action": "fetch_messages", "channel_id": "304"}))
    assert [message["content"] for message in history["messages"]] == ["hello"]


def test_discord_send_uses_outbound_route_and_records_the_posted_thread(monkeypatch, discord_request, tmp_path):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    (tmp_path / "channel_directory.json").write_text(json.dumps({"platforms": {"discord": [
        {"id": "300", "type": "forum", "name": "Forum"},
    ]}}), encoding="utf-8")
    body = json.dumps({"id": "400", "message": {"id": "500"}}).encode()
    response = SimpleNamespace(status=201, content=SimpleNamespace(read=AsyncMock(side_effect=[body, b""])))
    session = MagicMock()
    session.__aenter__.return_value = session
    session.post.return_value.__aenter__.return_value = response
    monkeypatch.setattr("aiohttp.ClientSession", Mock(return_value=session))
    record = Mock()
    monkeypatch.setattr(discord_tool, "record_outbound_message", record)
    args = {"action": "send_message", "channel_id": "300", "message": "Forum post"}

    result = json.loads(registry.dispatch("discord", args))
    assert result["success"] and result["message_id"] == "500"
    assert result["thread_id"] == "400"
    session.post.assert_called_once()
    assert session.post.call_args.args[0].endswith("/channels/300/threads")
    assert session.post.call_args.kwargs["json"]["message"] == {
        "content": "Forum post",
        "allowed_mentions": {"parse": ["users"], "replied_user": True},
    }
    assert session.post.call_args.kwargs["headers"]["Authorization"] == "Bot test-bot"
    record.assert_called_once_with("400", "500")
    discord_request.assert_not_called()

    monkeypatch.setattr("gateway.relay.egress.authorize_relay_target", lambda *args, **kwargs: "Egress refused")
    result = json.loads(registry.dispatch("discord", args))
    assert result["error"] == "Egress refused"
    assert session.post.call_count == record.call_count == 1


@pytest.mark.parametrize("args", [
    {"channel_id": "slack:300"},
    {"message": "mEdıA:~/example.txt"},
    {"message": "[[as_document]]"},
    {"message": " "},
    {"message": "x" * 2001},
])
def test_discord_send_rejects_non_text_or_non_discord_targets(args, monkeypatch, discord_request):
    send = Mock()
    monkeypatch.setattr(discord_tool, "send_message_tool", send)
    params = {"action": "send_message", "channel_id": "300", "message": "Hello", **args}

    assert "error" in json.loads(registry.dispatch("discord", params))
    send.assert_not_called()
    discord_request.assert_not_called()
