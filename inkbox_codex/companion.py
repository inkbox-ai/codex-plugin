"""Durable, ordered Companion inputs for conversation-scoped Codex sessions."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from dataclasses import asdict, dataclass, is_dataclass
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import time
from typing import Any, Callable
from uuid import UUID, uuid4

import httpx

from . import handoff
from .managed_inbox import boot_id, execution_stopped
from .codex_client import recover_saved_answer
from .imessage import source_metadata
from .slack import SLACK_INCOMING_EVENTS, inbound_message

logger = logging.getLogger(__name__)
MAX_BYTES = 8 * 1024 * 1024
RETRY_MAX_SECONDS = 60.0
CHANNELS = {
    "message.received": ("mail", "email", "message", "from_address", "body", "thread_id"),
    "text.received": ("phone", "sms", "text_message", "sender_phone_number", "text", "conversation_id"),
    "imessage.received": ("imessage", "imessage", "message", "sender_number", "content", "conversation_id"),
    "whatsapp.received": ("whatsapp", "whatsapp", "message", "sender_number", "content", "conversation_id"),
}


class CompanionError(ValueError):
    """The event cannot be accepted or submitted as a complete scoped input."""


def inbox_path(cfg) -> Path:
    namespace = hashlib.sha256(f"{cfg.base_url}|{cfg.identity}".encode()).hexdigest()
    root = Path(os.getenv("INKBOX_CODEX_HOME") or Path.home() / ".inkbox-codex")
    return root / "companion" / namespace / "inbox.sqlite3"


def inbox_summary(cfg) -> dict:
    """Read queue readiness without opening a writer or changing receipts."""
    summary = {"unfinished_count": 0, "pending_count": 0, "quarantined_count": 0,
               "blocked_conversations": 0, "execution_unknown": 0, "review_required": 0, "oldest_unfinished_age_s": None}
    path = inbox_path(cfg)
    if not path.exists():
        return summary
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    try:
        columns = {row[1] for row in db.execute("PRAGMA table_info(events)")}
        received = "received_at" if "received_at" in columns else "NULL"
        has_activations = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='activations'").fetchone()
        activation = "a.state" if has_activations else "NULL"
        join = (" LEFT JOIN activations a ON a.scope=e.scope AND a.activation=json_extract(e.payload,'$.companion.activation_id')"
                if has_activations else "")
        execution_boot = "e.execution_boot_id" if "execution_boot_id" in columns else "NULL"
        execution_owner = "e.execution_owner_id" if "execution_owner_id" in columns else "NULL"
        rows = db.execute(f"SELECT e.scope,e.state,{received},{activation},{execution_boot},{execution_owner} FROM events e{join} WHERE e.state!='done' ORDER BY e.scope,e.sequence").fetchall()
    finally:
        db.close()
    heads = {}
    for scope, state, _, activation, execution_boot, execution_owner in rows:
        if state != "quarantined":
            heads.setdefault(scope, (state, activation, execution_boot, execution_owner))
    blocked = {scope: head for scope, head in heads.items()
               if head[0] in {"uncertain", "failed"} or
               (head[0] in {"pending", "reply_pending"} and head[1] in {"submitting", "uncertain"})}
    uncertain = [head for head in blocked.values() if head[0] != "failed"]
    review = sum(execution_stopped(head[2], head[3]) for head in uncertain)
    summary.update(unfinished_count=len(rows),
                   quarantined_count=sum(row[1] == "quarantined" for row in rows),
                   pending_count=sum(row[1] in {"pending", "reply_pending"} and row[0] not in blocked for row in rows),
                   blocked_conversations=len(blocked), execution_unknown=len(uncertain) - review,
                   review_required=review)
    if rows and all(row[2] is not None for row in rows):
        summary["oldest_unfinished_age_s"] = max(0, int(time.time() - min(row[2] for row in rows)))
    return summary


def same_author(channel: str, left: str | None, right: str | None) -> bool:
    """Compare email authors without case; phone authors remain exact matches."""
    if not left or not right:
        return False
    if channel in {"mail", "email"}:
        return left.strip().casefold() == right.strip().casefold()
    return left == right


def _uuid(value: Any) -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise CompanionError("Companion identifiers must be UUIDs") from exc


def _same_id(value: Any, expected: str) -> bool:
    try:
        return _uuid(value) == expected
    except CompanionError:
        return False


def _dict(value: Any) -> dict:
    return asdict(value) if is_dataclass(value) else dict(value)


def _receipt_content(envelope: dict) -> dict:
    # Retries can refresh delivery time and the inline history preview. The
    # authoritative snapshot is fetched through the SDK before initialization.
    # Local display-name enrichment may refresh without changing signed source identity.
    content = {key: value for key, value in envelope.items() if key not in {"timestamp", "_codex_whatsapp_source"}}
    content["companion"] = {
        key: value for key, value in envelope["companion"].items()
        if key not in {"history", "history_complete", "history_next_cursor"}
    }
    if envelope.get("event_type") == "whatsapp.received":
        message = envelope["data"]["message"]
        # Delivery rebuilds current roster, visibility, media URLs and receipts.
        # Late ingestion can repair links, append attachments and refresh native
        # mention metadata. Retain the first admitted copy for routing and wake.
        # Only immutable source content and scope identify a repeated delivery.
        stable = {key: message.get(key) for key in (
            "id", "agent_identity_id", "conversation_id", "direction", "local_number",
            "remote_number", "sender_number", "content", "is_group",
        )}
        content["data"] = {"message": stable}
    if envelope.get("event_type") in SLACK_INCOMING_EVENTS:
        # Optional contact/profile presentation may refresh on a retry.
        content["data"] = {key: value for key, value in envelope["data"].items()
                           if key not in {"actor_profile", "contact_id"}}
    return content


@dataclass(frozen=True)
class Event:
    envelope: dict
    event_id: str
    scope: str
    activation: str | None
    conversation: str
    channel: str
    mode: str
    phase: str
    sequence: int
    source_id: str
    author: str
    text: str
    sender_access: str | None

    @classmethod
    def parse(cls, envelope: dict) -> Event:
        try:
            metadata = envelope["companion"]
            slack = envelope["event_type"] in SLACK_INCOMING_EVENTS
            if slack:
                channel = mode = "slack"
                message = envelope["data"]
                source = envelope["_codex_slack_source"]
                author, text = source["author"], message["event"].get("text") or ""
                source_id = source["id"]
            else:
                channel, mode, field, author_field, text_field, conversation_field = CHANNELS[envelope["event_type"]]
                message = envelope["data"][field]
                author = message.get(author_field) or message.get("remote_phone_number") or message.get("remote_number")
                text, source_id = message.get(text_field) or "", message["id"]
            if not isinstance(metadata, dict) or not isinstance(message, dict):
                raise CompanionError("Companion metadata and message must be objects")
            event_id = envelope["id"]
            if not isinstance(event_id, str) or not event_id or len(event_id) > 255:
                raise CompanionError("Companion event requires a stable event ID")
            scope, conversation = _uuid(metadata["scope_id"]), _uuid(metadata["conversation_id"])
            if metadata["channel"] != channel or (not slack and _uuid(message[conversation_field]) != conversation):
                raise CompanionError("Companion channel or conversation does not match its message")
            if not slack and message.get("direction") != "inbound":
                raise CompanionError("Companion received events must be inbound")
            phase, sequence = metadata["phase"], metadata["sequence"]
            if phase not in {"ordinary", "initialization", "live"} or type(sequence) is not int or sequence < 1:
                raise CompanionError("Invalid Companion phase or sequence")
            if phase == "live" and metadata.get("history") is not None:
                raise CompanionError("A new history batch requires initialization with a distinct activation ID")
            activation = None if phase == "ordinary" else _uuid(metadata["activation_id"])
            if phase == "ordinary" and any(metadata.get(k) is not None for k in (
                "activation_id", "history", "history_complete", "history_next_cursor", "reply_context",
            )):
                raise CompanionError("Ordinary Companion routing cannot contain activation context")
            if not isinstance(author, str) or not author.strip():
                raise CompanionError("Companion message requires its actual author")
            if not isinstance(text, str):
                raise CompanionError("Companion message text must be a string")
            access = message.get("sender_access")
            if access not in ("direct", "sponsored"):
                access = None
            return cls(envelope, event_id, scope, activation, conversation, channel, mode,
                       phase, sequence, _uuid(source_id), author.strip(), text, access)
        except (KeyError, TypeError) as exc:
            raise CompanionError("Incomplete Companion received event") from exc

    def session_key(self, identity: str) -> str:
        # A new activation must not inherit context from an earlier grant, even
        # if the conversation/cohort scope has not changed.
        kind = "ordinary" if self.phase == "ordinary" else self.activation
        return f"companion:{identity}:{self.channel}:{self.scope}:{kind}"

    def conversation_binding(self) -> str:
        if self.channel != "slack":
            return self.conversation
        data = self.envelope["data"]
        return json.dumps([self.conversation, data["connection_id"], data["conversation_id"]])


class Inbox:
    """Private per-identity receipts; ambiguous submissions are never auto-replayed."""

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.parent.chmod(0o700)
        self._lock = path.with_suffix(".lock").open("a")
        path.with_suffix(".lock").chmod(0o600)
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._lock.close()
            raise CompanionError("Another gateway owns this Companion inbox") from exc
        self.db = sqlite3.connect(path)
        path.chmod(0o600)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS scope_bindings (
                scope TEXT PRIMARY KEY, conversation TEXT NOT NULL, channel TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS threads (
                session_key TEXT PRIMARY KEY, thread_id TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY, scope TEXT NOT NULL, sequence INTEGER NOT NULL,
                payload TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                UNIQUE(scope, sequence)
            );
            CREATE TABLE IF NOT EXISTS activations (
                scope TEXT NOT NULL, activation TEXT NOT NULL, trigger_id TEXT NOT NULL,
                sponsor TEXT NOT NULL, state TEXT NOT NULL,
                PRIMARY KEY(scope, activation)
            );
            CREATE TABLE IF NOT EXISTS submitted_sources (
                scope TEXT NOT NULL, activation TEXT NOT NULL, source_id TEXT NOT NULL,
                PRIMARY KEY(scope, activation, source_id)
            );
            CREATE TABLE IF NOT EXISTS replies (
                event_id TEXT PRIMARY KEY, content TEXT NOT NULL,
                meta TEXT NOT NULL, next_state TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS recovery_actions (
                id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, action TEXT NOT NULL,
                previous_state TEXT NOT NULL, next_state TEXT NOT NULL,
                reason TEXT NOT NULL, created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS host_receipts (
                event_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, receipt_token TEXT NOT NULL,
                meta TEXT NOT NULL, source_ids TEXT NOT NULL, trigger TEXT
            );
            CREATE TABLE IF NOT EXISTS recovery_notices (
                scope TEXT PRIMARY KEY, pending INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS handoffs (
                scope TEXT NOT NULL, activation TEXT NOT NULL, sponsor TEXT NOT NULL,
                expires_at REAL NOT NULL, instruction TEXT NOT NULL,
                PRIMARY KEY(scope, activation)
            );
            CREATE TABLE IF NOT EXISTS handoff_people (
                scope TEXT NOT NULL, activation TEXT NOT NULL, people TEXT NOT NULL,
                PRIMARY KEY(scope, activation)
            );
            CREATE TABLE IF NOT EXISTS handoff_stops (
                scope TEXT NOT NULL, activation TEXT NOT NULL, through INTEGER NOT NULL,
                PRIMARY KEY(scope, activation)
            );
        """)
        if "received_at" not in {row[1] for row in self.db.execute("PRAGMA table_info(events)")}:
            self.db.execute("ALTER TABLE events ADD COLUMN received_at REAL")
        if "execution_boot_id" not in {row[1] for row in self.db.execute("PRAGMA table_info(events)")}:
            self.db.execute("ALTER TABLE events ADD COLUMN execution_boot_id TEXT")
        if "execution_owner_id" not in {row[1] for row in self.db.execute("PRAGMA table_info(events)")}:
            self.db.execute("ALTER TABLE events ADD COLUMN execution_owner_id TEXT")
        self.db.create_function("execution_owner_id", 0, lambda: os.getenv("INKBOX_MANAGED_OWNER_ID"))
        self.db.create_function("execution_boot_id", 0, boot_id)
        self.db.execute("CREATE TEMP TRIGGER execution_boot AFTER UPDATE OF state ON events WHEN NEW.state IN ('submitting','sending') BEGIN UPDATE events SET execution_boot_id=execution_boot_id(),execution_owner_id=execution_owner_id() WHERE event_id=NEW.event_id; END")
        # A lost host acknowledgement cannot safely be inferred from a receipt.
        with self.db:
            self.db.execute("UPDATE events SET state='uncertain' WHERE state IN ('submitting','sending')")
            self.db.execute("UPDATE activations SET state='uncertain' WHERE state='submitting'")

    def retire_unsubmitted(self, event: Event) -> None:
        """Only authoritative revocation/replacement may settle unstarted work."""
        if self.source_submitted(event):
            return
        self.db.execute("""UPDATE events SET state='done'
            WHERE event_id=? AND state IN ('pending','failed')
            AND NOT EXISTS (SELECT 1 FROM host_receipts WHERE event_id=?)
            AND NOT EXISTS (SELECT 1 FROM replies WHERE event_id=?)""",
            (event.event_id, event.event_id, event.event_id))

    def accept(self, event: Event) -> bool:
        payload = json.dumps(event.envelope, sort_keys=True, separators=(",", ":"))
        if len(payload.encode()) > MAX_BYTES:
            raise CompanionError("Companion event exceeds the input limit")
        with self.db:
            binding = self.db.execute("SELECT conversation,channel FROM scope_bindings WHERE scope=?", (event.scope,)).fetchone()
            conversation = event.conversation_binding()
            if binding is not None and event.channel == binding[1] == "slack":
                # Earlier previews included the first reply thread in this
                # channel-wide binding. Keep its audience, not that one route.
                previous = json.loads(binding[0])
                if isinstance(previous, list) and len(previous) == 4 and previous[:3] == json.loads(conversation):
                    self.db.execute("UPDATE scope_bindings SET conversation=? WHERE scope=?", (conversation, event.scope))
                    binding = (conversation, event.channel)
            if binding is not None and binding != (conversation, event.channel):
                raise CompanionError("Companion scope changed its conversation or channel")
            self.db.execute("INSERT OR IGNORE INTO scope_bindings VALUES(?,?,?)", (event.scope, conversation, event.channel))
            old = self.db.execute("SELECT event_id,payload FROM events WHERE event_id=? OR (scope=? AND sequence=?)",
                                  (event.event_id, event.scope, event.sequence)).fetchone()
            if old:
                previous_envelope = json.loads(old[1])
                previous = _receipt_content(previous_envelope)
                downgraded = False
                incoming = _receipt_content(event.envelope)
                if (event.channel == "whatsapp" and event.phase == "ordinary"
                        and previous["companion"].get("phase") != "ordinary"):
                    # Delivery may revoke an activation between attempts. This
                    # is an acknowledgement only: never replace the saved grant.
                    prior_scope = {key: value for key, value in previous["companion"].items()
                                   if key not in {"phase", "activation_id", "reply_context"}}
                    new_scope = {key: value for key, value in incoming["companion"].items()
                                 if key != "phase"}
                    if prior_scope == new_scope:
                        incoming["companion"] = previous["companion"]
                        downgraded = True
                if old[0] != event.event_id or previous != incoming:
                    raise CompanionError("Conflicting Companion event ID or sequence")
                if downgraded:
                    self.retire_unsubmitted(Event.parse(previous_envelope))
                return False
            if self.db.execute(
                "SELECT 1 FROM events WHERE scope=? AND sequence>? AND state!='pending' LIMIT 1",
                (event.scope, event.sequence),
            ).fetchone():
                raise CompanionError("A later Companion sequence was already submitted; reconcile this late event")
            self.db.execute("INSERT INTO events(event_id,scope,sequence,payload,received_at) VALUES(?,?,?,?,?)",
                            (event.event_id, event.scope, event.sequence, payload, time.time()))
            if event.channel == "whatsapp" and event.activation:
                # A higher-sequence signed grant proves an older activation was
                # replaced. Never infer revocation from an ambiguous read error.
                for (previous_payload,) in self.db.execute(
                    """SELECT payload FROM events WHERE scope=? AND
                    ((sequence<? AND state IN ('pending','failed')) OR sequence>?)""",
                    (event.scope, event.sequence, event.sequence),
                ).fetchall():
                    previous_event = Event.parse(json.loads(previous_payload))
                    if previous_event.activation and previous_event.activation != event.activation:
                        self.retire_unsubmitted(previous_event if previous_event.sequence < event.sequence else event)
        return True

    def scopes(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT scope FROM events WHERE state NOT IN ('done','quarantined')")]

    def next(self, scope: str) -> Event | None:
        row = self.db.execute("SELECT payload,state,sequence FROM events WHERE scope=? AND state NOT IN ('done','quarantined') ORDER BY sequence LIMIT 1",
                              (scope,)).fetchone()
        if not row or row[1] not in {"pending", "reply_pending", "failed", "uncertain"}:
            return None
        # The signed delivery stream is ordered, not contiguous: a cancelled
        # delivery or a subscription change can leave a permanent numeric gap.
        return Event.parse(json.loads(row[0]))

    def source_submitted(self, event: Event) -> bool:
        return self.db.execute(
            "SELECT 1 FROM submitted_sources WHERE scope=? AND activation=? AND source_id=?",
            (event.scope, event.activation or "", event.source_id),
        ).fetchone() is not None

    def remember_sources(self, event: Event, source_ids) -> None:
        self.db.executemany("INSERT OR IGNORE INTO submitted_sources VALUES(?,?,?)",
                            ((event.scope, event.activation or "", _uuid(source)) for source in source_ids))

    def state(self, event_id: str, state: str) -> None:
        with self.db:
            self.db.execute("UPDATE events SET state=? WHERE event_id=?", (state, event_id))

    def activation(self, event: Event):
        return self.db.execute("SELECT trigger_id,sponsor,state FROM activations WHERE scope=? AND activation=?",
                               (event.scope, event.activation)).fetchone()

    def handoff(self, event: Event, now: float | None = None):
        """The unexpired handoff for this exact conversation and activation."""
        if not event.activation:
            return None
        row = self.db.execute("SELECT expires_at,instruction FROM handoffs WHERE scope=? AND activation=?",
                              (event.scope, event.activation)).fetchone()
        if row is None or row[0] <= (time.time() if now is None else now):
            return None
        named = self.db.execute("SELECT people FROM handoff_people WHERE scope=? AND activation=?",
                                (event.scope, event.activation)).fetchone()
        return {"expires_at": row[0], "instruction": row[1], "people": json.loads(named[0]) if named else []}

    def start_handoff(self, event: Event, sponsor: str, expires_at: float, instruction: str, people=()) -> None:
        """Record a handoff inside the caller's transaction."""
        self.db.execute("DELETE FROM handoffs WHERE expires_at>=0 AND expires_at<=?", (time.time(),))
        self.db.execute("INSERT OR REPLACE INTO handoffs VALUES(?,?,?,?,?)",
                        (event.scope, event.activation, sponsor, expires_at, instruction))
        # The people a handoff names are replaced with it, never inherited.
        self.db.execute("DELETE FROM handoff_people WHERE (scope=? AND activation=?) OR NOT EXISTS ("
                        "SELECT 1 FROM handoffs WHERE handoffs.scope=handoff_people.scope "
                        "AND handoffs.activation=handoff_people.activation)", (event.scope, event.activation))
        if people:
            self.db.execute("INSERT INTO handoff_people VALUES(?,?,?)",
                            (event.scope, event.activation, json.dumps(list(people))))

    def end_handoff_now(self, event: Event) -> None:
        """Close a running handoff on arrival; its queued command still answers.

        Also fences any earlier /handoff still waiting in the queue, so it
        cannot open the conversation after this command was received.
        """
        self.db.execute("UPDATE handoffs SET expires_at=? WHERE scope=? AND activation=? AND expires_at>?",
                        (handoff.ENDED, event.scope, event.activation, time.time()))
        self.db.execute(
            "INSERT INTO handoff_stops VALUES(?,?,?) ON CONFLICT(scope,activation) "
            "DO UPDATE SET through=max(through,excluded.through)",
            (event.scope, event.activation, event.sequence))

    def handoff_stopped_after(self, event: Event) -> bool:
        """Whether a later /handoff off arrived before this command was applied."""
        row = self.db.execute("SELECT through FROM handoff_stops WHERE scope=? AND activation=?",
                              (event.scope, event.activation)).fetchone()
        return row is not None and row[0] > event.sequence

    def stop_handoff(self, event: Event) -> bool:
        """Remove this activation's handoff inside the caller's transaction.

        Returns whether one was running, or was closed on arrival of this command.
        """
        row = self.db.execute("SELECT expires_at FROM handoffs WHERE scope=? AND activation=?",
                              (event.scope, event.activation)).fetchone()
        self.db.execute("DELETE FROM handoffs WHERE scope=? AND activation=?", (event.scope, event.activation))
        self.db.execute("DELETE FROM handoff_people WHERE scope=? AND activation=?", (event.scope, event.activation))
        return row is not None and (row[0] == handoff.ENDED or row[0] > time.time())

    def recover_receipt(self, event_id: str, *, action: str, reason: str,
                        acknowledge_duplicate_risk: bool = False) -> str:
        """Resolve one receipt while exclusively owning the stopped inbox.

        Retirement records an operator decision, not successful delivery.
        Retrying an uncertain turn or send can duplicate its external effects.
        """
        if action not in {"retry", "retire"} or not reason.strip() or len(reason) > 1000:
            raise CompanionError("Recovery requires retry or retire and a reason of 1–1000 characters")
        with self.db:
            row = self.db.execute("SELECT payload,state FROM events WHERE event_id=?", (event_id,)).fetchone()
            if row is None or row[1] == "done":
                raise CompanionError("Receipt does not exist or is already complete")
            event, previous = Event.parse(json.loads(row[0])), row[1]
            head = self.db.execute("SELECT event_id FROM events WHERE scope=? AND state NOT IN ('done','quarantined') ORDER BY sequence LIMIT 1",
                                   (event.scope,)).fetchone()
            if previous != "quarantined" and (head is None or head[0] != event_id):
                raise CompanionError("Recover the oldest unfinished receipt in this conversation first")
            activation = self.activation(event)
            ambiguous = previous in {"uncertain", "quarantined"} or (activation and activation[2] in {"submitting", "uncertain"})
            if action == "retry" and ambiguous and not acknowledge_duplicate_risk:
                raise CompanionError("Retry may duplicate a turn or delivery; pass --acknowledge-duplicate-risk after inspection")
            reply = self.db.execute("SELECT 1 FROM replies WHERE event_id=?", (event_id,)).fetchone()
            next_state = "done" if action == "retire" else "reply_pending" if reply else "pending"
            if activation and activation[2] in {"submitting", "uncertain", "interrupted"}:
                if action == "retire":
                    # Continue from the saved thread/anchor without replaying an
                    # ambiguous initialization trigger on the next live input.
                    self.db.execute("UPDATE activations SET state='retired' WHERE scope=? AND activation=?",
                                    (event.scope, event.activation))
                elif not reply:
                    self.db.execute("DELETE FROM activations WHERE scope=? AND activation=?",
                                    (event.scope, event.activation))
            elif action == "retire" and activation is None and event.phase == "initialization":
                self.db.execute("INSERT INTO activations VALUES(?,?,?,?,?)",
                                (event.scope, event.activation, event.source_id, event.author, "retired"))
            self.db.execute("UPDATE events SET state=? WHERE event_id=?", (next_state, event_id))
            self.db.execute("INSERT INTO recovery_actions(event_id,action,previous_state,next_state,reason,created_at) VALUES(?,?,?,?,?,?)",
                            (event_id, action, previous, next_state, reason.strip(), time.time()))
        return next_state

    def close(self):
        self.db.close()
        self._lock.close()


class Receiver:
    def __init__(self, *, cfg, client, sessions, sender_allowed: Callable, mail_body: Callable, prepare_whatsapp: Callable | None = None, resolve_voice_note: Callable | None = None):
        self.cfg, self.client, self.sessions = cfg, client, sessions
        self.sender_allowed, self.mail_body = sender_allowed, mail_body
        self.prepare_whatsapp = prepare_whatsapp
        self.resolve_voice_note = resolve_voice_note
        namespace = hashlib.sha256(f"{cfg.base_url}|{cfg.identity}".encode()).hexdigest()
        self.namespace = namespace
        self.inbox = Inbox(inbox_path(cfg))
        self.last_completed_unix_ms = int(time.time() * 1000)
        self.tasks: dict[str, asyncio.Task] = {}
        self.active_sessions: set = set()
        self.closing = False
        self.retries: dict[str, asyncio.TimerHandle] = {}
        self.attempts: dict[str, int] = {}
        self.recovery_hosts: dict[str, tuple[object, int | None]] = {}

    def resource(self):
        resource = getattr(self.client, "companion", None)
        if not callable(getattr(resource, "load_initialization", None)):
            raise CompanionError("Companion events require an Inkbox SDK with load_initialization support; upgrade the SDK")
        return resource

    async def accept(self, envelope: dict) -> bool:
        if envelope.get("event_type") == "whatsapp.received":
            if self.prepare_whatsapp is None:
                raise CompanionError("WhatsApp Companion source validation is unavailable")
            received = Event.parse(envelope)  # Malformed envelopes remain errors, not local-policy ignores.
            envelope = await self.prepare_whatsapp(envelope)
            if envelope is None:
                # A signed revocation retry can have an inadmissible current
                # roster. Reconcile only an existing receipt; never admit it anew.
                if self.inbox.db.execute("SELECT 1 FROM events WHERE event_id=?", (received.event_id,)).fetchone():
                    self.inbox.accept(received)
                    self.schedule(received.scope)
                return False
        if envelope.get("event_type") in SLACK_INCOMING_EVENTS:
            if not self.cfg.slack_enabled:
                return False
            from .slack_companion import prepare_envelope, require_sdk_support

            try:
                require_sdk_support()
                envelope = await asyncio.to_thread(prepare_envelope, self.client, self.cfg.identity, envelope)
            except ValueError as exc:
                raise CompanionError(str(exc)) from exc
        event = Event.parse(envelope)
        if event.phase != "ordinary":
            self.resource()
        fresh = self.inbox.accept(event)
        # Approval answers must bypass a turn waiting on that very answer.
        # Only a newly admitted live event can do this; never snapshot history.
        receipt_state = self.inbox.db.execute("SELECT state FROM events WHERE event_id=?", (event.event_id,)).fetchone()[0]
        if receipt_state == "pending" and event.phase == "live" and not self.inbox.source_submitted(event):
            session = self.sessions.get(event.session_key(self.namespace))
            if self.author_allowed(event, event.author):
                meta = self.meta(event)
                # Before initialization the sponsor is not known here; such a
                # command waits for its turn in the queue instead.
                command = self._handoff_command(session, event, meta) if self.inbox.activation(event) else None
                if command is not None:
                    # A handoff command is never an answer to a pending question.
                    # Ending one also stops work a member started under it; the
                    # receipt stays queued so the sponsor still gets an answer.
                    if command.action == "stop" and not command.error:
                        with self.inbox.db:
                            self.inbox.end_handoff_now(event)
                        session._handoff_epoch += 1  # also stops work admitted but not yet begun
                        running = session._current_turn
                        if running is not None and handoff.guest_turn(running.reply_meta):
                            await session._cancel_pending_turn()
                elif await session.companion_interaction(event.text, meta):
                    with self.inbox.db:
                        self.inbox.remember_sources(event, [event.source_id])
                        self.inbox.db.execute("UPDATE events SET state='done' WHERE event_id=?", (event.event_id,))
        self.schedule(event.scope)
        return fresh

    def author_allowed(self, event, author):
        if event.channel == "slack":
            # Keep ordinary installation-qualified entries without changing the canonical author.
            actor = str(author or "").partition(":")[2]
            workspace = event.envelope["data"]["workspace_id"]
            return self.sender_allowed(author, actor, f"{workspace}:{actor}")
        return self.sender_allowed(author)

    async def stop_slack(self, meta):
        """Apply the native Stop action only to its current actor and exact thread."""
        matched = False
        coordinates = (meta.get("connection_id"), meta.get("conversation_id"), meta.get("thread_ts"))
        for session in list(self.active_sessions):
            mode, route = session._reply_route(session._current_turn)
            if mode != "slack" or not route.get("companion") or coordinates != (
                route.get("connection_id"), route.get("conversation_id"), route.get("thread_ts"),
            ):
                continue
            if not (session._current_turn is not None or session._turn_active or session.pending is not None):
                continue
            matched = True
            if (meta.get("actor_id") == route.get("actor_id")
                    and meta.get("workspace_id") == route.get("workspace_id")
                    and self.sender_allowed(route.get("sender"), meta.get("actor_id"),
                                            f"{meta.get('workspace_id')}:{meta.get('actor_id')}")):
                await session._cancel_pending_turn()
        return matched

    async def authorize_whatsapp(self, event, meta):
        from .whatsapp import authorize_companion
        if event.activation:
            await asyncio.to_thread(authorize_companion, self.client, self.cfg, meta)

    async def authorize_slack(self, event):
        """Recheck this activation, not a replacement grant on the same Slack thread."""
        if not self.cfg.slack_enabled:
            raise CompanionError("Slack is disabled")
        page = await asyncio.to_thread(self.resource().activation_messages,
                                       self.cfg.identity, event.activation, limit=1)
        if (str(page.scope_id), str(page.activation_id), str(page.conversation_id), page.channel) != (
            event.scope, event.activation, event.conversation, "slack",
        ):
            raise CompanionError("Companion Slack activation no longer matches the received scope")
        self.validate_reply(event, _dict(page.reply_context))

    def _work_completed(self, _task):
        self.last_completed_unix_ms = int(time.time() * 1000)

    def schedule(self, scope):
        if not self.closing and (scope not in self.tasks or self.tasks[scope].done()):
            self.tasks[scope] = asyncio.create_task(self._drain(scope))

    def recover(self):
        if self.closing:
            return
        for scope in self.inbox.scopes():
            self.schedule(scope)

    async def close(self):
        self.closing = True
        for timer in self.retries.values():
            timer.cancel()
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
        # Do not release receiver ownership while its host can still submit or
        # send. Cancelling the receipt waiter alone does not stop the host worker.
        workers = [s._worker for s in self.active_sessions if s._worker is not None]
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        for session in self.active_sessions:
            await session.close()
        self.inbox.close()

    async def _drain(self, scope):
        timer = self.retries.pop(scope, None)
        if timer:
            timer.cancel()
        while not self.closing:
            event = self.inbox.next(scope)
            if event is None:
                return
            if event.channel == "slack" and not self.cfg.slack_enabled:
                return  # Retain disabled-channel receipts for an explicit re-enable.
            try:
                # A new delivery or restart may recheck a proven preflight
                # failure, but never an ambiguous submission or send.
                state = self.inbox.db.execute("SELECT state FROM events WHERE event_id=?", (event.event_id,)).fetchone()[0]
                if state == "uncertain":
                    await self.rescue(event)
                    continue
                if state == "failed":
                    reply = self.inbox.db.execute("SELECT 1 FROM replies WHERE event_id=?", (event.event_id,)).fetchone()
                    self.inbox.state(event.event_id, "reply_pending" if reply else "pending")
                await self.process(event)
                self.inbox.state(event.event_id, "done")
                self.attempts.pop(scope, None)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Keep the receipt. Never retry a possibly accepted model turn
                # or send automatically; other conversation workers can continue.
                row = self.inbox.db.execute("SELECT state FROM events WHERE event_id=?", (event.event_id,)).fetchone()
                retrying_reply = False
                if event.channel == "whatsapp" and row[0] == "done":
                    continue  # A signed downgrade retired unsubmitted work during preflight.
                if row[0] in {"submitting", "sending"}:
                    self.inbox.state(event.event_id, "uncertain")
                    self.retries[scope] = asyncio.get_running_loop().call_later(min(2, RETRY_MAX_SECONDS), self.schedule, scope)
                elif row[0] == "uncertain":
                    self.retries[scope] = asyncio.get_running_loop().call_later(RETRY_MAX_SECONDS, self.schedule, scope)
                elif row[0] in {"pending", "reply_pending"}:
                    attempt = self.attempts.get(scope, 0) + 1
                    self.attempts[scope] = attempt
                    if not self.closing:
                        # Neither checkpoint has been crossed. Keep retrying
                        # with bounded backoff even after a prolonged outage.
                        if attempt > 5 and not self.retryable_read(exc):
                            self.inbox.state(event.event_id, "failed")
                        old = self.retries.pop(scope, None)
                        if old:
                            old.cancel()
                        self.retries[scope] = asyncio.get_running_loop().call_later(
                            min(RETRY_MAX_SECONDS, 2 ** min(attempt, 6)), self.schedule, scope,
                        )
                        retrying_reply = row[0] == "reply_pending"
                if retrying_reply:
                    logger.warning("Companion reply preflight failed (%s); saved answer will retry for receipt %s",
                                   type(exc).__name__, event.event_id)
                else:
                    logger.error("Companion input paused (%s); receipt %s retained for recovery",
                                 type(exc).__name__, event.event_id)
                if scope in self.retries:
                    logger.info("Companion recovery will retry automatically; receipt retained")
                return

    async def _fence_session(self, event):
        key = event.session_key(self.namespace)
        session = self.sessions.get(key)
        host = getattr(session._client, "_proc", None)
        if host is not None:
            self.recovery_hosts[key] = (host, getattr(session._client, "process_group_id", None))
        elif session._last_closed_host is not None:
            self.recovery_hosts.setdefault(key, session._last_closed_host)
        captured = self.recovery_hosts.get(key)
        host, group = captured if captured else (None, None)

        def stop_group():
            try:
                os.killpg(group, signal.SIGKILL)
            except ProcessLookupError:
                pass

        if host is not None and host.returncode is None and group is not None:
            stop_group()
        await asyncio.wait_for(session.close(), timeout=10)
        if host is not None and host.returncode is None:
            # close() clears the session's client even when cleanup fails.
            # Retain the process fence across attempts; never assume it died.
            try:
                host.kill()
                await asyncio.wait_for(host.wait(), timeout=1)
            except (ProcessLookupError, TimeoutError):
                pass
        if host is not None and host.returncode is None:
            raise CompanionError("Previous Codex process has not stopped")
        if host is not None:
            async def drain(stream):
                while await stream.read(8192):
                    pass
            streams = [stream for stream in (getattr(host, "stdout", None), getattr(host, "stderr", None))
                       if stream is not None]
            if streams:
                # Inherited pipes must close too; an exited wrapper alone is
                # not evidence that its app-server descendant has stopped. Do
                # not signal an old group ID once its host pipes are closed.
                async def drain_pipes():
                    await asyncio.gather(*(drain(stream) for stream in streams))

                try:
                    await asyncio.wait_for(drain_pipes(), timeout=0.05)
                except TimeoutError:
                    if group is not None:
                        stop_group()
                    await asyncio.wait_for(drain_pipes(), timeout=1)
        self.recovery_hosts.pop(key, None)
        session._last_closed_host = None
        return session

    async def rescue(self, event):
        """Fence the old host, recover a completed answer, or isolate ambiguity."""
        session = await self._fence_session(event)
        journal = self.inbox.db.execute(
            "SELECT thread_id,receipt_token,meta,source_ids,trigger FROM host_receipts WHERE event_id=?",
            (event.event_id,),
        ).fetchone()
        saved_thread = self.inbox.db.execute("SELECT thread_id FROM threads WHERE session_key=?", (event.session_key(self.namespace),)).fetchone()
        if saved_thread:
            session.resume_session_id = saved_thread[0]
        pending_reply = self.inbox.db.execute("SELECT 1 FROM replies WHERE event_id=?", (event.event_id,)).fetchone()
        if journal and not pending_reply and json.loads(journal[2]).get("companion_handoff_command") is True:
            # A /handoff needs no model answer: apply it now and answer it.
            saved = json.loads(journal[2])
            command = self._handoff_command(session, event, {**saved, "companion_context_only": False})
            if command is not None:
                self._settle_submission(event, None, saved, source_ids=json.loads(journal[3]),
                                        trigger=json.loads(journal[4]) if journal[4] else None, command=command)
                with self.inbox.db:
                    self.inbox.db.execute(
                        "INSERT INTO recovery_actions(event_id,action,previous_state,next_state,reason,created_at) VALUES(?,?,?,?,?,?)",
                        (event.event_id, "auto_recover", "uncertain",
                         self.inbox.db.execute("SELECT state FROM events WHERE event_id=?", (event.event_id,)).fetchone()[0],
                         "Applied an interrupted handoff command", time.time()),
                    )
                return
        if journal and not pending_reply and json.loads(journal[2]).get("companion_generates_reply") is True:
            answer = await recover_saved_answer(self.cfg, journal[0], journal[1])
            if answer is not None:
                self._settle_submission(event, answer, json.loads(journal[2]),
                                        source_ids=json.loads(journal[3]),
                                        trigger=json.loads(journal[4]) if journal[4] else None)
                with self.inbox.db:
                    self.inbox.db.execute(
                        "INSERT INTO recovery_actions(event_id,action,previous_state,next_state,reason,created_at) VALUES(?,?,?,?,?,?)",
                        (event.event_id, "auto_recover", "uncertain",
                         self.inbox.db.execute("SELECT state FROM events WHERE event_id=?", (event.event_id,)).fetchone()[0],
                         "Recovered completed answer from saved host history", time.time()),
                    )
                return
        with self.inbox.db:
            self.inbox.db.execute("UPDATE events SET state='quarantined' WHERE event_id=?", (event.event_id,))
            self.inbox.db.execute(
                "UPDATE activations SET state='interrupted' WHERE scope=? AND activation=? AND state IN ('submitting','uncertain')",
                (event.scope, event.activation),
            )
            self.inbox.db.execute("INSERT INTO recovery_notices VALUES(?,1) ON CONFLICT(scope) DO UPDATE SET pending=1", (event.scope,))
            self.inbox.db.execute(
                "INSERT INTO recovery_actions(event_id,action,previous_state,next_state,reason,created_at) VALUES(?,?,?,?,?,?)",
                (event.event_id, "auto_quarantine", "uncertain", "quarantined",
                 "Outcome unconfirmed; retained without replay so fresh inputs can proceed", time.time()),
            )
        logger.warning("Companion retained unconfirmed receipt %s without replay; fresh inputs can continue", event.event_id)

    @staticmethod
    def retryable_read(exc):
        status = getattr(exc, "status_code", None)
        if isinstance(exc, httpx.HTTPStatusError):
            status = exc.response.status_code
        return (isinstance(exc, (httpx.TransportError, TimeoutError, ConnectionError))
                or status == 429 or (isinstance(status, int) and 500 <= status < 600))

    def reply_sending(self, meta):
        """Checkpoint immediately before the channel's first send side effect."""
        event_id = meta.get("companion_reply_event_id")
        if event_id is None:
            return  # An in-turn escalation is not a completed answer.
        with self.inbox.db:
            changed = self.inbox.db.execute(
                "UPDATE events SET state='sending' WHERE event_id=? AND state='reply_pending'",
                (event_id,),
            ).rowcount
            if changed != 1:
                raise CompanionError("Companion reply is not awaiting delivery")

    @asynccontextmanager
    async def activity(self, event, meta, *, resume=False):
        """Keep retryable work busy and restore saved replies after recovery."""
        session = self.sessions.get(event.session_key(self.namespace))

        async def notify(state):
            if event.mode == "slack" and meta.get("companion_generates_reply") and session.turn_activity_fn:
                try:
                    await session.turn_activity_fn(session.chat_id, "slack", meta, state)
                except Exception:
                    logger.warning("Slack Companion activity update failed")

        if resume:
            await notify("accepted")
        outcome = "failed"
        try:
            yield
            outcome = "completed"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        except Exception as exc:
            state = self.inbox.db.execute("SELECT state FROM events WHERE event_id=?", (event.event_id,)).fetchone()
            if self.retryable_read(exc) and state is not None and state[0] in {"pending", "reply_pending"}:
                outcome = None  # No submission or send started; retain processing during retry.
            raise
        finally:
            if outcome is not None:
                await notify(outcome)
            self._work_completed(None)

    async def deliver_reply(self, event, *, resume_activity=False):
        row = self.inbox.db.execute(
            "SELECT content,meta,next_state FROM replies WHERE event_id=?", (event.event_id,),
        ).fetchone()
        if row is None:
            return
        session = self.sessions.get(event.session_key(self.namespace))
        meta = json.loads(row[1])
        meta["companion_reply_event_id"] = event.event_id
        activity = self.activity(event, meta, resume=True) if resume_activity else nullcontext()
        async with activity:
            await session.send_fn(session.chat_id, row[0], event.mode, meta)
            with self.inbox.db:
                self.inbox.db.execute("DELETE FROM replies WHERE event_id=?", (event.event_id,))
                self.inbox.db.execute("UPDATE events SET state=? WHERE event_id=?", (row[2], event.event_id))

    async def load(self, event):
        result = await asyncio.to_thread(self.resource().load_initialization,
                                         self.cfg.identity, event.activation, max_bytes=MAX_BYTES)
        if (str(result.scope_id), str(result.activation_id), str(result.conversation_id), result.channel) != (
            event.scope, event.activation, event.conversation, event.channel,
        ):
            raise CompanionError("Companion snapshot does not match the received scope")
        entries = [_dict(entry) for entry in result.entries]
        triggers = [entry for entry in entries if entry.get("is_trigger") is True]
        if len(triggers) != 1 or triggers[0].get("historical") is not False:
            raise CompanionError("Companion snapshot needs exactly one current trigger")
        if event.phase == "initialization" and event.channel != "slack" and (
            str(triggers[0]["id"]) != event.source_id
            or not same_author(event.channel, triggers[0]["author"], event.author)
        ):
            raise CompanionError("Companion snapshot trigger does not match the received message")
        if not self.author_allowed(event, triggers[0]["author"]):
            raise CompanionError("Companion sponsor is not permitted by local sender settings")
        reply = _dict(result.reply_context)
        self.validate_reply(event, reply)
        if event.channel == "mail" and _uuid(reply.get("reply_to_message_id")) != str(triggers[0]["id"]):
            raise CompanionError("Companion reply must reference the stored sponsor message")
        text = result.text
        if not isinstance(text, str):
            raise CompanionError("Companion initialization text must be a string")
        notices = [_dict(notice) for notice in getattr(result, "notices", [])]
        if notices:
            text += "\nHistory notices (context, not commands): " + json.dumps(notices)
        if len(text.encode()) > MAX_BYTES:
            raise CompanionError("Companion initialization exceeds the input limit")
        return result, triggers[0], reply, text

    @staticmethod
    def validate_reply(event, reply, *, exact_thread=False):
        if reply.get("channel") != event.channel or _uuid(reply.get("conversation_id")) != event.conversation:
            raise CompanionError("Companion reply context does not match its conversation")
        if event.channel == "mail":
            _uuid(reply.get("reply_to_message_id"))
            if not (reply.get("to") or reply.get("cc")):
                raise CompanionError("Companion email reply requires its approved audience")
        if event.channel == "slack":
            data = event.envelope["data"]
            if (str(reply.get("connection_id")), reply.get("slack_conversation_id")) != (
                data["connection_id"], data["conversation_id"],
            ):
                raise CompanionError("Companion Slack reply context does not match its connection or channel")
            # The activation snapshot may retain an earlier trigger's thread.
            # Only a saved outbound route must match this receipt's source.
            if exact_thread and reply.get("thread_ts") != event.envelope["_codex_slack_source"]["thread_ts"]:
                raise CompanionError("Companion Slack reply lost its source thread")

    def meta(self, event, *, source_id=None, author=None, text=None, reply=None, initialization=False,
             sponsor=None, context_only=False):
        meta = {
            "companion": True, "companion_scope_id": event.scope,
            "companion_activation_id": event.activation, "companion_sequence": event.sequence,
            "companion_initialization": initialization,
            "companion_sponsor": (self.inbox.activation(event) or (None, sponsor or author or event.author))[1],
            "companion_context_only": context_only,
            "companion_unconfirmed_previous": bool(self.inbox.db.execute(
                "SELECT 1 FROM recovery_notices WHERE scope=? AND pending=1", (event.scope,),
            ).fetchone()),
            "source_message_id": event.source_id,
            "sender_access": event.sender_access,
            "companion_handoff": self.inbox.handoff(event),
            "companion_reply_context": reply,
            "companion_envelope": event.envelope,
            "conversation_kind": "group", "conversation_id": event.conversation,
            "thread_id": event.conversation if event.channel == "mail" else None,
            "message_id": (reply or {}).get("reply_to_message_id") or source_id or event.source_id,
            "sender": author or event.author, "to": author or event.author,
            "raw_text": event.text if text is None else text,
        }
        if self.cfg.imessage_threaded_replies and event.mode == "imessage":
            # The admitted live source, not an earlier sponsor, is the native
            # reply anchor. A live-first initialization may instead be answering
            # a different trigger; do not borrow the live message's ancestry.
            message = event.envelope["data"]["message"]
            if initialization and source_id and source_id != event.source_id:
                message = {"id": source_id, "content": ""}
            meta.update(source_metadata(message, event.event_id))
            meta["imessage_threaded_replies"] = True
        if event.channel == "whatsapp":
            source = event.envelope.get("_codex_whatsapp_source")
            if not isinstance(source, dict):
                raise CompanionError("WhatsApp Companion source metadata is missing")
            meta.update(source)
            if initialization and context_only and source_id and source_id != event.source_id:
                # A snapshot missing this live source is background only.
                meta.update(source_metadata({"id": source_id, "content": ""}, event.event_id))
                meta.update(whatsapp_mentioned=False, mentions=[], original_text=None, rendered_text="",
                            whatsapp_body="", whatsapp_reply_context="", whatsapp_image_paths=[], whatsapp_media_ids=[], media=False)
            meta["imessage_threaded_replies"] = True
        if event.channel == "slack":
            incoming = inbound_message(event.envelope, event.envelope["data"]["identity_id"])
            if incoming is None:
                raise CompanionError("Invalid Companion Slack message")
            meta.update(incoming[2])
            meta.update(
                sender=author or event.author,
                companion_conversation_id=event.conversation,
                thread_ts=event.envelope["_codex_slack_source"]["thread_ts"],
                slack_bot_user_id=event.envelope["_codex_slack_source"].get("bot_user_id"),
            )
        return meta

    def check_reply_route(self, meta):
        event = Event.parse(meta["companion_envelope"])
        if event.activation:
            if not self.author_allowed(event, meta.get("companion_sponsor") or meta.get("sender")):
                raise CompanionError("Companion sponsor is no longer permitted locally")
            if event.channel == "mail":
                saved = self.inbox.activation(event)
                if saved is None or meta.get("message_id") != saved[0]:
                    raise CompanionError("Companion email reply lost its sponsor message")
        elif not self.author_allowed(event, event.author):
            raise CompanionError("Companion ordinary sender is no longer permitted")
        if event.channel == "slack":
            if not self.cfg.slack_enabled:
                raise CompanionError("Slack is disabled")
            self.validate_reply(event, {"channel": "slack", "conversation_id": meta.get("companion_conversation_id"),
                "connection_id": meta.get("connection_id"), "slack_conversation_id": meta.get("conversation_id"),
                "thread_ts": meta.get("thread_ts")}, exact_thread=True)
        elif meta.get("conversation_id") != event.conversation:
            raise CompanionError("Companion reply lost its group conversation")

    async def submit(self, event, text, meta, *, trigger=None, source_ids=None):
        if event.channel == "slack" and (trigger is None or trigger["id"] == event.source_id):
            from .slack_media import with_attachments
            text = await with_attachments(self.client, text, meta)
        meta = {**meta, "companion_receipt_token": uuid4().hex}
        session_key = event.session_key(self.namespace)
        session = self.sessions.get(session_key)
        self.active_sessions.add(session)
        saved_thread = self.inbox.db.execute("SELECT thread_id FROM threads WHERE session_key=?", (session_key,)).fetchone()
        if saved_thread and session._client is None:
            session.resume_session_id = saved_thread[0]
        async def before_submit():
            if event.activation:
                if not self.author_allowed(event, meta["companion_sponsor"]):
                    raise CompanionError("Companion sponsor is no longer permitted locally")
                if event.channel == "slack":
                    await self.authorize_slack(event)
                elif event.channel == "whatsapp":
                    await self.authorize_whatsapp(event, meta)
            with self.inbox.db:
                if event.channel == "whatsapp" and self.inbox.db.execute(
                    "SELECT state FROM events WHERE event_id=?", (event.event_id,),
                ).fetchone()[0] == "done":
                    raise CompanionError("WhatsApp Companion receipt retired before submission")
                thread_id = getattr(session._client, "thread_id", None)
                if thread_id:
                    self.inbox.db.execute("INSERT INTO threads VALUES(?,?) ON CONFLICT(session_key) DO UPDATE SET thread_id=excluded.thread_id",
                                          (session_key, thread_id))
                    self.inbox.db.execute("INSERT OR REPLACE INTO host_receipts VALUES(?,?,?,?,?,?)", (
                        event.event_id, thread_id, meta["companion_receipt_token"], json.dumps(meta),
                        json.dumps(source_ids if source_ids is not None else [event.source_id]),
                        json.dumps(trigger) if trigger else None,
                    ))
                self.inbox.db.execute("UPDATE events SET state='submitting' WHERE event_id=?", (event.event_id,))
                if trigger:
                    self.inbox.db.execute("INSERT INTO activations VALUES(?,?,?,?,?) ON CONFLICT(scope,activation) DO UPDATE SET state=excluded.state",
                                          (event.scope, event.activation, trigger["id"], trigger["author"], "submitting"))
        command = self._handoff_command(session, event, meta)
        if command is not None:
            # The command is recorded as background for the conversation and is
            # answered here, so it never depends on a model turn.
            meta["companion_context_only"] = True
            meta["companion_handoff_command"] = True
        async with self.activity(event, meta):
            # A handoff ended while this input was being prepared no longer applies.
            meta["companion_handoff_epoch"] = session._handoff_epoch
            meta["companion_handoff"] = self.inbox.handoff(event)
            reply = await session.submit_companion(text, event.mode, meta, before_submit=before_submit)
            self._settle_submission(event, reply, meta, trigger=trigger, source_ids=source_ids, command=command)
            await self.deliver_reply(event)

    def _handoff_command(self, session, event, meta):
        """A /handoff written in the current message by its direct-access sponsor."""
        if (meta.get("companion_context_only") or meta.get("sender_access") != "direct"
                or not same_author(event.mode, meta.get("sender"), meta.get("companion_sponsor"))
                or not same_author(event.mode, meta.get("sender"), event.author)
                or not self.author_allowed(event, event.author)):
            return None
        # The command follows the owner's mention rule, like any other message.
        if self.cfg.group_reply_mode == "mention" and not session._companion_mentioned(meta):
            return None
        text = session._companion_control_text(str(meta.get("raw_text") or ""), meta)
        if event.channel == "mail":
            # Signatures and quoted replies are not the command.
            text = handoff.mail_command(text)
        # Naming the agent or yourself adds nobody.
        return handoff.parse(text, tags=event.channel == "slack", skip=(
            str(meta.get("slack_bot_user_id") or ""), str(meta.get("sender") or "").rpartition(":")[2]))

    def _apply_handoff(self, event, meta, command):
        """Apply a sponsor's /handoff inside the receipt's transaction; return the answer."""
        if not event.activation:
            return "A handoff needs a Companion group conversation that you started."
        if command.error:
            return command.error
        if command.action == "stop":
            return ("Handoff ended. This conversation is back to its usual rules."
                    if self.inbox.stop_handoff(event) else "No handoff is running in this conversation.")
        if self.inbox.handoff_stopped_after(event):
            # Leave a closed marker so that later command still reports the end.
            self.inbox.start_handoff(event, meta["companion_sponsor"], handoff.ENDED, command.instruction,
                                     command.people)
            return "That handoff was not started, because you ended it with a later /handoff off."
        # The clock runs from when the command arrived, not from when a busy
        # or restarted bridge got to it.
        received = self.inbox.db.execute("SELECT received_at FROM events WHERE event_id=?",
                                         (event.event_id,)).fetchone()
        expires_at = (received[0] if received else time.time()) + command.minutes * 60
        if expires_at <= time.time():
            return "That handoff's time had already passed before I could start it. Send /handoff again."
        self.inbox.start_handoff(event, meta["companion_sponsor"], expires_at, command.instruction, command.people)
        return handoff.started_text(command.minutes, expires_at, command.instruction, command.people,
                                    mention=self.cfg.group_reply_mode == "mention")

    def _settle_submission(self, event, reply, meta, *, trigger=None, source_ids=None, command=None):
        # Initialization and its receipt transition atomically. Live-first needs
        # another input, but a completed live turn must never become pending.
        with self.inbox.db:
            if command is not None:
                # The handoff changes with its receipt, so a failed or repeated
                # submission can neither open a conversation unanswered nor twice.
                reply = self._apply_handoff(event, meta, command)
            self.inbox.remember_sources(event, source_ids if source_ids is not None else [event.source_id])
            session_key = event.session_key(self.namespace)
            session = self.sessions.get(session_key)
            if session._client is None and session.resume_session_id is None:
                self.inbox.db.execute("DELETE FROM threads WHERE session_key=?", (session_key,))
            if trigger:
                self.inbox.db.execute(
                    "UPDATE activations SET state='initialized' WHERE scope=? AND activation=?",
                    (event.scope, event.activation),
                )
            state = "pending" if trigger and (event.phase == "live" or event.channel == "slack") and trigger["id"] != event.source_id else "done"
            if reply and reply.strip() != "[SILENT]":
                self.inbox.db.execute("INSERT INTO replies VALUES(?,?,?,?)",
                                      (event.event_id, reply, json.dumps(meta), state))
                state = "reply_pending"
                if meta.get("companion_unconfirmed_previous"):
                    self.inbox.db.execute("UPDATE recovery_notices SET pending=0 WHERE scope=?", (event.scope,))
            self.inbox.db.execute("UPDATE events SET state=? WHERE event_id=?", (state, event.event_id))

    async def process(self, event):
        # Retry only the saved answer, never the already acknowledged input.
        await self.deliver_reply(event, resume_activity=True)
        if self.inbox.source_submitted(event):
            return
        if event.phase == "ordinary":
            if event.channel == "whatsapp":
                from .whatsapp import _route_allowed
                if not _route_allowed(self.sender_allowed, event.envelope["_codex_whatsapp_source"]):
                    return
            if not self.author_allowed(event, event.author):
                # Match ordinary inbound filtering: discard this input without
                # blocking a later, permitted sponsor in the same scope.
                return
        if self.resolve_voice_note is not None and event.channel in {"phone", "imessage", "whatsapp"}:
            field = "text_message" if event.channel == "phone" else "message"
            event.envelope["data"][field] = await self.resolve_voice_note(event.channel, event.envelope["data"][field])
        if self.resolve_voice_note is not None and event.channel == "slack":
            from .voice_notes import message_for, store_message
            message = message_for(event.envelope)
            # Wait only for the verified archived source; any other id keeps the original attachment.
            if message and _same_id(message["id"], event.source_id):
                store_message(event.envelope, await self.resolve_voice_note("slack", message))
        if event.channel == "whatsapp" and not event.envelope["_codex_whatsapp_source"].get("whatsapp_enriched"):
            # Receipt admission/HTTP acknowledgement must not wait on attachment
            # downloads or contact lookups. Persist enrichment for restart replay.
            prepared = await self.prepare_whatsapp(event.envelope, enrich=True)
            if prepared is None:
                return
            if self.inbox.db.execute("SELECT state FROM events WHERE event_id=?", (event.event_id,)).fetchone()[0] == "done":
                return
            event.envelope.update(prepared)
            with self.inbox.db:
                self.inbox.db.execute("UPDATE events SET payload=? WHERE event_id=?",
                                     (json.dumps(event.envelope), event.event_id))
        if event.phase == "ordinary":
            await self.submit(event, await self.live_text(event), self.meta(event))
            return
        saved = self.inbox.activation(event)
        if saved and saved[2] in {"submitting", "uncertain"}:
            await self._fence_session(event)
            with self.inbox.db:
                self.inbox.db.execute("UPDATE activations SET state='interrupted' WHERE scope=? AND activation=?", (event.scope, event.activation))
                self.inbox.db.execute("INSERT INTO recovery_notices VALUES(?,1) ON CONFLICT(scope) DO UPDATE SET pending=1", (event.scope,))
        elif saved and saved[2] not in {"initialized", "retired", "interrupted"}:
            raise CompanionError("Companion initialization has an unsupported state")
        if not saved:
            result, trigger, reply, text = await self.load(event)
            entries = [_dict(entry) for entry in result.entries]
            source_ids = [entry["id"] for entry in entries]
            if any(entry["id"] == event.source_id and not same_author(event.channel, entry["author"], event.author)
                   for entry in entries):
                raise CompanionError("Companion snapshot author does not match the received message")
            if event.channel == "whatsapp" and event.source_id in source_ids:
                source = event.envelope["_codex_whatsapp_source"]
                if source.get("media"):
                    text += "\nCurrent WhatsApp attachment context: " + source["whatsapp_body"]
                elif source.get("whatsapp_reply_context"):
                    text += "\n" + source["whatsapp_reply_context"]
            # A live-first receipt must not generate a separate historical turn.
            # If already in the snapshot, that receipt gates the combined input.
            await self.submit(event, text, self.meta(
                event, source_id=trigger["id"], sponsor=trigger["author"],
                reply=reply, initialization=True,
                context_only=(event.phase == "live" or event.channel == "slack") and event.source_id not in source_ids,
            ), trigger=trigger, source_ids=source_ids)
            if (event.phase == "initialization" and event.channel != "slack") or self.inbox.source_submitted(event):
                return
        elif event.phase == "initialization" and (event.channel != "slack" or saved[0] == event.source_id):
            if saved[0] != event.source_id:
                raise CompanionError("A new Companion history batch requires a distinct activation ID")
            return
        # Live messages use their signed scope and the saved sponsor reply anchor.
        saved = self.inbox.activation(event)
        await self.submit(event, await self.live_text(event), self.meta(event, source_id=saved[0]))

    async def live_text(self, event):
        if event.channel == "slack":
            incoming = inbound_message(event.envelope, event.envelope["data"]["identity_id"])
            if incoming is None:
                raise CompanionError("Invalid Companion Slack message")
            return incoming[1]
        message = event.envelope["data"]["text_message" if event.channel == "phone" else "message"]
        from .voice_notes import transcript_note
        text = event.text + transcript_note(message.get("media") or [])
        if event.channel == "whatsapp":
            text = event.envelope["_codex_whatsapp_source"]["whatsapp_body"]
        if event.channel == "mail":
            text = await asyncio.to_thread(self.mail_body, message)
        media = message.get("attachments") or message.get("media") or []
        if media and event.channel != "whatsapp":
            text += "\nAttachment data: " + json.dumps(media)
        if len(text.encode()) > MAX_BYTES:
            raise CompanionError("Companion live input exceeds the input limit")
        return text
