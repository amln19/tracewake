"""Chat Completions for OpenAI-compatible model servers."""

from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from copy import deepcopy
from typing import Any, BinaryIO
from urllib.parse import urlsplit

from pydantic import ValidationError

from .events import (
    DecodeParams,
    Message,
    ModelResponse,
    StreamChunk,
    ToolCallRequest,
    Usage,
)
from .patches import TracewakeError
from .session import Completion, Session, StreamHandle


class OpenAIChat:
    """One agent conversation. Tools are OpenAI function definitions without the outer wrapper."""

    def __init__(
        self,
        session: Session,
        model: str,
        *,
        base_url: str = "http://127.0.0.1:11434/v1",
        tools: list[dict[str, Any]] | None = None,
        api_key: str | None = None,
        timeout: float = 90,
    ) -> None:
        server = urlsplit(base_url)
        if server.scheme not in ("http", "https") or not server.hostname or server.username is not None:
            raise ValueError("expected an HTTP(S) base URL without credentials")
        if server.query or server.fragment:
            raise ValueError("base URL must not contain a query string or fragment")
        if api_key and server.scheme == "http" and server.hostname not in {"localhost", "127.0.0.1", "::1"}:
            raise ValueError("use HTTPS for API keys outside localhost")
        self._endpoint = base_url.rstrip("/") + "/chat/completions"
        self._key = api_key
        self._timeout = timeout
        self._tools = deepcopy(tools or [])
        self._model = session.model(
            provider="openai-compatible", model_id=model, endpoint=self._endpoint,
            create_fn=self._request, stream_fn=self._stream,
        )
        self._calls: dict[str, ToolCallRequest] = {}

    def create(self, messages: list[Message], **params: Any) -> Completion:
        completion = self._model.create(messages=messages, tools=self._tools or None, **params)
        self._remember(completion.response)
        return completion

    def stream(self, messages: list[Message], **params: Any) -> StreamHandle:
        """Yield deltas as they arrive. Read .response after iteration or drain()."""
        return self._model.stream(
            messages=messages, tools=self._tools or None, on_complete=self._remember, **params
        )

    def _remember(self, response: ModelResponse) -> None:
        for call in response.tool_calls:
            self._calls[call.id] = call

    def _messages(self, messages: list[Message]) -> list[dict[str, Any]]:
        # Tracewake stores the assistant's tool requests in the preceding response.
        # Chat Completions also expects them on the assistant message in the next request.
        wire: list[dict[str, Any]] = []
        assistant: dict[str, Any] | None = None
        for message in messages:
            item: dict[str, Any] = {"role": message.role, "content": message.content}
            if message.role == "tool":
                call_id = message.tool_call_id
                if assistant is None or not call_id or call_id not in self._calls:
                    raise TracewakeError("a tool result needs a preceding assistant message and known tool ID")
                call = self._calls[call_id]
                item["tool_call_id"] = call_id
                assistant.setdefault("tool_calls", []).append({
                    "id": call_id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": json.dumps(call.args)},
                })
            else:
                assistant = item if message.role == "assistant" else None
            wire.append(item)
        return wire

    def _request(self, model_id: str, messages: list[Message], params: DecodeParams) -> ModelResponse:
        with self._open(model_id, messages, params, stream=False) as response:
            return self._decode(json.load(response))

    def _stream(
        self, model_id: str, messages: list[Message], params: DecodeParams,
    ) -> Generator[StreamChunk, None, ModelResponse]:
        with self._open(model_id, messages, params, stream=True) as response:
            return self._decode((yield from _stream_deltas(response)))

    @contextmanager
    def _open(
        self, model_id: str, messages: list[Message], params: DecodeParams, *, stream: bool,
    ) -> Iterator[BinaryIO]:
        payload = {
            "model": model_id, "messages": self._messages(messages), "stream": stream,
            **params.model_dump(exclude_none=True),
        }
        if stream:
            payload["stream_options"] = {"include_usage": True}
        if self._tools:
            payload["tools"] = [{"type": "function", "function": tool} for tool in self._tools]
        headers = {"Content-Type": "application/json"}
        if self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        request = urllib.request.Request(self._endpoint, json.dumps(payload).encode(), headers, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as response:
                yield response
        except urllib.error.HTTPError as exc:
            raise TracewakeError(f"model server returned HTTP {exc.code}") from exc
        except (OSError, http.client.HTTPException) as exc:
            raise TracewakeError(f"could not reach model server at {self._endpoint}: {exc}") from exc
        except ValidationError as exc:
            # Pydantic's default error text includes the original tool arguments.
            raise TracewakeError(f"invalid chat completion: {exc.errors(include_input=False)}") from exc
        except (KeyError, IndexError, ValueError, TypeError, AttributeError) as exc:
            raise TracewakeError(f"invalid chat completion: {exc}") from exc

    def _decode(self, data: dict[str, Any]) -> ModelResponse:
        result = _decode(data)
        ids = {call.id for call in result.tool_calls}
        if "" in ids or len(ids) != len(result.tool_calls) or ids.intersection(self._calls):
            raise TracewakeError("model server returned a missing or repeated tool ID in this conversation")
        return result


def _sse_data(response: BinaryIO) -> Iterator[str]:
    """Read complete SSE events, including multiline data and keepalive comments."""
    lines: list[str] = []
    for raw in response:
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line and lines:
            yield "\n".join(lines)
            lines.clear()
        elif line.startswith("data:"):
            lines.append(line[5:].removeprefix(" "))
    if lines:
        yield "\n".join(lines)


def _stream_deltas(response: BinaryIO) -> Generator[StreamChunk, None, dict[str, Any]]:
    """Assemble one completion while delivering each delta before reading the next event."""
    metadata: dict[str, Any] = {}
    text: list[str] = []
    reasoning: list[str] = []
    calls: dict[int, dict[str, Any]] = {}
    finish = None
    index = 0
    for payload in _sse_data(response):
        if payload == "[DONE]":
            break
        data = json.loads(payload)
        if data.get("error"):
            raise TracewakeError(f"model stream error: {data['error']}")
        for key in ("model", "system_fingerprint", "usage"):
            if data.get(key) is not None:
                metadata[key] = data[key]
        choices = data["choices"]
        if not choices:
            continue
        choice = choices[0]
        if choice.get("finish_reason") is not None:
            finish = choice["finish_reason"]
        delta = choice.get("delta") or {}
        content = delta.get("content") or ""
        thought = delta.get("reasoning_content") or delta.get("reasoning") or ""
        text.append(content)
        reasoning.append(thought)
        tools = delta.get("tool_calls") or []
        if not tools and (content or thought):
            yield StreamChunk(index=index, text_delta=content, reasoning_delta=thought)
            index += 1
        for item in tools:
            fragment = _tool_fragment(calls, item)
            yield StreamChunk(index=index, text_delta=content, reasoning_delta=thought, tool_call_delta=fragment)
            content = thought = ""
            index += 1
    if finish is None:
        raise TracewakeError("model stream ended before a finish reason")
    if finish == "tool_calls" and not calls:
        raise TracewakeError("model stream ended without the requested tool calls")
    message = {
        "content": "".join(text), "reasoning_content": "".join(reasoning),
        "tool_calls": [calls[i] for i in sorted(calls)],
    }
    return {**metadata, "choices": [{"message": message, "finish_reason": finish}]}


def _tool_fragment(calls: dict[int, dict[str, Any]], item: dict[str, Any]) -> dict[str, Any]:
    position = item["index"]
    if type(position) is not int or position < 0:
        raise ValueError("invalid tool index")
    call = calls.setdefault(position, {"function": {"name": "", "arguments": ""}})
    fragment: dict[str, Any] = {"index": position}
    if item.get("id"):
        if "id" in call and call["id"] != item["id"]:
            raise ValueError("tool ID changed during streaming")
        if "id" not in call:
            fragment["id"] = call["id"] = item["id"]
    function = item.get("function") or {}
    for key in ("name", "arguments"):
        if function.get(key) is not None:
            value = function[key]
            if key == "arguments" and isinstance(value, dict):
                value = json.dumps(value)
            call["function"][key] += value
            fragment[key] = value
    return fragment


def _decode(data: dict[str, Any]) -> ModelResponse:
    choice = data["choices"][0]
    message = choice["message"]
    calls = []
    for index, item in enumerate(message.get("tool_calls") or []):
        function = item["function"]
        if not function["name"]:
            raise ValueError("missing function name")
        args = function["arguments"]
        if isinstance(args, str):
            args = json.loads(args)
        calls.append(ToolCallRequest(
            id=item["id"], name=function["name"], args=args, batch_index=index,
        ))
    usage = data.get("usage") or {}
    return ModelResponse(
        text=message.get("content") or "",
        reasoning=message.get("reasoning_content") or message.get("reasoning"),
        reported_model=data.get("model"),
        system_fingerprint=data.get("system_fingerprint"),
        tool_calls=calls,
        finish_reason=choice.get("finish_reason") or "unknown",
        usage=Usage(
            input_tokens=usage.get("prompt_tokens"),
            output_tokens=usage.get("completion_tokens"),
            cached_input_tokens=(usage.get("prompt_tokens_details") or {}).get("cached_tokens"),
        ),
    )
