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


@pytest.mark.parametrize("source", ["schedule", "manual", "retry", "catch_up"])
def test_pending_schedule_waits_for_reauthorization_after_restart(tmp_path, monkeypatch, source):
    monkeypatch.setattr("inkbox_codex.schedules.time.time", lambda: 1060)
    cfg = BridgeConfig(identity="example", project_dir=str(tmp_path), codex_model=MODELS[0])

    async def scenario():
        with ScheduleStore(schedule_path(cfg)) as store:
            store.use_external_timer()
            job = store.create("Check", "Test prompt", {"kind": "interval", "seconds": 60},
                               now=800 if source == "catch_up" else 1000)
            requested = None
            if source == "manual":
                requested = store.enqueue(job["id"], now=1040.1234567)
            elif source == "retry":
                original = store._insert_run(job, "failed", "schedule", 950, 950, 1, 950)
                store.update(job["id"], prompt="New instructions", now=1001)
                with pytest.raises(ValueError, match="duplicate"):
                    store.recover(original)
                requested = store.recover(original, acknowledge_duplicate_risk=True, now=1040)
                assert requested["prompt"] == "Test prompt"
            elif source == "catch_up":
                requested = store.catch_up(job["id"], now=1040)
                assert requested["count"] == 4 and requested["first_due"] == 860
            if requested:
                assert requested["source"] == source
                assert store.claim(admitted={requested["id"]}) is None
                assert store.claim() is None
            regular_due = store.get(job["id"])["next_run"]
            registration, = store.registrations(pending_only=True)
            revision = registration["revision"]
            store.acknowledge_registration(job["id"], revision)
            factory = ClientFactory()
            gateway = SimpleNamespace(cfg=cfg, _managed_draining=False, _managed_ingress=0)
            gateway._scheduler = Scheduler(cfg, store=store, client_factory=factory, clock=lambda: 1060)
            control = ManagedControl(gateway, tmp_path / "control.sock")
            command = {"action": "invoke_schedule", "job_id": job["id"], "revision": revision,
                       "occurrence_id": "one", "due": registration["next_due_token"], "model": MODELS[-1]}

            async def call(**extra):
                return await control.handle(SimpleNamespace(json=AsyncMock(return_value=command | extra)))

            assert (await call()).status == 409
            assert (await call(model="other", model_key="scoped-denied")).status == 409
            first = await call(model_key="scoped-old")
            assert first.status == 200 and json.loads(first.text)["status"] == "pending"
            if requested:
                assert json.loads(first.text)["run_id"] == requested["id"]
            else:
                active, = store.registrations(pending_only=True)
                assert active["next_due"] is None
                store.acknowledge_registration(job["id"], active["revision"])
            assert not store.registrations(pending_only=True)
            await gateway._scheduler.close()
            store.use_external_timer()
            gateway._scheduler = Scheduler(cfg, store=store, client_factory=factory, clock=lambda: 1060)
            await settle(gateway._scheduler)
            assert not factory.clients
            assert (await call(occurrence_id="different", model_key="scoped-wrong")).status == 409
            assert (await call(model_key="scoped-new")).text == first.text
            await settle(gateway._scheduler)
            assert json.loads((await call(model_key="scoped-duplicate")).text)["status"] == "succeeded"
            await settle(gateway._scheduler)
            client, = factory.clients
            assert "Test prompt" in client.prompts[0]
            assert store.get(job["id"])["run_count"] == 1
            assert store.registrations(pending_only=True)[0]["next_due"] == (regular_due if requested else 1120)
            assert client.cfg.codex_model == MODELS[-1] and cfg.codex_model == MODELS[0]
            assert client.options["process_env"]["OPENAI_API_KEY"] == "scoped-new"
            assert os.environ["OPENAI_API_KEY"] == "event-only"
            assert not gateway._scheduler._grants
            assert "scoped-" not in str(client.prompts) + str(client.options["mcp_server_config"])
            assert "scoped-" not in str(list(store.db.iterdump()))
            await gateway._scheduler.close()

    asyncio.run(scenario())


def test_scoped_upgrade_preserves_legacy_pending_for_explicit_recovery(tmp_path, monkeypatch):
    path = tmp_path / "jobs.sqlite"
    with ScheduleStore(path) as store:
        with monkeypatch.context() as legacy:
            legacy.delenv("COMPUTERS_MODEL_ROUTES")
            store.use_external_timer()
            job = store.create("Example", "Check", {"kind": "interval", "seconds": 60}, now=1000)
            old = store.enqueue(job["id"], now=1010)
            old_revision = store.registrations()[0]["revision"]
            store.acknowledge_registration(job["id"], old_revision)
            store.db.execute("ALTER TABLE settings DROP COLUMN scoped_dispatch")
    with ScheduleStore(path) as store:
        store.use_external_timer()
        retired, = store.runs(job["id"])
        assert retired["status"] == "failed" and "explicitly retry" in retired["error"]
        assert store.claim(now=1015, admitted={old["id"]}) is None
        registration, = store.registrations(pending_only=True)
        assert registration["revision"] > old_revision and registration["next_due"] == 1060
        with monkeypatch.context() as cli:
            cli.delenv("COMPUTERS_MODEL_ROUTES")
            run = store.recover(old["id"], acknowledge_duplicate_risk=True, now=1020)
        store.use_external_timer()
        assert store.registrations()[0]["next_due"] == 1020
        assert store._run(run["id"])["status"] == "pending"


@pytest.mark.parametrize("failure", ["rejected", "cancelled", "expired", "edited"])
def test_manual_request_cannot_block_future_timers_after_refusal_or_edit(tmp_path, failure):
    with ScheduleStore(tmp_path / "jobs.sqlite") as store:
        store.use_external_timer()
        job = store.create("Example", "Check", {"kind": "interval", "seconds": 60}, now=1000,
                           duration_seconds=60, owner="owner")
        with pytest.raises(ValueError, match="not found"):
            store.enqueue(job["id"], owner="other")
        run = store.enqueue(job["id"], now=1010, owner="owner")
        revision = store.registrations()[0]["revision"]
        command = (job["id"], revision, "manual", 1010)
        assert store.accept_occurrence(*command, now=1011)["status"] == "deferred"
        store.acknowledge_registration(job["id"], revision,
                                       error="Rejected" if failure == "rejected" else None)
        if failure == "cancelled":
            store.cancel_occurrence(*command)
        elif failure == "rejected":
            assert store.get(job["id"])["registration_revision"] == revision
            assert store.get(job["id"])["registration_status"] == "rejected"
            assert not store.registrations(pending_only=True)
        elif failure == "expired":
            store.accept_occurrence(*command, now=1020)
            assert store.claim(now=1091, admitted={run["id"]}) is None
        elif failure == "edited":
            store.update(job["id"], prompt="Replacement", now=1015)
        assert store._run(run["id"])["status"] in {"failed", "cancelled"}
        assert store.claim(now=1100, admitted={run["id"]}) is None
        if failure != "expired":
            assert store.registrations()[0]["next_due"] == 1060


def test_recovery_retires_previous_occurrence_and_cannot_reuse_its_grant(tmp_path, monkeypatch):
    monkeypatch.setattr("inkbox_codex.schedules.time.time", lambda: 1060)
    cfg = BridgeConfig(identity="example", project_dir=str(tmp_path))
    control = ManagedControl(SimpleNamespace(cfg=cfg), tmp_path / "control.sock")
    with ScheduleStore(schedule_path(cfg)) as store:
        store.use_external_timer()
        job = store.create("Check", "Test prompt", {"kind": "interval", "seconds": 60}, now=1000)
        revision = job["registration_revision"]
        store.acknowledge_registration(job["id"], revision)
        command = {"action": "invoke_schedule", "job_id": job["id"], "revision": revision,
                   "occurrence_id": "old", "due": 1060}
        old = control.schedules(command)["run_id"]
        store.claim(admitted={old})
        active, = store.registrations(pending_only=True)
        assert active["revision"] > revision and active["next_due"] is None
        store.acknowledge_registration(job["id"], active["revision"])
        assert not store.registrations(pending_only=True)
        store.recover_interrupted()
        retry = store.recover(old, acknowledge_duplicate_risk=True)
        assert control.schedules(command)["status"] == "dismissed"
        assert store.claim(admitted={old}) is None
        new, = store.registrations(pending_only=True)
        assert new["revision"] > revision
        store.acknowledge_registration(job["id"], new["revision"])
        second = control.schedules(command | {"revision": new["revision"], "occurrence_id": "new"})
        assert second["run_id"] == retry["id"]
        assert store.claim(admitted={old}) is None
        assert store.claim(admitted={retry["id"]})["id"] == retry["id"]


def test_settings_drain_waits_for_sync_and_admitted_work_only(tmp_path):
    from inkbox_codex.gateway import InkboxGateway

    with ScheduleStore(tmp_path / "jobs.sqlite") as store:
        store.use_external_timer()
        job = store.create("Check", "Test prompt", {"kind": "interval", "seconds": 60}, now=1000)
        run = store.enqueue(job["id"], now=1020)
        scheduler = Scheduler(BridgeConfig(identity="example"), store=store)
        gateway = SimpleNamespace(
            _managed_draining=True, _managed_ingress=0, _scheduler=scheduler,
            _readiness=AsyncMock(return_value={"companion": {"readable": True}, "codex": {"startup_ok": True}}),
            sessions=SimpleNamespace(sessions={}), _companion_receiver=None, _a2a_jobs={}, _hosted_call_jobs={},
        )

        def drain():
            result = asyncio.run(InkboxGateway.managed_status(gateway))
            return result["pending_schedule_sync"], result["active"]

        assert drain() == (1, 0)
        revision = store.registrations()[0]["revision"]
        store.acknowledge_registration(job["id"], revision)
        assert drain() == (0, 0)
        store.accept_occurrence(job["id"], revision, "op", 1020, now=1021)
        scheduler.authorize(run["id"], "op", (MODELS[0], "scoped"))
        assert drain() == (0, 1)
        store.claim(now=1022, admitted=scheduler._grants)
        scheduler._grants.clear()
        assert drain() == (1, 1)
        running, = store.registrations(pending_only=True)
        assert running["next_due"] is None
        store.acknowledge_registration(job["id"], running["revision"])
        assert drain() == (0, 1)
        store.finish(run["id"], "succeeded", now=1023)
        assert drain() == (1, 0)
        finished, = store.registrations(pending_only=True)
        assert finished["revision"] > running["revision"]
        store.acknowledge_registration(job["id"], finished["revision"])
        assert drain() == (0, 0)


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
