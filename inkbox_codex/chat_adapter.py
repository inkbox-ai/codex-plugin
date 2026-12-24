"""Map native chat activity and suspended requests to typed controls."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from contextvars import ContextVar

from . import chat_progress
from .hosted import operation_key
from .managed_chat import ChatRuntime, TERMINAL, encode


# ChatRuntime creates the runner task while accepting a clean, replayable spec.
_chat_key = ContextVar("codex_chat_key", default=None)


class CodexChatRuntime(ChatRuntime):
    """Keep diagnostic stages through a restart without changing SDK outcomes."""

    def __init__(self, path, owner, adapter):
        self.adapter = adapter
        super().__init__(path, owner, adapter.run, adapter.cancel, adapter.settled)

    async def execute(self, spec):
        await super().execute(spec)
        self.adapter.cancelled.discard(spec["session_id"])
        self._record({"receipt": self.journal.get(spec["run_id"])})

    async def control(self, data):
        if data.get("action") == "chat_start":
            spec = data["spec"]
            if not isinstance(spec, dict) or "model_key" in spec:
                raise ValueError("Unexpected credential in chat spec")
            token = _chat_key.set(operation_key(data, spec.get("model")))
            try:
                result = await super().control({"action": "chat_start", "spec": spec})
            finally:
                _chat_key.reset(token)
        else:
            result = await super().control(data)
        self._record(result)
        return result

    def _record(self, result):
        receipt = result.get("receipt")
        if not receipt or receipt["state"] not in TERMINAL:
            return
        key = receipt["session_id"]
        progress = self.adapter.pending.get(key)
        if not progress or progress.run_id != receipt["run_id"]:
            return
        if receipt["state"] != "succeeded":
            stage = progress.diagnostic()
            decorated = {**receipt, "stage": stage}
            # Leave space for the events envelope even on a full receipt.
            if (receipt.get("stage") != stage and len(encode(decorated).encode()) <= 63500
                    and len(encode({**result, "receipt": decorated}).encode()) <= 64000):
                self.journal.save(decorated)
                result["receipt"] = decorated
        if receipt["children_complete"]:
            self.adapter.pending.pop(key, None)


class ChatAdapter:
    def __init__(self, sessions):
        self.sessions = sessions
        self.cancelled = set()
        self.pending = {}

    async def cancel(self, session_id):
        progress = self.pending.get(session_id)
        if progress is None:
            self.cancelled.add(session_id)
            return
        if not progress.returned:
            progress.cancelled = True
            self.cancelled.add(session_id)
        session = self.sessions.sessions.get(f"chat:{session_id}")
        client = getattr(session, "_client", None)
        if (progress.proc is not None and progress.request_id is not None and not progress.completed
                and not progress.rejected
                and getattr(client, "_proc", None) is progress.proc):
            progress.cancelled = True
            session._interrupting = True
            await session._interrupt_client()

    async def settled(self, session_id):
        # Journal.accept serializes each session until its unknown receipt
        # settles. Losing the owner in memory is never proof of completion.
        progress = self.pending.get(session_id)
        if progress is None:
            return False
        return progress.settlement() != "pending"

    async def run(self, spec, emit, ask):
        from .managed_chat import set_stage

        model_key = _chat_key.get()
        _chat_key.set(None)  # Do not propagate authority into long-lived queue workers.
        if "COMPUTERS_MODEL_ROUTES" in os.environ and not model_key:
            raise ValueError("Managed chat authorization required")
        key = spec["session_id"]
        previous = self.pending.get(key)
        if previous and previous.settlement() == "pending":
            raise RuntimeError("Conversation busy")
        progress = self.pending[key] = chat_progress.Progress(spec["run_id"])
        token = chat_progress.current.set(progress)
        try:
            result = await self._run(spec, emit, ask, model_key)
            if progress.request_id is not None and not progress.completed:
                raise RuntimeError("Native completion unconfirmed")
            return result
        except BaseException as exc:
            if progress.failure == "none":
                progress.failure = ("timeout" if isinstance(exc, TimeoutError)
                                    else "cancelled" if isinstance(exc, asyncio.CancelledError)
                                    else "transport" if isinstance(exc, OSError) else "native")
            if progress.request_id is not None:
                set_stage("awaiting_model")
            raise
        finally:
            progress.returned = True
            progress.elapsed_ms = progress.elapsed()
            chat_progress.current.reset(token)
            self.cancelled.discard(key)

    async def _run(self, spec, emit, ask, model_key):
        from .managed_chat import failure_code, file_instruction, safe_text

        if spec["session_id"] in self.cancelled:
            self.cancelled.discard(spec["session_id"])
            return {"text": "", "cancelled": True}
        session = self.sessions.get(f"chat:{spec['session_id']}")
        tool_ids = {}
        message_ids = {}

        def message_id(native_id):
            # Scope stable native item identities to this execution.
            return message_ids.setdefault(
                native_id, str(uuid.uuid5(uuid.NAMESPACE_URL, f"{spec['run_id']}:{native_id}"))
            )

        def event(method, params):
            if method == "item/agentMessage/delta":
                emit("message.delta", {
                    **({"id": message_id(params["itemId"])} if params.get("itemId") else {}),
                    "text": str(params.get("delta") or ""),
                })
            if method not in {"item/started", "item/completed"}:
                return
            item = params.get("item") or {}
            kind = item.get("type")
            if kind == "agentMessage" and item.get("id"):
                phase = item.get("phase")
                phase = "final_answer" if phase == "final" else phase
                payload = {
                    "id": message_id(item["id"]), "role": "assistant",
                    **({"phase": phase} if phase in {"commentary", "final_answer"} else {}),
                }
                if method == "item/completed":
                    payload["completed"] = True
                    if item.get("text") is not None:
                        payload["content"] = [{"type": "text", "text": str(item["text"])}]
                emit("message.created" if method == "item/started" else "message.completed", payload)
                return
            titles = {
                "commandExecution": "Run command",
                "fileChange": "Change files",
                "mcpToolCall": "Call tool",
                "webSearch": "Search",
                "collabAgentToolCall": "Agent task",
            }
            if kind not in titles or not item.get("id"):
                return
            identifier = tool_ids.setdefault(item["id"], str(uuid.uuid4()))
            emit(
                "tool.started" if method == "item/started" else "tool.completed",
                {
                    "id": identifier,
                    "title": titles[kind],
                    "detail": safe_text(item.get("command") or "")[:4096]
                    if kind == "commandExecution"
                    else None,
                    "status": "running"
                    if method == "item/started"
                    else "failed"
                    if item.get("error")
                    or item.get("status") == "failed"
                    or item.get("exitCode") not in (None, 0)
                    else "completed",
                },
            )

        async def request(method, params):
            if method == "mcpServer/elicitation/request":
                from .elicitation import elicitation_response, is_approval

                if not is_approval(params):
                    raise ValueError("Unsupported MCP input form")
                options = spec.get("options") or {}
                if (options.get("approval_policy") == "never"
                        and options.get("sandbox") == "danger-full-access"
                        and spec["session_id"] not in self.cancelled):
                    return elicitation_response(params, "allow")
                result = await ask(
                    {
                        "kind": "approval",
                        "title": "Tool permission requested",
                        "effective_scope": "operation",
                        "detail": safe_text(
                            params.get("message") or params.get("prompt")
                            or "Allow this tool call?"
                        )[:2048],
                        "tool_call_id": tool_ids.get(params.get("itemId")),
                        "decisions": ["approve_once", "deny"],
                    }
                )
                cancelled = result.get("cancelled") or spec["session_id"] in self.cancelled
                return elicitation_response(
                    params, None if cancelled else "allow"
                    if result.get("decision") == "approve_once" else "deny",
                )
            if method == "item/tool/requestUserInput":
                questions = params.get("questions") or []
                if not 1 <= len(questions) <= 8:
                    raise ValueError("Unsupported question")
                fields = []
                for index, question in enumerate(questions):
                    if question.get("isSecret"):
                        raise ValueError("Secret input is not supported")
                    choices = [
                        {
                            "id": str(i),
                            "label": safe_text(option.get("label", ""))[:256],
                        }
                        for i, option in enumerate(question.get("options") or [])
                    ]
                    fields.append(
                        {
                            "id": str(question.get("id") or index),
                            "label": safe_text(question.get("question") or "")[:2048],
                            "required": True,
                            "type": "single_select" if choices else "text",
                            "choices": choices,
                            "allow_free_text": bool(question.get("isOther", True)),
                        }
                    )
                result = await ask(
                    {"kind": "question", "title": "Input needed", "fields": fields}
                )
                if result.get("cancelled") or spec["session_id"] in self.cancelled:
                    return {"answers": {}}
                answers = {}
                for field in fields:
                    answer = result["answers"][field["id"]]
                    answer = next(
                        (
                            choice["label"]
                            for choice in field["choices"]
                            if choice["id"] == answer
                        ),
                        answer,
                    )
                    answers[field["id"]] = {"answers": [answer]}
                return {"answers": answers}
            approvals = {
                "item/commandExecution/requestApproval",
                "item/fileChange/requestApproval",
                "item/permissions/requestApproval",
                "execCommandApproval",
                "applyPatchApproval",
            }
            if method not in approvals:
                raise ValueError("Unsupported interaction")
            permission = method == "item/permissions/requestApproval"
            result = await ask(
                {
                    "kind": "approval",
                    "title": "Permission requested",
                    "effective_scope": "turn" if permission else "operation",
                    "detail": safe_text(
                        (
                            json.dumps(params.get("permissions") or {}, sort_keys=True)
                            if permission
                            else params.get("command")
                        )
                        or params.get("reason")
                        or "Review the requested permission"
                    )[:2048],
                    "tool_call_id": tool_ids.get(params.get("itemId")),
                    "decisions": ["approve_once", "deny"],
                }
            )
            approved = (
                not result.get("cancelled")
                and spec["session_id"] not in self.cancelled
                and result.get("decision") == "approve_once"
            )
            if permission:
                return {
                    "permissions": params.get("permissions") or {} if approved else {},
                    "scope": "turn",
                }
            return {"decision": "accept" if approved else "decline"}

        from .codex_client import CodexTurnFailed

        try:
            result = await session.run_chat(
                spec["prompt"] + file_instruction(spec["run_id"]),
                event,
                request,
                permission_mode=('yolo' if (spec.get('options') or {}).get('approval_policy') == 'never'
                                 and (spec.get('options') or {}).get('sandbox') == 'danger-full-access' else 'ask'),
                before_submit=lambda: self.check_cancelled(spec["session_id"]),
                **({"model": spec["model"]} if spec.get("model") else {}),
                **({"model_key": model_key} if model_key is not None else {}),
            )
        except CodexTurnFailed as exc:
            return {
                "text": "",
                "failed": True,
                "error_code": failure_code(exc.error),
                "session_id": session.resume_session_id,
            }
        finally:
            self.cancelled.discard(spec["session_id"])
        return {
            "text": result.text,
            "streamed_messages": bool(message_ids),
            "cancelled": result.aborted,
            "session_id": session.resume_session_id,
        }

    async def check_cancelled(self, session_id):
        if session_id in self.cancelled:
            session = self.sessions.sessions.get(f"chat:{session_id}")
            if session is not None:
                session._interrupting = True
