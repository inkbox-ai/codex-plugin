"""Dispatch durable managed deliveries through the existing channel handlers."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path

from . import turn_report
from .managed_inbox import ManagedInbox
from .managed_work import DeliveryWork, scope

logger = logging.getLogger(__name__)


class ManagedIngress:
    def __init__(self, gateway, activation):
        self.gateway = gateway
        key = hashlib.sha256(f'{gateway.cfg.base_url}|{gateway.cfg.identity}'.encode()).hexdigest()
        root = Path(os.getenv('INKBOX_CODEX_HOME') or Path.home() / '.inkbox-codex')
        self.inbox = ManagedInbox(root / 'managed' / key / 'events.sqlite3', activation)
        self.tasks = []

    def start(self):
        if os.getenv(turn_report.ENV):
            turn_report.install()
            # Turns cut off by a previous process exit were never finished.
            for (event_id,) in self.inbox.db.execute(
                    "SELECT event_id FROM deliveries WHERE activation=? AND state='unknown' AND finished IS NULL"
                    " AND settled_at IS NULL AND json_extract(payload,'$.hosted_delivery.starts_agent')=1"
                    " AND json_extract(payload,'$.companion') IS NULL", (self.inbox.activation_id,)).fetchall():
                turn_report.report(event_id, 'unknown', reason='crashed')
        self.tasks = [asyncio.create_task(self.loop()) for _ in range(4)]
        self.tasks.append(asyncio.create_task(self.loop(protocol_only=True)))
        runtime = getattr(self.gateway, "conversation_runtime", None)
        if runtime and hasattr(runtime, "maintain"):
            self.tasks.append(asyncio.create_task(runtime.maintain(self.inbox)))

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()
        self.inbox.close()

    async def loop(self, *, protocol_only=False):
        while True:
            claimed = self.inbox.claim(protocol_only=protocol_only)
            if claimed is None:
                await asyncio.sleep(0.25)
                continue
            event_id, payload = claimed
            # Companion handoffs and protocol events do not run a turn under this delivery.
            reported = bool(payload.get('hosted_delivery', {}).get('starts_agent')) and payload.get('companion') is None
            started = turn_report.now_ms()
            if reported:
                turn_report.report(event_id, 'started', started_unix_ms=started)
            completed = False
            state, error, reason, failure = 'unknown', None, None, None
            try:
                async with asyncio.timeout(86400):
                    payload = await refresh_media(self.gateway, payload)
                    if payload.get('companion') is not None and "conversation" not in payload["hosted_delivery"]:
                        await self.gateway._companion().accept(payload)
                        completed = True
                    else:
                        work = DeliveryWork()
                        with scope((work,)):
                            if "conversation" in payload["hosted_delivery"]:
                                from .conversation import dispatch_persistent
                                response = await dispatch_persistent(self.gateway, payload, self.inbox.activation_id)
                            else:
                                response = await self.gateway._route_inkbox_event(payload['event_type'], payload)
                        work.seal()
                        if 200 <= response.status < 300:
                            completed = await work.done
                            failure = None if work.uncertain else work.failure
                            state, error = ('unknown' if work.uncertain else 'failed'), work.error
                        else:
                            state, reason = 'failed', 'internal_error'
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("Managed delivery outcome is unknown (%s)", type(exc).__name__)
                completed, error = False, exc
            finally:
                self.inbox.finish(event_id, completed=completed, failure=failure)
                runtime = getattr(self.gateway, "conversation_runtime", None)
                if runtime and hasattr(runtime, "notify") and "conversation" in payload["hosted_delivery"]:
                    await runtime.notify("release", payload["hosted_delivery"]["conversation"])
                if reported:
                    turn_report.report(event_id, 'completed' if completed else state, error=error, reason=reason,
                                       started_unix_ms=started, finished_unix_ms=turn_report.now_ms())


async def refresh_media(gateway, payload):
    """Refresh expiring media at dispatch, including deliveries with no retry.

    Read through the identity-scoped SDK. Only media URLs are refreshed; routing and
    sender authorization continue to use the accepted delivery. Lookup failures
    propagate so a media-only message cannot silently run without its files.
    """
    from dataclasses import asdict, is_dataclass

    channel = payload.get('event_type')
    if channel not in {'text.received', 'imessage.received'}:
        return payload
    key = 'text_message' if channel == 'text.received' else 'message'
    message = (payload.get('data') or {}).get(key) or {}
    if not message.get('media'):
        return payload
    message_id = message.get('id')
    if not message_id:
        raise ValueError('Media message identity required')
    lookup = gateway._identity.get_text if channel == 'text.received' else gateway._identity.get_imessage
    fresh = await asyncio.to_thread(lookup, message_id)
    fresh_id = fresh.get('id') if isinstance(fresh, dict) else getattr(fresh, 'id', None)
    if fresh_id is not None and str(fresh_id) != str(message_id):
        raise ValueError('Fresh media message identity mismatch')
    media = fresh.get('media') if isinstance(fresh, dict) else fresh.media
    if not media:
        raise ValueError('Fresh media unavailable')
    media = [asdict(item) if is_dataclass(item) else dict(item) for item in media]
    accepted = message['media']
    by_id = {}
    for index, item in enumerate(media):
        if item.get('id'):
            attachment_id = str(item['id'])
            if attachment_id in by_id:
                raise ValueError('Ambiguous fresh attachment identity')
            by_id[attachment_id] = index
    positional = fresh_id is not None and len(media) == len(accepted)
    used = set()
    refreshed = []
    for index, item in enumerate(accepted):
        if item.get('id') and by_id:
            match_index = by_id.get(str(item['id']))
        elif positional:
            candidate = media[index]
            if (item.get('content_type') and candidate.get('content_type')
                    and item['content_type'] != candidate['content_type']):
                raise ValueError('Fresh attachment content type mismatch')
            match_index = index
        else:
            match_index = None
        if match_index is None or match_index in used:
            raise ValueError('Fresh attachment identity unavailable')
        used.add(match_index)
        match = media[match_index]
        current = {**item, 'url': match.get('url')}
        result = match.get('transcription')
        if isinstance(result, dict) and result.get('status') in {'completed', 'failed', 'skipped'}:
            current['transcription'] = result
        refreshed.append(current)
    return {**payload, 'data': {**payload['data'], key: {**message, 'media': refreshed}}}
