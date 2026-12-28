"""Local control never exposes scheduling mutations on public ingress."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientSession, UnixConnector

from inkbox_codex.config import BridgeConfig
from inkbox_codex.managed import ManagedControl
from inkbox_codex.schedules import ScheduleStore, schedule_path


def test_stale_schedule_rejection_is_proven_but_existing_execution_is_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path))
    monkeypatch.setattr('inkbox_codex.schedules.time.time', lambda: 1060)
    cfg = BridgeConfig(identity='test-agent', project_dir=str(tmp_path))
    control = ManagedControl(SimpleNamespace(cfg=cfg), tmp_path / 'control.sock')
    with ScheduleStore(schedule_path(cfg)) as store:
        store.use_external_timer()
        saved = store.create('Example', 'Check', {'kind': 'interval', 'seconds': 60}, now=1000)
        revision = store.registrations()[0]['revision']
        store.acknowledge_registration(saved['id'], revision)
        command = {'action': 'invoke_schedule', 'job_id': saved['id'], 'revision': revision,
                   'occurrence_id': 'original', 'due': 1060}
        accepted = control.schedules(command)
        assert accepted['status'] == 'pending'
        store.update(saved['id'], prompt='Changed', now=1060)
        replay = control.schedules(command)
        assert replay['run_id'] == accepted['run_id']
        assert replay['status'] == 'cancelled'
        assert control.schedules({**command, 'occurrence_id': 'stale', 'due': 1120}) == {
            'status': 'rejected', 'execution_stopped': True, 'reason': 'schedule_changed_or_not_due'}
        assert len(store.runs(saved['id'])) == 1
        store.delete(saved['id'])
        assert control.schedules({**command, 'occurrence_id': 'deleted', 'due': 1180}) == {
            'status': 'rejected', 'execution_stopped': True, 'reason': 'schedule_changed_or_not_due'}
        assert control.schedules(command)['run_id'] == accepted['run_id']


def test_private_socket_dispatches_once_and_returns_bounded_display_metadata(tmp_path, monkeypatch):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path / 'state'))
    monkeypatch.setenv('INKBOX_MANAGED_OWNER_ID', 'test-owner')
    cfg = BridgeConfig(identity='test-agent', project_dir=str(tmp_path))
    with ScheduleStore(schedule_path(cfg)) as store:
        store.use_external_timer()
        job = store.create('Example', 'private prompt', {'kind': 'interval', 'seconds': 60}, now=1000)
        registration, = store.registrations()
    private = tmp_path / 'private'
    private.mkdir(mode=0o700)
    control = ManagedControl(SimpleNamespace(cfg=cfg, sessions=SimpleNamespace(sessions={}), _managed_draining=False, _managed_ingress=0, managed_status=AsyncMock(return_value={'ready': True})), private / 'control.sock')

    async def scenario():
        await control.start()
        try:
            assert control.path.stat().st_mode & 0o777 == 0o600
            async with ClientSession(connector=UnixConnector(path=str(control.path))) as client:
                async def call(data):
                    async with client.post('http://localhost/control', json=data) as response:
                        return response.status, await response.json()
                code, metadata = await call({'action': 'schedules'})
                assert code == 200
                assert metadata['schedules'][0]['display']['task']['prompt'] == 'private prompt'
                status, health = await call({'action': 'status'})
                assert status == 200 and health['ready']
                assert health['capabilities']['normalized_chat'] == 1
                assert health['capabilities']['schedule_rejection_ack'] == 1
                assert (await call({'action': 'acknowledge_schedule', 'job_id': job['id'], 'revision': registration['revision']}))[0] == 200
                dispatch = {'action': 'invoke_schedule', 'job_id': job['id'], 'revision': registration['revision'],
                            'occurrence_id': 'test-occurrence', 'due': 1060}
                first = await call(dispatch)
                assert first[0] == 200
                assert await call(dispatch) == first
                assert set(first[1]) == {'run_id', 'status', 'execution'}
                assert first[1]['execution'] == {
                    'native_run_id': first[1]['run_id'], 'started_at': None,
                    'finished_at': None, 'output_source_ids': [],
                }
                assert (await call({'action': 'drain'}))[0] == 200
                assert (await call(dispatch))[0] == 503
                assert (await call({'action': 'resume'}))[0] == 200
                assert await call(dispatch) == first
                assert (await call({'action': 'status', 'unexpected': 'secret'}))[0] == 409
                assert (await call({'action': 'invoke_schedule', 'job_id': [], 'revision': True}))[0] == 409
        finally:
            await control.close()
        assert not control.path.exists()
    asyncio.run(scenario())


@pytest.mark.parametrize('kind', ['public_directory', 'existing_file', 'symlink'])
def test_socket_refuses_unsafe_paths(tmp_path, kind):
    directory = tmp_path / 'private'
    directory.mkdir(mode=0o700)
    path = directory / 'control.sock'
    if kind == 'public_directory':
        directory.chmod(0o755)
    elif kind == 'existing_file':
        path.write_text('preserve')
    else:
        path.symlink_to(directory / 'missing')
    control = ManagedControl(None, path)
    with pytest.raises(ValueError):
        asyncio.run(control.start())
    if kind == 'existing_file':
        assert path.read_text() == 'preserve'
    if kind == 'symlink':
        assert path.is_symlink()


def test_pending_registration_is_honest_and_acknowledgement_clears_it(tmp_path):
    with ScheduleStore(tmp_path / 'jobs.db') as store:
        store.use_external_timer()
        job = store.create('Example', 'Do work', {'kind': 'interval', 'seconds': 60})
        assert job['registration_status'] == 'pending'
        assert 'not yet confirmed' in job['notice']
        store.acknowledge_registration(job['id'], job['registration_revision'])
        saved = store.get(job['id'])
        assert saved['registration_status'] == 'registered'
        assert 'notice' not in saved


def test_rejection_is_durable_not_retried_and_edit_can_register_same_job(tmp_path, monkeypatch):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path))
    cfg = BridgeConfig(identity='test-agent', project_dir=str(tmp_path))
    control = ManagedControl(SimpleNamespace(cfg=cfg), tmp_path / 'control.sock')
    with ScheduleStore(schedule_path(cfg)) as store:
        store.use_external_timer()
        job = store.create('Example', 'Check', {'kind': 'interval', 'seconds': 300}, now=1000)
        revision = job['registration_revision']
        control.schedules({'action': 'acknowledge_schedule', 'job_id': job['id'], 'revision': revision,
                           'error': 'Minimum interval is 10 minutes (600 seconds).'})
        rejected = store.get(job['id'])
        assert rejected['registration_status'] == 'rejected'
        assert '10 minutes' in rejected['notice']
        assert not store.registrations()[0]['registered']
        assert control.schedules({'action': 'schedules'}) == {'schedules': []}
        assert control.schedules({'action': 'invoke_schedule', 'job_id': job['id'], 'revision': revision,
                                  'occurrence_id': 'rejected', 'due': 1300})['status'] == 'rejected'
        edited = store.update(job['id'], schedule={'kind': 'interval', 'seconds': 600}, now=1100)
        assert edited['registration_status'] == 'pending' and edited['registration_error'] is None
        pending, = control.schedules({'action': 'schedules'})['schedules']
        assert pending['job_id'] == job['id'] and pending['revision'] > revision
        control.schedules({'action': 'acknowledge_schedule', 'job_id': job['id'], 'revision': pending['revision']})
        assert store.get(job['id'])['registration_status'] == 'registered'
        assert control.schedules({'action': 'schedules'}) == {'schedules': []}
    with ScheduleStore(schedule_path(cfg)) as restarted:
        assert restarted.get(job['id'])['registration_status'] == 'registered'
        assert len(restarted.list_jobs()) == 1


def test_drain_fences_new_webhooks_without_interrupting_admitted_ingress():
    from inkbox_codex.gateway import InkboxGateway

    async def scenario():
        entered, release = asyncio.Event(), asyncio.Event()
        async def accept(request):
            entered.set()
            await release.wait()
            return 'accepted'
        gateway = SimpleNamespace(_managed_draining=False, _managed_ingress=0, _accept_webhook=accept)
        task = asyncio.create_task(InkboxGateway._handle_webhook(gateway, None))
        await entered.wait()
        assert gateway._managed_ingress == 1
        gateway._managed_draining = True
        assert (await InkboxGateway._handle_webhook(gateway, None)).status == 503
        assert not task.done()
        release.set()
        assert await task == 'accepted'
        assert gateway._managed_ingress == 0
    asyncio.run(scenario())


def test_unicode_questions_fit_actual_handler_wire_budget(tmp_path):
    import json
    from inkbox_codex.managed_chat import ChatRuntime
    from tests.test_managed_chat import spec
    async def scenario():
        ready = asyncio.Event()
        async def run(value, emit, ask):
            ready.set()
            await ask({"kind": "question", "fields": [
                {"id": f"q{i}", "type": "text", "label": "🙂" * 1900} for i in range(2)
            ]})
            return {"text": "Done"}
        async def cancel(_):
            pass
        runtime = ChatRuntime(tmp_path / 'chat.sqlite', 'owner', run, cancel)
        control = ManagedControl(SimpleNamespace(_managed_draining=False), tmp_path / 'control.sock')
        control.chat = runtime
        try:
            await runtime.control({"action": "chat_start", "spec": spec()})
            await ready.wait()
            async def body():
                return {"action": "chat_events", "run_id": "turn", "after": 0}
            response = await control.handle(SimpleNamespace(json=body))
            assert response.status == 200
            assert len(response.body) <= 65536
            value = json.loads(response.body)
            assert value['receipt']['requests'][0]['payload']['fields'][0]['label'] == '🙂' * 1900
            assert any(e['kind'] == 'interaction.created' for e in value['events'])
        finally:
            await runtime.close()
    asyncio.run(scenario())


def test_rejected_registration_does_not_pin_managed_lifecycle(tmp_path):
    from inkbox_codex.gateway import InkboxGateway
    with ScheduleStore(tmp_path / 'jobs.sqlite') as store:
        store.use_external_timer()
        job = store.create('Example', 'Check', {'kind': 'interval', 'seconds': 600}, now=1000)
        gateway = InkboxGateway.__new__(InkboxGateway)
        gateway._readiness = AsyncMock(return_value={'companion': {'readable': True}, 'codex': {'startup_ok': True}})
        gateway.sessions = SimpleNamespace(sessions={})
        gateway._companion_receiver = SimpleNamespace(last_completed_unix_ms=0)
        gateway._managed_draining = False
        gateway._managed_ingress = 0
        gateway._hosted_call_jobs = {}
        gateway._a2a_jobs = {}
        gateway._scheduler = SimpleNamespace(store=store, _unrecorded_hosts=set())
        assert asyncio.run(gateway.managed_status())['pending_schedule_sync'] == 1
        store.acknowledge_registration(job['id'], store.registrations()[0]['revision'], error='Minimum interval is 10 minutes')
        assert store.registrations()[0]['registered'] is False
        assert asyncio.run(gateway.managed_status())['pending_schedule_sync'] == 0


def test_unsettled_failed_delivery_does_not_make_status_unknown(tmp_path):
    from uuid import uuid4
    from inkbox_codex.gateway import InkboxGateway
    from inkbox_codex.managed_inbox import ManagedInbox
    from tests.test_managed_inbox import event
    activation = str(uuid4())
    inbox = ManagedInbox(tmp_path / 'inbox' / 'events.sqlite3', activation)
    with ScheduleStore(tmp_path / 'jobs.sqlite') as store:
        store.use_external_timer()
        gateway = InkboxGateway.__new__(InkboxGateway)
        gateway._readiness = AsyncMock(return_value={'companion': {'readable': True}, 'codex': {'startup_ok': True}})
        gateway.sessions = SimpleNamespace(sessions={})
        gateway._companion_receiver = SimpleNamespace(last_completed_unix_ms=0)
        gateway._managed_draining = False
        gateway._managed_ingress = 0
        gateway._hosted_call_jobs = {}
        gateway._a2a_jobs = {}
        gateway._scheduler = SimpleNamespace(store=store, _unrecorded_hosts=set())
        gateway._managed_control = SimpleNamespace(ingress=SimpleNamespace(inbox=inbox, tasks=[]), chat=None)
        try:
            for number, failure in ((1, None), (2, 'model_quota_exceeded')):
                inbox.accept(event(activation, number))
                inbox.claim()
                inbox.finish(event(activation, number)['id'], completed=False, failure=failure)
            status = asyncio.run(gateway.managed_status())
            assert status['unknown'] is False and status['active'] == 0
            assert (status['unsettled'], status['review_required']) == (1, 0)
            assert status['last_delivery_failure']['code'] == 'model_quota_exceeded'
            assert status['last_delivery_failure']['event_id'] == event(activation, 2)['id']
        finally:
            inbox.close()


@pytest.mark.parametrize('status, error, code', [
    ('failed', 'A scheduled tool call failed; inspect the execution output', 'native_tool_failed'),
    ('failed', 'Private error details', None),
    ('uncertain', 'A scheduled tool call failed; inspect the execution output', None),
    ('succeeded', '', None),
])
def test_schedule_poll_reports_only_confirmed_tool_failure(tmp_path, monkeypatch, status, error, code):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path))
    monkeypatch.setattr('inkbox_codex.schedules.time.time', lambda: 1060)
    cfg = BridgeConfig(identity='test-agent', project_dir=str(tmp_path))
    control = ManagedControl(SimpleNamespace(cfg=cfg), tmp_path / 'control.sock')
    with ScheduleStore(schedule_path(cfg)) as store:
        store.use_external_timer()
        job = store.create('Example', 'Check', {'kind': 'interval', 'seconds': 60}, now=1000)
        revision = store.registrations()[0]['revision']
        store.acknowledge_registration(job['id'], revision)
        command = {'action': 'invoke_schedule', 'job_id': job['id'], 'revision': revision,
                   'occurrence_id': 'one', 'due': 1060}
        accepted = control.schedules(command)
        assert 'error_code' not in accepted
        run_id = store.claim()['id']
        store.mark_running(run_id, 'thread')
        store.finish(run_id, status, result='Private output', error=error)
        receipt = control.schedules(command)
        assert receipt == control.schedules(command)
        assert receipt['run_id'] == run_id == accepted['run_id']
        assert control.schedules(command | {'action': 'cancel_schedule'}) == receipt
        assert receipt['status'] == status
        assert receipt.get('error_code') == code
        assert receipt.get('execution_stopped', False) == (status == 'uncertain')
        assert 'Private' not in str(receipt)
        assert 'inspect the execution output' not in str(receipt)
        assert len(store.runs(job['id'])) == 1


def test_delivery_receipt_uses_only_the_private_inbox(tmp_path):
    command = {'action': 'delivery_receipt', 'event_id': 'evt_' + 'c' * 64, 'activation_id': 'owner', 'attempt': 2}
    control = ManagedControl(SimpleNamespace(), tmp_path / 'control.sock')
    request = SimpleNamespace(json=AsyncMock(return_value=command))
    assert asyncio.run(control.handle(request)).status == 409
    calls = []

    def reconcile(value):
        calls.append(value)
        return {'receipt_id': 'b' * 32}

    control.ingress = SimpleNamespace(inbox=SimpleNamespace(reconcile_delivery=reconcile))
    result = asyncio.run(control.handle(request))
    assert result.status == 200 and calls == [command]


@pytest.mark.parametrize('manual', [False, True])
def test_denied_occurrence_advances_once_without_replay(tmp_path, monkeypatch, manual):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path))
    monkeypatch.setenv('COMPUTERS_MODEL_ROUTES', '[]')
    monkeypatch.setattr('inkbox_codex.schedules.time.time', lambda: 1050 if manual else 1061)
    cfg = BridgeConfig(identity='test-agent', project_dir=str(tmp_path))
    control = ManagedControl(SimpleNamespace(cfg=cfg), tmp_path / 'control.sock')
    with ScheduleStore(schedule_path(cfg)) as store:
        store.use_external_timer()
        saved = store.create('Example', 'Check', {'kind': 'interval', 'seconds': 60}, now=1000, catch_up=True)
        if manual:
            store.enqueue(saved['id'], now=1050)
        registration, = store.registrations(pending_only=True)
        store.acknowledge_registration(saved['id'], registration['revision'])
        command = {'action': 'cancel_schedule', 'skip': True, 'job_id': saved['id'],
                   'revision': registration['revision'], 'occurrence_id': 'skipped',
                   'due': registration['next_due_token']}
        assert control.schedules(command) == {'status': 'missed'}
        assert control.schedules(command) == {'status': 'missed'}
        assert store.claim(now=1062) is None
        assert store.runs(saved['id'])[0]['status'] == ('failed' if manual else 'missed')
        next_job, = store.registrations(pending_only=True)
        assert next_job['enabled'] and next_job['next_due'] == (1060 if manual else 1120)
        store.acknowledge_registration(saved['id'], next_job['revision'])
        receipt = store.accept_occurrence(saved['id'], next_job['revision'], 'recovered',
                                          next_job['next_due_token'], now=next_job['next_due'])
        assert receipt['status'] == 'pending'
        assert receipt['count'] == 1
