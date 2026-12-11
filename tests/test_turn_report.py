import asyncio
import json
import socket
import tempfile
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from aiohttp import web

from inkbox_codex import turn_report
from inkbox_codex.codex_client import CodexAppServerError, CodexTurnFailed
from inkbox_codex.managed_ingress import ManagedIngress
from inkbox_codex.managed_work import TurnQueue, finish
from inkbox_codex.sessions import _Turn
from tests.test_managed_inbox import event

EVENT = 'evt_' + 'a' * 64


@pytest.fixture
def receiver(monkeypatch):
    directory = tempfile.mkdtemp()
    path = str(Path(directory) / 'r.sock')
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    sock.bind(path)
    sock.settimeout(2)
    monkeypatch.setenv(turn_report.ENV, path)
    yield sock
    sock.close()


def receive(sock):
    data = sock.recv(1 << 20)
    assert len(data) <= turn_report.LIMIT
    return json.loads(data.decode())


def raise_and_catch(error):
    try:
        raise error
    except Exception as caught:  # noqa: BLE001
        return caught


def test_unset_socket_sends_nothing(monkeypatch):
    monkeypatch.delenv(turn_report.ENV, raising=False)
    monkeypatch.setattr(socket, 'socket', lambda *a: pytest.fail('socket opened'))
    turn_report.report(EVENT, 'failed', error=RuntimeError('boom'))


def test_started_and_completed_have_no_failure_fields(receiver):
    turn_report.report(EVENT, 'started', started_unix_ms=1)
    assert receive(receiver) == {'version': 1, 'event_id': EVENT, 'state': 'started', 'started_unix_ms': 1}
    turn_report.report(EVENT, 'completed', error=RuntimeError('ignored'), reason='timeout',
                       started_unix_ms=1, finished_unix_ms=2)
    assert receive(receiver) == {'version': 1, 'event_id': EVENT, 'state': 'completed',
                                 'started_unix_ms': 1, 'finished_unix_ms': 2}


def test_failed_and_unknown_carry_reason_and_error(receiver):
    turn_report.install()
    turn_report.logger.warning('line before failure')
    turn_report.report(EVENT, 'failed', error=raise_and_catch(ValueError('bad input')))
    body = receive(receiver)
    assert body['state'] == 'failed' and body['reason'] == 'internal_error'
    assert body['error']['type'] == 'ValueError' and body['error']['message'] == 'bad input'
    assert 'raise error' in body['error']['stack']
    assert 'line before failure' in body['error']['log_tail']
    turn_report.report(EVENT, 'unknown', reason='crashed')
    assert receive(receiver) == {'version': 1, 'event_id': EVENT, 'state': 'unknown', 'reason': 'crashed'}
    turn_report.report(EVENT, 'unknown')
    assert receive(receiver) == {'version': 1, 'event_id': EVENT, 'state': 'unknown'}


@pytest.mark.parametrize(('error', 'reason'), [
    (TimeoutError('agent turn did not finish within 30 minutes'), 'timeout'),
    (CodexAppServerError('Codex did not finish within 600s, so I restarted it.'), 'timeout'),
    (CodexAppServerError('Codex app-server exited'), 'crashed'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'unauthorized'}), 'model_auth_rejected'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': {'httpConnectionFailed': {'httpStatusCode': 401}}}),
     'model_auth_rejected'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'modelNotFound'}), 'model_auth_rejected'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'usageLimitExceeded'}), 'model_quota_exhausted'),
    (CodexTurnFailed({'error_code': 'included_credits_exhausted'}), 'model_quota_exhausted'),
    (CodexTurnFailed({'message': "Error code: 429 - {'error': {'code': 'insufficient_quota'}}",
                      'codexErrorInfo': {'responseTooManyFailedAttempts': {'httpStatusCode': 429}}}), 'model_quota_exhausted'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': {'responseStreamConnectionFailed': {'httpStatusCode': 429}}}),
     'model_rate_limited'),
    (CodexTurnFailed({'error_code': 'model_rate_limited'}), 'model_rate_limited'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'sandboxError'}), 'tool_error'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'internalServerError'}), 'model_error'),
    (CodexTurnFailed('turn failed'), 'model_error'),
    (RuntimeError('anything else'), 'internal_error'),
])
def test_reason_mapping(error, reason):
    assert turn_report.reason_for(error) == reason


def test_large_error_is_truncated_to_one_datagram(receiver, monkeypatch):
    monkeypatch.setattr(turn_report, '_tail', ['log ' * 10000 + 'newest'])
    error = raise_and_catch(RuntimeError('é"' * 40000 + 'end'))
    turn_report.report(EVENT, 'failed', error=error, started_unix_ms=1, finished_unix_ms=2)
    body = receive(receiver)
    assert body['finished_unix_ms'] == 2
    assert body['error']['message'].startswith('é"') and not body['error']['message'].endswith('end')
    assert body['error']['log_tail'].endswith('newest')


def test_socket_errors_are_swallowed(monkeypatch):
    monkeypatch.setenv(turn_report.ENV, str(Path(tempfile.mkdtemp()) / 'missing.sock'))
    turn_report.report(EVENT, 'failed', error=RuntimeError('boom'))


def test_full_receiver_does_not_block(receiver):
    receiver.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1)
    for _ in range(500):
        turn_report.report(EVENT, 'started', started_unix_ms=1)


def test_ingress_reports_turn_outcomes_and_interrupted_turns(receiver, tmp_path, monkeypatch):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path))
    activation = str(uuid4())

    async def scenario():
        queue = TurnQueue()

        async def route(name, payload):
            queue.put_nowait(_Turn(text=payload['id']))
            return web.json_response({'ok': True})
        gateway = SimpleNamespace(cfg=SimpleNamespace(base_url='https://api.example.test', identity='example'),
                                  _route_inkbox_event=route)
        ingress = ManagedIngress(gateway, activation)
        try:
            for number in (1, 2, 3):
                ingress.inbox.accept(event(activation, number))
            # Simulate a turn left running when a previous process exited.
            ingress.inbox.db.execute("UPDATE deliveries SET state='unknown' WHERE event_id=?",
                                     (event(activation, 3)['id'],))
            ingress.start()
            assert receive(receiver) == {'version': 1, 'event_id': event(activation, 3)['id'],
                                         'state': 'unknown', 'reason': 'crashed'}
            one = await asyncio.wait_for(queue.get(), 2)
            two = await asyncio.wait_for(queue.get(), 2)
            started = [receive(receiver), receive(receiver)]
            assert {item['state'] for item in started} == {'started'}
            finish(one, 'completed')
            await asyncio.sleep(0.05)
            done = receive(receiver)
            assert done['state'] == 'completed' and done['event_id'] == one.text
            assert done['finished_unix_ms'] >= done['started_unix_ms']
            failure = CodexTurnFailed({'message': 'denied', 'codexErrorInfo': 'unauthorized'})
            finish(two, 'failed', failure)
            await asyncio.sleep(0.05)
            failed = receive(receiver)
            assert failed['state'] == 'failed' and failed['reason'] == 'model_auth_rejected'
            assert failed['error']['type'] == 'CodexTurnFailed'
        finally:
            await ingress.close()
    asyncio.run(scenario())


def test_ingress_reports_uncertain_turn_as_unknown(receiver, tmp_path, monkeypatch):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path))
    activation = str(uuid4())

    async def scenario():
        queue = TurnQueue()

        async def route(name, payload):
            queue.put_nowait(_Turn(text=payload['id']))
            return web.json_response({'ok': True})
        gateway = SimpleNamespace(cfg=SimpleNamespace(base_url='https://api.example.test', identity='example'),
                                  _route_inkbox_event=route)
        ingress = ManagedIngress(gateway, activation)
        try:
            ingress.inbox.accept(event(activation))
            ingress.start()
            turn = await asyncio.wait_for(queue.get(), 2)
            assert receive(receiver)['state'] == 'started'
            finish(turn, 'uncertain')
            await asyncio.sleep(0.05)
            body = receive(receiver)
            assert body['state'] == 'unknown' and 'reason' not in body and 'error' not in body
        finally:
            await ingress.close()
    asyncio.run(scenario())


@pytest.mark.parametrize(('error', 'code'), [
    (CodexTurnFailed({'message': 'Quota exceeded.', 'codexErrorInfo': 'usageLimitExceeded'}), 'model_quota_exceeded'),
    (CodexTurnFailed({'message': "Error code: 429 - {'error': {'code': 'insufficient_quota'}}",
                      'codexErrorInfo': {'responseTooManyFailedAttempts': {'httpStatusCode': 429}}}),
     'model_quota_exceeded'),
    (CodexTurnFailed({'error_code': 'included_credits_exhausted'}), 'model_quota_exceeded'),
    (CodexTurnFailed({'message': 'unexpected status 402 Payment Required: payment_required, url: http://127.0.0.1/v1/responses',
                      'codexErrorInfo': 'other'}), 'model_quota_exceeded'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': {'responseStreamConnectionFailed': {'httpStatusCode': 402}}}),
     'model_quota_exceeded'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'unauthorized'}), 'model_auth_failed'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': {'httpConnectionFailed': {'httpStatusCode': 401}}}),
     'model_auth_failed'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'modelNotFound'}), 'model_auth_failed'),
    (CodexTurnFailed({'error_code': 'model_key_invalid'}), 'model_auth_failed'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': {'responseTooManyFailedAttempts': {'httpStatusCode': 503}}}),
     'model_unavailable'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': {'responseStreamConnectionFailed': {'httpStatusCode': 429}}}),
     'model_unavailable'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'serverOverloaded'}), 'model_unavailable'),
    (CodexTurnFailed({'error_code': 'model_upstream_failed'}), 'model_unavailable'),
    (CodexTurnFailed({'message': 'unexpected status 402: {"error":{"reason":"spending_limit_reached"}}'}),
     'model_quota_exceeded'),
    (CodexTurnFailed({'message': 'unexpected status 429: {"error":{"reason":"model_capacity_reserved"}}',
                      'codexErrorInfo': {'responseTooManyFailedAttempts': {'httpStatusCode': 429}}}),
     'model_quota_exceeded'),
    (CodexTurnFailed({'message': 'unexpected status 402: {"error":{"reason":"customer_credits_exhausted"}}'}),
     'model_quota_exceeded'),
    (CodexTurnFailed({'message': 'unexpected status 400: {"error":{"message":"model key invalid: customer_model_key_rejected"}}'}),
     'model_auth_failed'),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'contextWindowExceeded'}), None),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': 'sandboxError'}), None),
    (CodexTurnFailed({'message': 'x', 'codexErrorInfo': {'responseStreamDisconnected': {'httpStatusCode': None}}}), None),
    (CodexTurnFailed('turn failed'), None),
    (CodexAppServerError('Codex app-server exited'), None),
    (TimeoutError('agent turn did not finish within 30 minutes'), None),
    (RuntimeError('anything else'), None),
    (None, None),
])
def test_delivery_failure_mapping(error, code):
    assert turn_report.delivery_failure(error) == code
