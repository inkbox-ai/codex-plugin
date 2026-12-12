import asyncio
import json
from pathlib import Path

import pytest

from inkbox_codex import sessions as sessions_mod
from inkbox_codex.codex_client import CodexAppServerError, CodexTurnResult
from inkbox_codex.config import (
    BridgeConfig,
    channel_hints_path,
    hosted_sms_turn_context_path,
)
from inkbox_codex.sessions import (
    ContactSession,
    _parse_index,
    _Turn,
    list_recent_sessions,
)


@pytest.fixture(autouse=True)
def _isolated_state_dir(tmp_path, monkeypatch):
    # Keep session-state and channel-hint writes off the real home dir.
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))


def make_session(sent, typing=None):
    async def send_fn(chat_id, text, mode, meta):
        sent.append((chat_id, text, mode, dict(meta)))

    typing_fn = None
    if typing is not None:
        async def typing_fn(chat_id, mode, meta):  # noqa: F811
            typing.append((chat_id, mode, dict(meta)))

    cfg = BridgeConfig(permission_timeout_s=2.0, project_dir="/tmp")
    return ContactSession(
        chat_id="contact-1",
        cfg=cfg,
        send_fn=send_fn,
        mcp_server_config={},
        identity_info={"handle": "t", "email": "", "phone": ""},
        typing_fn=typing_fn,
    )


def test_abort_settles_queued_capture_future():
    # A consult/post-call/failure turn waiting in the queue must not hang when
    # the session is aborted (/stop, /clear) — its future settles to "".
    async def scenario():
        session = make_session([])
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        await session._queue.put(_Turn(text="do work", future=fut))

        await session._abort_in_flight()

        assert fut.done()
        assert fut.result() == ""
        assert session._queue.empty()

    asyncio.run(scenario())


def test_stop_command_aborts_queued_detailed_capture():
    async def scenario():
        sent = []
        session = make_session(sent)
        parked_worker = asyncio.create_task(asyncio.sleep(30))
        session._worker = parked_worker
        consult = asyncio.create_task(session.run_consult_detailed("post-call"))
        await asyncio.sleep(0)

        await session.handle_inbound("/stop", "sms", {"to": "+15551112222"})

        result = await asyncio.wait_for(consult, timeout=1)
        assert result.aborted is True
        assert result.mcp_tool_calls == ()
        assert sent[-1][1] == "Stopped."
        parked_worker.cancel()

    asyncio.run(scenario())


def test_clear_command_aborts_queued_detailed_capture():
    async def scenario():
        sent = []
        session = make_session(sent)
        parked_worker = asyncio.create_task(asyncio.sleep(30))
        session._worker = parked_worker
        consult = asyncio.create_task(session.run_consult_detailed("post-call"))
        await asyncio.sleep(0)

        await session.handle_inbound("/clear", "sms", {"to": "+15551112222"})

        result = await asyncio.wait_for(consult, timeout=1)
        assert result.aborted is True
        assert result.mcp_tool_calls == ()
        assert sent[-1][1].startswith("Started a fresh conversation")
        parked_worker.cancel()

    asyncio.run(scenario())


def test_stop_command_aborts_running_detailed_capture():
    async def scenario():
        sent = []
        session = make_session(sent)
        started = asyncio.Event()
        interrupted = asyncio.Event()

        class FakeClient:
            thread_id = "thread-1"

            async def run_detailed(self, _text):
                started.set()
                await interrupted.wait()
                raise CodexAppServerError("turn interrupted")

            async def interrupt(self):
                interrupted.set()

        session._client = FakeClient()
        consult = asyncio.create_task(session.run_consult_detailed("post-call"))
        await asyncio.wait_for(started.wait(), timeout=1)

        await session.handle_inbound("/stop", "sms", {"to": "+15551112222"})

        result = await asyncio.wait_for(consult, timeout=1)
        assert result.aborted is True
        assert result.mcp_tool_calls == ()
        assert sent[-1][1] == "Stopped."

    asyncio.run(scenario())


def test_detailed_capture_binds_private_hosted_sms_context():
    async def scenario():
        session = make_session([])
        seen = {}

        class FakeClient:
            thread_id = "thread-1"

            async def run_detailed(self, _text):
                path = hosted_sms_turn_context_path("contact-1")
                seen["context"] = json.loads(path.read_text())
                seen["mode"] = path.stat().st_mode & 0o777
                return CodexTurnResult(text="", mcp_tool_calls=())

        session._client = FakeClient()
        context = {
            "call_id": "call-1",
            "attempt": 1,
            "remote_phone": "+15551112222",
        }
        await session.run_consult_detailed(
            "post-call",
            hosted_sms_context=context,
        )

        assert seen == {"context": context, "mode": 0o600}
        assert not hosted_sms_turn_context_path("contact-1").exists()

    asyncio.run(scenario())


def test_hosted_sms_context_write_failure_settles_capture_without_running_codex(
    monkeypatch,
):
    async def scenario():
        session = make_session([])
        calls = []

        class FakeClient:
            thread_id = "thread-1"

            async def run_detailed(self, _text):
                calls.append("run")
                return CodexTurnResult(text="", mcp_tool_calls=())

        def fail_context_path(_chat_id):
            raise OSError("state directory unavailable")

        session._client = FakeClient()
        monkeypatch.setattr(
            sessions_mod,
            "hosted_sms_turn_context_path",
            fail_context_path,
        )
        with pytest.raises(OSError, match="state directory unavailable"):
            await asyncio.wait_for(
                session.run_consult_detailed(
                    "post-call",
                    hosted_sms_context={
                        "call_id": "call-1",
                        "attempt": 1,
                        "remote_phone": "+15551112222",
                    },
                ),
                timeout=1,
            )

        assert calls == []

    asyncio.run(scenario())


def test_clear_command_aborts_running_detailed_capture():
    async def scenario():
        sent = []
        session = make_session(sent)
        started = asyncio.Event()
        interrupted = asyncio.Event()

        class FakeClient:
            thread_id = "thread-1"

            async def run_detailed(self, _text):
                started.set()
                await interrupted.wait()
                raise CodexAppServerError("turn interrupted")

            async def interrupt(self):
                interrupted.set()

            async def disconnect(self):
                interrupted.set()

        session._client = FakeClient()
        consult = asyncio.create_task(session.run_consult_detailed("post-call"))
        await asyncio.wait_for(started.wait(), timeout=1)

        await session.handle_inbound("/clear", "sms", {"to": "+15551112222"})

        result = await asyncio.wait_for(consult, timeout=1)
        assert result.aborted is True
        assert result.mcp_tool_calls == ()
        assert sent[-1][1].startswith("Started a fresh conversation")

    asyncio.run(scenario())


def test_new_message_does_not_interrupt_a_running_capture_turn():
    # A capture turn (voice consult, post-call, failure recovery) runs to
    # completion; a new inbound queues behind it instead of interrupting.
    async def scenario():
        session = make_session([])

        class FakeClient:
            def __init__(self):
                self.interrupts = 0

            async def interrupt(self):
                self.interrupts += 1

        fake = FakeClient()
        session._client = fake
        session._turn_active = True
        # A capture turn is mid-flight (future set) — must NOT be interrupted.
        session._current_turn = _Turn(text="consult", future=asyncio.get_running_loop().create_future())
        session._worker = asyncio.create_task(asyncio.sleep(10))

        await session.handle_inbound("hello while busy", "sms", {})

        assert fake.interrupts == 0
        assert session._interrupting is False
        assert session._queue.get_nowait().text.endswith("hello while busy")
        session._worker.cancel()

    asyncio.run(scenario())


def test_rejected_reply_send_spawns_one_recovery_turn():
    # A blocked outbound reply (e.g. carrier spam filter 422) must not surface a
    # generic error — it queues a one-shot recovery turn with the real reason so
    # Codex can rephrase or switch channels.
    async def scenario():
        session = make_session([])

        class Blocked(Exception):
            detail = {"error": "message_blocked_spam_filter", "rule": "crypto_content",
                      "message": "Cryptocurrency price content is restricted."}

        async def boom(_chat_id, _text, _mode, _meta):
            raise Blocked()
        session.send_fn = boom

        # First (normal) turn's reply is rejected → one recovery turn queued.
        await session._deliver_reply(_Turn(text="orig"), "Bitcoin: $63295")
        assert session._queue.qsize() == 1
        recovery = session._queue.get_nowait()
        assert recovery.recovery is True
        assert "Cryptocurrency price content is restricted." in recovery.text
        assert "Bitcoin: $63295" in recovery.text

        # A recovery turn that ALSO fails re-raises (no second recovery → no loop).
        raised = False
        try:
            await session._deliver_reply(_Turn(text="retry", recovery=True), "Bitcoin: $1")
        except Blocked:
            raised = True
        assert raised is True
        assert session._queue.empty()

    asyncio.run(scenario())


def test_pending_escalation_consumes_next_inbound():
    async def scenario():
        sent = []
        session = make_session(sent)
        session.mode = "sms"

        task = asyncio.create_task(
            session._escalate("permission", "ok to run tests?", tool_name="Bash")
        )
        await asyncio.sleep(0.05)  # escalation text goes out, future is pending
        assert sent and sent[0][1].startswith("ok to run tests?\n")
        assert "expires 2 seconds after delivery" in sent[0][1]

        # The human's reply answers the escalation instead of queueing a turn.
        await session.handle_inbound("yes", "sms", {"conversation_id": "c1"})
        assert await task == "yes"
        assert session._queue.empty()

    asyncio.run(scenario())


def test_inkbox_mcp_elicitation_auto_approves_when_trusted():
    async def scenario():
        sent = []
        session = make_session(sent)
        session.cfg.auto_approve_inkbox_tools = True

        result = await session._handle_codex_request(
            "mcpServer/elicitation/request",
            {"message": 'Allow the inkbox MCP server to run tool "inkbox_send_email"?'},
        )

        assert result == {"action": "accept", "content": None}
        assert sent == []
        assert session.pending is None

    asyncio.run(scenario())


def test_non_inkbox_mcp_elicitation_still_prompts():
    async def scenario():
        sent = []
        session = make_session(sent)
        session.cfg.auto_approve_inkbox_tools = True

        task = asyncio.create_task(
            session._handle_codex_request(
                "mcpServer/elicitation/request",
                {"message": 'Allow the github MCP server to run tool "create_issue"?'},
            )
        )
        await asyncio.sleep(0.05)
        assert sent and "github MCP server" in sent[0][1]

        await session.handle_inbound("yes", "sms", {"conversation_id": "c1"})
        assert await task == {"action": "accept", "content": None}

    asyncio.run(scenario())


def test_plain_elicitation_question_still_asks_human():
    async def scenario():
        sent = []
        session = make_session(sent)
        session.cfg.permission_timeout_s = 0.05

        result = await session._handle_codex_request(
            "mcpServer/elicitation/request",
            {"message": "Which account should I use?"},
        )

        assert result == {"action": "cancel", "content": None}
        assert sent and "Which account should I use?" in sent[0][1]

    asyncio.run(scenario())


def test_escalation_timeout_returns_none():
    async def scenario():
        sent = []
        session = make_session(sent)
        session.cfg.permission_timeout_s = 0.05
        result = await session._escalate("permission", "anyone there?")
        assert result is None
        assert session.pending is None

    asyncio.run(scenario())


def test_typing_loop_pings_imessage_only():
    async def scenario():
        typing = []
        session = make_session([], typing)
        session.mode = "imessage"
        session.reply_meta = {"conversation_id": "c1"}

        task = asyncio.create_task(session._typing_loop())
        await asyncio.sleep(0.05)  # first tick fires immediately
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert typing and typing[0] == ("contact-1", "imessage", {"conversation_id": "c1"})

    asyncio.run(scenario())


def test_typing_loop_skips_non_imessage():
    async def scenario():
        typing = []
        session = make_session([], typing)
        session.mode = "sms"  # SMS has no typing indicator

        task = asyncio.create_task(session._typing_loop())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert typing == []

    asyncio.run(scenario())


def test_typing_loop_skips_reaction_policy_without_visible_reply():
    async def scenario():
        typing = []
        session = make_session([], typing)
        session.mode = "imessage"
        session.reply_meta = {"conversation_id": "c1", "typing": False}

        await session._typing_loop()

        assert typing == []

    asyncio.run(scenario())


def test_typing_loop_stops_at_safety_cap(monkeypatch):
    monkeypatch.setattr(sessions_mod, "TYPING_REFRESH_SECONDS", 0.01)
    monkeypatch.setattr(sessions_mod, "TYPING_MAX_SECONDS", 0.025)

    async def scenario():
        typing = []
        session = make_session([], typing)
        session.mode = "imessage"
        session.reply_meta = {"conversation_id": "c1"}

        await asyncio.wait_for(session._typing_loop(), timeout=0.2)

        assert len(typing) == 3

    asyncio.run(scenario())


def test_clear_command_starts_fresh_session():
    async def scenario():
        sent = []
        cleared = []
        session = make_session(sent)
        session.on_clear = lambda chat_id: cleared.append(chat_id)
        session.mode = "imessage"

        class FakeClient:
            def __init__(self):
                self.disconnects = 0

            async def disconnect(self):
                self.disconnects += 1

        fake = FakeClient()
        session._client = fake
        session.resume_session_id = "old-session"
        session.always_allowed.add("Bash")

        await session.handle_inbound("/clear", "imessage", {"conversation_id": "c1"})

        # Resume id forgotten, client torn down, persisted state cleared.
        assert session.resume_session_id is None
        assert session._client is None
        assert fake.disconnects == 1
        assert cleared == ["contact-1"]
        assert session.always_allowed == set()
        # The command is confirmed and never queued as a Codex turn.
        assert session._queue.empty()
        assert "fresh conversation" in sent[-1][1].lower()

    asyncio.run(scenario())


def test_stop_command_interrupts_turn_without_clearing():
    async def scenario():
        sent = []
        session = make_session(sent)

        class FakeClient:
            def __init__(self):
                self.interrupts = 0

            async def interrupt(self):
                self.interrupts += 1

        fake = FakeClient()
        session._client = fake
        session._turn_active = True
        session.resume_session_id = "keep-me"
        session._worker = asyncio.create_task(asyncio.sleep(10))

        await session.handle_inbound("/stop", "imessage", {"conversation_id": "c1"})

        assert fake.interrupts == 1
        assert session._interrupting is True
        # Context is preserved — /stop only halts the current work.
        assert session.resume_session_id == "keep-me"
        assert session._queue.empty()
        assert sent[-1][1] == "Stopped."

        session._worker.cancel()

    asyncio.run(scenario())


def test_stop_command_when_idle():
    async def scenario():
        sent = []
        session = make_session(sent)
        await session.handle_inbound("/stop", "sms", {"conversation_id": "c1"})
        assert sent[-1][1] == "Nothing to stop — I'm idle."
        assert session._queue.empty()

    asyncio.run(scenario())


def test_cancel_is_an_alias_for_stop():
    from inkbox_codex.sessions import _control_command

    assert _control_command("/cancel") == "stop"

    async def scenario():
        sent = []
        session = make_session(sent)
        await session.handle_inbound("/cancel", "sms", {"conversation_id": "c1"})
        assert sent[-1][1] == "Nothing to stop — I'm idle."  # same behavior as /stop
        assert session._queue.empty()

    asyncio.run(scenario())


def test_non_command_is_forwarded_as_a_turn():
    async def scenario():
        sent = []
        session = make_session(sent)
        # A message that merely mentions a slash word is a normal turn.
        await session.handle_inbound("please /clear the cache", "sms", {})
        assert not session._queue.empty()
        assert session._queue.get_nowait().text.endswith("please /clear the cache")
        session._worker.cancel()

    asyncio.run(scenario())


def test_status_command_reports_idle_without_queueing():
    async def scenario():
        sent = []
        session = make_session(sent)
        await session.handle_inbound("/status", "imessage", {"conversation_id": "c1"})
        # Reports state, starts no turn.
        assert "idle" in sent[-1][1].lower()
        assert session._queue.empty()

    asyncio.run(scenario())


def test_status_command_does_not_interrupt_a_running_turn():
    async def scenario():
        sent = []
        session = make_session(sent)

        class FakeClient:
            def __init__(self):
                self.interrupts = 0

            async def interrupt(self):
                self.interrupts += 1

        fake = FakeClient()
        session._client = fake
        session._turn_active = True
        session._worker = asyncio.create_task(asyncio.sleep(10))

        await session.handle_inbound("/status", "imessage", {"conversation_id": "c1"})

        # Read-only: it reports "working" and leaves the turn running.
        assert fake.interrupts == 0
        assert session._interrupting is False
        assert "working" in sent[-1][1].lower()

        session._worker.cancel()

    asyncio.run(scenario())


def test_health_command_reports_gateway_health():
    async def scenario():
        sent = []
        session = make_session(sent)

        async def fake_health():
            return "Inkbox: reachable as agent (iMessage)\nCodex: ready (subscription login)"

        session.health_fn = fake_health
        await session.handle_inbound("/health", "imessage", {"conversation_id": "c1"})
        assert "Inkbox: reachable" in sent[-1][1]
        assert "Codex: ready" in sent[-1][1]
        assert session._queue.empty()  # report only, no Codex turn

    asyncio.run(scenario())


def test_usage_command_reports_codex_usage(monkeypatch):
    # /usage delegates to codex_usage.usage_report (the real subscription fetch).
    import inkbox_codex.codex_usage as cu

    async def scenario():
        sent = []
        session = make_session(sent)
        monkeypatch.setattr(cu, "usage_report", lambda: "Codex usage:\n5-hour session: 12% used")
        await session.handle_inbound("/usage", "imessage", {"conversation_id": "c1"})
        assert "5-hour session: 12% used" in sent[-1][1]
        assert session._queue.empty()  # report only, no Codex turn

    asyncio.run(scenario())


def _write_session_index(base, specs):
    """Write fake Codex session_index.jsonl rows.

    Each spec is (id, thread_name, updated_at_iso).
    """
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    path = base / "session_index.jsonl"
    path.write_text("".join(json.dumps({
        "id": session_id,
        "thread_name": thread_name,
        "updated_at": updated_at,
    }) + "\n" for session_id, thread_name, updated_at in specs))
    return path


def test_list_recent_sessions_orders_excludes_and_summarizes(tmp_path, monkeypatch):
    project = str(tmp_path / "proj")
    base = tmp_path / "cfg"
    monkeypatch.setenv("CODEX_HOME", str(base))

    _write_session_index(
        base,
        [
            ("ccc", "older one", "2026-06-16T10:00:00Z"),
            ("aaa", "[iMessage from +1] fix the auth bug", "2026-06-16T11:00:00Z"),
            ("bbb", "exclude me", "2026-06-16T12:00:00Z"),
            ("ddd", "the real message", "2026-06-16T13:00:00Z"),
        ],
    )

    out = list_recent_sessions(project, exclude_id="bbb")
    # Newest first, excluded id dropped.
    assert [s["id"] for s in out] == ["ddd", "aaa", "ccc"]
    # Channel tag stripped.
    assert out[1]["summary"] == "fix the auth bug"
    assert out[0]["summary"] == "the real message"


def test_parse_index():
    assert _parse_index("2", 3) == 1
    assert _parse_index("#3 please", 3) == 2
    assert _parse_index("0", 3) is None
    assert _parse_index("9", 3) is None
    assert _parse_index("nope", 3) is None


def test_resume_command_with_no_sessions(tmp_path, monkeypatch):
    async def scenario():
        sent = []
        session = make_session(sent)
        session.cfg.project_dir = str(tmp_path / "empty-proj")
        monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cfg"))
        await session.handle_inbound("/resume", "imessage", {"conversation_id": "c1"})
        assert sent[-1][1] == "No other recent conversations to resume."
        assert session._queue.empty()

    asyncio.run(scenario())


def test_resume_command_lists_then_swaps_on_pick(tmp_path, monkeypatch):
    async def scenario():
        project = str(tmp_path / "proj")
        base = tmp_path / "cfg"
        monkeypatch.setenv("CODEX_HOME", str(base))
        _write_session_index(
            base,
            [
                ("older", "the older conversation", "2026-06-16T10:00:00Z"),
                ("newer", "the newer conversation", "2026-06-16T11:00:00Z"),
            ],
        )

        sent = []
        persisted = []
        session = make_session(sent)
        session.cfg.project_dir = project
        session.on_session_id = lambda chat_id, sid: persisted.append((chat_id, sid))

        class FakeClient:
            async def disconnect(self):
                pass

        session._client = FakeClient()

        # /resume sends the numbered menu and parks waiting for a pick.
        await session.handle_inbound("/resume", "imessage", {"conversation_id": "c1"})
        await asyncio.sleep(0.05)
        assert "Recent conversations" in sent[-1][1]
        assert session.pending is not None

        # Picking #2 swaps in the older session and persists it.
        await session.handle_inbound("2", "imessage", {"conversation_id": "c1"})
        await asyncio.sleep(0.05)
        assert session.resume_session_id == "older"
        assert persisted == [("contact-1", "older")]
        assert session._client is None
        assert sent[-1][1] == "Resumed: the older conversation"

    asyncio.run(scenario())


def test_double_text_interrupts_running_turn():
    async def scenario():
        session = make_session([])

        class FakeClient:
            def __init__(self):
                self.interrupts = 0

            async def interrupt(self):
                self.interrupts += 1

        fake = FakeClient()
        session._client = fake
        session._turn_active = True
        # A normal turn is mid-flight (future is None) — that's what makes a new
        # message interrupt it. A capture turn would instead be left to finish.
        session._current_turn = _Turn(text="previous message")
        # Pretend a turn worker is already draining so handle_inbound doesn't
        # spawn a real one (which would touch the fake client).
        session._worker = asyncio.create_task(asyncio.sleep(10))

        await session.handle_inbound("do this instead", "imessage", {"conversation_id": "c1"})

        assert fake.interrupts == 1
        assert session._interrupting is True
        # The new (channel-tagged) message is queued for the worker to pick up.
        assert session._queue.get_nowait().text.endswith("do this instead")

        session._worker.cancel()

    asyncio.run(scenario())


def test_handle_inbound_records_channel_hint(tmp_path, monkeypatch):
    # The tool process resolves outbound-call origination from this file, so
    # every inbound turn must refresh the session's last channel.
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))

    async def scenario():
        session = make_session([])
        session._worker = asyncio.create_task(asyncio.sleep(10))

        await session.handle_inbound("hi", "imessage", {"conversation_id": "c1"})
        hints = json.loads(channel_hints_path().read_text())
        assert hints["contact-1"]["mode"] == "imessage"

        await session.handle_inbound("hi again", "sms", {"conversation_id": "c2"})
        hints = json.loads(channel_hints_path().read_text())
        assert hints["contact-1"]["mode"] == "sms"

        session._worker.cancel()

    asyncio.run(scenario())


def test_double_text_restarts_client_when_interrupt_hangs():
    async def scenario():
        session = make_session([])
        session.cfg.codex_interrupt_timeout_s = 0.01

        class StuckClient:
            def __init__(self):
                self.disconnects = 0

            async def interrupt(self):
                await asyncio.sleep(10)

            async def disconnect(self):
                self.disconnects += 1

        stuck = StuckClient()
        session._client = stuck
        session._turn_active = True
        session._current_turn = _Turn(text="previous message")
        session._worker = asyncio.create_task(asyncio.sleep(10))

        await session.handle_inbound("do this instead", "imessage", {"conversation_id": "c1"})

        assert stuck.disconnects == 1
        assert session._client is None
        assert session._interrupting is True
        assert session._queue.get_nowait().text.endswith("do this instead")

        session._worker.cancel()

    asyncio.run(scenario())


def test_session_stamps_chat_id_into_tool_env():
    # Each session's MCP tool subprocess learns which conversation it serves;
    # the shared config's env must not leak one session's id into another's.
    async def scenario():
        shared = {"env": {"INKBOX_API_KEY": "k"}}
        first = make_session([])
        assert first.mcp_server_config["env"]["INKBOX_CODEX_CHAT_ID"] == "contact-1"

        cfg = BridgeConfig(permission_timeout_s=2.0, project_dir="/tmp")

        async def send_fn(*_a):
            pass

        second = ContactSession(
            chat_id="contact-2",
            cfg=cfg,
            send_fn=send_fn,
            mcp_server_config=shared,
            identity_info={},
        )
        assert second.mcp_server_config["env"]["INKBOX_CODEX_CHAT_ID"] == "contact-2"
        assert second.mcp_server_config["env"]["INKBOX_API_KEY"] == "k"
        # The caller's dict is untouched.
        assert "INKBOX_CODEX_CHAT_ID" not in shared["env"]

    asyncio.run(scenario())


def test_browser_mcp_policy_overrides_saved_autoapprove_without_leaking(monkeypatch):
    created = []

    class Client:
        thread_id = "native-thread"

        def __init__(self, config, **options):
            created.append((config, options))

        async def connect(self, resume):
            return self.thread_id

    monkeypatch.setattr(sessions_mod, "CodexAppServerClient", Client)

    async def scenario():
        browser = make_session([])
        browser.chat_id = "chat:browser"
        browser.cfg.auto_approve_inkbox_tools = True
        browser.mcp_server_config["default_tools_approval_mode"] = "approve"
        await browser._ensure_client()
        assert created[-1][1]["mcp_server_config"]["default_tools_approval_mode"] == "prompt"
        assert browser.mcp_server_config["default_tools_approval_mode"] == "approve"
        channel = make_session([])
        channel.mcp_server_config["default_tools_approval_mode"] = "approve"
        await channel._ensure_client()
        assert created[-1][1]["mcp_server_config"]["default_tools_approval_mode"] == "approve"

    asyncio.run(scenario())


def test_catalog_refresh_waits_for_idle_and_resumes_same_native_thread(monkeypatch):
    connected, disconnected = [], []

    class Client:
        thread_id = "native-thread"
        is_alive = True

        def __init__(self, *args, **kwargs):
            pass

        async def connect(self, resume):
            connected.append(resume)
            return self.thread_id

        async def disconnect(self):
            disconnected.append(self.thread_id)

    monkeypatch.setattr(sessions_mod, "CodexAppServerClient", Client)

    async def scenario():
        session = make_session([])
        old = session._client = Client()
        session._catalog_refreshed_at = sessions_mod.time.monotonic() - 301
        session._turn_active = True
        assert await session._ensure_client() is old
        assert disconnected == []
        session._turn_active = False
        assert await session._ensure_client() is not old
        assert connected == ["native-thread"]
        assert disconnected == ["native-thread"]
        assert await session._ensure_client() is session._client
        assert len(connected) == 1

    asyncio.run(scenario())


def test_codex_turn_timeout_restarts_client():
    async def scenario():
        sent = []
        session = make_session(sent)
        session.cfg.codex_turn_timeout_s = 0.01

        class StuckClient:
            thread_id = "thread-1"

            def __init__(self):
                self.disconnects = 0

            async def run(self, _text):
                await asyncio.sleep(10)

            async def disconnect(self):
                self.disconnects += 1

        stuck = StuckClient()

        async def ensure_client():
            session._client = stuck
            return stuck

        session._ensure_client = ensure_client

        raised = False
        try:
            await session._run_turn(_Turn(text="slow work"))
        except CodexAppServerError as exc:
            raised = True
            assert "did not finish within" in str(exc)

        assert raised is True
        assert stuck.disconnects == 1
        assert session._client is None
        assert session._turn_active is False

    asyncio.run(scenario())


def test_run_external_waits_for_the_turn_outcome():
    async def scenario():
        sent = []
        session = make_session(sent)
        texts = []

        class FakeClient:
            thread_id = "thread-1"
            fail = False

            async def run(self, text, **_options):
                texts.append(text)
                if self.fail:
                    raise CodexAppServerError("turn failed")
                return "done"

        session._client = FakeClient()
        await asyncio.wait_for(session.run_external("work", {"external": True, "source": "billing"}), 5)
        session._client.fail = True
        with pytest.raises(CodexAppServerError, match="turn failed"):
            await asyncio.wait_for(session.run_external("work", {"external": True, "source": "billing"}), 5)
        assert len(texts) == 2 and sent == []

    asyncio.run(scenario())


def test_run_consult_raises_instead_of_returning_failed_turn_text():
    async def scenario():
        sent = []
        session = make_session(sent)

        class FakeClient:
            thread_id = "thread-1"

            async def run(self, text, **_options):
                raise CodexAppServerError("turn failed")

        session._client = FakeClient()
        with pytest.raises(CodexAppServerError, match="turn failed"):
            await asyncio.wait_for(session.run_consult("work", a2a_context={"task_id": "t"}), 5)
        assert sent == []

    asyncio.run(scenario())


def test_run_external_timeout_interrupts_the_running_turn():
    async def scenario():
        session = make_session([])
        released = asyncio.Event()

        class FakeClient:
            thread_id = "thread-1"
            interrupts = 0

            async def run(self, text, **_options):
                await released.wait()
                return ""

            async def interrupt(self):
                FakeClient.interrupts += 1
                released.set()

        session._client = FakeClient()
        with pytest.raises(TimeoutError):
            await session.run_external("work", {"external": True, "source": "billing"}, timeout=0.05)
        await asyncio.wait_for(session._worker, 5)
        assert FakeClient.interrupts == 1 and session._turn_active is False

    asyncio.run(scenario())


def test_run_external_timeout_excludes_queue_wait():
    async def scenario():
        session = make_session([])
        gate = asyncio.Event()
        texts = []

        class FakeClient:
            thread_id = "thread-1"

            async def run(self, text, **_options):
                texts.append(text)
                if len(texts) == 1:
                    await gate.wait()
                return ""

        session._client = FakeClient()
        first = asyncio.create_task(session.run_external("first", {"external": True, "source": "a"}))
        await asyncio.sleep(0)
        second = asyncio.create_task(
            session.run_external("second", {"external": True, "source": "a"}, timeout=0.1))
        await asyncio.sleep(0.3)
        gate.set()
        await asyncio.wait_for(asyncio.gather(first, second), 5)
        assert len(texts) == 2

    asyncio.run(scenario())


def test_run_external_timeout_drops_a_still_queued_turn():
    async def scenario():
        session = make_session([])
        gate = asyncio.Event()
        texts = []

        class FakeClient:
            thread_id = "thread-1"

            async def run(self, text, **_options):
                texts.append(text)
                await gate.wait()
                return ""

        session._client = FakeClient()
        first = asyncio.create_task(session.run_external("first", {"external": True, "source": "a"}))
        await asyncio.sleep(0)
        waiting = asyncio.create_task(session.run_external("second", {"external": True, "source": "a"}))
        await asyncio.sleep(0.05)
        waiting.cancel()
        gate.set()
        await asyncio.wait_for(first, 5)
        await asyncio.wait_for(session._worker, 5)
        assert len(texts) == 1

    asyncio.run(scenario())


REFUSALS = {
    "included_credits_unavailable": (402, "payment required"),
    "included_credits_exhausted": (402, "payment required"),
    "spending_limit_reached": (402, "payment required"),
    "model_capacity_reserved": (429, "model capacity reserved"),
    "customer_model_key_rejected": (401, "model key invalid"),
    "customer_credits_exhausted": (402, "payment required"),
}


def refused_turn(reason):
    from inkbox_codex.codex_client import CodexTurnFailed

    status, label = REFUSALS[reason]
    body = json.dumps({"error": {"code": label.replace(" ", "_"), "reason": reason,
                                 "message": f"{label}: {reason}", "type": "invalid_request_error"}})
    return CodexTurnFailed({
        "message": f"unexpected status {status}: {body}, url: http://127.0.0.1:8080/v1/responses",
        "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": status}},
        "additionalDetails": None,
    })


def failed_reply(error):
    async def scenario():
        sent = []
        session = make_session(sent)

        class Client:
            thread_id = "codex-thread"

            async def run(self, _text):
                raise error

        session._client = Client()
        await session.handle_inbound("Hello", "sms", {"sender": "+15550000001"})
        await session._worker
        return [item[1] for item in sent]

    return asyncio.run(scenario())


@pytest.mark.parametrize("reason", list(REFUSALS))
def test_refused_model_call_sends_the_canonical_reply(reason):
    from inkbox.model_refusals import MODEL_REFUSAL_REPLIES

    assert failed_reply(refused_turn(reason)) == [MODEL_REFUSAL_REPLIES[reason]]


@pytest.mark.parametrize("error", [
    "rate limit",
    "outage",
    "timeout",
])
def test_other_failures_send_the_generic_reply_without_error_text(error):
    from inkbox_codex.codex_client import CodexTurnFailed

    failure = {
        "rate limit": CodexTurnFailed({
            "message": 'exceeded retry limit, last status: 429 Too Many Requests, request id: req-secret-123',
            "codexErrorInfo": {"responseTooManyFailedAttempts": {"httpStatusCode": 429}},
        }),
        "outage": CodexTurnFailed({
            "message": 'unexpected status 503: {"error":{"message":"upstream provider overloaded"}}',
            "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": 503}},
        }),
        "timeout": CodexAppServerError("Codex did not finish within 600s, so I restarted it."),
    }[error]
    replies = failed_reply(failure)
    assert replies == ["Sorry, I hit an error while working on that and had to stop. Try sending it again."]
    assert "req-secret" not in replies[0] and "overloaded" not in replies[0] and "600s" not in replies[0]
