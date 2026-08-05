from __future__ import annotations

import threading
import warnings
from collections import deque
from collections.abc import Callable, Generator, Iterator
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, NoReturn, Self

from .config import Config, RecordMode
from .events import (
    AnyEvent,
    BlobRef,
    CallFailure,
    DecodeParams,
    EnvironmentEvent,
    EnvironmentSource,
    EventMeta,
    FsReadEvent,
    FsWriteEvent,
    Message,
    ModelCallEvent,
    ModelIdentity,
    ModelResponse,
    ModelTools,
    OutcomeEvent,
    RunHeader,
    StoredEvent,
    StreamChunk,
    StreamRecord,
    ToolCallEvent,
    ToolCallRequest,
    ToolOutcome,
    Usage,
    hash_args,
    hash_messages,
    model_calls_in_request_order,
)
from .fs import Fs, tool_scope
from .matching import ReplayReport, request_mismatch, value_difference
from .patches import (
    TracewakeError,
    real_monotonic,
    real_perf_counter,
    real_time,
    real_uuid4,
)
from .redaction import Redactor
from .store import Store

CreateFn = Callable[[str, list[Message], DecodeParams], ModelResponse]
StreamFn = Callable[[str, list[Message], DecodeParams], Generator[StreamChunk, None, ModelResponse]]
DispatchFn = Callable[[str, dict[str, Any]], ToolOutcome]
_Scope = tuple[str | None, str | None]
_EnvKey = tuple[str | None, str | None, EnvironmentSource, str | None]
_FsKey = tuple[_Scope, str, str]

SECONDS_PER_DAY = 86400.0


class ReplayMiss(TracewakeError):
    """The replayed agent asked for something the recorded run does not contain."""


class RecordedCallError(TracewakeError):
    """A recorded exception whose original class is unavailable for offline replay."""

    def __init__(self, failure: CallFailure) -> None:
        self.exception_type = failure.exception_type
        super().__init__(failure.describe(include_location=False))


# Never import a class or execute a constructor named by a recording.
_REPLAY_ERRORS: dict[str, type[Exception]] = {
    cls.__name__: cls for cls in (
        ValueError, TypeError, KeyError, IndexError, RuntimeError, TimeoutError,
        ConnectionError, ConnectionRefusedError, ConnectionResetError, OSError,
        FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError,
        AssertionError, ZeroDivisionError, UnicodeError, TracewakeError,
    )
}


def _failure(exc: Exception) -> CallFailure:
    cls = type(exc)
    name = cls.__name__ if cls in _REPLAY_ERRORS.values() else f"{cls.__module__}.{cls.__qualname__}"
    frame = exc.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    location = None
    if frame is not None:
        code = frame.tb_frame.f_code
        location = f"{Path(code.co_filename).name}:{frame.tb_lineno} in {code.co_name}"
    return CallFailure(exception_type=name, message=str(exc), location=location)


def _raise_recorded(failure: CallFailure) -> NoReturn:
    kind = _REPLAY_ERRORS.get(failure.exception_type)
    if kind is None:
        raise RecordedCallError(failure)
    raise kind(failure.message)


class CassetteStale(UserWarning):
    """A cassette old enough that the model behind it may have changed."""


class EndpointChanged(UserWarning):
    """The configured model server differs from the one used for recording."""


@dataclass(frozen=True)
class Completion:
    call_id: str
    response: ModelResponse


class _GeneratorSource:
    """Drives a stream generator and captures its return value.

    Provider SDKs hand back the assembled message separately from the chunk
    iterator. Expressing that as a generator return keeps the backend contract
    to one object, so record and replay can share `StreamHandle` unchanged.
    """

    def __init__(self, gen: Generator[StreamChunk, None, ModelResponse]) -> None:
        self._gen = gen
        self.response: ModelResponse | None = None

    def __iter__(self) -> Generator[StreamChunk]:
        self.response = yield from self._gen


class StreamHandle:
    """The streaming interface the agent sees. Identical on record and replay.

    Replay re-emits recorded chunks through this same object with no delay.
    Original inter-chunk timing is recorded into `EventMeta` and never
    reproduced — it is not semantically meaningful and would make replay slow.
    """

    def __init__(
        self,
        call_id: str,
        source: Iterator[StreamChunk],
        finalize: Callable[[list[StreamChunk], list[float], Exception | None], ModelResponse],
        on_complete: Callable[[ModelResponse], None] | None = None,
    ) -> None:
        self.call_id = call_id
        self._source = source
        self._finalize = finalize
        self._on_complete = on_complete
        self._chunks: list[StreamChunk] = []
        self._offsets: list[float] = []
        self._response: ModelResponse | None = None
        self._start = real_perf_counter()

    def __iter__(self) -> StreamHandle:
        return self

    def __next__(self) -> StreamChunk:
        if self._response is not None:
            raise StopIteration
        try:
            chunk = next(self._source)
        except StopIteration:
            self._response = self._finalize(self._chunks, self._offsets, None)
            if self._on_complete is not None:
                self._on_complete(self._response)
            raise
        except Exception as exc:
            self._response = self._finalize(self._chunks, self._offsets, exc)
            raise
        self._chunks.append(chunk)
        self._offsets.append((real_perf_counter() - self._start) * 1000.0)
        return chunk

    def drain(self) -> ModelResponse:
        for _ in self:
            pass
        return self.response

    @property
    def response(self) -> ModelResponse:
        if self._response is None:
            raise RuntimeError(
                "the stream has not been consumed to completion, so there is no assembled "
                "response yet. Iterate it fully or call drain() before reading .response."
            )
        return self._response

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> Literal[False]:
        # A caller that breaks out early, or a backend that fails mid-stream,
        # still made a model call. An unrecorded call silently breaks replay.
        # Never suppresses: the exception that triggered this context, if any,
        # must keep propagating.
        if self._response is not None:
            return False
        if exc_type is None:
            self.drain()
        else:
            self._abort()
        return False

    def _abort(self, failure: Exception | None = None) -> None:
        if isinstance(self._source, Generator):
            self._source.close()
        self._response = self._finalize(self._chunks, self._offsets, failure)


class Model:
    def __init__(
        self,
        session: Session,
        provider: str,
        model_id: str,
        model_version: str | None,
        endpoint: str | None,
        create_fn: CreateFn | None,
        stream_fn: StreamFn | None,
    ) -> None:
        self._session = session
        self._model_id = model_id
        scrub = session._redactor.text
        self._identity = ModelIdentity(
            provider=scrub(provider),
            model_id=scrub(model_id),
            model_version=scrub(model_version) if model_version is not None else None,
        )
        self._endpoint = endpoint
        self._create_fn = create_fn
        self._stream_fn = stream_fn
        session._saw_model(self._identity)

    def _matched(
        self, messages: list[Message], tools: ModelTools | None, params: DecodeParams, *, streaming: bool
    ) -> tuple[int, ModelCallEvent] | None:
        session = self._session
        if not session.can_replay:
            return None
        with session._replay_lock:
            index = session.report.matched
            if index == len(session._calls):
                session._miss(f"unexpected model call {index + 1}: no recorded calls left")
            step, call = session._calls[index]
            if streaming != (call.stream is not None):
                if streaming:
                    session._miss(f"call {call.call_id} has no chunk boundaries. Use create() to replay it", step=step)
                session._miss(f"call {call.call_id} was recorded as a stream. Use stream() to replay it", step=step)
            mismatch = request_mismatch(
                call, self._identity.provider, self._identity.model_id, self._identity.model_version,
                session._redactor.messages(messages),
                session._redactor.tools(tools), session._redactor.params(params),
            )
            if mismatch:
                session._miss(f"model call {index + 1} differs from the recording. {mismatch}", step=step)
            endpoint = session._redactor.text(self._endpoint) if self._endpoint is not None else None
            if endpoint != call.endpoint:
                message = f"model endpoint changed from {call.endpoint!r} to {endpoint!r}"
                if session.config.strict_endpoint:
                    session._miss(message, step=step)
                warnings.warn(message, EndpointChanged, stacklevel=2)
            session.report.matched += 1
            if streaming and call.stream and not call.stream.failed_to_start:
                session.report.unfinished_streams.append(step)
                session.report.evidence[step] = "matched request · unfinished stream"
            else:
                result = "failure" if call.failure else "response"
                session.report.evidence[step] = f"matched request · recorded {result}"
            return step, call

    def _backend(self, fn: CreateFn | StreamFn | None, kind: str) -> Any:
        if fn is None:
            raise ReplayMiss(
                f"the recorded run has no match for this request and no {kind}_fn was "
                f"supplied, so there is nothing to call. Pass {kind}_fn to model() to "
                f"let record mode {self._session.mode!r} record the new request."
            )
        return fn

    def create(
        self, *, messages: list[Message], tools: ModelTools | None = None, **params: Any
    ) -> Completion:
        decode = DecodeParams(**params)
        messages = list(messages)
        match = self._matched(messages, tools, decode, streaming=False)
        if match is not None:
            _, hit = match
            self._session._current_call_id = hit.call_id
            if hit.failure is not None:
                _raise_recorded(hit.failure)
            return Completion(call_id=hit.call_id, response=hit.response)

        backend = self._backend(self._create_fn, "create")
        call_id = self._session._begin_model_call()
        started = real_perf_counter()
        try:
            response = backend(self._model_id, messages, decode)
        except Exception as exc:
            self._record(
                messages, tools, decode, started, ModelResponse(finish_reason="error"),
                failure=_failure(exc), call_id=call_id,
            )
            raise
        except BaseException:
            self._session._finish_model_call(call_id, None)
            raise
        self._record(messages, tools, decode, started, response, call_id=call_id)
        return Completion(call_id=call_id, response=response)

    def _record(
        self, messages: list[Message], tools: ModelTools | None, params: DecodeParams,
        started: float, response: ModelResponse, *,
        failure: CallFailure | None = None, stream: StreamRecord | None = None,
        offsets: list[float] | None = None, call_id: str,
    ) -> None:
        session = self._session
        event = None
        try:
            stored_messages = session._redactor.messages(messages)
            event = ModelCallEvent(
                call_id=call_id,
                provider=self._identity.provider,
                model_id=self._identity.model_id,
                model_version=self._identity.model_version,
                endpoint=self._endpoint,
                params=params,
                tools=tools,
                messages=stored_messages,
                messages_hash=hash_messages(stored_messages),
                response=response,
                failure=failure,
                stream=stream,
                meta=EventMeta(
                    recorded_at=real_time(),
                    duration_ms=(real_perf_counter() - started) * 1000.0,
                    chunk_offsets_ms=offsets,
                ),
            )
        finally:
            session._finish_model_call(call_id, event)

    def stream(
        self, *, messages: list[Message], tools: ModelTools | None = None,
        on_complete: Callable[[ModelResponse], None] | None = None, **params: Any
    ) -> StreamHandle:
        decode = DecodeParams(**params)
        # Snapshot the request: the event is written when the stream drains, and
        # agents append to their message list as they go. Hashing the mutated
        # list would record a request that was never sent, and matching hashes at
        # call time, so the two paths would disagree.
        messages = deepcopy(messages)
        tools = deepcopy(tools)
        match = self._matched(messages, tools, decode, streaming=True)
        if match is not None:
            step, hit = match
            self._session._current_call_id = hit.call_id
            assert hit.stream is not None
            if hit.stream.failed_to_start:
                assert hit.failure is not None
                _raise_recorded(hit.failure)

            def replay_chunks() -> Iterator[StreamChunk]:
                assert hit is not None and hit.stream is not None
                yield from hit.stream.chunks
                if hit.failure is not None:
                    _raise_recorded(hit.failure)

            def finish_replay(
                chunks: list[StreamChunk], offsets: list[float], exc: Exception | None,
            ) -> ModelResponse:
                assert hit is not None and hit.stream is not None
                if len(chunks) == len(hit.stream.chunks) and (hit.failure is None or exc is not None):
                    report = self._session.report
                    report.unfinished_streams.remove(step)
                    result = "failure" if hit.failure else "response"
                    report.evidence[step] = f"matched request · recorded {result}"
                return hit.response

            return StreamHandle(hit.call_id, replay_chunks(), finish_replay, on_complete)

        backend = self._backend(self._stream_fn, "stream")
        call_id = self._session._begin_model_call()
        started = real_perf_counter()
        try:
            source = _GeneratorSource(backend(self._model_id, messages, decode))
        except Exception as exc:
            self._record(
                messages, tools, decode, started, ModelResponse(finish_reason="error"),
                failure=_failure(exc), stream=StreamRecord(chunks=[], failed_to_start=True),
                offsets=[], call_id=call_id,
            )
            raise
        except BaseException:
            self._session._finish_model_call(call_id, None)
            raise

        def finalize(
            chunks: list[StreamChunk], offsets: list[float], exc: Exception | None,
        ) -> ModelResponse:
            self._session._recording_streams.pop(call_id)
            response = source.response
            if response is None:
                # Backend raised or returned nothing after yielding chunks. Record
                # what was delivered so replay still has the call the agent saw.
                response = ModelResponse(
                    text="".join(c.text_delta for c in chunks),
                    reasoning="".join(c.reasoning_delta for c in chunks) or None,
                    finish_reason="error",
                )
            self._record(
                messages, tools, decode, started, response,
                failure=_failure(exc) if exc is not None else None,
                stream=StreamRecord(chunks=chunks), offsets=offsets, call_id=call_id,
            )
            return response

        handle = StreamHandle(call_id, iter(source), finalize, on_complete)
        self._session._recording_streams[call_id] = handle
        return handle


class Tools:
    def __init__(self, session: Session, dispatch_fn: DispatchFn | None) -> None:
        self._session = session
        self._dispatch = dispatch_fn

    def call(
        self, parent_call_id: str, request: ToolCallRequest, *,
        verify_write: Callable[[Fs, dict[str, Any]], None] | None = None,
        verify_result: Callable[[dict[str, Any]], ToolOutcome] | None = None,
    ) -> ToolOutcome:
        """Replay a recorded result, optionally checking proposed writes and recomputing the result.

        Verification callbacks run only on replay. Supply trusted, side-effect-free
        code. A changed result stops replay before the agent receives the old one.
        """
        token = tool_scope.set((parent_call_id, request.id))
        try:
            return self._call(parent_call_id, request, verify_write, verify_result)
        finally:
            tool_scope.reset(token)

    def _call(
        self, parent_call_id: str, request: ToolCallRequest,
        verify_write: Callable[[Fs, dict[str, Any]], None] | None,
        verify_result: Callable[[dict[str, Any]], ToolOutcome] | None,
    ) -> ToolOutcome:
        # Hash the form that will be stored, exactly as the model call path does.
        # Redaction rewrites argument values on their way to disk, so a hash taken
        # before it and one taken after it would never agree — and a cassette
        # scrubbed on one machine has to match on another, where the raw home
        # paths behind those arguments differ.
        stored_args = self._session._redactor.args(request.args)
        args_hash = hash_args(stored_args)
        session = self._session
        if session.can_replay:
            key = (parent_call_id, request.id)
            with session._replay_lock:
                entry = session._tool_calls.get(key)
                if entry is None:
                    session._miss(f"no recorded result for tool {request.name!r} ({request.id}) under {parent_call_id}")
                step, recorded = entry
                if key in session._consumed_tools:
                    session._miss(f"tool {request.name!r} ({request.id}) was already replayed", step=step)
                if request.name != recorded.name:
                    session._miss(f"tool {request.id}: expected {recorded.name!r}, got {request.name!r}", step=step)
                if request.batch_index != recorded.batch_index:
                    session._miss(f"tool {request.id}: expected position {recorded.batch_index}, got {request.batch_index}", step=step)
                if args_hash != recorded.args_hash:
                    detail = value_difference("args", recorded.args, stored_args)
                    session._miss(f"tool {request.name!r} called with different arguments. {detail}", step=step)
                session._consumed_tools.add(key)
                session.report.tool_calls_replayed += 1
            if verify_write is not None:
                verify_write(session.fs, deepcopy(request.args))
            outcome = None
            if recorded.result is not None:
                content = session._store.blobs.get(recorded.result.digest).decode("utf-8")
                outcome = ToolOutcome(content=content, status=recorded.status, error=recorded.error)
            if verify_result is not None:
                self._verify_result(step, recorded, outcome, verify_result, deepcopy(request.args))
            session._check_writes(key)
            evidence = "recomputed · matched" if verify_result is not None else "matched arguments"
            if recorded.failure is not None:
                session.report.evidence[step] = f"{evidence} · recorded failure"
                _raise_recorded(recorded.failure)
            assert outcome is not None
            session.report.evidence[step] = f"{evidence} · recorded result"
            return outcome

        if self._dispatch is None:
            raise ReplayMiss(
                f"tool {request.name!r} (id {request.id}) has no recorded result and no "
                f"dispatch function was supplied, so there is nothing to call."
            )
        started = real_perf_counter()

        def record_tool(outcome: ToolOutcome | None, failure: CallFailure | None) -> None:
            duration = (real_perf_counter() - started) * 1000.0
            session._append(
                ToolCallEvent(
                    parent_call_id=parent_call_id,
                    tool_call_id=request.id,
                    batch_index=request.batch_index,
                    name=request.name,
                    args=stored_args,
                    args_hash=args_hash,
                    result=session._put_blob(outcome.content.encode("utf-8")) if outcome else None,
                    status=outcome.status if outcome else "error",
                    error=outcome.error if outcome else None,
                    failure=failure,
                    meta=EventMeta(recorded_at=real_time(), duration_ms=duration),
                )
            )

        try:
            outcome = self._dispatch(request.name, request.args)
        except Exception as exc:
            record_tool(None, _failure(exc))
            raise
        record_tool(outcome, None)
        return outcome

    def _verify_result(
        self, step: int, recorded: ToolCallEvent, expected: ToolOutcome | None,
        verify: Callable[[dict[str, Any]], ToolOutcome], args: dict[str, Any],
    ) -> None:
        session = self._session
        try:
            actual = verify(args)
        except ReplayMiss:
            raise
        except Exception as exc:  # noqa: BLE001 - tools can raise arbitrary recorded exceptions
            failure = _failure(exc)
            message = session._redactor.text(failure.message)
            if recorded.failure and (failure.exception_type, message) == (
                recorded.failure.exception_type, recorded.failure.message
            ):
                return
            detail = f"raised {failure.exception_type}: {message}"
        else:
            if not isinstance(actual, ToolOutcome):
                detail = "verification callback must return a ToolOutcome"
            elif expected is None:
                assert recorded.failure is not None
                detail = f"previously raised {recorded.failure.exception_type}, now returned {actual.status!r}"
            else:
                error = session._redactor.text(actual.error) if actual.error is not None else None
                for field, before, after in (
                    ("status", expected.status, actual.status),
                    ("error", expected.error, error),
                    ("content", expected.content, session._redactor.text(actual.content)),
                ):
                    if before != after:
                        detail = value_difference(field, before, after)
                        break
                else:
                    return
        session.report.evidence[step] = "recomputed · mismatch"
        session._miss(f"tool {recorded.name!r} result changed. {detail}", step=step)


class Clock:
    def __init__(self, session: Session) -> None:
        self._session = session

    def time(self) -> float:
        return float(self._session.env_value("clock", None, real_time))

    def monotonic(self) -> float:
        return float(self._session.env_value("monotonic", None, real_monotonic))


class Session:
    """One recording or replaying agent run.

    Once mode replays an existing cassette or records a new one.
    """

    def __init__(
        self,
        *,
        store: Store,
        header: RunHeader,
        mode: RecordMode,
        config: Config,
        replay_events: list[StoredEvent] | None,
        owns_store: bool = True,
    ) -> None:
        self.run_id = header.run_id
        self.name = header.name
        self.mode = mode
        self.config = config
        self.header = header
        self._store = store
        self._owns_store = owns_store
        self._redactor = Redactor(config)
        self._current_call_id: str | None = None
        self._models: dict[tuple[str, str, str | None], ModelIdentity] = {}

        self.can_replay = replay_events is not None
        self.can_record = mode == "all" or (
            mode == "once" and not self.can_replay
        )
        self.report = ReplayReport(can_record=self.can_record)
        self._calls: list[tuple[int, ModelCallEvent]] = []
        self._pending_calls: dict[str, str | None] = {}
        self._last_request: str | None = None
        self._model_lock = threading.RLock()
        self._recording_streams: dict[str, StreamHandle] = {}
        self._consumed_tools: set[tuple[str, str]] = set()
        self._tool_calls: dict[tuple[str, str], tuple[int, ToolCallEvent]] = {}
        self._env: dict[_EnvKey, list[tuple[int, Any]]] = {}
        self._env_cursor: dict[_EnvKey, int] = {}
        self._pending_fs: dict[str, deque[str]] = {}
        self._tool_writes: dict[tuple[str, str], set[str]] = {}
        self._fs: dict[_FsKey, list[tuple[int, FsReadEvent | FsWriteEvent]]] = {}
        self._fs_cursor: dict[_FsKey, int] = {}
        # Consuming a recorded value is a read of a cursor followed by a write of
        # it, and a tool in a parallel batch runs in its own thread. Two of them
        # reading between another's read and write would hand back the same
        # recorded value twice and leave the next one to be reported as a miss.
        # Tool identity checks and consumption share the same lock.
        self._replay_lock = threading.Lock()
        self._outcomes: deque[tuple[int, OutcomeEvent]] = deque()
        self._recorded_status: Literal["ok", "error"] | None = None
        if replay_events is not None:
            self._index(replay_events)
        self.clock = Clock(self)
        self.fs = Fs(self)

    def _index(self, events: list[StoredEvent]) -> None:
        for stored in events:
            ev = stored.event
            match ev:
                case ToolCallEvent():
                    key = (ev.parent_call_id, ev.tool_call_id)
                    if key in self._tool_calls:
                        raise ReplayMiss(f"duplicate recorded tool ID {ev.tool_call_id!r} under {ev.parent_call_id}")
                    self._tool_calls[key] = (stored.seq, ev)
                case EnvironmentEvent():
                    parent = ev.parent_call_id if ev.tool_call_id else None
                    key_env = (parent, ev.tool_call_id, ev.source, ev.key)
                    self._env.setdefault(key_env, []).append((stored.seq, ev.value))
                    if self._track_runtime(key_env):
                        self.report.unused_runtime += 1
                case FsReadEvent() | FsWriteEvent():
                    scope = (ev.parent_call_id, ev.tool_call_id) if ev.tool_call_id else (None, None)
                    kind = ev.kind if isinstance(ev, FsReadEvent) else "write"
                    self._fs.setdefault((scope, kind, ev.path), []).append((stored.seq, ev))
                    if scope == (None, None):
                        self._pending_fs.setdefault(ev.path, deque()).append(kind)
                        self.report.unused_fs += 1
                    elif isinstance(ev, FsWriteEvent) and ev.parent_call_id and ev.tool_call_id:
                        self._tool_writes.setdefault((ev.parent_call_id, ev.tool_call_id), set()).add(ev.path)
                case OutcomeEvent():
                    self._outcomes.append((stored.seq, ev))
                    self.report.unused_outcome = True
        self._update_first_unused_fs()
        self._calls = model_calls_in_request_order(events)
        self.report.recorded_calls = len(self._calls)
        self.report.recorded_tools = len(self._tool_calls)

    def model(
        self,
        *,
        provider: str,
        model_id: str,
        model_version: str | None = None,
        endpoint: str | None = None,
        create_fn: CreateFn | None = None,
        stream_fn: StreamFn | None = None,
    ) -> Model:
        # The backend functions are optional so harness code stays byte-identical
        # between record and replay. A pure replay never calls them.
        return Model(self, provider, model_id, model_version, endpoint, create_fn, stream_fn)

    def tools(self, dispatch_fn: DispatchFn | None = None) -> Tools:
        return Tools(self, dispatch_fn)

    def outcome(
        self,
        *,
        status: Literal["ok", "error"],
        error: str | None = None,
        usage: Usage | None = None,
        patch: str | None = None,
        test_summary: str | None = None,
    ) -> None:
        if not self.can_record:
            if not self._outcomes:
                self._miss(f"run {self.run_id} has no recorded outcome left to replay against.")
            step, expected = self._outcomes[0]
            if status != expected.status:
                self._miss(
                    f"replayed run ended {status!r} but was recorded as "
                    f"{expected.status!r}. The replayed agent diverged.",
                    step=step,
                )
            self._outcomes.popleft()
            self.report.unused_outcome = bool(self._outcomes)
            self.report.evidence[step] = "matched status"
            return
        if self._recorded_status is not None and status != self._recorded_status:
            raise ReplayMiss(f"run already recorded outcome {self._recorded_status!r}, got {status!r}")
        event = OutcomeEvent(
            status=status,
            error=error,
            usage=usage or Usage(),
            patch=self._put_blob(patch.encode("utf-8")) if patch is not None else None,
            test_summary=test_summary,
            parent_call_id=self._current_call_id,
            meta=EventMeta(recorded_at=real_time()),
        )
        self._append(event)
        self._recorded_status = status

    def env_value(self, source: EnvironmentSource, key: str | None, produce: Callable[[], Any]) -> Any:
        if self.can_replay:
            found, value = self._pop_env(source, key)
            if found:
                return self._redactor.restore_path(value) if source == "env" else value
        if not self.can_record:
            self._miss(
                f"run {self.run_id} has no unconsumed {source!r} value"
                f"{f' for {key!r}' if key else ''} left. The replayed agent read it more "
                f"times than the recorded run did."
            )
        value = produce()
        self._append(
            EnvironmentEvent(
                source=source,
                key=key,
                value=value,
                **self._scope_fields(),
            )
        )
        return value

    @staticmethod
    def _track_runtime(key: _EnvKey) -> bool:
        # Tool dispatch is skipped. Environment lookups can vary across machines,
        # but each agent-level clock, random or UUID read consumes a value.
        return key[1] is None and key[2] != "env"

    def _pop_env(self, source: EnvironmentSource, key: str | None) -> tuple[bool, Any]:
        # Replay skips dispatch. Its random draws and clock reads must never
        # advance the agent's sequence or another tool's verification sequence.
        lookup = (*tool_scope.get(), source, key)
        values = self._env.get(lookup)
        if not values:
            return (False, None)
        with self._replay_lock:
            index = self._env_cursor.get(lookup, 0)
            if index < len(values):
                self._env_cursor[lookup] = index + 1
                if self._track_runtime(lookup):
                    self.report.unused_runtime -= 1
                step, value = values[index]
                self.report.evidence[step] = "recorded value"
                return (True, value)
        # A variable is looked up by name, not consumed from a sequence, and how
        # many times library code reads one varies between runs. Re-reading a
        # variable the run did record is not divergence; reading one it never
        # recorded is, and that still misses above.
        if source == "env":
            return (True, values[-1][1])
        return (False, None)

    def _update_first_unused_fs(self) -> None:
        path = next(iter(self._pending_fs), None)
        self.report.first_unused_fs = f"{self._pending_fs[path][0]} {path!r}" if path is not None else None

    def _replay_fs(self, kind: str, path: str) -> tuple[int, FsReadEvent | FsWriteEvent] | None:
        if not self.can_replay:
            return None
        key = (tool_scope.get(), kind, path)
        entries = self._fs.get(key)
        with self._replay_lock:
            index = self._fs_cursor.get(key, 0)
            if entries and index < len(entries):
                if key[0] == (None, None):
                    # Independent paths can be accessed in parallel. On a single
                    # path, a read before a write must see the original contents.
                    pending = self._pending_fs[path]
                    if pending[0] != kind:
                        expected = (key[0], pending[0], path)
                        step, _ = self._fs[expected][self._fs_cursor.get(expected, 0)]
                        self._miss(f"expected {pending[0]} before {kind} on {path!r}", step=step)
                    pending.popleft()
                    self.report.unused_fs -= 1
                    if not pending:
                        del self._pending_fs[path]
                    self._update_first_unused_fs()
                self._fs_cursor[key] = index + 1
                if kind != "write":
                    self.report.evidence[entries[index][0]] = "recorded read"
                return entries[index]
        # Both ways of running out are divergence, and a replay that cannot record
        # has to say so rather than fall through: falling through would read the
        # live filesystem and hand the agent content the cassette never held.
        if not self.can_record:
            if not entries:
                self._miss(
                    f"the replayed agent accessed {path!r} ({kind}), which the recorded run "
                    "never accessed. The replayed agent diverged."
                )
            self._miss(
                f"the replayed agent accessed {path!r} more times than the recorded run "
                f"did ({len(entries)} recorded {kind} accesses). The replayed agent "
                f"diverged."
            )
        return None

    def _check_writes(self, tool: tuple[str, str]) -> None:
        for path in sorted(self._tool_writes.get(tool, ())):
            key = (tool, "write", path)
            cursor = self._fs_cursor.get(key, 0)
            if cursor != len(self._fs[key]):
                step, _ = self._fs[key][cursor]
                self._miss(f"tool {tool[1]!r} left a recorded write to {path!r} unused", step=step)

    def _fs_key(self, path: str | Path) -> str:
        return self._redactor.text(str(path))

    def _scope_fields(self) -> dict[str, Any]:
        parent, tool_call_id = tool_scope.get()
        return {
            "parent_call_id": parent or self._current_call_id,
            "tool_call_id": tool_call_id,
            "meta": EventMeta(recorded_at=real_time()),
        }

    def _miss(self, message: str, *, step: int | None = None) -> NoReturn:
        if step is not None:
            self.report.evidence.setdefault(step, "mismatch")
            message = f"step {step} · {message}"
        if self.report.missed == 0:
            self.report.first_miss = message
            self.report.inspect_step = step
        self.report.missed += 1
        raise ReplayMiss(message)

    def _close_streams(self, *, interrupted: bool = False) -> None:
        if not self._recording_streams:
            return
        failure = TracewakeError("stream left unfinished. Use a with block or call drain() before exiting.")
        for stream in list(self._recording_streams.values()):
            stream._abort(failure)
        if not interrupted:
            raise failure

    def _first_unused_step(self) -> int | None:
        steps = list(self.report.unfinished_streams)
        if self.report.unconsumed:
            steps.append(self._calls[self.report.matched][0])
        steps.extend(seq for key, (seq, _) in self._tool_calls.items() if key not in self._consumed_tools)
        for path, kinds in self._pending_fs.items():
            key = ((None, None), kinds[0], path)
            steps.append(self._fs[key][self._fs_cursor.get(key, 0)][0])
        for lookup, values in self._env.items():
            cursor = self._env_cursor.get(lookup, 0)
            if self._track_runtime(lookup) and cursor < len(values):
                steps.append(values[cursor][0])
        if self._outcomes:
            steps.append(self._outcomes[0][0])
        return min(steps, default=None)

    def _saw_model(self, identity: ModelIdentity) -> None:
        self._models[(identity.provider, identity.model_id, identity.model_version)] = identity

    @property
    def models(self) -> list[ModelIdentity]:
        return list(self._models.values())

    def _put_blob(self, data: bytes) -> BlobRef:
        return self._store.blobs.put(self._redactor.blob(data))

    def _append(self, event: AnyEvent) -> int | None:
        # A replay reads its own run, so an append during one would rewrite the
        # recording being measured against. Every path that reaches here is meant
        # to have checked already; this is the backstop, because the failure is
        # silent corruption of a cassette rather than a visible error.
        if not self.can_record:
            raise ReplayMiss(
                f"a {event.type!r} event was recorded while replaying run {self.run_id}, "
                f"which is read-only. Record mode {self.mode!r} cannot write."
            )
        redacted = self._redactor.event(event)
        if redacted is None:
            return None
        return self._store.append(self.run_id, redacted)

    def _begin_model_call(self) -> str:
        call_id = real_uuid4().hex
        with self._model_lock:
            self._pending_calls[call_id] = self._last_request
            self._last_request = call_id
        return call_id

    def _finish_model_call(self, call_id: str, event: ModelCallEvent | None) -> None:
        with self._model_lock:
            parent = self._pending_calls.pop(call_id)
            if event is not None:
                event.parent_call_id = parent
                if self._append(event) is not None:
                    self._current_call_id = call_id
                    return
            # A rejected or filtered request does not belong in the chain.
            if self._last_request == call_id:
                self._last_request = parent
            for key, previous in self._pending_calls.items():
                if previous == call_id:
                    self._pending_calls[key] = parent
                    break


def warn_if_stale(header: RunHeader, config: Config) -> str | None:
    if config.stale_after_days is None:
        return None
    age_days = (real_time() - header.started_at) / SECONDS_PER_DAY
    if age_days < config.stale_after_days:
        return None
    models = ", ".join(f"{m.provider}/{m.model_id}" for m in header.models) or "unknown"
    message = (
        f"cassette {header.name!r} was recorded {age_days:.0f} days ago against {models}. "
        f"Model weights change under a stable model id, so this may be replaying a model "
        f"that no longer behaves the way it did when recorded. Re-record to be sure."
    )
    warnings.warn(message, CassetteStale, stacklevel=3)
    return message
