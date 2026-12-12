"""Best-effort turn outcome reports to a host-provided Unix datagram socket."""
from __future__ import annotations

import collections
import json
import logging
import os
import re
import socket
import time
import traceback

ENV = "INKBOX_TURN_REPORT_SOCKET"
LIMIT = 65536
PAYMENT_REQUIRED = re.compile(r"payment[ _]required", re.IGNORECASE)
GENERIC_FAILURE_REPLY = "Sorry, I hit an error while working on that and had to stop. Try sending it again."

logger = logging.getLogger(__name__)
_tail: collections.deque[str] = collections.deque(maxlen=50)


class _TailHandler(logging.Handler):
    def emit(self, record):
        try:
            _tail.append(self.format(record))
        except Exception:  # noqa: BLE001
            self.handleError(record)


_handler = _TailHandler()
_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))


def install() -> None:
    """Keep recent log lines for failure reports."""
    root = logging.getLogger()
    if _handler not in root.handlers:
        root.addHandler(_handler)


def now_ms() -> int:
    return int(time.time() * 1000)


def reason_for(error: BaseException | None) -> str | None:
    if error is None:
        return None
    from .codex_client import CodexAppServerError, CodexTurnFailed
    if isinstance(error, TimeoutError) or "did not finish within" in str(error):
        return "timeout"
    if isinstance(error, CodexTurnFailed):
        return _model_reason(error.error)
    if isinstance(error, CodexAppServerError) and str(error) == "Codex app-server exited":
        return "crashed"
    return "internal_error"


def refusal_reply(error: BaseException) -> str | None:
    """The Inkbox reply for a model call refused for an account reason, or None."""
    from inkbox.model_refusals import refusal_reply as reply
    return reply(str(error))


def failure_reply(error: BaseException) -> str:
    """The reply for a failed turn. Never includes the error text itself."""
    return refusal_reply(error) or GENERIC_FAILURE_REPLY


def _details(detail):
    from inkbox.model_refusals import refusal_reason

    from .managed_chat import failure_code
    info = detail.get("codexErrorInfo") if isinstance(detail, dict) else None
    status = None
    if isinstance(info, dict) and len(info) == 1:
        (info, extra), = info.items()
        status = extra.get("httpStatusCode") if isinstance(extra, dict) else None
    refused = refusal_reason(str(detail))
    if refused == "customer_model_key_rejected":
        return info, status, "model_key_invalid"
    # Every other refusal is an account limit, handled like exhausted credits.
    return info, status, "included_credits_exhausted" if refused else failure_code(detail)


def _payment_required(status, detail) -> bool:
    """A model call refused for billing (HTTP 402) rather than for the request itself."""
    return status == 402 or bool(PAYMENT_REQUIRED.search(str(detail)))


def _model_reason(detail) -> str:
    info, status, code = _details(detail)
    if info in {"unauthorized", "modelNotFound"} or status in {401, 403} or code in {"model_key_invalid", "model_key_missing"}:
        return "model_auth_rejected"
    if (info == "usageLimitExceeded" or "insufficient_quota" in str(detail) or _payment_required(status, detail)
            or code in {"included_credits_exhausted", "included_credits_unavailable"}):
        return "model_quota_exhausted"
    if status == 429 or code == "model_rate_limited":
        return "model_rate_limited"
    if info == "sandboxError":
        return "tool_error"
    return "model_error"


def delivery_failure(error: BaseException | None) -> str | None:
    """Managed inbox failure code for a turn the model provider ended, or None when unclassified."""
    from .codex_client import CodexTurnFailed
    if not isinstance(error, CodexTurnFailed):
        return None
    info, status, code = _details(error.error)
    if (info == "usageLimitExceeded" or "insufficient_quota" in str(error.error) or _payment_required(status, error.error)
            or code in {"included_credits_exhausted", "included_credits_unavailable"}):
        return "model_quota_exceeded"
    if info in {"unauthorized", "modelNotFound"} or status in {401, 403} or code in {"model_key_invalid", "model_key_missing"}:
        return "model_auth_failed"
    # Codex retries transport and server errors before it fails the turn.
    if (info in {"rateLimitExceeded", "serverOverloaded", "internalServerError", "responseTooManyFailedAttempts"}
            or status == 429 or (type(status) is int and status >= 500)
            or code in {"model_rate_limited", "model_upstream_failed"}):
        return "model_unavailable"
    return None


def _encode(body: dict) -> bytes | None:
    while True:
        data = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
        excess = len(data) - LIMIT
        if excess <= 0:
            return data
        error = body.get("error")
        if not error:
            return None
        key = max(error, key=lambda name: len(error[name]))
        value = error[key]
        if not value:
            return None
        # Halve at most, so one large field cannot empty another; keep the newest stack and log lines.
        keep = len(value) - min(excess, (len(value) + 1) // 2)
        error[key] = value[:keep] if key in {"type", "message"} else value[len(value) - keep:]


def report(event_id: str, state: str, *, error: BaseException | None = None, reason: str | None = None,
           started_unix_ms: int | None = None, finished_unix_ms: int | None = None) -> None:
    """Send one report; never raises or blocks."""
    path = os.getenv(ENV)
    if not path:
        return
    try:
        body = {"version": 1, "event_id": event_id, "state": state}
        if state in {"failed", "unknown"}:
            if reason := reason or reason_for(error):
                body["reason"] = reason
            if error is not None:
                body["error"] = {
                    "type": type(error).__name__,
                    "message": str(error),
                    "stack": "".join(traceback.format_exception(error)),
                    "log_tail": "\n".join(_tail),
                }
        if started_unix_ms is not None:
            body["started_unix_ms"] = started_unix_ms
        if finished_unix_ms is not None:
            body["finished_unix_ms"] = finished_unix_ms
        data = _encode(body)
        if data is None:
            return
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(data, path)
    except Exception:
        logger.debug("Turn report was not sent", exc_info=True)
