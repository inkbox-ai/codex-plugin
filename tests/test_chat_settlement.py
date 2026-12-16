"""Exercise the journal and the actual app-server write/response boundaries."""

import asyncio
import json
import time
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from inkbox_codex import codex_client as native
from inkbox_codex.chat_adapter import ChatAdapter, CodexChatRuntime
from inkbox_codex.managed_chat import Journal


def make_client():
    return native.CodexAppServerClient(
        NS(project_dir=None, codex_model=None, codex_approval_policy=None,
           codex_sandbox=None, codex_bin="codex"), developer_instructions="",
    )


def spec():
    return dict(session_id=str(uuid4()), run_id=str(uuid4()), prompt="private",
                harness="codex", deadline_unix_ms=int(time.time() * 1000) + 60000)


def complete(client, turn="one"):
    client._handle_notification({"method": "turn/completed", "params": {
        "turn": {"id": turn, "status": "completed"}}})


@pytest.mark.parametrize("case", [
    "spawn", "initialize", "thread_start", "thread_resume", "prepare",
    "ambiguous", "delayed", "exit", "disconnect", "cancel",
])
def test_interruption(tmp_path, monkeypatch, case):
    async def run():
        client = make_client()
        writes = []

        def write(line):
            data = json.loads(line)
            writes.append(data["id"])
            if case == "ambiguous":
                raise BrokenPipeError("private")
            client._handle_response({"id": data["id"], "result": {"turn": {"id": "one"}}})
            raise ConnectionError("private")

        proc = NS(stdin=NS(write=write), returncode=None)
        client._proc = proc
        client._process_group_id = 12345
        client.thread_id = "thread"

        async def run_chat(text, event, request, **kwargs):
            if case == "spawn":
                client._proc = None
                monkeypatch.setattr(native, "resolve_codex_launcher", lambda _: "codex")
                monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(side_effect=OSError("private")))
                await client._ensure_process()
            if case == "initialize":
                monkeypatch.setattr(client, "_initialize_request", AsyncMock(side_effect=TimeoutError("private")))
                await client._initialize()
            if case.startswith("thread"):
                client._initialized = True
                monkeypatch.setattr(client, "_lock_session", lambda _: None)
                monkeypatch.setattr(client, "_request", AsyncMock(side_effect=OSError("private")))
                await client.connect("thread" if case == "thread_resume" else None)
            if case == "prepare":
                native.chat_progress.stage("prepare")
                await client.run_detailed(object())  # JSON serialization fails before write
            if case == "cancel":
                await adapter.cancel(item["session_id"])
            return await client.run_detailed(text)

        session = NS(run_chat=run_chat, _client=client, _interrupt_client=AsyncMock())
        item = spec()
        key = item["session_id"]
        sessions = {"chat:" + key: session}
        adapter = ChatAdapter(NS(get=sessions.get, sessions=sessions))
        db = tmp_path / "journal"
        runtime = CodexChatRuntime(db, "owner", adapter)
        await runtime.control({"action": "chat_start", "spec": item})
        await asyncio.gather(*list(runtime.tasks.values()))

        async def inspect():
            result = await runtime.control({"action": "chat_inspect", "run_id": item["run_id"]})
            receipt = result["receipt"]
            assert receipt["state"] == "outcome_unknown"
            assert receipt["error_code"] == "execution_interrupted"
            assert "private" not in receipt["stage"]
            return receipt

        first = await inspect()
        if not writes:
            assert case in {"spawn", "initialize", "thread_start", "thread_resume", "prepare", "cancel"}
            assert first["children_complete"] and "not_attempted" in first["stage"]
            if case != "cancel":
                assert case in first["stage"]
            if case == "initialize":
                assert ":timeout:" in first["stage"]
            if case.startswith("thread_"):
                assert first["stage"].endswith(":starting" if case == "thread_start" else ":resuming")
        else:
            assert len(writes) == 1 and not first["children_complete"]
            assert runtime.journal.activity()["unknown"]
            session._interrupt_client.assert_awaited_once()
            other = make_client()
            sessions["chat:" + key] = NS(_client=other)
            complete(other)
            complete(client, "other")
            sessions.clear()
            assert not (await inspect())["children_complete"]
            with pytest.raises(ValueError, match="busy"):
                await runtime.control({"action": "chat_start", "spec": dict(item, run_id=str(uuid4()))})
            if case == "ambiguous":
                assert ":uncertain:" in first["stage"]
                client._handle_response({"id": writes[0], "result": {"turn": {"id": "one"}}})
            if case == "exit":
                proc.returncode = 1
                monkeypatch.setattr("os.killpg", lambda *_: None)
                assert not (await inspect())["children_complete"]
                def gone(*_):
                    raise ProcessLookupError
                monkeypatch.setattr("os.killpg", gone)
            elif case == "disconnect":
                client._proc = None
                assert not (await inspect())["children_complete"]
            else:
                complete(client)
            for _ in range(3):
                assert (await inspect())["children_complete"] == (case != "disconnect")
        await runtime.close()
        for owner in ("owner", "new-owner"):
            journal = Journal(db, owner)
            assert journal.get(item["run_id"])["state"] == "outcome_unknown"
            assert journal.get(item["run_id"])["stage"].startswith("codex1:")
            assert journal.activity()["unknown"] == (case == "disconnect" and owner == "owner")
            journal.close()

    asyncio.run(run())


def test_cancel_acknowledgement_never_proves_completion(tmp_path):
    async def scenario():
        client = make_client()
        client.thread_id = "thread"
        started = asyncio.Event()

        def write(line):
            data = json.loads(line)
            result = {"turn": {"id": "one"}} if data["method"] == "turn/start" else {}
            client._handle_response({"id": data["id"], "result": result})
            started.set()

        client._proc = NS(stdin=NS(write=write), returncode=None)

        async def run_chat(text, *args, **kwargs):
            return await client.run_detailed(text)

        session = NS(run_chat=run_chat, _client=client, _interrupt_client=client.interrupt,
                     resume_session_id="thread")
        item = spec()
        key = item["session_id"]
        sessions = {"chat:" + key: session}
        adapter = ChatAdapter(NS(get=sessions.get, sessions=sessions))
        runtime = CodexChatRuntime(tmp_path / "journal", "owner", adapter)
        try:
            await runtime.control({"action": "chat_start", "spec": item})
            await asyncio.wait_for(started.wait(), 2)
            await runtime.control({"action": "chat_cancel", "run_id": item["run_id"]})
            assert not await adapter.settled(key)
            assert runtime.journal.activity()["active"]
            complete(client)
            await asyncio.gather(*list(runtime.tasks.values()))
            receipt = runtime.journal.get(item["run_id"])
            assert receipt["state"] == "cancelled" and receipt["children_complete"]
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_cold_start_timeout_releases_the_same_conversation(tmp_path, monkeypatch):
    from inkbox_codex.config import BridgeConfig
    from inkbox_codex.sessions import ContactSession
    from tests.test_codex_startup_readiness import launcher

    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(native, "STARTUP_TIMEOUT_SECONDS", 0.1)
    path = launcher(tmp_path, "import time\ntime.sleep(60)\n")

    async def scenario():
        item = spec()
        key = "chat:" + item["session_id"]
        session = ContactSession(key, BridgeConfig(codex_bin=path, project_dir=str(tmp_path)),
                                 AsyncMock(), {}, {"handle": "test"})
        sessions = {key: session}
        adapter = ChatAdapter(NS(get=sessions.get, sessions=sessions))
        runtime = CodexChatRuntime(tmp_path / "journal", "owner", adapter)
        try:
            for _ in range(2):
                item["run_id"] = str(uuid4())
                await runtime.control({"action": "chat_start", "spec": item})
                await asyncio.wait_for(asyncio.gather(*list(runtime.tasks.values())), 5)
                response = await runtime.control({"action": "chat_events", "run_id": item["run_id"], "after": 0})
                receipt = response["receipt"]
                assert receipt["state"] == "outcome_unknown"
                assert receipt["stage"].startswith("codex1:initialize:timeout:not_attempted:")
                assert receipt["stage"].endswith(":initializing:absent")
                assert receipt["children_complete"] and not runtime.journal.activity()["unknown"]
        finally:
            await runtime.close()
            await session.close()

    asyncio.run(scenario())


def test_invalid_native_json_never_logs_response_bytes(caplog):
    async def scenario():
        client = make_client()
        stdout = asyncio.StreamReader()
        stdout.feed_data(b"private-message-and-credentials\n")
        stdout.feed_eof()
        client._proc = NS(stdout=stdout, returncode=1)
        await client._read_messages()

    asyncio.run(scenario())
    assert "invalid app-server JSON" in caplog.text
    assert "private-message" not in caplog.text


def test_rejected_start_releases_conversation_without_replaying_or_stopping_owner(tmp_path, monkeypatch):
    from inkbox_codex.config import BridgeConfig
    from inkbox_codex.sessions import ContactSession
    from tests.test_codex_startup_readiness import launcher

    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    requests = tmp_path / "requests"
    path = launcher(tmp_path, f"""
import json, sys
starts = 0
for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    with open({str(requests)!r}, "a") as log:
        print(method, file=log)
    if "id" not in request:
        continue
    response = {{"id": request["id"], "result": {{}}}}
    if method == "thread/start":
        response["result"] = {{"thread": {{"id": "thread"}}}}
    if method == "turn/start":
        starts += 1
        if starts == 1:
            del response["result"]
            response["error"] = {{"code": -32600, "message": "private rejection"}}
        else:
            response["result"] = {{"turn": {{"id": "two"}}}}
    print(json.dumps(response), flush=True)
    if method == "turn/start" and starts == 2:
        print(json.dumps({{"method": "turn/completed",
                          "params": {{"turn": {{"id": "two", "status": "completed"}}}}}}), flush=True)
""")

    async def scenario():
        item = spec()
        key = "chat:" + item["session_id"]
        session = ContactSession(key, BridgeConfig(codex_bin=path, project_dir=str(tmp_path)),
                                 AsyncMock(), {}, {"handle": "test"})
        sessions = {key: session}
        adapter = ChatAdapter(NS(get=sessions.get, sessions=sessions))
        db = tmp_path / "journal"
        runtime = CodexChatRuntime(db, "owner", adapter)

        async def submit(turn):
            await runtime.control({"action": "chat_start", "spec": turn})
            await asyncio.wait_for(asyncio.gather(*list(runtime.tasks.values())), 5)
            return runtime.journal.get(turn["run_id"])

        try:
            rejected = await submit(item)
            assert rejected["state"] == "outcome_unknown"
            assert rejected["error_code"] == "execution_interrupted"
            assert rejected["children_complete"] and not runtime.journal.activity()["unknown"]
            assert ":native:rejected:present:rejected:0:" in rejected["stage"]
            assert "private" not in rejected["stage"]
            owner = session._client._proc
            assert owner.returncode is None
            assert requests.read_text().splitlines().count("turn/start") == 1
            second = await submit(dict(item, run_id=str(uuid4()), prompt="next"))
            assert second["state"] == "succeeded"
            assert session._client._proc is owner
            methods = requests.read_text().splitlines()
            assert methods.count("turn/start") == 2 and "turn/interrupt" not in methods
        finally:
            await runtime.close()
            await session.close()
        journal = Journal(db, "owner")
        try:
            assert journal.get(item["run_id"])["state"] == "outcome_unknown"
            assert not journal.activity()["unknown"]
        finally:
            journal.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("case", [
    "invalid_method", "invalid_params", "late", "wrong_owner", "wrong_id", "malformed",
    "internal", "missing_turn", "conflicting", "earlier_activity", "accepted", "wrong_id_type",
])
def test_only_owner_bound_pre_execution_rejection_can_settle(case):
    client = make_client()
    client._proc = NS(returncode=None)
    progress = native.chat_progress.Progress("run")
    progress.submitting(client, 1)
    client._chat_progress = progress
    code = {"internal": -32603, "invalid_method": -32601, "invalid_params": -32602}.get(case, -32600)
    rejection = {"id": 1, "error": {"code": code, "message": "private"}}
    if case == "wrong_owner":
        client._proc = NS(returncode=None)
    elif case == "wrong_id":
        rejection["id"] = 2
    elif case == "wrong_id_type":
        rejection["id"] = True
    elif case == "malformed":
        del rejection["error"]["message"]
    elif case == "missing_turn":
        client._handle_response({"id": 1, "result": {}})
    elif case == "conflicting":
        rejection["result"] = {"turn": {"id": "one"}}
    elif case == "earlier_activity":
        client._handle_notification({"method": "turn/started", "params": {"turn": {"id": "one"}}})
    elif case == "accepted":
        client._handle_response({"id": 1, "result": {"turn": {"id": "one"}}})
    elif case == "late":
        progress.returned = True
    client._handle_response(rejection)
    if not progress.returned:
        assert progress.settlement() == "pending"
        progress.returned = True
    expected = "rejected" if case in {"invalid_method", "invalid_params", "late"} else "pending"
    assert progress.settlement() == expected
    assert "private" not in progress.diagnostic()
