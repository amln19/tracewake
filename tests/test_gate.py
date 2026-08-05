"""The gate: a fully mocked agent run replays byte-identically."""

from __future__ import annotations

from pathlib import Path

import pytest
from mock_agent import (
    TASK,
    MockBackend,
    Transcript,
    forbidden_create,
    forbidden_dispatch,
    forbidden_stream,
    run_agent,
)

import tracewake
from tracewake import (
    DecodeParams,
    Message,
    ModelCallEvent,
    ModelResponse,
    Store,
    StreamChunk,
    ToolCallEvent,
    ToolCallRequest,
    ToolOutcome,
    Usage,
    canonical_order,
    run_digest,
)


def record_run(store: Path, task: str = TASK) -> tuple[str, Transcript, MockBackend]:
    backend = MockBackend()
    transcript = Transcript()
    with tracewake.record("gate", store=store) as rec:
        model = rec.model(
            provider="mock",
            model_id="mock-1",
            create_fn=backend.create,
            stream_fn=backend.stream,
        )
        usage = run_agent(model, rec.tools(backend.dispatch), rec.clock, transcript, task)
        rec.outcome(status="ok", usage=usage)
        run_id = rec.run_id
    return run_id, transcript, backend


def replay_run(store: Path, run_id: str, task: str = TASK) -> Transcript:
    transcript = Transcript()
    with tracewake.replay(run_id, store=store) as rep:
        model = rep.model(
            provider="mock",
            model_id="mock-1",
            create_fn=forbidden_create,
            stream_fn=forbidden_stream,
        )
        usage = run_agent(model, rep.tools(forbidden_dispatch), rep.clock, transcript, task)
        rep.outcome(status="ok", usage=usage)
    return transcript


def test_mocked_run_replays_byte_identically(tmp_path: Path) -> None:
    run_id, recorded, backend = record_run(tmp_path)
    replayed = replay_run(tmp_path, run_id)

    assert replayed.to_bytes() == recorded.to_bytes()
    assert len(recorded.lines) > 40
    assert (backend.streams, backend.dispatches) == (3, 5)


def test_replay_is_stable_across_repeats(tmp_path: Path) -> None:
    run_id, _, _ = record_run(tmp_path)
    assert replay_run(tmp_path, run_id).to_bytes() == replay_run(tmp_path, run_id).to_bytes()


def test_clock_values_replay_exactly(tmp_path: Path) -> None:
    run_id, recorded, _ = record_run(tmp_path)
    replayed = replay_run(tmp_path, run_id)

    clock_lines = [ln for ln in recorded.lines if ln.startswith(("elapsed\t", "wall\t"))]
    assert len(clock_lines) == 4
    assert clock_lines == [ln for ln in replayed.lines if ln.startswith(("elapsed\t", "wall\t"))]
    # A real wall clock, not a frozen zero — replay reproduces the recorded value.
    assert float(clock_lines[1].split("\t")[1]) > 1_700_000_000


def test_stream_chunk_boundaries_replay_exactly(tmp_path: Path) -> None:
    run_id, recorded, _ = record_run(tmp_path)
    replayed = replay_run(tmp_path, run_id)

    chunks = [ln for ln in recorded.lines if ln.startswith("chunk\t")]
    assert len(chunks) > 20
    assert chunks == [ln for ln in replayed.lines if ln.startswith("chunk\t")]


def test_failed_tool_replays_with_status_and_error(tmp_path: Path) -> None:
    run_id, recorded, _ = record_run(tmp_path)
    replayed = replay_run(tmp_path, run_id)

    failures = [ln for ln in recorded.lines if "run_tests" in ln and '"error"' in ln]
    assert len(failures) == 1
    assert "pytest exited 1" in failures[0]
    assert failures == [ln for ln in replayed.lines if "run_tests" in ln and '"error"' in ln]


def test_parallel_batch_is_ordered_by_batch_index_not_arrival(tmp_path: Path) -> None:
    run_id, _, _ = record_run(tmp_path)
    store = Store(tmp_path)
    events = store.events(run_id)

    first_batch = [
        e for e in events if isinstance(e.event, ToolCallEvent) and e.event.batch_index is not None
    ][:3]
    arrival = [e.event.batch_index for e in first_batch]
    assert arrival != sorted(arrival), (
        "the mocked tools are meant to complete out of batch order; without that this "
        "test proves nothing"
    )

    ordered = [
        e.event.batch_index
        for e in canonical_order(events)
        if isinstance(e.event, ToolCallEvent)
    ]
    assert ordered[:3] == [0, 1, 2]
    assert ordered[3:] == [0, 1]
    store.close()


def test_canonical_bytes_survive_the_store_round_trip(tmp_path: Path) -> None:
    run_id, _, _ = record_run(tmp_path)
    store = Store(tmp_path)
    events = store.events(run_id)
    store.close()
    store = Store(tmp_path)
    reread = store.events(run_id)
    assert run_digest(events) == run_digest(reread)
    assert len({run_digest(events), run_digest(canonical_order(events))}) == 1
    store.close()


def test_divergent_request_raises_instead_of_replaying_something_else(tmp_path: Path) -> None:
    run_id, _, _ = record_run(tmp_path)
    with pytest.raises(tracewake.ReplayMiss, match="model call"):
        replay_run(tmp_path, run_id, task="a completely different task")


def test_divergent_tool_args_raise(tmp_path: Path) -> None:
    run_id, _, _ = record_run(tmp_path)
    store = Store(tmp_path)
    call = next(e.event for e in store.events(run_id) if isinstance(e.event, ModelCallEvent))
    recorded_tool = call.response.tool_calls[0]
    store.close()

    with tracewake.replay(run_id, store=tmp_path) as rep:
        tools = rep.tools()
        mutated = ToolCallRequest(
            id=recorded_tool.id,
            name=recorded_tool.name,
            args={"path": "src/somewhere_else.py"},
            batch_index=recorded_tool.batch_index,
        )
        with pytest.raises(tracewake.ReplayMiss, match="different arguments"):
            tools.call(call.call_id, mutated)


def test_tool_result_verification_is_opt_in_and_compares_redacted_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    request = ToolCallRequest(id="t", name="parse", args={"n": 2}, batch_index=0)
    monkeypatch.setenv("DEMO_API_KEY", "original-secret")

    def check(args):
        return ToolOutcome(content=f"value: {args['n']} replacement-secret")

    with tracewake.record("parse", store=tmp_path) as rec:
        rec.tools(lambda name, args: ToolOutcome(content="value: 2 original-secret")).call(
            "parent", request, verify_result=check
        )
    monkeypatch.setenv("DEMO_API_KEY", "replacement-secret")
    with tracewake.replay("parse", store=tmp_path, strict=True) as rep:
        result = rep.tools(forbidden_dispatch).call("parent", request, verify_result=check)
        assert result.content == "value: 2 [REDACTED]"
        assert rep.report.evidence[0] == "recomputed · matched · recorded result"
    with tracewake.replay("parse", store=tmp_path) as rep:
        with pytest.raises(tracewake.ReplayMiss, match="step 0 · tool 'parse' result changed") as exc:
            rep.tools().call("parent", request, verify_result=lambda args: ToolOutcome(content="replacement-secret"))
        assert "replacement-secret" not in str(exc.value)
        assert rep.report.evidence[0] == "recomputed · mismatch"


def test_unknown_tool_id_raises(tmp_path: Path) -> None:
    run_id, _, _ = record_run(tmp_path)
    with tracewake.replay(run_id, store=tmp_path) as rep:
        with pytest.raises(tracewake.ReplayMiss, match="no recorded result"):
            rep.tools().call(
                "nonexistent-call",
                ToolCallRequest(id="x", name="read_file", args={}, batch_index=0),
            )


def test_streaming_and_non_streaming_are_not_interchangeable(tmp_path: Path) -> None:
    messages = [Message(role="user", content="hi", provenance="user_task")]

    def create(model_id: str, _msgs: list[Message], params: DecodeParams) -> ModelResponse:
        return ModelResponse(text="hello", finish_reason="end_turn", usage=Usage())

    with tracewake.record("nonstream", store=tmp_path) as rec:
        model = rec.model(
            provider="mock", model_id="mock-1", create_fn=create, stream_fn=forbidden_stream
        )
        assert model.create(messages=messages).response.text == "hello"
        rec.outcome(status="ok")
        run_id = rec.run_id

    with tracewake.replay(run_id, store=tmp_path) as rep:
        model = rep.model(provider="mock", model_id="mock-1")
        with pytest.raises(tracewake.ReplayMiss, match="no chunk boundaries"):
            model.stream(messages=messages)


def test_mutating_the_message_list_before_draining_does_not_corrupt_the_record(
    tmp_path: Path,
) -> None:
    def leaky(model: object, transcript: Transcript) -> None:
        messages = [Message(role="user", content="hi", provenance="user_task")]
        stream = model.stream(messages=messages)
        messages.append(Message(role="assistant", content="appended too early"))
        for chunk in stream:
            transcript.observe("chunk", chunk.model_dump_json())
        transcript.observe("response", stream.response.model_dump_json())

    backend = MockBackend()
    recorded = Transcript()
    with tracewake.record("leaky", store=tmp_path) as rec:
        leaky(
            rec.model(
                provider="mock",
                model_id="mock-1",
                create_fn=backend.create,
                stream_fn=backend.stream,
            ),
            recorded,
        )
        rec.outcome(status="ok")
        run_id = rec.run_id

    replayed = Transcript()
    with tracewake.replay(run_id, store=tmp_path) as rep:
        leaky(
            rep.model(
                provider="mock",
                model_id="mock-1",
                create_fn=forbidden_create,
                stream_fn=forbidden_stream,
            ),
            replayed,
        )
    assert replayed.to_bytes() == recorded.to_bytes()


def test_overlapping_streams_replay_in_request_order(tmp_path: Path) -> None:
    def backend(model_id, messages, params):
        text = messages[0].content
        yield StreamChunk(index=0, text_delta=text)
        return ModelResponse(text=text, finish_reason="stop")

    def run(session, stream_fn):
        model = session.model(provider="p", model_id="m", stream_fn=stream_fn)
        first = model.stream(messages=[Message(role="user", content="first")])
        second = model.stream(messages=[Message(role="user", content="second")])
        assert second.drain().text == "second"
        if not session.can_record:
            assert first.drain().text == "first"
            return
        # A separate connection must see the completed response immediately
        # and still find it at the same step after the first stream closes.
        db = Store(tmp_path)
        try:
            saved, = db.events(session.run_id)
            assert saved.event.call_id == second.call_id
            assert first.drain().text == "first"
            events = db.events(session.run_id)
            assert events[0] == saved
            assert events[1].event.call_id == first.call_id
        finally:
            db.close()

    with tracewake.record("overlap", store=tmp_path) as rec:
        run(rec, backend)
    with tracewake.replay("overlap", store=tmp_path, strict=True) as rep:
        run(rep, forbidden_stream)
    db = Store(tmp_path)
    try:
        cassette = tracewake.export_cassette(db, "overlap", tmp_path / "cassette")
    finally:
        db.close()
    restored = Store(tmp_path / "restored")
    try:
        tracewake.import_cassette(cassette, restored)
    finally:
        restored.close()
    with tracewake.replay("overlap", store=tmp_path / "restored", strict=True) as rep:
        run(rep, forbidden_stream)


def test_strict_replay_consumes_each_outcome(tmp_path: Path) -> None:
    with tracewake.record("outcomes", store=tmp_path) as rec:
        rec.outcome(status="ok")
        rec.outcome(status="ok")
    with pytest.raises(tracewake.ReplayMiss, match="recorded outcome unused"):
        with tracewake.replay("outcomes", store=tmp_path, strict=True) as rep:
            rep.outcome(status="ok")
    with tracewake.replay("outcomes", store=tmp_path, strict=True) as rep:
        rep.outcome(status="ok")
        rep.outcome(status="ok")


def test_a_partially_consumed_stream_is_still_recorded(tmp_path: Path) -> None:
    def first_chunk_only(model: object, transcript: Transcript) -> None:
        messages = [Message(role="user", content="hi", provenance="user_task")]
        with model.stream(messages=messages) as stream:
            for chunk in stream:
                transcript.observe("chunk", chunk.model_dump_json())
                break

    backend = MockBackend()
    recorded = Transcript()
    with tracewake.record("partial", store=tmp_path) as rec:
        first_chunk_only(
            rec.model(
                provider="mock",
                model_id="mock-1",
                create_fn=backend.create,
                stream_fn=backend.stream,
            ),
            recorded,
        )
        rec.outcome(status="ok")
        run_id = rec.run_id

    store = Store(tmp_path)
    assert sum(isinstance(e.event, ModelCallEvent) for e in store.events(run_id)) == 1
    store.close()

    replayed = Transcript()
    with tracewake.replay(run_id, store=tmp_path) as rep:
        first_chunk_only(
            rep.model(
                provider="mock",
                model_id="mock-1",
                create_fn=forbidden_create,
                stream_fn=forbidden_stream,
            ),
            replayed,
        )
    assert replayed.to_bytes() == recorded.to_bytes()


def test_unfinished_stream_is_preserved_and_strict_replay_requires_consumption(tmp_path: Path) -> None:
    def backend(*args):
        yield StreamChunk(index=0, text_delta="first")
        yield StreamChunk(index=1, text_delta="second")
        return ModelResponse(text="firstsecond", finish_reason="stop")

    with pytest.raises(tracewake.TracewakeError, match="stream left unfinished"):
        with tracewake.record("partial", store=tmp_path) as rec:
            stream = rec.model(provider="p", model_id="m", stream_fn=backend).stream(messages=[])
            assert next(stream).text_delta == "first"
    with tracewake.replay("partial", store=tmp_path, strict=True) as rep:
        stream = rep.model(provider="p", model_id="m").stream(messages=[])
        assert next(stream).text_delta == "first"
        with pytest.raises(tracewake.TracewakeError, match="stream left unfinished"):
            next(stream)

    with tracewake.record("complete", store=tmp_path) as rec:
        rec.model(provider="p", model_id="m", stream_fn=backend).stream(messages=[]).drain()
    with pytest.raises(tracewake.ReplayMiss, match="unfinished stream at step 0"):
        with tracewake.replay("complete", store=tmp_path, strict=True) as rep:
            stream = rep.model(provider="p", model_id="m").stream(messages=[])
            next(stream)
            assert rep.report.incomplete


def test_a_stream_that_errors_mid_flight_is_still_recorded(tmp_path: Path) -> None:
    def broken_stream(model_id, messages, params):
        yield StreamChunk(index=0, text_delta="partial ")
        yield StreamChunk(index=1, text_delta="answer")
        raise RuntimeError("provider dropped")

    with tracewake.record("broken-stream", store=tmp_path) as rec:
        model = rec.model(
            provider="mock",
            model_id="mock-1",
            stream_fn=broken_stream,
        )
        with pytest.raises(RuntimeError, match="provider dropped"):
            with model.stream(messages=[Message(role="user", content="hi")]) as stream:
                for _ in stream:
                    pass
        rec.outcome(status="ok")
        run_id = rec.run_id

    store = Store(tmp_path)
    calls = [e.event for e in store.events(run_id) if isinstance(e.event, ModelCallEvent)]
    store.close()
    assert len(calls) == 1
    assert calls[0].response.text == "partial answer"
    assert calls[0].response.finish_reason == "error"
    with tracewake.replay(run_id, store=tmp_path, strict=True) as rep:
        with rep.model(provider="mock", model_id="mock-1").stream(
            messages=[Message(role="user", content="hi")]
        ) as stream:
            assert next(stream).text_delta == "partial "
            assert next(stream).text_delta == "answer"
            with pytest.raises(RuntimeError, match="provider dropped"):
                next(stream)
            assert stream.response.text == "partial answer"
        rep.outcome(status="ok")


def test_tool_exception_replays_without_dispatch_or_leaking_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DEMO_API_KEY", "secret-value-123")
    request = ToolCallRequest(id="t", name="fetch", args={}, batch_index=0)

    def dispatch(name, args):
        raise TimeoutError("timeout for secret-value-123")

    with tracewake.record("timeout", store=tmp_path) as rec:
        with pytest.raises(TimeoutError, match="timeout for"):
            rec.tools(dispatch).call("parent", request)
    with tracewake.replay("timeout", store=tmp_path, strict=True) as rep:
        with pytest.raises(TimeoutError, match=r"timeout for \[REDACTED\]"):
            rep.tools(forbidden_dispatch).call("parent", request, verify_result=lambda args: dispatch("fetch", args))
    db = Store(tmp_path)
    event = next(e.event for e in db.events(rec.run_id) if isinstance(e.event, ToolCallEvent))
    db.close()
    assert event.result is None
    assert event.failure is not None and "in dispatch" in event.failure.describe()
    assert b"secret-value-123" not in event.canonical_bytes()


def test_custom_exceptions_replay_as_recorded_call_errors(tmp_path: Path) -> None:
    class CustomError(Exception):
        pass

    def fail(model_id, messages, params):
        raise CustomError("unavailable")

    with tracewake.record("custom", store=tmp_path) as rec:
        with pytest.raises(CustomError):
            rec.model(provider="p", model_id="m", create_fn=fail).create(messages=[])
    with tracewake.replay("custom", store=tmp_path, strict=True) as rep:
        with pytest.raises(tracewake.RecordedCallError, match="CustomError: unavailable"):
            rep.model(provider="p", model_id="m").create(messages=[])


def test_a_stream_that_errors_before_its_first_chunk_is_still_recorded(
    tmp_path: Path,
) -> None:
    def broken_stream(model_id, messages, params):
        yield from ()
        raise RuntimeError("provider failed before streaming")

    with tracewake.record("empty-broken-stream", store=tmp_path) as rec:
        model = rec.model(
            provider="mock",
            model_id="mock-1",
            stream_fn=broken_stream,
        )
        with pytest.raises(RuntimeError, match="before streaming"):
            with model.stream(messages=[Message(role="user", content="hi")]) as stream:
                next(stream)
        rec.outcome(status="ok")
        run_id = rec.run_id

    store = Store(tmp_path)
    calls = [e.event for e in store.events(run_id) if isinstance(e.event, ModelCallEvent)]
    store.close()
    assert len(calls) == 1
    assert calls[0].response.finish_reason == "error"
    assert calls[0].stream is not None and calls[0].stream.chunks == []

    with tracewake.replay(run_id, store=tmp_path) as replay:
        with replay.model(provider="mock", model_id="mock-1").stream(
            messages=[Message(role="user", content="hi")]
        ) as stream:
            with pytest.raises(RuntimeError, match="before streaming"):
                next(stream)
            assert stream.response.finish_reason == "error"


def test_replay_of_a_missing_run_names_what_exists(tmp_path: Path) -> None:
    record_run(tmp_path)
    with pytest.raises(KeyError, match="Known runs"):
        with tracewake.replay("does-not-exist", store=tmp_path):
            pass
