"""Managed admission must not put operation credentials into replayable state."""

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from inkbox_codex import sessions
from inkbox_codex.chat_adapter import ChatAdapter, CodexChatRuntime
from inkbox_codex.codex_client import CodexTurnResult
from inkbox_codex.config import BridgeConfig
from inkbox_codex.managed import ManagedControl
from inkbox_codex.scheduler import Scheduler
from inkbox_codex.schedules import ScheduleStore, schedule_path
from tests.test_chat_settlement import spec
from tests.test_scheduler import ClientFactory, settle
from tests.test_sessions import make_session


MODELS = ["gpt-6.1-sol", "gpt-6-astra", "gpt-6.2-sol", "gpt-6.3-astra"]


@pytest.fixture(autouse=True)
def managed(tmp_path, monkeypatch):
    monkeypatch.setenv("INKBOX_CODEX_HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "event-only")
    monkeypatch.setenv("COMPUTERS_MODEL_ROUTES", json.dumps([
        {"id": model, "provider": "openai", "protocol": "responses",
         "context_window": 128000, "max_output_tokens": 8192} for model in MODELS
    ]))


def test_concurrent_chats_resume_with_fresh_process_keys_and_clean_journal(tmp_path, monkeypatch):
    launches = []
    closed = []

    class Client:
        def __init__(self, cfg, **options):
            self.env = options["process_env"]
            self.model = cfg.codex_model
            assert self.env["OPENAI_API_KEY"] not in str(options["mcp_server_config"])

        async def connect(self, resume):
            self.thread_id = resume or self.env["INKBOX_CODEX_CHAT_ID"]
            launches.append((resume, self.model, self.env["OPENAI_API_KEY"]))
            return self.thread_id

        async def run_detailed(self, text, *, model, **kwargs):
            await asyncio.sleep(0)
            assert self.model == model == self.env["CODEX_MODEL"]
            assert self.env["OPENAI_API_KEY"] == "scoped-" + model
            assert "scoped-" not in text
            return CodexTurnResult(text="Done", mcp_tool_calls=(), aborted=False)

        async def disconnect(self):
            closed.append(self.thread_id)

    monkeypatch.setattr(sessions, "CodexAppServerClient", Client)

    async def scenario():
        active = {}
        for key in ("chat:first", "chat:second"):
            session = active[key] = make_session([])
            session.chat_id = key
            session.cfg.codex_model = "saved"
            session.on_session_id = lambda *_: None
        adapter = ChatAdapter(SimpleNamespace(sessions=active, get=active.get))
        runtime = CodexChatRuntime(tmp_path / "chat.sqlite", "owner", adapter)
        try:
            for pair in (MODELS[:2], MODELS[2:]):
                for name, model in zip(("first", "second"), pair):
                    item = dict(spec(), model=model, session_id=name)
                    start = {"action": "chat_start", "spec": item}
                    with pytest.raises(ValueError):
                        await runtime.control(start)
                    with pytest.raises(ValueError):
                        await runtime.control(dict(start, spec=dict(item, model_key="injected"), model_key="test"))
                    with pytest.raises(ValueError):
                        await runtime.control(dict(start, spec=dict(item, model="other"), model_key="test"))
                    await runtime.control(dict(start, model_key="scoped-" + model))
                await asyncio.gather(*list(runtime.tasks.values()))
                receipt = await runtime.control(dict(start, model_key="duplicate"))
                assert receipt["receipt"]["state"] == "succeeded"
                assert not runtime.tasks
            assert launches == [
                (None, MODELS[0], "scoped-" + MODELS[0]), (None, MODELS[1], "scoped-" + MODELS[1]),
                ("chat:first", MODELS[2], "scoped-" + MODELS[2]),
                ("chat:second", MODELS[3], "scoped-" + MODELS[3]),
            ]
            assert len(closed) == 4
            assert all(s._client is None and s.cfg.codex_model == "saved" for s in active.values())
            assert os.environ["OPENAI_API_KEY"] == "event-only"
            assert "scoped-" not in str(list(runtime.journal.db.iterdump()))
        finally:
            await runtime.close()

    asyncio.run(scenario())


def test_pending_schedule_waits_for_reauthorization_after_restart(tmp_path, monkeypatch):
    monkeypatch.setattr("inkbox_codex.schedules.time.time", lambda: 1060)
    cfg = BridgeConfig(identity="example", project_dir=str(tmp_path), codex_model=MODELS[0])

    async def scenario():
        with ScheduleStore(schedule_path(cfg)) as store:
            store.use_external_timer()
            job = store.create("Check", "Test prompt", {"kind": "interval", "seconds": 60}, now=1000)
            revision = store.registrations()[0]["revision"]
            store.acknowledge_registration(job["id"], revision)
            for create in (store.enqueue, store.catch_up):
                with pytest.raises(ValueError, match="controller dispatch"):
                    create(job["id"])
            factory = ClientFactory()
            gateway = SimpleNamespace(cfg=cfg, _managed_draining=False, _managed_ingress=0)
            gateway._scheduler = Scheduler(cfg, store=store, client_factory=factory, clock=lambda: 1060)
            control = ManagedControl(gateway, tmp_path / "control.sock")
            command = {"action": "invoke_schedule", "job_id": job["id"], "revision": revision,
                       "occurrence_id": "one", "due": 1060, "model": MODELS[-1]}

            async def call(**extra):
                return await control.handle(SimpleNamespace(json=AsyncMock(return_value=command | extra)))

            assert (await call()).status == 409
            assert (await call(model="other", model_key="scoped-denied")).status == 409
            first = await call(model_key="scoped-old")
            assert first.status == 200 and json.loads(first.text)["status"] == "pending"
            await gateway._scheduler.close()
            gateway._scheduler = Scheduler(cfg, store=store, client_factory=factory, clock=lambda: 1060)
            await settle(gateway._scheduler)
            assert not factory.clients
            assert (await call(occurrence_id="different", model_key="scoped-wrong")).status == 409
            assert (await call(model_key="scoped-new")).text == first.text
            await settle(gateway._scheduler)
            assert json.loads((await call(model_key="scoped-duplicate")).text)["status"] == "succeeded"
            await settle(gateway._scheduler)
            client, = factory.clients
            assert client.cfg.codex_model == MODELS[-1] and cfg.codex_model == MODELS[0]
            assert client.options["process_env"]["OPENAI_API_KEY"] == "scoped-new"
            assert os.environ["OPENAI_API_KEY"] == "event-only"
            assert not gateway._scheduler._grants
            assert "scoped-" not in str(client.prompts) + str(client.options["mcp_server_config"])
            assert "scoped-" not in str(list(store.db.iterdump()))
            await gateway._scheduler.close()

    asyncio.run(scenario())


def test_event_and_auxiliary_threads_require_responses(monkeypatch):
    from inkbox_codex.codex_client import CodexAppServerClient

    cfg = BridgeConfig(codex_model=MODELS[0])
    client = CodexAppServerClient(cfg, developer_instructions="")
    params = client._thread_params()
    assert params["model"] == MODELS[0]
    assert params["config"]["shell_environment_policy.exclude"] == ["OPENAI_API_KEY"]
    monkeypatch.setenv("COMPUTERS_MODEL_ROUTES", json.dumps([
        {"id": MODELS[0], "provider": "openrouter", "protocol": "chat_completions"},
    ]))
    with pytest.raises(ValueError, match="Responses model"):
        client._thread_params()
