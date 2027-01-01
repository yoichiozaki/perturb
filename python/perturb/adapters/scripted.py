"""A scripted model for offline experiments (ADR 0037).

:class:`ScriptedModel` is an httpx- or httpx2-compatible transport, for async
and synchronous clients, that answers Chat Completions and Responses requests as
a model would, from a script: a function of what the model has seen so far that
returns its next tool call, several tool calls in one answer, or its final
answer. A client of the real SDK built on it runs the SDK's own parsing, retries
and error handling, so faults on its HTTP traffic reach the agent as a real
model's would. It imports neither library.
"""

from __future__ import annotations

import importlib
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Literal

from ..model import RecordedScript
from ._wire import _MODEL_ATTEMPT


@dataclass(frozen=True)
class Turn:
    """What the model has seen when it is asked for its next step:
    ``instructions`` (system and developer text), the user's ``prompt``, each
    tool ``result`` so far as (tool name, text), in order, and the names of the
    ``tools`` it is offered. A result sent as a JSON string is read as the
    string."""

    instructions: str
    prompt: str
    results: tuple[tuple[str, str], ...]
    tools: tuple[str, ...]

    def called(self, tool: str) -> int:
        """How many times the model has called ``tool`` and seen its result."""
        return sum(name == tool for name, _ in self.results)

    @property
    def last(self) -> tuple[str, str] | None:
        """The latest tool result, or None before any."""
        return self.results[-1] if self.results else None


@dataclass(frozen=True)
class ToolCall:
    """A tool call the scripted model makes."""

    name: str
    arguments: Mapping[str, object] = field(default_factory=dict)


Script = Callable[[Turn], "ToolCall | Sequence[ToolCall] | str"]


def _library(request: object) -> Any:
    # httpx and httpx2 have the same Response; answer in the request's own.
    return importlib.import_module(type(request).__module__.split(".")[0])


def _text(content: object) -> str:
    if isinstance(content, list):
        return "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return "" if content is None else str(content)


def _result(content: object) -> str:
    """A tool result's text. Frameworks differ in whether they send a string
    result as it is or as a JSON string; a script reads the string either way."""
    text = _text(content)
    if len(text) >= 2 and text[0] == text[-1] == '"':
        try:
            value = json.loads(text)
        except ValueError:
            return text
        if isinstance(value, str):
            return value
    return text


class ScriptedModel:
    """Answer each Chat Completions or Responses request with the script's next
    step. Create one per arm: like the service, it keeps the conversations of
    the responses it returns, so a client may continue with
    ``previous_response_id``."""

    def __init__(self, script: Script, *, model: str = "scripted") -> None:
        self._script = script
        self._model = model
        self._stored: dict[str, list[dict[str, Any]]] = {}
        self.requests = 0
        # Synchronous clients may ask from several worker threads at once.
        self._answering = threading.Lock()

    async def _request_body(self, request: Any) -> Mapping[str, Any]:
        body: Mapping[str, Any] = json.loads(await request.aread())
        return body

    def _read_body(self, request: Any) -> Mapping[str, Any]:
        body: Mapping[str, Any] = json.loads(request.read())
        return body

    async def handle_async_request(self, request: Any) -> Any:
        return self._answer(request, await self._request_body(request))

    async def aclose(self) -> None:
        return None

    def handle_request(self, request: Any) -> Any:
        """Answer a synchronous client as ``handle_async_request`` answers an
        async one, from the same script and stored conversations."""
        body = self._read_body(request)
        with self._answering:
            return self._answer(request, body)

    def close(self) -> None:
        return None

    def _answer(self, request: Any, body: Mapping[str, Any]) -> Any:
        self.requests += 1
        path = str(request.url.path)
        if path.endswith("/chat/completions"):
            document = self._completion(body)
        elif path.endswith("/responses"):
            document = self._response(body)
        else:
            return _library(request).Response(
                404,
                json={"error": {"message": f"No scripted route for {path}"}},
                request=request,
            )
        return _library(request).Response(200, json=document, request=request)

    def _step(self, turn: Turn) -> tuple[ToolCall, ...] | str:
        """The script's next step: a final answer, or the tool calls of one
        answer, which a framework may run at once (ADR 0067)."""
        step = self._script(turn)
        if isinstance(step, (ToolCall, str)):
            return (step,) if isinstance(step, ToolCall) else step
        if (
            isinstance(step, (list, tuple))
            and step
            and all(isinstance(call, ToolCall) for call in step)
        ):
            return tuple(step)
        raise TypeError(
            "A script returns a ToolCall, a non-empty list of ToolCalls or a str, "
            f"not {type(step).__name__}"
        )

    def _completion(self, body: Mapping[str, Any]) -> dict[str, Any]:
        messages = body["messages"]
        names = {
            call["id"]: call["function"]["name"]
            for m in messages
            if m.get("role") == "assistant"
            for call in m.get("tool_calls") or []
        }
        results = tuple(
            (names.get(m.get("tool_call_id"), ""), _result(m.get("content")))
            for m in messages
            if m.get("role") == "tool"
        )
        turn = Turn(
            instructions="".join(
                _text(m.get("content"))
                for m in messages
                if m.get("role") in ("system", "developer")
            ),
            prompt=next(
                (_text(m.get("content")) for m in messages if m.get("role") == "user"),
                "",
            ),
            results=results,
            tools=tuple(t["function"]["name"] for t in body.get("tools") or []),
        )
        return self._chat_answer(self._step(turn), len(results))

    def _chat_answer(
        self, step: tuple[ToolCall, ...] | str, offset: int
    ) -> dict[str, Any]:
        if isinstance(step, str):
            message: dict[str, object] = {"role": "assistant", "content": step}
            finish = "stop"
        else:
            calls = [
                {
                    "id": f"call_{offset + 1 + n}",
                    "type": "function",
                    "function": {
                        "name": call.name,
                        "arguments": json.dumps(dict(call.arguments)),
                    },
                }
                for n, call in enumerate(step)
            ]
            message = {"role": "assistant", "content": None, "tool_calls": calls}
            finish = "tool_calls"
        return {
            "id": f"chatcmpl-{self.requests}",
            "object": "chat.completion",
            "created": 0,
            "model": self._model,
            "choices": [{"index": 0, "finish_reason": finish, "message": message}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
        }

    def _response(self, body: Mapping[str, Any]) -> dict[str, Any]:
        previous = body.get("previous_response_id")
        items = list(self._stored[previous]) if previous else []
        new = body["input"]
        items += (
            [{"type": "message", "role": "user", "content": new}]
            if isinstance(new, str)
            else list(new)
        )
        names = {
            item["call_id"]: item["name"]
            for item in items
            if item.get("type") == "function_call"
        }
        turn = Turn(
            instructions=str(body.get("instructions") or "")
            + "".join(
                _text(item.get("content"))
                for item in items
                if item.get("role") in ("system", "developer")
            ),
            prompt=next(
                (_text(i.get("content")) for i in items if i.get("role") == "user"), ""
            ),
            results=tuple(
                (names.get(item["call_id"], ""), _result(item.get("output")))
                for item in items
                if item.get("type") == "function_call_output"
            ),
            tools=tuple(
                str(t.get("name"))
                for t in body.get("tools") or []
                if t.get("type") == "function"
            ),
        )
        step = self._step(turn)
        if body.get("tool_choice") == "none" and not isinstance(step, str):
            step = ""
        answer = self._responses_answer(step, len(turn.results), len(self._stored) + 1)
        self._stored[answer["id"]] = [*items, *answer["output"]]
        return answer

    def _responses_answer(
        self, step: tuple[ToolCall, ...] | str, offset: int, number: int
    ) -> dict[str, Any]:
        output: list[dict[str, object]]
        if isinstance(step, str):
            output = [
                {
                    "type": "message",
                    "id": f"msg_{number}",
                    "role": "assistant",
                    "status": "completed",
                    "content": [
                        {"type": "output_text", "text": step, "annotations": []}
                    ],
                }
            ]
        else:
            output = [
                {
                    "type": "function_call",
                    "id": f"fc_{number}" if n == 0 else f"fc_{number}_{n + 1}",
                    "call_id": f"call_{offset + 1 + n}",
                    "name": call.name,
                    "arguments": json.dumps(dict(call.arguments)),
                    "status": "completed",
                }
                for n, call in enumerate(step)
            ]
        return {
            "id": f"resp_{number}",
            "object": "response",
            "created_at": 0,
            "status": "completed",
            "model": self._model,
            "output": output,
            "parallel_tool_calls": len(output) > 1,
            "tool_choice": "auto",
            "tools": [],
            "usage": {
                "input_tokens": 50,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens": 10,
                "output_tokens_details": {"reasoning_tokens": 0},
                "total_tokens": 60,
            },
        }


class _ProviderError(Exception):
    """A recorded provider failure instead of a successful model answer."""


class RecordedModel(ScriptedModel):
    """One offline transport per arm. Only the tool name reaches ``arguments``;
    no prompt, tool output or conversation is kept. After the last answer,
    return synthetic text so the engine can judge divergence from the trace.
    An SDK retry repeats a provider error unless the host records the retry
    as a separate model invocation through ``FaultTransport``."""

    def __init__(
        self,
        script: RecordedScript,
        arguments: Callable[[str], Mapping[str, object]],
        *,
        arm: Literal["control", "treatment"],
    ) -> None:
        if not isinstance(script, RecordedScript) or not callable(arguments):
            raise TypeError("Pass a RecordedScript and a synthetic argument builder")
        if arm not in ("control", "treatment"):
            raise ValueError("A recorded model needs a control or treatment arm")
        turns = iter(script.control if arm == "control" else script.treatment)
        pending = next(turns, None)

        def answer(_: Turn) -> tuple[ToolCall, ...] | str:
            nonlocal pending
            if pending is None:
                return "Done."
            turn, pending = pending, next(turns, None)
            if turn.error is not None:
                raise _ProviderError
            if not turn.tools:
                # Leave continuation to the host. Only the final text turn
                # stands for a delivered reply rather than silence.
                return "" if pending is not None else "Done."
            return tuple(ToolCall(name, arguments(name)) for name in turn.tools)

        super().__init__(answer)
        self._offset = 0
        self._failed: ContextVar[int | None] = ContextVar(
            "recorded_failure", default=None
        )

    def _answer(self, request: Any, body: Mapping[str, Any]) -> Any:
        # The SDK resets this counter on each new request. A host that
        # instruments HTTP also supplies a distinct attempt per retry.
        retry = getattr(request, "headers", {}).get("x-stainless-retry-count", "0")
        attempt = _MODEL_ATTEMPT.get() or 0
        if self._failed.get() == attempt and retry != "0":
            self.requests += 1
        else:
            if self._failed.get() is not None:
                self._failed.set(None)
            try:
                return super()._answer(request, body)
            except _ProviderError:
                self._failed.set(attempt)
        return _library(request).Response(
            503,
            headers={"retry-after": "0", "retry-after-ms": "1"},
            json={
                "error": {
                    "message": "Recorded provider error",
                    "type": "server_error",
                    "code": "503",
                }
            },
            request=request,
        )

    async def _request_body(self, request: Any) -> Mapping[str, Any]:
        # A recorded decision does not need the prompt or the conversation.
        return {}

    def _read_body(self, request: Any) -> Mapping[str, Any]:
        return {}

    def _next(self) -> tuple[tuple[ToolCall, ...] | str, int]:
        step = self._step(Turn("", "", (), ()))
        offset = self._offset
        if not isinstance(step, str):
            self._offset += len(step)
        return step, offset

    def _completion(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._chat_answer(*self._next())

    def _response(self, body: Mapping[str, Any]) -> dict[str, Any]:
        return self._responses_answer(*self._next(), self.requests)
