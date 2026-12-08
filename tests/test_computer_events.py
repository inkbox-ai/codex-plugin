import asyncio
import json
import types

import pytest

from inkbox_codex import gateway, managed_work
from inkbox_codex.config import BridgeConfig
from inkbox_codex.gateway import COMPUTER_EVENT_DIRECTIVE
from inkbox_codex.prompts import frame_inbound

COMPUTER_A = "3f1c2a8e-0000-4000-8000-00000000000a"
COMPUTER_B = "3f1c2a8e-0000-4000-8000-00000000000b"


class _FakeResponse:
    def __init__(self, *, status=200, text=""):
        self.status = status
        self.text = text


class _FakeRequest:
    def __init__(self, envelope, *, request_id):
        self._body = json.dumps(envelope).encode()
        self.headers = {"X-Inkbox-Request-Id": request_id, "X-Inkbox-Signature": "sha256=unchecked"}
        self.url = "https://agent.example/webhook"

    async def read(self):
        return self._body


@pytest.fixture(autouse=True)
def fake_web(monkeypatch):
    monkeypatch.setattr(gateway, "web", types.SimpleNamespace(
        Response=_FakeResponse, json_response=lambda payload: _FakeResponse(text=json.dumps(payload))))


class _Session:
    def __init__(self, calls, chat_id):
        self.calls, self.chat_id = calls, chat_id

    async def run_external(self, text, meta, *, timeout=None):
        self.calls.append((self.chat_id, text, meta))


def _gateway():
    gw = gateway.InkboxGateway(BridgeConfig(require_signature=False, allow_all_users=True))
    gw.calls = []
    gw.sessions = types.SimpleNamespace(get=lambda chat_id: _Session(gw.calls, chat_id))
    return gw


def _envelope(event_type, computer_id, *, event_id, state, failure=None):
    data = {"computer_id": computer_id, "identity_id": "id-1", "agent_handle": "agent", "state": state}
    if failure:
        data["failure_category"] = failure
    return {"id": event_id, "event_type": event_type, "timestamp": "2026-12-04T10:00:00Z", "data": data}


async def _deliver(gw, envelope, request_id="r"):
    response = await gw._handle_webhook(_FakeRequest(envelope, request_id=request_id))
    for _ in range(5):
        await asyncio.sleep(0)
    return json.loads(response.text)


def test_failed_event_runs_a_turn_in_the_computer_session():
    gw = _gateway()
    envelope = _envelope("computer.failed", COMPUTER_A, event_id="evt-1", state="failed", failure="disk_full")

    assert asyncio.run(_deliver(gw, envelope)) == {"ok": True}

    [(chat_id, text, meta)] = gw.calls
    assert chat_id == f"computer:{COMPUTER_A}"
    assert text.splitlines() == [
        f"[inkbox:computer event=computer.failed computer={COMPUTER_A}]",
        COMPUTER_EVENT_DIRECTIVE,
        "",
        "Event: computer.failed",
        f"Computer: {COMPUTER_A}",
        "State: failed",
        "Failure category: disk_full",
        "At: 2026-12-04T10:00:00Z",
    ]
    assert meta == {"external": True, "source": "computer", "event": "computer.failed",
                    "event_key": "evt-1", "verified": True}
    assert frame_inbound("external", meta, text).startswith("[inkbox:external")


def test_events_share_one_session_per_computer_without_the_external_flag():
    gw = _gateway()
    assert gw.cfg.external_events_enabled is False

    async def scenario():
        await _deliver(gw, _envelope("computer.started", COMPUTER_A, event_id="evt-1", state="running"), "r1")
        await _deliver(gw, _envelope("computer.stopped", COMPUTER_A, event_id="evt-2", state="stopped"), "r2")
        await _deliver(gw, _envelope("computer.started", COMPUTER_B, event_id="evt-3", state="running"), "r3")

    asyncio.run(scenario())

    assert [call[0] for call in gw.calls] == [
        f"computer:{COMPUTER_A}", f"computer:{COMPUTER_A}", f"computer:{COMPUTER_B}",
    ]
    assert "Failure category" not in gw.calls[0][1]


def test_redelivered_event_runs_once():
    gw = _gateway()
    envelope = _envelope("computer.deleted", COMPUTER_A, event_id="evt-1", state="deleted")

    async def scenario():
        await _deliver(gw, envelope, "r1")
        return await _deliver(gw, envelope, "r2")

    assert asyncio.run(scenario()) == {"ok": True, "deduped": True}
    assert len(gw.calls) == 1


def test_event_without_computer_id_is_ignored():
    gw = _gateway()
    envelope = {"id": "evt-1", "event_type": "computer.started", "data": {}}

    assert asyncio.run(_deliver(gw, envelope)) == {"ok": True, "ignored": "no-computer-id"}
    assert gw.calls == []


def test_managed_delivery_waits_for_the_turn():
    gw = _gateway()
    envelope = _envelope("computer.paused", COMPUTER_B, event_id="evt-1", state="paused")

    async def scenario():
        work = managed_work.DeliveryWork()
        with managed_work.scope((work,)):
            await gw._route_inkbox_event(envelope["event_type"], envelope)
        work.seal()
        return await asyncio.wait_for(work.done, 1)

    assert asyncio.run(scenario()) is True
    assert gw.calls[0][0] == f"computer:{COMPUTER_B}"
