from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    TypeAdapter,
    model_validator,
)

EVENT_SCHEMA_VERSION = 1

# Every digest Tracewake writes comes from sha256_hex. Constraining the schema keeps
# a cassette from smuggling a path through BlobRef and having the blob store
# open it.
DIGEST_PATTERN = r"^[0-9a-f]{64}$"


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sort_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _sort_keys(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [_sort_keys(v) for v in value]
    return value


# Canonical serialization sorts keys, so a mapping that round-trips through the
# store comes back in a different *insertion* order than the one recorded. Agent
# code that serializes tool arguments would then see different bytes on replay.
# Normalizing at the schema boundary makes the record and replay paths agree.
CanonicalValue = Annotated[JsonValue, BeforeValidator(_sort_keys)]
CanonicalMapping = Annotated[dict[str, JsonValue], BeforeValidator(_sort_keys)]


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class BlobRef(BaseModel):
    digest: Annotated[str, StringConstraints(pattern=DIGEST_PATTERN)]
    size: int = Field(ge=0)


class EventMeta(BaseModel):
    """Observational data about recording. Never part of an event's canonical bytes.

    Wall clocks and durations differ on every run by definition, so keeping them
    out of the canonical payload is what makes byte-identity checkable at all.
    Chunk offsets live here too: inter-chunk timing is recorded, but deliberately
    never reproduced on replay.
    """

    recorded_at: float
    duration_ms: float | None = None
    chunk_offsets_ms: list[float] | None = None


class Event(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    parent_call_id: str | None = None
    # Set on anything produced while a tool call was on the stack. Parallel
    # batches complete in nondeterministic order, so an event that only knew its
    # parent model call could not be placed within the batch deterministically.
    tool_call_id: str | None = None
    meta: EventMeta

    def canonical_bytes(self) -> bytes:
        return canonical_json(self.model_dump(mode="json", exclude={"meta"})).encode("utf-8")


Role = Literal["system", "user", "assistant", "tool"]


class Message(BaseModel):
    role: Role
    content: str
    tool_call_id: str | None = None
    # Free at record time and impossible to reconstruct afterward, so it is
    # captured before anything reads it. Per-block token attribution needs it.
    provenance: str | None = None


class DecodeParams(BaseModel):
    # A misspelled decode param must not be silently dropped: it would change
    # the request without changing messages_hash, so replay would match a call
    # that was never made.
    model_config = ConfigDict(extra="forbid")

    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    stop: list[str] | None = None
    seed: int | None = None


class ModelIdentity(BaseModel):
    provider: str
    model_id: str
    model_version: str | None = None


class ToolCallRequest(BaseModel):
    id: str
    name: str
    args: CanonicalMapping
    # Parallel batches give a partial order, not a total one. Position within
    # the batch is the stable identity; arrival order is not.
    batch_index: int


class Usage(BaseModel):
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)

    @classmethod
    def total(cls, values: Sequence[Usage]) -> Usage:
        def count(tokens: list[int | None]) -> int | None:
            return None if None in tokens else sum(n for n in tokens if n is not None)

        return cls(
            input_tokens=count([u.input_tokens for u in values]),
            output_tokens=count([u.output_tokens for u in values]),
            cached_input_tokens=count([u.cached_input_tokens for u in values]),
        )


class CallFailure(BaseModel):
    exception_type: str
    message: str
    location: str | None = None

    def describe(self, *, include_location: bool = True) -> str:
        description = f"{self.exception_type}: {self.message}"
        return f"{description}\n  at {self.location}" if include_location and self.location else description


class ModelResponse(BaseModel):
    text: str = ""
    reasoning: str | None = None
    reported_model: str | None = None
    system_fingerprint: str | None = None
    tool_calls: list[ToolCallRequest] = Field(default_factory=list)
    finish_reason: str
    usage: Usage = Field(default_factory=Usage)
    logprobs: list[CanonicalValue] | None = None


class StreamChunk(BaseModel):
    index: int
    text_delta: str = ""
    reasoning_delta: str = ""
    tool_call_delta: CanonicalMapping | None = None


class StreamRecord(BaseModel):
    chunks: list[StreamChunk]
    failed_to_start: bool = False


class ToolOutcome(BaseModel):
    content: str
    status: Literal["ok", "error"] = "ok"
    error: str | None = None


def hash_messages(messages: list[Message]) -> str:
    # Provenance is an annotation about where a block came from, not something
    # the model saw, so it must not affect whether two requests match.
    payload = [m.model_dump(mode="json", exclude={"provenance"}) for m in messages]
    return sha256_hex(canonical_json(payload).encode("utf-8"))


def hash_args(args: dict[str, JsonValue]) -> str:
    return sha256_hex(canonical_json(args).encode("utf-8"))


# Low-level adapters can supply names. Chat Completions supplies the complete
# function definitions because descriptions and schemas affect model behavior.
ModelTools = list[str] | list[dict[str, Any]]


class ModelCallEvent(Event):
    type: Literal["model_call"] = "model_call"
    call_id: str
    provider: str
    model_id: str
    model_version: str | None = None
    endpoint: str | None = None
    params: DecodeParams
    tools: ModelTools | None = None
    messages: list[Message]
    messages_hash: str
    response: ModelResponse
    failure: CallFailure | None = None
    stream: StreamRecord | None = None

    @model_validator(mode="after")
    def _stream_reassembles(self) -> ModelCallEvent:
        if self.failure is not None and self.response.finish_reason != "error":
            raise ValueError("a failed model call requires an error finish reason")
        if self.stream is None:
            return self
        if self.stream.failed_to_start and (self.failure is None or self.stream.chunks):
            raise ValueError("a stream that failed to start requires a failure and no chunks")
        assembled = "".join(c.text_delta for c in self.stream.chunks)
        if assembled != self.response.text:
            raise ValueError(
                f"stream chunks for call {self.call_id} do not reassemble to the recorded "
                f"response: {len(assembled)} chars from {len(self.stream.chunks)} chunks vs "
                f"{len(self.response.text)} chars in response.text. The stream adapter is "
                f"dropping or duplicating deltas; fix it before recording."
            )
        reasoning = "".join(c.reasoning_delta for c in self.stream.chunks)
        if reasoning and reasoning != self.response.reasoning:
            raise ValueError("stream reasoning deltas do not reassemble to the recorded response")
        # Partial tool arguments in an interrupted stream are evidence, never
        # executable tool requests.
        if self.response.finish_reason == "error" and not self.response.tool_calls:
            return self
        # Tool call ids are always strings by construction (`ToolCallRequest.id:
        # str`), but the delta's own type is the general JsonValue union.
        delta_ids = [
            str(c.tool_call_delta["id"])
            for c in self.stream.chunks
            if c.tool_call_delta is not None and "id" in c.tool_call_delta
        ]
        if delta_ids:
            response_ids = [t.id for t in self.response.tool_calls]
            if sorted(delta_ids) != sorted(response_ids):
                raise ValueError(
                    f"stream tool_call_delta ids for call {self.call_id} do not match "
                    f"response.tool_calls: deltas={delta_ids!r} response={response_ids!r}. "
                    f"The stream adapter is dropping or duplicating tool-call deltas; "
                    f"fix it before recording."
                )
        return self


class ToolCallEvent(Event):
    type: Literal["tool_call"] = "tool_call"
    parent_call_id: str
    tool_call_id: str
    batch_index: int
    name: str
    args: CanonicalMapping
    args_hash: str
    result: BlobRef | None
    status: Literal["ok", "error"]
    error: str | None = None
    failure: CallFailure | None = None

    @model_validator(mode="after")
    def _check_result(self) -> ToolCallEvent:
        if self.failure is None and self.result is None:
            raise ValueError("a tool that returned requires a result")
        if self.failure is not None and (self.result is not None or self.status != "error"):
            raise ValueError("a tool exception requires error status and no result")
        return self


EnvironmentSource = Literal["clock", "monotonic", "perf_counter", "random", "uuid", "env"]


class EnvironmentEvent(Event):
    type: Literal["environment"] = "environment"
    source: EnvironmentSource
    key: str | None = None
    value: CanonicalValue


class FsReadEvent(Event):
    type: Literal["fs_read"] = "fs_read"
    path: str
    kind: Literal["content", "listing", "exists"]
    exists: bool
    content: BlobRef | None = None


class FsWriteEvent(Event):
    type: Literal["fs_write"] = "fs_write"
    path: str
    content: BlobRef


class OutcomeEvent(Event):
    type: Literal["outcome"] = "outcome"
    status: Literal["ok", "error"]
    error: str | None = None
    usage: Usage = Field(default_factory=Usage)
    patch: BlobRef | None = None
    test_summary: str | None = None


AnyEvent = Annotated[
    ModelCallEvent
    | ToolCallEvent
    | EnvironmentEvent
    | FsReadEvent
    | FsWriteEvent
    | OutcomeEvent,
    Field(discriminator="type"),
]

EVENT_ADAPTER: TypeAdapter[AnyEvent] = TypeAdapter(AnyEvent)


class RunHeader(BaseModel):
    run_id: str
    name: str
    started_at: float
    finished_at: float | None = None
    status: Literal["running", "ok", "error"]
    schema_version: int = EVENT_SCHEMA_VERSION
    # Model weights change under a stable model id, so a replay months later may
    # be replaying against a model that no longer exists. Recording what was
    # actually called is what lets replay say so instead of silently passing.
    models: list[ModelIdentity] = Field(default_factory=list)
    command: list[str] | None = None
    # Redaction rewrites message content before it is hashed, so a replay that
    # scrubs differently than the recording did would miss every call. How the
    # cassette was written governs how it is matched.
    redacted: bool = True
    # Repeated runs of one task are the unit everything downstream compares, so
    # grouping them has to survive without loading each run's events.
    task_id: str | None = None


class StoredEvent(BaseModel):
    run_id: str
    seq: int
    event: AnyEvent


def model_calls_in_request_order(events: Sequence[StoredEvent]) -> list[tuple[int, ModelCallEvent]]:
    """Follow the request chain while retaining each response's original step number.

    Older recordings and partial runs may lack a complete chain. In that case
    keep the stored order instead of guessing or dropping an event.
    """
    calls = [(item.seq, item.event) for item in events if isinstance(item.event, ModelCallEvent)]
    successors = {event.parent_call_id: (seq, event) for seq, event in calls}
    if len(successors) != len(calls):
        return calls
    ordered: list[tuple[int, ModelCallEvent]] = []
    parent: str | None = None
    while parent in successors:
        entry = successors.pop(parent)
        ordered.append(entry)
        parent = entry[1].call_id
    return calls if successors else ordered


def canonical_order(events: Sequence[StoredEvent]) -> list[StoredEvent]:
    """Order a run's events deterministically.

    Not `seq` order. Sequence numbers are assigned at insert time, so a parallel
    tool batch numbers its calls by completion, which is nondeterministic. Group
    children under their parent model call and order them by `batch_index`
    instead. Whatever a tool call produced while it ran sorts under that tool's
    batch position and ahead of the tool call itself, which is only appended once
    the tool returns. Events that are neither a model call nor a child of one
    fall back to `seq`, which is only deterministic if nothing concurrent
    produced them.
    """
    seq_of_call = {
        e.event.call_id: e.seq for e in events if isinstance(e.event, ModelCallEvent)
    }
    batch_of_tool: dict[tuple[str | None, str], int] = {
        (e.event.parent_call_id, e.event.tool_call_id): e.event.batch_index
        for e in events
        if isinstance(e.event, ToolCallEvent)
    }

    def key(e: StoredEvent) -> tuple[int, int, int, int, int]:
        ev = e.event
        if isinstance(ev, ModelCallEvent):
            return (e.seq, 0, 0, 0, 0)
        group = seq_of_call.get(ev.parent_call_id, e.seq) if ev.parent_call_id else e.seq
        if isinstance(ev, ToolCallEvent):
            return (group, 1, ev.batch_index, 1, e.seq)
        batch = batch_of_tool.get((ev.parent_call_id, ev.tool_call_id), -1) if ev.tool_call_id else -1
        return (group, 1, batch, 0, e.seq)

    return sorted(events, key=key)


def run_digest(events: Sequence[StoredEvent]) -> str:
    h = hashlib.sha256()
    for e in canonical_order(events):
        h.update(e.event.canonical_bytes())
        h.update(b"\n")
    return h.hexdigest()
