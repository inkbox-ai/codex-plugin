import asyncio
import json
import threading
import types

import pytest

from inkbox_codex import gateway as gateway_mod
from inkbox_codex import tools as tools_mod
from inkbox_codex.a2a_progress_gate import (
    a2a_progress_fence_owner,
    acquire_a2a_progress_gate,
    fence_a2a_progress,
    release_a2a_progress_gate,
)
from inkbox_codex.config import BridgeConfig
from inkbox_codex.gateway import InkboxGateway


@pytest.fixture(autouse=True)
def fake_web(monkeypatch, tmp_path):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(
        gateway_mod,
        "web",
        types.SimpleNamespace(
            json_response=lambda payload, status=200: types.SimpleNamespace(
                status=status,
                text=json.dumps(payload),
            )
        ),
    )


class _Session:
    def __init__(self):
        self.calls = []
        self.inbound = []

    async def run_consult(
        self,
        prompt,
        *,
        a2a_context=None,
        activity_handler=None,
    ):
        self.calls.append((prompt, dict(a2a_context or {})))
        return "Completed."

    async def handle_inbound(self, prompt, mode, meta):
        self.inbound.append((prompt, mode, meta))


class _Sessions:
    def __init__(self):
        self.session = _Session()
        self.keys = []

    def get(self, key):
        self.keys.append(key)
        return self.session


def _gateway(tmp_path):
    gateway = object.__new__(InkboxGateway)
    gateway._managed_control = None
    gateway._a2a_registry_path = tmp_path / "a2a.json"
    gateway._a2a_jobs = {}
    gateway._a2a_progress_jobs = {}
    gateway._a2a_progress_stop_events = {}
    gateway._a2a_admission_tasks = set()
    gateway._a2a_canceled_messages = {}
    gateway._a2a_ingest_lock = asyncio.Lock()
    gateway._a2a_closing = False
    gateway._a2a_identifiers = {}
    gateway.cfg = BridgeConfig(a2a_progress_interval_seconds=0)
    task = types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state="submitted",
        caller=types.SimpleNamespace(
            identity_id="caller-1",
            organization_id="org-1",
            handle="caller",
        ),
        messages=[types.SimpleNamespace(
            role="ROLE_CALLER",
            message_id="message-1",
            parts=[{"text": "Investigate."}],
        )],
    )
    gateway._identity = types.SimpleNamespace(
        id="identity-1",
        a2a_task=lambda _task_id: task,
        a2a_reply=lambda task_id, **kwargs: gateway.replies.append(
            (task_id, kwargs)
        ),
    )
    gateway.replies = []
    gateway.sessions = _Sessions()
    return gateway


def _event():
    return {
        "id": "evt-1",
        "event_type": "a2a.task.created",
        "data": {
            "task_id": "task-1",
            "context_id": "context-1",
            "message_id": "message-1",
            "caller": {
                "identity_id": "caller-1",
                "organization_id": "org-1",
                "handle": "caller",
            },
            "parts": [{"text": "Investigate."}],
        },
    }


def test_a2a_gateway_persists_dedupes_and_completes(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)

    async def scenario():
        first = await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])
        second = await gateway._on_a2a_event(_event())
        return first, second

    first, second = asyncio.run(scenario())
    registry = json.loads(gateway._a2a_registry_path.read_text())

    assert first.status == 200
    assert json.loads(second.text)["deduped"] is True
    assert registry["task-1:message-1"]["state"] == "finalized"
    assert gateway.sessions.keys[0] == "a2a:identity-1:context-1"
    assert gateway.replies == [
        (
            "task-1",
            {
                "intent": "progress",
                "text": (
                    "Task task-1 received. Work is queued and starting. "
                    "Periodic progress updates are disabled."
                ),
            },
        ),
        ("task-1", {"intent": "complete", "text": "Completed."})
    ]


class _FailingSession(_Session):
    async def run_consult(self, prompt, *, a2a_context=None, activity_handler=None):
        self.calls.append((prompt, dict(a2a_context or {})))
        raise RuntimeError("Synthetic model failure detail")


def test_a2a_failed_turn_fails_task_with_generic_reason(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    gateway.sessions.session = _FailingSession()

    async def scenario():
        await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())
    registry = json.loads(gateway._a2a_registry_path.read_text())

    assert registry["task-1:message-1"]["state"] == "finalized"
    assert gateway.replies[-1] == (
        "task-1",
        {"intent": "fail", "text": gateway_mod.A2A_TURN_FAILED_REASON},
    )
    assert "Synthetic model failure" not in json.dumps(gateway.replies)


def test_a2a_failed_turn_after_attempted_outcome_is_not_failed_again(
    tmp_path, monkeypatch
):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)

    class Session(_Session):
        async def run_consult(self, prompt, *, a2a_context=None, activity_handler=None):
            gate = acquire_a2a_progress_gate("task-1")
            try:
                fence_a2a_progress("task-1", "message-1")
            finally:
                release_a2a_progress_gate(gate)
            raise RuntimeError("explicit outcome delivery was not confirmed")

    gateway.sessions.session = Session()

    async def scenario():
        await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())
    registry = json.loads(gateway._a2a_registry_path.read_text())

    assert [kwargs["intent"] for _task_id, kwargs in gateway.replies] == ["progress"]
    assert registry["task-1:message-1"]["state"] == "running"


def test_a2a_failed_turn_retries_transient_read_error(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    monkeypatch.setattr(gateway_mod, "A2A_FAIL_RETRY_DELAYS", (0.0, 0.0))
    gateway = _gateway(tmp_path)
    task = gateway._identity.a2a_task("task-1")
    reads = []

    def flaky_read(_task_id):
        reads.append(_task_id)
        if len(reads) == 1:
            raise RuntimeError("transient read error")
        return task

    class Session(_FailingSession):
        async def run_consult(self, prompt, *, a2a_context=None, activity_handler=None):
            gateway._identity.a2a_task = flaky_read
            return await super().run_consult(prompt, a2a_context=a2a_context)

    gateway.sessions.session = Session()

    async def scenario():
        await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())
    registry = json.loads(gateway._a2a_registry_path.read_text())

    assert gateway.replies[-1] == (
        "task-1",
        {"intent": "fail", "text": gateway_mod.A2A_TURN_FAILED_REASON},
    )
    assert registry["task-1:message-1"]["state"] == "finalized"
    assert a2a_progress_fence_owner("task-1") == "message-1"


def test_a2a_unsent_failure_leaves_task_retryable(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    monkeypatch.setattr(gateway_mod, "A2A_FAIL_RETRY_DELAYS", (0.0, 0.0))
    gateway = _gateway(tmp_path)
    attempts = []
    record_reply = gateway._identity.a2a_reply

    def reply(task_id, **kwargs):
        if kwargs["intent"] == "fail":
            attempts.append(task_id)
            raise RuntimeError("send failed")
        return record_reply(task_id, **kwargs)

    gateway._identity.a2a_reply = reply
    gateway.sessions.session = _FailingSession()

    async def scenario():
        await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())
    registry = json.loads(gateway._a2a_registry_path.read_text())

    assert len(attempts) == 3
    assert a2a_progress_fence_owner("task-1") == ""
    assert registry["task-1:message-1"]["state"] == "running"


def test_a2a_failed_turn_rechecks_fence_under_gate(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    gateway.sessions.session = _FailingSession()
    acquire = gateway._acquire_a2a_progress_gate

    async def acquire_after_tool_outcome(task_id):
        # The tool process fences this message while the gateway waits for the gate.
        gate = acquire_a2a_progress_gate(task_id)
        try:
            fence_a2a_progress(task_id, "message-1")
        finally:
            release_a2a_progress_gate(gate)
        return await acquire(task_id)

    async def scenario():
        await gateway._on_a2a_event(_event())
        gateway._acquire_a2a_progress_gate = acquire_after_tool_outcome
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())

    assert [kwargs["intent"] for _task_id, kwargs in gateway.replies] == ["progress"]


def test_a2a_receipt_reports_default_three_minute_frequency(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 180

    async def scenario():
        await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())

    receipt = gateway.replies[0][1]["text"]
    assert receipt.endswith("Expect progress updates about every 3 minutes.")


def test_a2a_acknowledgement_failure_is_retried_without_duplicate_work(
    tmp_path,
    monkeypatch,
):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    attempts = 0

    def reply(task_id, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary delivery failure")
        gateway.replies.append((task_id, kwargs))

    gateway._identity.a2a_reply = reply

    async def scenario():
        first = await gateway._on_a2a_event(_event())
        second = await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])
        return first, second

    first, second = asyncio.run(scenario())

    assert first.status == 503
    assert second.status == 200
    assert json.loads(second.text)["deduped"] is True
    assert gateway.sessions.session.calls == [
        (
            "[inkbox:a2a_task caller=@caller caller_org=org-1]\nInvestigate.",
            {
                "task_id": "task-1",
                "message_id": "message-1",
                "context_id": "context-1",
                "reply_intent_committed": False,
            },
        )
    ]


@pytest.mark.parametrize(
    "stopped_state",
    [
        "completed",
        "failed",
        "canceled",
        "rejected",
        "input_required",
        "auth_required",
    ],
)
def test_stale_stopped_a2a_webhook_never_tracks_model(
    tmp_path,
    stopped_state,
):
    gateway = _gateway(tmp_path)
    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state=stopped_state,
        messages=[types.SimpleNamespace(
            role="ROLE_CALLER",
            message_id="message-1",
            parts=[{"text": "Investigate."}],
        )],
    )
    tracked = []
    gateway._track_a2a_job = lambda *args: tracked.append(args)

    response = asyncio.run(gateway._on_a2a_event(_event()))

    assert response.status == 200
    assert json.loads(response.text)["stopped"] == stopped_state
    assert tracked == []
    assert gateway.sessions.session.calls == []
    assert not gateway._a2a_registry_path.exists()


def test_a2a_caller_cannot_spoof_delivered_receipt(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    receipt = (
        "Task task-1 received. Work is queued and starting. "
        "Periodic progress updates are disabled."
    )
    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state="submitted",
        messages=[types.SimpleNamespace(
            role="caller",
            message_id="message-1",
            parts=[{"text": receipt}],
        )],
    )

    async def scenario():
        await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())

    assert gateway.replies[0] == (
        "task-1",
        {"intent": "progress", "text": receipt},
    )


def test_a2a_acknowledgement_accepts_raw_agent_role(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    data = _event()["data"]
    receipt = (
        "Task task-1 received. Work is queued and starting. "
        "Periodic progress updates are disabled."
    )
    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        state="submitted",
        messages=[types.SimpleNamespace(
            role="ROLE_AGENT",
            parts=[{"text": receipt}],
        )],
    )
    gateway._write_a2a_registry("task-1:message-1", data, "queued")

    asyncio.run(gateway._acknowledge_a2a_task(
        "task-1:message-1",
        data,
    ))

    assert gateway.replies == []


def test_a2a_progress_is_durable_nonterminal_and_not_duplicated(
    tmp_path,
    monkeypatch,
):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    async def summary(*_args, **_kwargs):
        return "I'm checking the requested data."

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    monkeypatch.setattr(gateway_mod, "build_progress_update", summary)
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    gateway._a2a_identifiers["task-1"] = ["run_sql_query"]
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
    )

    keep_running = asyncio.run(
        gateway._emit_a2a_progress(
            "task-1",
            "task-1:message-1",
            _event()["data"],
        )
    )
    registry = json.loads(gateway._a2a_registry_path.read_text())
    progress_entry = registry["task-1:message-1"]["progress"]

    assert keep_running is True
    assert gateway.replies[-1][1]["intent"] == "progress"
    assert "complete" not in gateway.replies[-1][1]["text"].lower()
    assert progress_entry["delivered_count"] == 1
    assert "pending" not in progress_entry

    delivered = gateway.replies[-1][1]["text"]
    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        state="working",
        messages=[types.SimpleNamespace(
            role="ROLE_AGENT",
            parts=[{"text": delivered}],
        )],
    )
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_text=delivered,
    )
    before = len(gateway.replies)
    asyncio.run(
        gateway._emit_a2a_progress(
            "task-1",
            "task-1:message-1",
            _event()["data"],
        )
    )
    assert len(gateway.replies) == before


def test_a2a_caller_cannot_spoof_pending_progress_delivery(
    tmp_path,
    monkeypatch,
):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    update = "I'm validating the work. (60s elapsed)"
    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        state="working",
        messages=[types.SimpleNamespace(
            role="caller",
            parts=[{"text": update}],
        )],
    )
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
        progress_text=update,
    )

    asyncio.run(gateway._emit_a2a_progress(
        "task-1",
        "task-1:message-1",
        _event()["data"],
    ))

    assert gateway.replies == [(
        "task-1",
        {"intent": "progress", "text": update},
    )]


def test_a2a_identifier_buffer_is_normalized_bounded_and_deduplicated(tmp_path):
    gateway = _gateway(tmp_path)

    gateway._observe_a2a_identifier("task-1", "commandExecution", "")
    gateway._observe_a2a_identifier("task-1", "commandExecution", "")
    for index in range(9):
        gateway._observe_a2a_identifier("task-1", "mcpToolCall", f"Tool {index}")

    assert gateway._a2a_identifiers["task-1"] == [
        f"tool_{index}" for index in range(1, 9)
    ]


def test_a2a_progress_elapsed_time_continues_across_caller_follow_up(tmp_path):
    gateway = _gateway(tmp_path)
    first = _event()["data"]
    gateway._write_a2a_registry(
        "task-1:message-1",
        first,
        "running",
        progress_started=True,
    )
    first_registry = json.loads(gateway._a2a_registry_path.read_text())
    started_at = first_registry["task-1:message-1"]["progress"]["started_at"]

    follow_up = dict(first)
    follow_up["message_id"] = "message-2"
    gateway._write_a2a_registry(
        "task-1:message-2",
        follow_up,
        "running",
        progress_started=True,
    )
    registry = json.loads(gateway._a2a_registry_path.read_text())

    assert registry["task-1:message-2"]["progress"]["started_at"] == started_at


def test_a2a_progress_pending_moves_to_follow_up_without_duplication(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    gateway = _gateway(tmp_path)
    first = _event()["data"]
    update = "I'm validating the work. (59s elapsed)"
    gateway._write_a2a_registry(
        "task-1:message-1",
        first,
        "running",
        progress_started=True,
        progress_text=update,
    )
    follow_up = dict(first)
    follow_up["message_id"] = "message-2"
    gateway._write_a2a_registry(
        "task-1:message-2",
        follow_up,
        "running",
        progress_started=True,
    )
    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        state="working",
        messages=[types.SimpleNamespace(
            role="ROLE_AGENT",
            parts=[{"text": update}],
        )],
    )
    original_emit = gateway._emit_a2a_progress

    async def no_sleep(_delay):
        pytest.fail("inherited pending progress must reconcile before sleeping")

    async def reconcile_once(*args):
        result = await original_emit(*args)
        assert result is True
        return False

    gateway._emit_a2a_progress = reconcile_once
    monkeypatch.setattr(gateway_mod.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(
        gateway_mod,
        "build_progress_update",
        lambda *_args, **_kwargs: pytest.fail(
            "inherited pending text must not be regenerated"
        ),
    )

    asyncio.run(gateway._run_a2a_progress(
        "task-1",
        "task-1:message-2",
        follow_up,
    ))

    registry = json.loads(gateway._a2a_registry_path.read_text())
    progress = registry["task-1:message-2"]["progress"]
    assert progress["delivered_count"] == 1
    assert progress["last_delivered_text"] == update
    assert "pending" not in progress


def test_a2a_progress_runner_preserves_restart_phase(monkeypatch, tmp_path):
    now = 1_000.0
    monkeypatch.setattr(gateway_mod.time, "time", lambda: now)
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
    )
    now = 1_059.0
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def stop_after_one(*_args):
        return False

    monkeypatch.setattr(gateway_mod.asyncio, "sleep", fake_sleep)
    gateway._emit_a2a_progress = stop_after_one

    asyncio.run(gateway._run_a2a_progress(
        "task-1",
        "task-1:message-1",
        _event()["data"],
    ))

    assert sleeps == [1]


def test_a2a_progress_runner_preserves_follow_up_phase(monkeypatch, tmp_path):
    now = 2_000.0
    monkeypatch.setattr(gateway_mod.time, "time", lambda: now)
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
    )
    now = 2_059.0
    follow_up = dict(_event()["data"])
    follow_up["message_id"] = "message-2"
    gateway._write_a2a_registry(
        "task-1:message-2",
        follow_up,
        "running",
        progress_started=True,
    )
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    async def stop_after_one(*_args):
        return False

    monkeypatch.setattr(gateway_mod.asyncio, "sleep", fake_sleep)
    gateway._emit_a2a_progress = stop_after_one

    asyncio.run(gateway._run_a2a_progress(
        "task-1",
        "task-1:message-2",
        follow_up,
    ))

    assert sleeps == [1]


def test_a2a_progress_runner_retries_pending_delivery_immediately(
    monkeypatch,
    tmp_path,
):
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
        progress_text="I'm validating the work. (59s elapsed)",
    )

    async def unexpected_sleep(_delay):
        pytest.fail("a pending delivery must be retried before sleeping")

    async def stop_after_one(*_args):
        return False

    monkeypatch.setattr(gateway_mod.asyncio, "sleep", unexpected_sleep)
    gateway._emit_a2a_progress = stop_after_one

    asyncio.run(gateway._run_a2a_progress(
        "task-1",
        "task-1:message-1",
        _event()["data"],
    ))


def test_a2a_progress_runner_retries_active_delivery_after_five_seconds(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
    )
    reply_attempts = 0

    def reply(task_id, **kwargs):
        nonlocal reply_attempts
        reply_attempts += 1
        if reply_attempts == 1:
            raise OSError("delivery unavailable")
        gateway.replies.append((task_id, kwargs))

    gateway._identity.a2a_reply = reply
    summary_calls = 0

    async def summary(*_args, **_kwargs):
        nonlocal summary_calls
        summary_calls += 1
        return "I'm validating the work."

    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(gateway_mod, "build_progress_update", summary)
    monkeypatch.setattr(gateway_mod.asyncio, "sleep", fake_sleep)
    original_emit = gateway._emit_a2a_progress

    async def stop_after_retry(*args):
        result = await original_emit(*args)
        return False if reply_attempts == 2 else result

    gateway._emit_a2a_progress = stop_after_retry

    asyncio.run(gateway._run_a2a_progress(
        "task-1",
        "task-1:message-1",
        _event()["data"],
    ))

    assert sleeps[0] == pytest.approx(60, abs=0.1)
    assert sleeps[1:] == [5]
    assert summary_calls == 1
    assert reply_attempts == 2


def test_a2a_terminal_tool_waits_for_inflight_progress(monkeypatch, tmp_path):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    gateway = _gateway(tmp_path)
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
    )
    progress_entered = asyncio.Event()
    release_progress = asyncio.Event()
    terminal_replies = []

    async def paused_summary(*_args, **_kwargs):
        progress_entered.set()
        await release_progress.wait()
        return "I'm validating the work."

    class Identity:
        def a2a_reply(self, task_id, **kwargs):
            terminal_replies.append((task_id, kwargs))
            return {"id": task_id, "state": kwargs["intent"]}

    client = types.SimpleNamespace(
        get_identity=lambda _handle: Identity(),
    )
    monkeypatch.setattr(gateway_mod, "build_progress_update", paused_summary)

    async def scenario():
        token = tools_mod.A2A_TURN_CONTEXT.set({
            "task_id": "task-1",
            "message_id": "message-1",
            "context_id": "context-1",
            "reply_intent_committed": False,
        })
        try:
            progress_task = asyncio.create_task(gateway._emit_a2a_progress(
                "task-1",
                "task-1:message-1",
                _event()["data"],
            ))
            await progress_entered.wait()
            terminal_task = asyncio.create_task(tools_mod.call_inkbox_tool(
                client,
                "agent",
                "inkbox_a2a_complete",
                {"text": "Done."},
            ))
            await asyncio.sleep(0.05)
            assert terminal_replies == []
            release_progress.set()
            await progress_task
            await terminal_task
        finally:
            tools_mod.A2A_TURN_CONTEXT.reset(token)

    asyncio.run(scenario())

    assert gateway.replies[-1][1]["intent"] == "progress"
    assert terminal_replies == [(
        "task-1",
        {"intent": "complete", "text": "Done."},
    )]


def test_a2a_progress_gate_wait_is_cancellation_safe(monkeypatch, tmp_path):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    gateway = _gateway(tmp_path)
    held = acquire_a2a_progress_gate("task-1")

    async def scenario():
        blocked = asyncio.create_task(gateway._emit_a2a_progress(
            "task-1",
            "task-1:message-1",
            _event()["data"],
        ))
        await asyncio.sleep(0.01)
        blocked.cancel()
        with pytest.raises(asyncio.CancelledError):
            await blocked

    try:
        asyncio.run(scenario())
    finally:
        release_a2a_progress_gate(held)

    available = acquire_a2a_progress_gate("task-1")
    release_a2a_progress_gate(available)


def test_a2a_terminal_failure_keeps_progress_fenced(monkeypatch, tmp_path):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    gateway = _gateway(tmp_path)
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
    )

    class Identity:
        def a2a_reply(self, *_args, **_kwargs):
            raise OSError("ambiguous delivery")

    client = types.SimpleNamespace(get_identity=lambda _handle: Identity())

    async def scenario():
        token = tools_mod.A2A_TURN_CONTEXT.set({
            "task_id": "task-1",
            "message_id": "message-1",
            "context_id": "context-1",
            "reply_intent_committed": False,
        })
        try:
            result = await tools_mod.call_inkbox_tool(
                client,
                "agent",
                "inkbox_a2a_fail",
                {"reason": "Cannot continue."},
            )
        finally:
            tools_mod.A2A_TURN_CONTEXT.reset(token)
        keep_running = await gateway._emit_a2a_progress(
            "task-1",
            "task-1:message-1",
            _event()["data"],
        )
        return result, keep_running

    result, keep_running = asyncio.run(scenario())

    assert "ambiguous delivery" in result["content"][0]["text"]
    assert keep_running is False
    assert gateway.replies == []


def test_a2a_ask_caller_follow_up_reacquires_progress(monkeypatch, tmp_path):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    first = _event()["data"]
    gateway._write_a2a_registry(
        "task-1:message-1",
        first,
        "finalized",
        progress_started=True,
        preserve_progress_pending=True,
    )
    gate = acquire_a2a_progress_gate("task-1")
    try:
        fence_a2a_progress("task-1", "message-1")
    finally:
        release_a2a_progress_gate(gate)
    follow_up = dict(first)
    follow_up["message_id"] = "message-2"

    async def scenario():
        await gateway._start_a2a_progress(
            "task-1",
            "task-1:message-2",
            follow_up,
        )
        await gateway._stop_a2a_progress("task-1", "task-1:message-2")
        return await gateway._emit_a2a_progress(
            "task-1",
            "task-1:message-2",
            follow_up,
        )

    assert asyncio.run(scenario()) is True
    assert gateway.replies[-1][1]["intent"] == "progress"


def test_a2a_same_key_restart_with_older_sibling_keeps_fence(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    first = _event()["data"]
    second = dict(first)
    second["message_id"] = "message-2"
    gateway._write_a2a_registry(
        "task-1:message-1",
        first,
        "finalized",
        progress_started=True,
    )
    gateway._write_a2a_registry(
        "task-1:message-2",
        second,
        "running",
        progress_started=True,
    )
    gate = acquire_a2a_progress_gate("task-1")
    try:
        fence_a2a_progress("task-1", "message-2")
    finally:
        release_a2a_progress_gate(gate)

    async def scenario():
        await gateway._start_a2a_progress(
            "task-1",
            "task-1:message-2",
            second,
        )
        await gateway._stop_a2a_progress("task-1", "task-1:message-2")
        return await gateway._emit_a2a_progress(
            "task-1",
            "task-1:message-2",
            second,
        )

    assert asyncio.run(scenario()) is False
    assert gateway.replies == []


def test_a2a_restart_does_not_track_outcome_fenced_message(
    monkeypatch,
    tmp_path,
):
    gateway = _gateway(tmp_path)
    data = _event()["data"]
    gateway._write_a2a_registry(
        "task-1:message-1",
        data,
        "running",
    )
    gate = acquire_a2a_progress_gate("task-1")
    try:
        fence_a2a_progress("task-1", "message-1")
    finally:
        release_a2a_progress_gate(gate)
    authoritative = types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state="working",
        messages=[types.SimpleNamespace(
            role="ROLE_CALLER",
            message_id="message-1",
            parts=[{"text": "Investigate."}],
        )],
    )
    gateway._identity.a2a_task = lambda _task_id: authoritative
    gateway._identity.iter_a2a_tasks = lambda **_kwargs: iter(())
    tracked = []
    gateway._track_a2a_job = lambda *args: tracked.append(args)

    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)

    async def scenario():
        await gateway._catch_up_a2a_tasks()
        await gateway._on_a2a_event(_event())
        follow_up = _event()
        follow_up["event_type"] = "a2a.task.message"
        follow_up["data"] = dict(follow_up["data"])
        follow_up["data"]["message_id"] = "message-2"
        authoritative.messages = [types.SimpleNamespace(
            role="ROLE_CALLER",
            message_id="message-2",
            parts=[{"text": "Continue."}],
        )]
        await gateway._on_a2a_event(follow_up)

    asyncio.run(scenario())

    assert len(tracked) == 1
    assert tracked[0][1] == "task-1:message-2"


def test_a2a_progress_update_does_not_wake_requester_session(tmp_path):
    gateway = _gateway(tmp_path)
    event = _event()
    event["event_type"] = "a2a.sent_task.updated"
    event["data"]["state"] = "working"
    event["data"]["parts"] = [{"text": "Still working."}]

    asyncio.run(gateway._on_a2a_event(event))

    assert gateway.sessions.keys == []
    assert gateway.sessions.session.inbound == []


def test_a2a_terminal_update_still_wakes_requester_session(
    tmp_path,
    monkeypatch,
):
    gateway = _gateway(tmp_path)
    monkeypatch.setattr(
        gateway_mod,
        "find_a2a_delegation",
        lambda _task_id: {
            "session_key": "contact-1",
            "card_url": "https://target.example/card",
        },
    )
    event = _event()
    event["event_type"] = "a2a.sent_task.updated"
    event["data"]["state"] = "completed"
    event["data"]["parts"] = [{"text": "Finished."}]

    asyncio.run(gateway._on_a2a_event(event))

    assert gateway.sessions.keys == ["contact-1"]
    assert "state=completed" in gateway.sessions.session.inbound[0][0]


def test_a2a_cancel_stops_progress_child(tmp_path):
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    event = _event()
    event["event_type"] = "a2a.task.canceled"

    async def scenario():
        stop_event = asyncio.Event()
        child = asyncio.create_task(stop_event.wait())
        gateway._a2a_progress_jobs["task-1"] = (
            "task-1:message-1",
            child,
        )
        gateway._a2a_progress_stop_events["task-1"] = stop_event
        gateway._a2a_identifiers["task-1"] = ["command_execution"]
        await gateway._on_a2a_event(event)
        return child

    child = asyncio.run(scenario())

    assert child.done() and not child.cancelled()
    assert gateway._a2a_progress_jobs == {}
    assert gateway._a2a_identifiers == {}


def test_a2a_cancel_drains_all_same_task_jobs_before_return(tmp_path):
    gateway = _gateway(tmp_path)
    event = _event()
    event["event_type"] = "a2a.task.canceled"
    canceled = asyncio.Event()
    release = asyncio.Event()
    effects = []

    async def cancellation_insensitive_worker():
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            canceled.set()
            await release.wait()
        effects.append("old-worker-finished")

    async def scenario():
        old_job = asyncio.create_task(cancellation_insensitive_worker())
        gateway._a2a_jobs["task-1"] = {old_job}
        cancellation = asyncio.create_task(gateway._on_a2a_event(event))
        await canceled.wait()
        assert not cancellation.done()
        new_job = asyncio.create_task(asyncio.sleep(60))
        gateway._a2a_jobs["task-1"].add(new_job)
        release.set()
        await cancellation
        effects_at_return = list(effects)
        await asyncio.sleep(0.05)
        return effects_at_return, new_job

    effects_at_return, new_job = asyncio.run(scenario())

    assert effects_at_return == ["old-worker-finished"]
    assert effects == effects_at_return
    assert new_job.cancelled()
    assert gateway._a2a_jobs == {}


def test_a2a_cancel_serializes_blocked_admission_and_worker_drain(tmp_path):
    gateway = _gateway(tmp_path)
    lookup_entered = threading.Event()
    lookup_release = threading.Event()
    worker_started = asyncio.Event()
    worker_canceled = asyncio.Event()
    worker_release = asyncio.Event()
    effects = []
    tracked = []

    def task(_task_id):
        lookup_entered.set()
        lookup_release.wait(timeout=5)
        return types.SimpleNamespace(
            id="task-1",
            context_id="context-1",
            state="working",
            messages=[types.SimpleNamespace(
                role="ROLE_CALLER",
                message_id="message-1",
                parts=[{"text": "Investigate."}],
            )],
        )

    gateway._identity.a2a_task = task

    async def worker():
        worker_started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            worker_canceled.set()
            await worker_release.wait()
        effects.append("worker-finished")

    async def scenario():
        worker_job = asyncio.create_task(worker())
        await worker_started.wait()

        def track(task_id, _registry_key, _data):
            tracked.append(task_id)
            gateway._a2a_jobs.setdefault(task_id, set()).add(worker_job)

        gateway._track_a2a_job = track
        webhook = asyncio.create_task(gateway._on_a2a_event(_event()))
        while not lookup_entered.is_set():
            await asyncio.sleep(0.01)
        canceled_event = _event()
        canceled_event["event_type"] = "a2a.task.canceled"
        cancellation = asyncio.create_task(gateway._on_a2a_event(canceled_event))
        await asyncio.sleep(0.05)
        assert not cancellation.done()
        lookup_release.set()
        await webhook
        await worker_canceled.wait()
        assert not cancellation.done()
        worker_release.set()
        await cancellation
        effects_at_return = list(effects)
        replay = await gateway._on_a2a_event(_event())
        await asyncio.sleep(0.05)
        return effects_at_return, replay

    effects_at_return, replay = asyncio.run(scenario())

    assert effects_at_return == ["worker-finished"]
    assert effects == effects_at_return
    assert tracked == ["task-1"]
    assert json.loads(replay.text)["deduped"] is True
    assert gateway._a2a_jobs == {}


def test_a2a_cancel_tombstone_allows_only_genuine_later_caller_message(tmp_path):
    gateway = _gateway(tmp_path)
    current = {
        "state": "canceled",
        "task_id": "task-1",
        "context_id": "context-1",
        "role": "ROLE_CALLER",
        "message_id": "message-1",
    }
    tracked = []

    def task(_task_id):
        return types.SimpleNamespace(
            state=current["state"],
            id=current["task_id"],
            context_id=current["context_id"],
            messages=[
                types.SimpleNamespace(
                    role=current["role"],
                    message_id=current["message_id"],
                    parts=[{"text": "Continue."}],
                )
            ],
        )

    gateway._identity.a2a_task = task
    gateway._track_a2a_job = lambda *args: tracked.append(args)
    canceled_event = _event()
    canceled_event["event_type"] = "a2a.task.canceled"
    canceled_event["data"].pop("message_id")
    follow_up = _event()
    follow_up["event_type"] = "a2a.task.message"
    follow_up["data"]["message_id"] = "message-2"
    spoofed = _event()
    spoofed["event_type"] = "a2a.task.message"
    spoofed["data"]["message_id"] = "message-3"

    async def scenario():
        await gateway._on_a2a_event(canceled_event)
        canceled_replay = await gateway._on_a2a_event(_event())
        current.update(state="working", message_id="message-2")
        created = dict(follow_up)
        created["event_type"] = "a2a.task.created"
        created_response = await gateway._on_a2a_event(created)
        current["context_id"] = "context-other"
        wrong_context = await gateway._on_a2a_event(follow_up)
        current["context_id"] = "context-1"
        current["task_id"] = "task-other"
        wrong_task = await gateway._on_a2a_event(follow_up)
        current["task_id"] = "task-1"
        current["state"] = "completed"
        stopped = await gateway._on_a2a_event(follow_up)
        current["state"] = "working"
        current["role"] = "ROLE_AGENT"
        noncaller = await gateway._on_a2a_event(follow_up)
        current["role"] = "ROLE_CALLER"
        spoofed_response = await gateway._on_a2a_event(spoofed)
        resumed = await gateway._on_a2a_event(follow_up)
        duplicate = await gateway._on_a2a_event(follow_up)
        return (
            canceled_replay,
            created_response,
            wrong_context,
            wrong_task,
            stopped,
            noncaller,
            spoofed_response,
            resumed,
            duplicate,
        )

    responses = asyncio.run(scenario())

    assert json.loads(responses[0].text)["stopped"] == "canceled"
    assert all(json.loads(response.text)["deduped"] is True for response in responses[1:4])
    assert json.loads(responses[4].text)["stopped"] == "completed"
    assert all(json.loads(response.text)["deduped"] is True for response in responses[5:7])
    assert responses[7].status == 200
    assert json.loads(responses[8].text)["deduped"] is True
    assert [call[1] for call in tracked] == ["task-1:message-2"]
    assert gateway._a2a_canceled_messages == {}


def test_a2a_cancel_without_message_id_tombstones_known_registry_keys(tmp_path):
    gateway = _gateway(tmp_path)
    gateway._write_a2a_registry(
        "task-1:message-0",
        _event()["data"] | {"message_id": "message-0"},
        "running",
    )
    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state="canceled",
        messages=[types.SimpleNamespace(
            role="ROLE_CALLER",
            message_id="message-1",
            parts=[],
        )],
    )
    canceled = _event()
    canceled["event_type"] = "a2a.task.canceled"
    canceled["data"].pop("message_id")

    asyncio.run(gateway._on_a2a_event(canceled))

    assert gateway._a2a_canceled_messages == {
        "task-1": ("context-1", {"message-0", "message-1"})
    }


def test_a2a_restart_rejects_delayed_canceled_message_and_uses_authoritative_parts(
    tmp_path,
):
    before_restart = _gateway(tmp_path)
    canceled_task = before_restart._identity.a2a_task("task-1")
    canceled_task.state = "canceled"
    canceled = _event()
    canceled["event_type"] = "a2a.task.canceled"
    canceled["data"].pop("message_id")
    asyncio.run(before_restart._on_a2a_event(canceled))

    gateway = _gateway(tmp_path)
    authoritative = gateway._identity.a2a_task("task-1")
    authoritative.state = "working"
    authoritative.caller = types.SimpleNamespace(
        identity_id="trusted-caller",
        organization_id="trusted-org",
        handle="trusted-handle",
    )
    authoritative.messages = [types.SimpleNamespace(
        role="ROLE_CALLER",
        message_id="message-2",
        parts=[{"text": "Trusted follow-up."}],
    )]
    gateway._track_a2a_job = lambda *args: gateway.tracked.append(args)
    gateway.tracked = []
    delayed = _event()
    delayed["event_type"] = "a2a.task.message"
    follow_up = _event()
    follow_up["event_type"] = "a2a.task.message"
    follow_up["data"]["message_id"] = "message-2"
    follow_up["data"]["caller"] = {
        "identity_id": "spoofed-caller",
        "organization_id": "spoofed-org",
        "handle": "spoofed-handle",
    }
    follow_up["data"]["parts"] = [{"text": "Spoofed webhook text."}]

    async def scenario():
        delayed_response = await gateway._on_a2a_event(delayed)
        admitted = await gateway._on_a2a_event(follow_up)
        duplicate = await gateway._on_a2a_event(follow_up)
        return delayed_response, admitted, duplicate

    delayed_response, admitted, duplicate = asyncio.run(scenario())

    assert json.loads(delayed_response.text)["deduped"] is True
    assert admitted.status == 200
    assert json.loads(duplicate.text)["deduped"] is True
    assert [call[1] for call in gateway.tracked] == ["task-1:message-2"]
    registry = json.loads(gateway._a2a_registry_path.read_text())
    assert registry["task-1:message-2"]["data"]["parts"] == [
        {"text": "Trusted follow-up."}
    ]
    assert registry["task-1:message-2"]["data"]["caller"] == {
        "identity_id": "trusted-caller",
        "organization_id": "trusted-org",
        "handle": "trusted-handle",
    }


def test_a2a_closing_rejects_cancellation_and_sent_update(tmp_path, monkeypatch):
    gateway = _gateway(tmp_path)
    gateway._a2a_closing = True
    monkeypatch.setattr(
        gateway_mod,
        "find_a2a_delegation",
        lambda _task_id: {
            "session_key": "requester-session",
            "card_url": "https://target.example/card",
        },
    )
    canceled = _event()
    canceled["event_type"] = "a2a.task.canceled"
    sent_update = _event()
    sent_update["event_type"] = "a2a.sent_task.updated"
    sent_update["data"]["state"] = "completed"

    async def scenario():
        return (
            await gateway._on_a2a_event(canceled),
            await gateway._on_a2a_event(sent_update),
        )

    responses = asyncio.run(scenario())

    assert [response.status for response in responses] == [503, 503]
    assert all(
        json.loads(response.text) == {
            "ok": False,
            "retry": "gateway-stopping",
        }
        for response in responses
    )
    assert gateway._a2a_canceled_messages == {}
    assert gateway.sessions.session.inbound == []
    assert gateway.replies == []


def test_a2a_cleanup_waits_for_inflight_reply_thread(tmp_path):
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    gateway._hosted_call_jobs = {}
    gateway._runner = None
    gateway._tunnel = None
    gateway.sessions = None
    entered = threading.Event()
    release = threading.Event()
    replies = []

    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        state="working",
        messages=[],
    )

    def reply(task_id, **kwargs):
        entered.set()
        release.wait(timeout=5)
        replies.append((task_id, kwargs))

    gateway._identity.a2a_reply = reply
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
        progress_text="I'm validating the work. (60s elapsed)",
    )

    async def scenario():
        await gateway._start_a2a_progress(
            "task-1",
            "task-1:message-1",
            _event()["data"],
        )
        while not entered.is_set():
            await asyncio.sleep(0.01)
        cleanup = asyncio.create_task(gateway._cleanup())
        await asyncio.sleep(0.05)
        assert not cleanup.done()
        release.set()
        await cleanup
        await asyncio.sleep(0.05)

    asyncio.run(scenario())

    assert len(replies) == 1
    assert gateway._a2a_progress_jobs == {}


def test_a2a_cleanup_closes_admission_before_drain(tmp_path):
    gateway = _gateway(tmp_path)
    gateway._hosted_call_jobs = {}
    gateway._runner = None
    gateway._tunnel = None
    gateway.sessions = None
    entered = threading.Event()
    release = threading.Event()
    tracked = []

    def task(_task_id):
        entered.set()
        release.wait(timeout=5)
        return types.SimpleNamespace(
            id="task-1",
            context_id="context-1",
            state="working",
            messages=[types.SimpleNamespace(
                role="ROLE_CALLER",
                message_id="message-1",
                parts=[{"text": "Investigate."}],
            )],
        )

    gateway._identity.a2a_task = task
    gateway._track_a2a_job = lambda *args: tracked.append(args)

    async def scenario():
        webhook = asyncio.create_task(gateway._on_a2a_event(_event()))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        cleanup = asyncio.create_task(gateway._cleanup())
        await asyncio.sleep(0.05)
        assert not cleanup.done()
        release.set()
        response = await webhook
        await cleanup
        await asyncio.sleep(0.05)
        return response

    response = asyncio.run(scenario())

    assert response.status == 503
    assert tracked == []
    assert gateway.replies == []
    assert gateway._a2a_jobs == {}


def test_a2a_default_completion_drains_and_fences_progress(tmp_path):
    gateway = _gateway(tmp_path)
    gateway.cfg.a2a_progress_interval_seconds = 60
    entered = threading.Event()
    release = threading.Event()
    replies = []

    gateway._identity.a2a_task = lambda _task_id: types.SimpleNamespace(
        state="working",
        messages=[],
    )

    def reply(task_id, **kwargs):
        if kwargs.get("text") == "I'm validating the work. (60s elapsed)":
            entered.set()
            release.wait(timeout=5)
        replies.append((task_id, kwargs))

    gateway._identity.a2a_reply = reply
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
        progress_started=True,
        progress_text="I'm validating the work. (60s elapsed)",
    )

    class Session(_Session):
        async def run_consult(self, prompt, *, a2a_context=None, activity_handler=None):
            self.calls.append((prompt, dict(a2a_context or {})))
            while not entered.is_set():
                await asyncio.sleep(0.01)
            return "Completed."

    gateway.sessions.session = Session()

    async def scenario():
        turn = asyncio.create_task(gateway._run_a2a_turn(
            "task-1:message-1",
            _event()["data"],
        ))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert "complete" not in [
            kwargs["intent"] for _task_id, kwargs in replies
        ]
        release.set()
        await turn
        await asyncio.sleep(0.05)

    asyncio.run(scenario())

    assert [kwargs["intent"] for _task_id, kwargs in replies] == [
        "progress",
        "progress",
        "complete",
    ]


def test_a2a_gateway_resumes_nonfinal_registry_entries(tmp_path, monkeypatch):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    task = types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state="working",
        caller=types.SimpleNamespace(
            identity_id="caller-1",
            organization_id="org-1",
            handle="caller",
        ),
        messages=[
            types.SimpleNamespace(
                message_id="message-1",
                role="ROLE_CALLER",
                parts=[{"text": "SDK copy must not replace persisted input."}],
            ),
            types.SimpleNamespace(
                message_id="receipt-1",
                role="ROLE_AGENT",
                parts=[{"text": (
                    "Task task-1 received. Work is queued and starting. "
                    "Periodic progress updates are disabled."
                )}],
            ),
            types.SimpleNamespace(
                message_id="progress-1",
                role="agent",
                parts=[{"text": "I'm continuing the requested work. (60s elapsed)"}],
            ),
        ],
    )
    gateway._identity.a2a_task = lambda _task_id: task
    gateway._identity.iter_a2a_tasks = lambda *, state: (
        iter((task,)) if state == "working" else iter(())
    )
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
    )

    async def scenario():
        await gateway._catch_up_a2a_tasks()
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())
    registry = json.loads(gateway._a2a_registry_path.read_text())

    assert registry["task-1:message-1"]["state"] == "finalized"
    assert list(registry) == ["task-1:message-1"]
    assert gateway.sessions.session.calls[0][0].endswith(
        "SDK copy must not replace persisted input."
    )


def test_a2a_catch_up_rejects_stale_persisted_message_and_admits_current_once(
    tmp_path,
    monkeypatch,
):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
    )
    task = types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state="working",
        caller=types.SimpleNamespace(
            identity_id="current-caller",
            organization_id="current-org",
            handle="current-handle",
        ),
        messages=[types.SimpleNamespace(
            message_id="message-2",
            role="ROLE_CALLER",
            parts=[{"text": "Current authoritative request."}],
        )],
    )
    gateway._identity.a2a_task = lambda _task_id: task
    queried_states = []

    def iter_tasks(*, state):
        queried_states.append(state)
        return iter((task,)) if state == "working" else iter(())

    gateway._identity.iter_a2a_tasks = iter_tasks

    async def scenario():
        await gateway._catch_up_a2a_tasks()
        await asyncio.gather(*gateway._a2a_jobs["task-1"])
        await gateway._catch_up_a2a_tasks()

    asyncio.run(scenario())

    registry = json.loads(gateway._a2a_registry_path.read_text())
    assert registry["task-1:message-1"]["state"] == "finalized"
    assert registry["task-1:message-2"]["state"] == "finalized"
    assert registry["task-1:message-2"]["data"]["parts"] == [
        {"text": "Current authoritative request."}
    ]
    assert registry["task-1:message-2"]["data"]["caller"] == {
        "identity_id": "current-caller",
        "organization_id": "current-org",
        "handle": "current-handle",
    }
    assert len(gateway.sessions.session.calls) == 1
    assert gateway.sessions.session.calls[0][0].endswith(
        "Current authoritative request."
    )
    assert queried_states == ["submitted", "working", "submitted", "working"]


@pytest.mark.parametrize("settled_state", ["input_required", "auth_required"])
def test_a2a_catch_up_finalizes_settled_task_without_rerun(
    tmp_path,
    monkeypatch,
    settled_state,
):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    task = types.SimpleNamespace(state=settled_state)
    gateway._identity.a2a_task = lambda _task_id: task
    gateway._identity.iter_a2a_tasks = lambda **_kwargs: iter(())
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
    )

    asyncio.run(gateway._catch_up_a2a_tasks())

    registry = json.loads(gateway._a2a_registry_path.read_text())
    assert registry["task-1:message-1"]["state"] == "finalized"
    assert gateway.sessions.session.calls == []
    assert gateway._a2a_jobs == {}


def test_a2a_new_caller_follow_up_runs_after_settled_recovery(
    tmp_path,
    monkeypatch,
):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    authoritative = types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state="input_required",
        messages=[types.SimpleNamespace(
            role="ROLE_CALLER",
            message_id="message-1",
            parts=[{"text": "Investigate."}],
        )],
    )
    gateway._identity.a2a_task = lambda _task_id: authoritative
    gateway._identity.iter_a2a_tasks = lambda **_kwargs: iter(())
    gateway._write_a2a_registry(
        "task-1:message-1",
        _event()["data"],
        "running",
    )

    async def scenario():
        await gateway._catch_up_a2a_tasks()
        authoritative.state = "working"
        authoritative.messages = [types.SimpleNamespace(
            role="ROLE_CALLER",
            message_id="message-2",
            parts=[{"text": "Continue."}],
        )]
        follow_up = _event()
        follow_up["event_type"] = "a2a.task.message"
        follow_up["data"] = dict(follow_up["data"])
        follow_up["data"]["message_id"] = "message-2"
        await gateway._on_a2a_event(follow_up)
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())

    registry = json.loads(gateway._a2a_registry_path.read_text())
    assert "task-1:message-2" in registry
    assert len(gateway.sessions.session.calls) == 1


def test_a2a_catch_up_new_task_selects_latest_caller_message(
    tmp_path,
    monkeypatch,
):
    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)
    task = types.SimpleNamespace(
        id="task-1",
        context_id="context-1",
        state="submitted",
        caller=types.SimpleNamespace(
            identity_id="caller-1",
            organization_id="org-1",
            handle="caller",
        ),
        messages=[
            types.SimpleNamespace(
                message_id="message-1",
                role="ROLE_CALLER",
                parts=[{"text": "Use this caller request."}],
            ),
            types.SimpleNamespace(
                message_id="progress-1",
                role="ROLE_AGENT",
                parts=[{"text": "Ignore this worker progress."}],
            ),
        ],
    )
    gateway._identity.a2a_task = lambda _task_id: task
    gateway._identity.iter_a2a_tasks = lambda *, state: (
        iter((task,)) if state == "submitted" else iter(())
    )

    async def scenario():
        await gateway._catch_up_a2a_tasks()
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())

    assert len(gateway.sessions.session.calls) == 1
    assert gateway.sessions.session.calls[0][0].endswith(
        "Use this caller request."
    )
    registry = json.loads(gateway._a2a_registry_path.read_text())
    assert list(registry) == ["task-1:message-1"]


def test_a2a_sent_update_returns_to_the_delegating_session(
    tmp_path,
    monkeypatch,
):
    gateway = _gateway(tmp_path)
    monkeypatch.setattr(
        gateway_mod,
        "find_a2a_delegation",
        lambda _task_id: {
            "session_key": "contact-1",
            "card_url": "https://target.example/card",
        },
    )
    event = _event()
    event["event_type"] = "a2a.sent_task.updated"
    event["data"]["state"] = "input_required"
    event["data"]["parts"] = [{"text": "Which region?"}]

    asyncio.run(gateway._on_a2a_event(event))

    assert gateway.sessions.keys[0] == "contact-1"
    prompt, mode, meta = gateway.sessions.session.inbound[0]
    assert "Which region?" in prompt
    assert mode == "external"
    assert meta["a2a_task_id"] == "task-1"


def test_hosted_startup_does_not_discover_unadmitted_tasks(monkeypatch):
    monkeypatch.setenv('INKBOX_HOSTED_ACTIVATION_ID', 'activation-example')
    gateway = object.__new__(InkboxGateway)
    def forbidden():
        raise AssertionError('Hosted work must come through durable admission')
    gateway._read_a2a_registry = forbidden
    asyncio.run(gateway._catch_up_a2a_tasks())


REFUSALS = {
    "included_credits_unavailable": (402, "payment required"),
    "included_credits_exhausted": (402, "payment required"),
    "spending_limit_reached": (402, "payment required"),
    "model_capacity_reserved": (429, "model capacity reserved"),
    "customer_model_key_rejected": (401, "model key invalid"),
    "customer_credits_exhausted": (402, "payment required"),
}


def _refused_turn(reason):
    from inkbox_codex.codex_client import CodexTurnFailed

    status, label = REFUSALS[reason]
    body = json.dumps({"error": {"code": label.replace(" ", "_"), "reason": reason,
                                 "message": f"{label}: {reason}", "type": "invalid_request_error"}})
    return CodexTurnFailed({
        "message": f"unexpected status {status}: {body}, url: http://127.0.0.1:8080/v1/responses",
        "codexErrorInfo": {"responseStreamConnectionFailed": {"httpStatusCode": status}},
    })


def _failed_a2a_reply(tmp_path, monkeypatch, error):
    from inkbox_codex.sessions import ContactSession

    async def inline(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(gateway_mod.asyncio, "to_thread", inline)
    gateway = _gateway(tmp_path)

    async def send(*_args):
        raise AssertionError("A2A failures are not sent as channel replies")

    session = ContactSession(
        chat_id="a2a:identity-1:context-1",
        cfg=BridgeConfig(permission_timeout_s=2.0, project_dir="/tmp"),
        send_fn=send,
        mcp_server_config={},
        identity_info={"handle": "agent", "email": "", "phone": ""},
    )

    class Client:
        thread_id = "codex-thread"

        async def run(self, _text, **_kwargs):
            raise error

    session._client = Client()
    gateway.sessions.session = session

    async def scenario():
        await gateway._on_a2a_event(_event())
        await asyncio.gather(*gateway._a2a_jobs["task-1"])

    asyncio.run(scenario())
    return [kwargs for _task_id, kwargs in gateway.replies if kwargs["intent"] == "fail"]


@pytest.mark.parametrize("reason", list(REFUSALS))
def test_refused_a2a_turn_fails_task_with_the_refusal_text(tmp_path, monkeypatch, reason):
    from inkbox.model_refusals import MODEL_REFUSAL_REPLIES

    fails = _failed_a2a_reply(tmp_path, monkeypatch, _refused_turn(reason))

    assert fails == [{"intent": "fail", "text": MODEL_REFUSAL_REPLIES[reason]}]


def test_other_model_failure_fails_a2a_task_with_generic_reason(tmp_path, monkeypatch):
    from inkbox_codex.codex_client import CodexTurnFailed

    error = CodexTurnFailed({
        "message": "exceeded retry limit, last status: 429 Too Many Requests",
        "codexErrorInfo": {"responseTooManyFailedAttempts": {"httpStatusCode": 429}},
    })

    fails = _failed_a2a_reply(tmp_path, monkeypatch, error)

    assert fails == [{"intent": "fail", "text": gateway_mod.A2A_TURN_FAILED_REASON}]
