"""Safe pre-submission outages recover without another delivery or operator action."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from inkbox_codex import companion
from inkbox_codex.codex_client import CodexStartupError
from inkbox_codex.companion import Event, inbox_summary
from tests.test_companion import drained, fixture, harness


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv('INKBOX_CODEX_HOME', str(tmp_path))
    monkeypatch.setattr(companion, 'RETRY_MAX_SECONDS', 0.001)


def pause_after_seven_failures(receiver):
    paused, resume = asyncio.Event(), asyncio.Event()
    drain = receiver._drain

    async def gated_drain(scope):
        # Observe the failed receipt before the next automatic retry resets it to pending.
        if receiver.attempts.get(scope) == 7:
            paused.set()
            await resume.wait()
        await drain(scope)

    receiver._drain = gated_drain
    return paused, resume


@pytest.mark.parametrize('channel', ['phone', 'imessage', 'mail'])
def test_startup_outage_recovers_after_more_than_five_failures_without_new_input(channel):
    async def scenario():
        envelope = fixture(channel)
        receiver, _, session, sent = harness(envelope)
        host = session._client
        paused, resume = pause_after_seven_failures(receiver)

        async def ensure():
            if not resume.is_set():
                raise CodexStartupError('Codex startup temporarily unavailable')
            return host

        session._ensure_client = AsyncMock(side_effect=ensure)
        try:
            await receiver.accept(envelope)
            await asyncio.wait_for(paused.wait(), 1)
            assert session._ensure_client.await_count == 7
            assert receiver.inbox.db.execute('SELECT state FROM events').fetchone()[0] == 'failed'
            assert inbox_summary(receiver.cfg)['blocked_conversations'] == 1
            assert not host.events and not sent
            assert not receiver.inbox.db.execute('SELECT 1 FROM activations').fetchone()
            resume.set()
            await drained(receiver)
            assert session._ensure_client.await_count == 8
            assert [kind for kind, _ in host.events] == ['run']
            assert len(sent) == 1
            assert receiver.inbox.db.execute('SELECT state FROM events').fetchone()[0] == 'done'
            assert inbox_summary(receiver.cfg)['blocked_conversations'] == 0
            assert not receiver.retries
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_saved_answer_retries_preflight_forever_without_regenerating():
    async def scenario():
        envelope = fixture()
        receiver, _, session, sent = harness(envelope)
        paused, resume = pause_after_seven_failures(receiver)
        original_send = session.send_fn

        async def send(*args):
            if not resume.is_set():
                raise PermissionError('Temporary local delivery restriction')
            receiver.reply_sending(args[3])
            await original_send(*args)

        session.send_fn = AsyncMock(side_effect=send)
        try:
            await receiver.accept(envelope)
            await asyncio.wait_for(paused.wait(), 1)
            assert session.send_fn.await_count == 7
            assert receiver.inbox.db.execute('SELECT state FROM events').fetchone()[0] == 'failed'
            assert len(session._client.events) == 1
            assert not sent
            resume.set()
            await drained(receiver)
            assert session.send_fn.await_count == 8
            assert len(session._client.events) == len(sent) == 1
            assert not receiver.inbox.db.execute('SELECT 1 FROM replies').fetchone()
            assert receiver.inbox.db.execute('SELECT state FROM events').fetchone()[0] == 'done'
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_closing_gateway_cancels_automatic_retries():
    async def scenario():
        envelope = fixture()
        receiver, _, session, _ = harness(envelope)
        session._ensure_client = AsyncMock(side_effect=CodexStartupError('unavailable'))
        await receiver.accept(envelope)
        await drained(receiver)
        assert receiver.retries
        await receiver.close()
        attempts = session._ensure_client.await_count
        await asyncio.sleep(0.01)
        assert session._ensure_client.await_count == attempts
        assert all(timer.cancelled() for timer in receiver.retries.values())
    asyncio.run(scenario())


def test_restart_automatically_retries_persisted_known_preflight_failure():
    async def scenario():
        envelope = fixture()
        receiver, _, _, _ = harness(envelope)
        receiver.inbox.accept(Event.parse(envelope))
        receiver.inbox.state(envelope['id'], 'failed')
        await receiver.close()
        receiver, _, session, sent = harness(envelope)
        try:
            receiver.recover()
            await drained(receiver)
            assert len(session._client.events) == len(sent) == 1
            assert receiver.inbox.db.execute('SELECT state FROM events').fetchone()[0] == 'done'
        finally:
            await receiver.close()
    asyncio.run(scenario())


def test_heartbeat_recovery_is_harmless_after_receiver_closes():
    async def scenario():
        receiver, _, _, _ = harness(fixture())
        await receiver.close()
        receiver.recover()
        assert not receiver.tasks
    asyncio.run(scenario())
