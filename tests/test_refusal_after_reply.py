import asyncio

import pytest

from inkbox_codex import terminal_reply
from inkbox_codex.codex_client import CodexTurnFailed
from inkbox_codex.config import BridgeConfig
from inkbox_codex.managed_work import DeliveryWork, scope
from inkbox_codex.sessions import ContactSession, _Turn

QUOTA = {'message': 'Quota exceeded.', 'codexErrorInfo': 'usageLimitExceeded'}


class Client:
    thread_id = None
    turn_started = None

    def __init__(self, error):
        self.error = error

    async def run(self, *args, **kwargs):
        raise CodexTurnFailed(self.error)

    run_detailed = run


def run_turn(monkeypatch, tmp_path, error, receipt):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path))
    monkeypatch.setattr(terminal_reply, 'settlement', lambda remote, bound, journal: receipt)
    sent = []

    async def send_fn(chat_id, text, mode, meta):
        sent.append(text)

    async def scenario():
        session = ContactSession(
            chat_id='c', cfg=BridgeConfig(permission_timeout_s=2.0, project_dir=str(tmp_path)), send_fn=send_fn,
            mcp_server_config={}, identity_info={'handle': 't', 'email': '', 'phone': '', 'id': 'identity',
                                                 'api_origin': 'http://127.0.0.1:9'})

        async def client():
            return Client(error)
        session._ensure_client = client
        work = DeliveryWork()
        with scope((work,)):
            await session._queue.put(_Turn(text='x', reply_mode='sms', reply_meta={'message_id': 'in'}))
        work.seal()
        await session._drain()
        return await work.done, work.failure, work.uncertain
    return asyncio.run(scenario()), sent


@pytest.mark.parametrize('error', [QUOTA, {'message': 'x', 'codexErrorInfo': 'contextWindowExceeded'}])
def test_failure_after_an_accepted_reply_completes_without_an_apology(monkeypatch, tmp_path, error):
    (done, failure, uncertain), sent = run_turn(monkeypatch, tmp_path, error, 'accepted')
    assert (done, failure, uncertain, sent) == (True, None, False, [])


def test_failure_after_an_unconfirmed_reply_stays_unknown(monkeypatch, tmp_path):
    (done, failure, uncertain), sent = run_turn(monkeypatch, tmp_path, QUOTA, 'uncertain')
    assert (done, failure, uncertain, sent) == (False, None, True, [])


def test_failure_without_a_reply_settles_with_its_code_and_one_apology(monkeypatch, tmp_path):
    (done, failure, uncertain), sent = run_turn(monkeypatch, tmp_path, QUOTA, None)
    assert (done, failure, uncertain) == (False, 'model_quota_exceeded', False)
    assert len(sent) == 1 and sent[0].startswith('Sorry')
