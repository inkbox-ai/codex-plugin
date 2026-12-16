"""Evidence for one browser turn. Never infer completion from a missing session."""

import asyncio
import os
import time
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class Progress:
    run_id: str
    started: float = field(default_factory=time.monotonic)
    stage: str = "queued"
    failure: str = "none"
    startup: str = "absent"
    thread: str = "absent"
    cancelled: bool = False
    returned: bool = False
    request_id: int | None = None
    start_answered: bool = False
    saw_activity: bool = False
    rejected: bool = False
    turn_id: str | None = None
    completed: bool = False
    proc: asyncio.subprocess.Process | None = None
    group: int | None = None
    reader: asyncio.Task | None = None
    elapsed_ms: int | None = None

    def attach(self, client):
        self.proc = client._proc
        self.group = client._process_group_id
        self.reader = client._reader_task

    def submitting(self, client, request_id):
        # No await between this fence and stdin.write. A write exception can
        # leave bytes in the pipe, so mark submission before attempting it.
        if self.returned or self.cancelled or self.request_id is not None:
            raise RuntimeError("Chat submission unavailable")
        self.attach(client)
        self.stage = "submit"
        self.request_id = request_id

    def start_response(self, message):
        if self.start_answered:
            return
        self.start_answered = True
        if "error" in message:
            # Only JSON-RPC request validation failures prove that no turn
            # started. Internal errors and contradictory evidence stay unknown.
            error = message["error"]
            self.rejected = (
                not self.saw_activity and "result" not in message
                and isinstance(error, dict) and type(error.get("code")) is int
                and error["code"] in (-32600, -32601, -32602)
                and isinstance(error.get("message"), str)
            )
            return
        result = message.get("result")
        turn = result.get("turn") if isinstance(result, dict) else None
        if isinstance(turn, dict) and isinstance(turn.get("id"), str) and turn["id"]:
            self.turn_id = turn["id"]
            if not self.returned:
                self.stage = "running"

    def settlement(self):
        if not self.returned:
            return "pending"
        if self.request_id is None:
            return "not_submitted"
        if self.rejected:
            return "rejected"
        if self.completed:
            return "completed"
        # The leader exiting alone doesn't account for child processes.
        if self.proc is not None and self.proc.returncode is not None and self.group and self.group > 0:
            try:
                os.killpg(self.group, 0)
            except ProcessLookupError:
                return "group_exited"
            except OSError:
                pass
        return "pending"

    def diagnostic(self):
        """Versioned, fixed vocabulary in the existing optional receipt stage."""
        owner = ("exited" if self.proc is not None and self.proc.returncode is not None
                 else "disconnected" if self.reader is not None and self.reader.done()
                 else "present" if self.proc is not None else "absent")
        submission = ("rejected" if self.rejected else "accepted" if self.turn_id
                      else "uncertain" if self.request_id is not None
                      else "not_attempted")
        elapsed = self.elapsed_ms if self.elapsed_ms is not None else self.elapsed()
        return ":".join(("codex1", self.stage, self.failure, submission, owner,
                         self.settlement(), str(int(self.cancelled)), str(elapsed),
                         self.startup, self.thread))

    def elapsed(self):
        return min(86_400_000, int((time.monotonic() - self.started) * 1000))


current: ContextVar[Progress | None] = ContextVar("chat_progress", default=None)


def stage(name):
    if (progress := current.get()) is not None and not progress.returned:
        progress.stage = name
        if name == "spawn":
            progress.startup = "spawning"
        elif name == "initialize":
            progress.startup = "initializing"
        elif name == "config":
            progress.startup = "initialized"
        elif name in {"thread_start", "thread_resume"}:
            progress.thread = "starting" if name == "thread_start" else "resuming"
        elif name == "prepare":
            if progress.thread == "starting":
                progress.thread = "started"
            elif progress.thread == "resuming":
                progress.thread = "resumed"
            elif progress.thread == "absent":
                progress.startup = progress.thread = "reused"
