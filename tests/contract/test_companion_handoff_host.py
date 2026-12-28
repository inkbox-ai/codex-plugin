"""A handoff starts real Codex turns for guests, and only while it runs."""
import asyncio
import json
import shutil
import threading
from http.server import ThreadingHTTPServer

import pytest

from inkbox_codex.codex_client import CodexAppServerClient
from tests.contract.test_host_interface import _free_port
from tests.live import mock_openai
from tests.test_companion import fixture, harness, isolated  # noqa: F401
from tests.test_companion_handoff import guest_says, sponsor_says

CODEX_BIN = shutil.which('codex')
pytestmark = pytest.mark.skipif(CODEX_BIN is None, reason='requires real codex CLI')


@pytest.mark.parametrize('channel', ['phone', 'imessage', 'mail'])
def test_handoff_runs_guest_turns_on_the_real_host_until_it_ends(tmp_path, monkeypatch, channel):
    requests = []

    class Handler(mock_openai.Handler):
        def _respond_responses(self, request):
            requests.append(request)
            super()._respond_responses(request)

    server = ThreadingHTTPServer(('127.0.0.1', _free_port()), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home = tmp_path / 'codex-home'
    home.mkdir()
    (home / 'config.toml').write_text(
        'model="mock-model"\nmodel_provider="mock"\n'
        '[model_providers.mock]\nname="Mock"\n'
        f'base_url="http://127.0.0.1:{server.server_port}/v1"\nwire_api="responses"\n'
    )
    monkeypatch.setenv('CODEX_HOME', str(home))

    async def scenario():
        e = fixture(channel)
        # The owner's usual setting: only their own mentioned messages start work.
        r, _, s, sent = harness(e, reply_mode='mention', response_mode='safe')
        if channel == 'mail':
            s.identity_info['email'] = 'agent@example.com'
        s.cfg.project_dir = str(tmp_path)
        s.cfg.codex_bin, s.cfg.codex_model, s.cfg.codex_sandbox = CODEX_BIN, 'mock-model', 'read-only'
        host = CodexAppServerClient(s.cfg, developer_instructions='contract-test')
        s._client = host

        async def deliver(envelope):
            await r.accept(envelope)
            await asyncio.wait_for(asyncio.gather(*r.tasks.values()), 30)

        try:
            await host.connect()
            await deliver(e)
            baseline, replies = len(requests), len(sent)

            await deliver(guest_says(e, 2, '@agent which day works best?'))
            assert len(requests) == baseline and len(sent) == replies

            await deliver(sponsor_says(e, 3, '@agent /handoff 5 Help the group pick a meeting day'))
            assert len(requests) == baseline  # answered by the bridge, not the model
            assert len(sent) == replies + 1 and 'For the next 5 minutes' in sent[-1][1]

            await deliver(guest_says(e, 4, '@agent which day would work best?'))
            assert len(requests) == baseline + 1 and len(sent) == replies + 2
            model_input = json.dumps(requests[-1]['input'])
            assert 'Help the group pick a meeting day' in model_input
            assert 'do not deviate from it' in model_input
            assert 'sender_access=sponsored' in model_input
            # Earlier quiet context reached the same thread exactly once.
            assert model_input.count('@agent which day works best?') == 1
            assert model_input.count('@agent /handoff 5 Help the group pick a meeting day') == 1

            await deliver(sponsor_says(e, 5, '@agent /handoff off'))
            assert len(requests) == baseline + 1
            assert sent[-1][1].startswith('Handoff ended')

            await deliver(guest_says(e, 6, '@agent and what about Friday?'))
            assert len(requests) == baseline + 1 and len(sent) == replies + 3
        finally:
            await r.close()
            await host.disconnect()

    try:
        asyncio.run(scenario())
    finally:
        server.shutdown()
        server.server_close()
