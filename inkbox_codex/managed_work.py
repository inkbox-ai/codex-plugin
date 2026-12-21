"""Associate asynchronous turns with their durable delivery receipt."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar

from .turn_report import delivery_failure


class FreshSessionRequired(Exception):
    """The queued message can start only in a new session."""


class ConversationRefused(ValueError):
    """The current conversation is no longer eligible to start."""


_current = ContextVar('managed_deliveries', default=())


class DeliveryWork:
    def __init__(self):
        self.parts = set()
        self.failed = False
        self.uncertain = False
        self.error = None
        self.failure = None
        self.sealed = False
        self.done = asyncio.get_running_loop().create_future()

    def add(self, part):
        if self.done.done():
            raise RuntimeError('Delivery work was already completed')
        self.parts.add(part)

    def finish(self, part, *, success, uncertain=False, error=None):
        if not success:
            # The delivery failed only if every failed part has a classified failure.
            code = None if uncertain else delivery_failure(error)
            if not uncertain and isinstance(error, ConversationRefused):
                code = "native_dispatch_failed"
            if error is not None and (self.error is None or (code is None and self.failure is not None)):
                # The reported error is the one that decided the outcome: an unclassified part outranks a classified one.
                self.error = error
            self.failure = code if not self.failed or self.failure else None
        self.failed |= not success
        self.uncertain |= uncertain
        self.error = self.error or error
        self.parts.discard(part)
        self.check()

    def seal(self):
        self.sealed = True
        self.check()

    def check(self):
        if self.sealed and not self.parts and not self.done.done():
            self.done.set_result(not self.failed)


@contextmanager
def scope(work):
    token = _current.set(tuple(work))
    try:
        yield
    finally:
        _current.reset(token)


def attach(turn):
    for work in _current.get():
        if work not in turn.managed_work:
            work.add(id(turn))
            turn.managed_work.append(work)


def finish(turn, outcome, error=None):
    for work in turn.managed_work:
        work.finish(id(turn), success=outcome in {'completed', 'cancelled'},
                    uncertain=outcome == 'uncertain', error=error)
    turn.managed_work.clear()


class TurnQueue(asyncio.Queue):
    def put_nowait(self, turn):
        if not turn.managed_admitted:
            attach(turn)
            turn.managed_admitted = True
        super().put_nowait(turn)


def spawn(coroutine, **kwargs):
    task = asyncio.create_task(coroutine, **kwargs)
    owners = _current.get()
    for work in owners:
        work.add(task)
    def finished(done):
        error = None if done.cancelled() else done.exception()
        for work in owners:
            work.finish(done, success=not done.cancelled() and error is None,
                        uncertain=done.cancelled(), error=error)
    if owners:
        task.add_done_callback(finished)
    return task
