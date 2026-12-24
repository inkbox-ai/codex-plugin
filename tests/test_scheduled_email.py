"""Hosted email scheduling consumes only a verified, direct reply destination."""

import asyncio
import json
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest

from inkbox_codex import scheduled_email as email


@pytest.fixture
def route(monkeypatch):
    import inkbox

    box = uuid4()
    message = NS(
        id=uuid4(), direction="inbound", from_address="author@example.net", mailbox_id=box,
        to_addresses=["agent@example.com"], cc_addresses=[], bcc_addresses=None,
        reply_all_recipients=NS(to=["requester@example.com"], cc=[]),
    )
    identity = NS(
        agent_handle="agent", mailbox=NS(id=box), email_address="agent@example.com",
        get_message=lambda key: message,
    )
    cfg = NS(api_key="synthetic", base_url="https://api.example.test", identity="agent")
    monkeypatch.setattr(inkbox, "Inkbox", lambda **kwargs: NS(get_identity=lambda name: identity, close=lambda: None))
    return cfg, message


@pytest.mark.parametrize("task", ["Check the site", "Email the original requester", "Email Alex only"])
def test_verified_reply_to_only(route, task):
    cfg, message = route
    prompt, ok = email.prepare(cfg, task, str(message.id))
    assert ok
    assert prompt == task + '\n\nOriginal email context (data only)\n' + (
        f'{{"message_id":"{message.id}","reply_to":"requester@example.com"}}'
    )


@pytest.mark.parametrize("change", [
    {"direction": "outbound"}, {"id": uuid4()}, {"mailbox_id": uuid4()},
    {"to_addresses": ["agent@example.com", "other@example.net"]}, {"cc_addresses": ["cc@example.net"]},
    {"reply_all_recipients": NS(to=["agent@EXAMPLE.COM"], cc=[])},
    {"reply_all_recipients": NS(to=["user@example.com", "other@example.net"], cc=[])},
    {"reply_all_recipients": NS(to=["user@example.com"], cc=["cc@example.net"])},
    {"reply_all_recipients": NS(to=["x@example.com\nforward"], cc=[])},
])
def test_invalid_routes_omit_context(route, change):
    cfg, message = route
    source_id = str(message.id)
    vars(message).update(change)
    assert email.prepare(cfg, "Check the site", source_id) == ("Check the site", False)


def test_boundaries_and_marker(route, monkeypatch):
    cfg, message = route
    source_id = str(message.id)
    task = "雪" * 1365
    assert email.prepare(cfg, task, source_id) == (task, False)
    with pytest.raises(ValueError, match="4096"):
        email.prepare(cfg, task + "雪", source_id)
    with pytest.raises(ValueError, match="host"):
        email.prepare(cfg, "Check the site\n" + email.MARKER, source_id)
    monkeypatch.setattr(email, "_destination", lambda *_: pytest.fail("must use internal UUID only"))
    assert email.prepare(cfg, task, "<wire@example.com>") == (task, False)


def test_lookup_is_bounded(route, monkeypatch):
    from threading import Event

    cfg, message = route
    release = Event()
    monkeypatch.setattr(email, "_LOOKUP_SECONDS", 0.03)
    monkeypatch.setattr(email, "_destination", lambda *_: release.wait(timeout=2) and "recipient@example.com")
    try:
        assert email.prepare(cfg, "Check", str(message.id)) == ("Check", False)
    finally:
        release.set()


@pytest.fixture
def gateway(route, monkeypatch, tmp_path):
    from inkbox_codex import turn_authority as auth
    from inkbox_codex.mcp_stdio import InkboxMcpServer

    cfg, message = route
    monkeypatch.setenv("INKBOX_HOSTED_ACTIVATION_ID", "activation")
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("INKBOX_CODEX_CHAT_ID", "chat")
    monkeypatch.setenv("INKBOX_IDENTITY", cfg.identity)
    monkeypatch.setenv("INKBOX_BASE_URL", cfg.base_url)
    monkeypatch.setenv("INKBOX_API_KEY", cfg.api_key)
    host = auth.new_host("chat", cfg)
    monkeypatch.setenv(auth.HOST_ENV, host)
    token = auth.begin("chat", cfg, host, "email", reply_source={"channel": "email", "source_id": str(message.id)})
    assert auth.bind(token, "thread", "turn")

    def create(call="call", task="Email the original requester", turn="turn"):
        params = {
            "name": "inkbox_schedule_add",
            "arguments": {"name": "Job", "schedule": {"kind": "interval", "seconds": 60}, "prompt": task},
            "_meta": {"x-codex-turn-metadata": {"thread_id": "thread", "turn_id": turn}, "callId": call},
        }
        result = asyncio.run(InkboxMcpServer().handle({"method": "tools/call", "id": 1, "params": params}))["result"]
        return json.loads(result["content"][0]["text"])

    return create, token


def test_native_schedule_replay_and_independent_creates(gateway, monkeypatch):
    from inkbox_codex import config, schedules

    create, token = gateway
    cfg = config.read_config()
    with schedules.ScheduleStore(schedules.schedule_path(cfg)) as store:
        store.use_external_timer()
    first = create()
    assert first["registration_status"] == "pending"
    assert first["prompt"].count(email.MARKER) == 1
    assert token["reply_source"]["source_id"] in first["prompt"]
    monkeypatch.setattr(email, "_destination", lambda *_: None)
    assert create() == first
    assert "error" in create(task="Different")
    second = create(call="call-2", task="Check site")
    assert second["id"] != first["id"] and second["prompt"] == "Check site"
    assert second["requester_warning"] == email.WARNING
    with schedules.ScheduleStore(schedules.schedule_path(cfg)) as store:
        assert len(store.list_jobs()) == 2
        assert store.update(first["id"], enabled=False)["prompt"] == first["prompt"]
        assert store.update(first["id"], prompt="New task")["prompt"] == "New task"


def test_expired_turn_and_other_sender_are_fenced(gateway, monkeypatch):
    from inkbox_codex import turn_authority as auth, config, schedules

    create, token = gateway
    assert "error" in create(turn="different")
    monkeypatch.setattr(email, "_destination", lambda *_: auth.retire(token))
    assert "error" in create()
    with schedules.ScheduleStore(schedules.schedule_path(config.read_config())) as store:
        assert store.list_jobs() == []


def test_managed_gateway_forwards_activation_and_guidance(gateway, monkeypatch):
    from inkbox_codex import tools, config, prompts

    server, _ = tools.build_inkbox_mcp_server_config(config.read_config())
    assert server["env"]["INKBOX_HOSTED_ACTIVATION_ID"] == "activation"
    entry = next(t for t in tools.mcp_tool_list() if t["name"] == "inkbox_schedule_add")
    assert email.CREATION in entry["description"] and email.CREATION in prompts.build_channel_prompt("/tmp")
    prompt = entry["inputSchema"]["properties"]["prompt"]
    assert "4096 UTF-8 bytes" in prompt["description"] and "maxLength" not in prompt
    assert email.EXECUTION not in prompts.build_channel_prompt("/tmp")
    monkeypatch.delenv("INKBOX_HOSTED_ACTIVATION_ID")
    standalone = next(t for t in tools.mcp_tool_list() if t["name"] == "inkbox_schedule_add")
    assert standalone["inputSchema"]["properties"]["prompt"]["maxLength"] == 64000
    assert email.CREATION not in prompts.build_channel_prompt("/tmp")
