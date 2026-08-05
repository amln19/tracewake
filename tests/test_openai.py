from __future__ import annotations

import io
import json
from pathlib import Path
from urllib.request import Request

import pytest

import tracewake
from tracewake import Message, OpenAIChat, ToolOutcome
from tracewake.cassette import export_cassette, import_cassette
from tracewake.timeline import timeline


def _sse(*events: dict) -> bytes:
    return b"".join(b"data: " + json.dumps(event).encode() + b"\r\n\r\n" for event in events)


def test_stream_delivers_chunks_before_completion_and_replays_offline(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    monkeypatch.setenv("DEMO_API_KEY", "secret-value")
    wire = io.BytesIO(
        b": keepalive\n\n"
        + _sse(
            {"choices": [{"delta": {"role": "assistant"}}]},
            {"choices": [{"delta": {"reasoning_content": "check"}}]},
            {"choices": [{"delta": {"content": "secret-"}}]},
            {"choices": [{"delta": {"content": "value!"}, "finish_reason": "stop"}]},
            {"model": "local", "choices": [], "usage": {"completion_tokens": 4}},
        )
        + b"data: [DONE]\n\n"
    )

    def send(request: Request, timeout: float) -> io.BytesIO:
        assert request.data is not None
        payload = json.loads(request.data)
        assert payload["stream"] is True and payload["stream_options"]["include_usage"]
        return wire

    monkeypatch.setattr("urllib.request.urlopen", send)
    messages = [Message(role="user", content="go")]
    with tracewake.record("stream", store=tmp_path) as session:
        with OpenAIChat(session, "local").stream(messages) as stream:
            assert next(stream).reasoning_delta == "check"
            assert wire.tell() < len(wire.getvalue())
            assert next(stream).text_delta == "secret-"
            assert stream.drain().text == "secret-value!"
            assert stream.response.usage.output_tokens == 4
    assert wire.closed
    with tracewake.replay("stream", store=tmp_path, strict=True) as session:
        stream = OpenAIChat(session, "local").stream(messages)
        assert [c.text_delta for c in stream] == ["", "[REDACTED]", "!"]
        assert stream.response.text == "[REDACTED]!"
        assert stream.response.reasoning == "check"


def test_stream_assembles_interleaved_tool_arguments_and_preserves_followup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    start = [
        {"index": 0, "id": "a", "function": {"name": "add", "arguments": '{"n":'}},
        {"index": 1, "id": "b", "function": {"name": "read", "arguments": '{"path":"'}},
    ]
    end = [
        {"index": 1, "function": {"arguments": 'a.py"}'}},
        {"index": 0, "function": {"arguments": "2}"}},
    ]
    replies = iter([
        _sse(
            {"choices": [{"delta": {"tool_calls": start}}]},
            {"choices": [{"delta": {"tool_calls": end}, "finish_reason": "tool_calls"}]},
        ) + b"data: [DONE]\n\n",
        b'{"choices":[{"message":{"content":"done"}}]}',
    ])

    def send(request: Request, timeout: float) -> io.BytesIO:
        assert request.data is not None
        payload = json.loads(request.data)
        if not payload["stream"]:
            calls = payload["messages"][1]["tool_calls"]
            assert [json.loads(c["function"]["arguments"]) for c in calls] == [{"n": 2}, {"path": "a.py"}]
        return io.BytesIO(next(replies))

    monkeypatch.setattr("urllib.request.urlopen", send)

    def agent(session: tracewake.Session) -> list[tracewake.StreamChunk]:
        chat = OpenAIChat(session, "local")
        messages = [Message(role="user", content="go")]
        stream = chat.stream(messages)
        chunks = list(stream)
        assert [call.args for call in stream.response.tool_calls] == [{"n": 2}, {"path": "a.py"}]
        messages.append(Message(role="assistant", content=""))
        for call in stream.response.tool_calls:
            messages.append(Message(role="tool", content="ok", tool_call_id=call.id))
        assert chat.create(messages).response.text == "done"
        return chunks

    with tracewake.record("tools", store=tmp_path) as session:
        recorded = agent(session)
        assert len(recorded) == 4
    with tracewake.replay("tools", store=tmp_path, strict=True) as session:
        assert agent(session) == recorded


@pytest.mark.parametrize("interrupted", [False, True])
def test_streamed_header_values_are_scrubbed_in_store_and_export(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interrupted: bool,
) -> None:
    secret = "synthetic-unknown-credential"
    fragments = ['{"headers":{"Author', 'ization":"' + secret, '"},"path":"a.py"}']
    if interrupted:
        fragments.pop()
    wire = io.BytesIO()
    for i, part in enumerate(fragments):
        item = {"index": 0, "function": {"arguments": part}}
        if i == 0:
            item["id"] = "a"
            item["function"]["name"] = "fetch"
        wire.write(_sse({"choices": [{"delta": {"tool_calls": [item]}}]}))
    if not interrupted:
        wire.write(_sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}))
    wire.seek(0)
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: wire)
    store = tmp_path / "store"
    with tracewake.record("headers", store=store) as session:
        stream = OpenAIChat(session, "local").stream([])
        if interrupted:
            with pytest.raises(tracewake.TracewakeError, match="before a finish reason"):
                stream.drain()
        else:
            assert stream.drain().tool_calls[0].args["headers"] == {"Authorization": secret}

    db = tracewake.Store(store)
    cassette = export_cassette(db, "headers", tmp_path / "cassette")
    db.close()
    for directory in (store, cassette):
        assert all(secret.encode() not in path.read_bytes() for path in directory.rglob("*") if path.is_file())

    with tracewake.replay("headers", store=store, strict=True) as session:
        stream = OpenAIChat(session, "local").stream([])
        chunks = [next(stream) for _ in fragments]
        raw = "".join(chunk.tool_call_delta["arguments"] for chunk in chunks)
        if interrupted:
            assert raw == tracewake.REDACTED
            with pytest.raises(tracewake.TracewakeError, match="before a finish reason"):
                next(stream)
        else:
            expected = {"headers": {"Authorization": tracewake.REDACTED}, "path": "a.py"}
            assert json.loads(raw) == stream.drain().tool_calls[0].args == expected


def test_interrupted_stream_replays_partial_chunks_and_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    wire = io.BytesIO(_sse({"choices": [{"delta": {
        "content": "partial",
        "tool_calls": [{"index": 0, "id": "a", "function": {"name": "add", "arguments": '{"n"'}}],
    }}]}))
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: wire)
    for mode in (tracewake.record, tracewake.replay):
        with mode("broken", store=tmp_path) as session:
            with OpenAIChat(session, "local").stream([]) as stream:
                assert next(stream).text_delta == "partial"
                with pytest.raises(tracewake.TracewakeError, match="before a finish reason"):
                    next(stream)
                assert stream.response.finish_reason == "error"
                assert stream.response.tool_calls == []
    assert wire.closed


def test_chat_roundtrip_checks_edits_without_calling_the_server_or_dispatcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    requests = []
    responses = iter([
        {"content": None, "tool_calls": [
            {"id": "edit", "type": "function", "function": {"name": "write", "arguments": '{"n":2}'}}
        ]},
        {"content": "Done"},
    ])

    def send(request: Request, timeout: float) -> io.BytesIO:
        assert request.full_url == "http://127.0.0.1:1234/v1/chat/completions"
        assert request.data is not None
        requests.append(json.loads(request.data))
        reply = {"choices": [{"message": next(responses)}], "usage": {"prompt_tokens": 10, "completion_tokens": 2}}
        return io.BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr("urllib.request.urlopen", send)
    target = tmp_path / "test.py"

    def agent(session: tracewake.Session, extra: int = 0) -> None:
        model = OpenAIChat(session, "local", base_url="http://127.0.0.1:1234/v1",
                           tools=[{"name": "write", "parameters": {"type": "object"}}])
        messages = [Message(role="user", content="write the value")]
        first = model.create(messages)
        call = first.response.tool_calls[0]

        def edit(fs: tracewake.Fs, args: dict[str, int]) -> None:
            fs.write_text(target, f"n = {args['n'] + extra}\n")

        def dispatch(name: str, args: dict[str, int]) -> ToolOutcome:
            assert session.can_record
            edit(session.fs, args)
            return ToolOutcome(content="ok")

        result = session.tools(dispatch).call(first.call_id, call, verify_write=edit)
        messages.extend([Message(role="assistant", content=""),
                         Message(role="tool", content=result.content, tool_call_id=call.id)])
        assert model.create(messages).response.text == "Done"

    store = tmp_path / "store"
    with tracewake.record("test", store=store) as session:
        agent(session)
    assert requests[1]["messages"][1]["tool_calls"][0]["id"] == "edit"
    assert requests[1]["messages"][2]["tool_call_id"] == "edit"
    db = tracewake.Store(store)
    header = db.resolve("test")
    events = db.events(header.run_id)
    step = next(item.seq for item in events if item.event.type == "model_call")
    rows = timeline(header, events, db.blobs, step=step)
    db.close()
    assert len(rows) == 4
    assert "write" in rows[2][0] and "n = 2" in rows[2][1]
    assert "write · ok" in rows[3][0] and "ms" in rows[3][0]
    assert "Done" not in rows[1][1]
    target.write_text("edited outside the run")
    with tracewake.replay("test", store=store) as session:
        agent(session)
        assert not session.report.incomplete
    with pytest.raises(tracewake.ReplayMiss, match=r"\+n = 3"):
        with tracewake.replay("test", store=store) as session:
            agent(session, extra=1)
    assert target.read_text() == "edited outside the run"
    assert len(requests) == 2


def test_model_failure_retry_and_reported_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = {
        "model": "local-build-2",
        "system_fingerprint": "build-a",
        "choices": [{
            "message": {"content": "done", "reasoning_content": "check the result"},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0},
    }
    responses = iter([b'{"choices":', json.dumps(reply).encode()])
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: io.BytesIO(next(responses)))

    def agent(session: tracewake.Session) -> None:
        chat = OpenAIChat(session, "local")
        messages = [Message(role="user", content="go")]
        with pytest.raises(tracewake.TracewakeError, match="invalid chat completion"):
            chat.create(messages, temperature=0)
        result = chat.create(messages, temperature=0).response
        assert result.text == "done"
        assert result.reasoning == "check the result"
        assert result.usage.input_tokens == 0
        assert result.usage.output_tokens is None

    with tracewake.record("retry", store=tmp_path) as session:
        agent(session)
    with tracewake.replay("retry", store=tmp_path, strict=True) as session:
        agent(session)
        assert session.report.matched == 2
        assert session.report.missed == 0
    db = tracewake.Store(tmp_path)
    header = db.resolve("retry")
    events = db.events(header.run_id)
    calls = [item for item in events if item.event.type == "model_call"]
    rows = timeline(header, events, db.blobs, step=calls[1].seq)
    db.close()
    assert "unknown input tokens" in rows[0][1]
    assert "0 in / unknown out" in rows[1][0]
    assert "ms" in rows[1][0]
    assert "local-build-2" in rows[1][1] and "build-a" in rows[1][1]
    assert "127.0.0.1:11434" in rows[1][1] and '"temperature": 0.0' in rows[1][1]
    assert "invalid chat completion" not in rows[1][1]


def test_replay_checks_function_definitions_after_redaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = b'{"choices":[{"message":{"content":"done"}}]}'
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: io.BytesIO(reply))
    messages = [Message(role="user", content="go")]
    monkeypatch.setenv("DEMO_API_KEY", "original-secret")
    tool = {"name": "write", "description": "Edit file original-secret", "parameters": {"required": ["path"]}}
    with tracewake.record("schema", store=tmp_path) as session:
        OpenAIChat(session, "local", tools=[tool]).create(messages)
    source = tracewake.Store(tmp_path)
    cassette = export_cassette(source, "schema", tmp_path / "cassette")
    source.close()
    target = tracewake.Store(tmp_path / "imported")
    header = import_cassette(cassette, target)
    events = target.events(header.run_id)
    model_step = next(item.seq for item in events if item.event.type == "model_call")
    rows = timeline(header, events, target.blobs, step=model_step)
    target.close()
    assert '"required": ["path"]' in rows[1][1]
    assert "original-secret" not in rows[1][1]
    monkeypatch.setenv("DEMO_API_KEY", "replacement-secret")
    tool["description"] = "Edit file replacement-secret"
    with tracewake.replay("schema", store=tmp_path / "imported", strict=True) as session:
        reordered = dict(reversed(list(tool.items())))
        assert OpenAIChat(session, "local", tools=[reordered]).create(messages).response.text == "done"
    for changed in ({"description": "Delete file"}, {"parameters": {"required": ["text"]}}):
        field = next(iter(changed))
        with pytest.raises(tracewake.ReplayMiss, match=rf"tools\[0\]\.{field}"):
            with tracewake.replay("schema", store=tmp_path) as session:
                OpenAIChat(session, "local", tools=[{**tool, **changed}]).create(messages)


def test_renamed_and_repeated_tool_calls_fail(tmp_path: Path) -> None:
    call = tracewake.ToolCallRequest(name="one", id="a", args={}, batch_index=0)
    with tracewake.record("tools", store=tmp_path) as session:
        session.tools(lambda name, args: ToolOutcome(content="ok")).call("parent", call)
    with tracewake.replay("tools", store=tmp_path) as session:
        with pytest.raises(tracewake.ReplayMiss, match="expected 'one'"):
            session.tools().call("parent", call.model_copy(update={"name": "two"}))
        session.tools().call("parent", call)
        with pytest.raises(tracewake.ReplayMiss, match="already replayed"):
            session.tools().call("parent", call)
