from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any

from .cassette import (
    CASSETTE_FORMAT_VERSION,
    ExportPreview,
    export_cassette,
    import_cassette,
    preview_export,
    read_header,
)
from .config import (
    RECORD_MODES,
    Config,
    RecordMode,
    configure,
    current_config,
    resolve,
)
from .events import (
    EVENT_SCHEMA_VERSION,
    BlobRef,
    CallFailure,
    DecodeParams,
    EnvironmentEvent,
    EventMeta,
    FsReadEvent,
    FsWriteEvent,
    Message,
    ModelCallEvent,
    ModelIdentity,
    ModelResponse,
    OutcomeEvent,
    RunHeader,
    StoredEvent,
    StreamChunk,
    StreamRecord,
    ToolCallEvent,
    ToolCallRequest,
    ToolOutcome,
    Usage,
    canonical_order,
    hash_args,
    hash_messages,
    run_digest,
)
from .matching import ReplayReport
from .openai import OpenAIChat
from .patches import (
    HashSeedError,
    NetworkBlocked,
    TracewakeError,
    block_network,
    patch_environment,
    real_time,
    real_uuid4,
    require_hash_seed,
)
from .redaction import REDACTED, Redactor
from .session import (
    CassetteStale,
    Completion,
    EndpointChanged,
    RecordedCallError,
    ReplayMiss,
    Session,
    StreamHandle,
    warn_if_stale,
)
from .store import STORE_SCHEMA_VERSION, BlobStore, Store

__all__ = [
    "CASSETTE_FORMAT_VERSION",
    "EVENT_SCHEMA_VERSION",
    "RECORD_MODES",
    "REDACTED",
    "STORE_SCHEMA_VERSION",
    "BlobRef",
    "BlobStore",
    "CallFailure",
    "CassetteStale",
    "Completion",
    "Config",
    "DecodeParams",
    "EndpointChanged",
    "EnvironmentEvent",
    "EventMeta",
    "ExportPreview",
    "FsReadEvent",
    "FsWriteEvent",
    "HashSeedError",
    "Message",
    "ModelCallEvent",
    "ModelIdentity",
    "ModelResponse",
    "NetworkBlocked",
    "OpenAIChat",
    "OutcomeEvent",
    "RecordMode",
    "RecordedCallError",
    "Redactor",
    "ReplayMiss",
    "ReplayReport",
    "RunHeader",
    "Session",
    "Store",
    "StoredEvent",
    "StreamChunk",
    "StreamHandle",
    "StreamRecord",
    "ToolCallEvent",
    "ToolCallRequest",
    "ToolOutcome",
    "TracewakeError",
    "Usage",
    "canonical_order",
    "configure",
    "current",
    "current_config",
    "export_cassette",
    "hash_args",
    "hash_messages",
    "import_cassette",
    "preview_export",
    "read_header",
    "record",
    "replay",
    "run_digest",
    "session",
]

_ambient: Session | None = None


def current() -> Session | None:
    """The session opened by the `tracewake` CLI for this process, if any."""
    return _ambient


def _adopt(session: Session | None) -> None:
    global _ambient
    _ambient = session


@contextmanager
def _open_session(
    run_or_name: str,
    *,
    store: str | Path = ".tracewake",
    mode: RecordMode = "once",
    config: Config | None = None,
    command: list[str] | None = None,
    task_id: str | None = None,
    **overrides: Any,
) -> Iterator[Session]:
    if mode not in RECORD_MODES:
        raise ValueError(
            f"unknown record mode {mode!r}. Choose one of {', '.join(RECORD_MODES)}."
        )
    cfg = resolve(config, overrides)
    db = Store(store)
    stack = ExitStack()
    try:
        redactor = Redactor(cfg)
        # Scrub before the header hits the store. Every other sink goes through
        # the redactor; the command is what `tracewake export` puts in a cassette
        # that is meant to be committed. Secrets stay gone; home paths restore
        # on replay so the recorded argv is still runnable.
        scrubbed = (
            [redactor.text(part) for part in command] if command is not None else None
        )
        header = None if mode == "all" else db.find(run_or_name)
        if header is None and mode == "none":
            db.resolve(run_or_name)
        if header is None:
            header = RunHeader(
                run_id=real_uuid4().hex,
                name=run_or_name,
                started_at=real_time(),
                status="running",
                command=scrubbed,
                redacted=cfg.redact,
                task_id=redactor.text(task_id) if task_id is not None else None,
            )
            db.create_run(header)
            replay_events = None
        else:
            # How the cassette was written governs how it is matched, or a
            # replay configured differently would miss every call.
            cfg = replace(cfg, redact=header.redacted)
            replay_events = db.events(header.run_id)

        active = Session(
            store=db,
            header=header,
            mode=mode,
            config=cfg,
            replay_events=replay_events,
        )
        if active.can_replay:
            require_hash_seed(cfg)
            warn_if_stale(header, cfg)
        if cfg.patch_environment:
            stack.enter_context(patch_environment(active))
        if not active.can_record:
            stack.enter_context(block_network())
    except BaseException:
        stack.close()
        db.close()
        raise

    try:
        yield active
        active._close_streams()
    except BaseException:
        try:
            active._close_streams(interrupted=True)
        finally:
            stack.close()
            if active.can_record:
                db.finish_run(active.run_id, "error", real_time(), active.models)
            db.close()
        raise
    stack.close()
    if active.can_record:
        db.finish_run(active.run_id, "ok", real_time(), active.models)
    db.close()


@contextmanager
def _entered(
    run_or_name: str,
    mode: RecordMode,
    store: str | Path,
    config: Config | None,
    task_id: str | None,
    overrides: Any,
) -> Iterator[Session]:
    ambient = current()
    if ambient is not None:
        # Under `tracewake record -- ...` the wrapper owns the run, so a script that
        # opens its own session joins that one instead of starting a second.
        yield ambient
        return
    with _open_session(
        run_or_name, store=store, mode=mode, config=config, task_id=task_id, **overrides
    ) as s:
        yield s


@contextmanager
def record(
    name: str,
    *,
    store: str | Path = ".tracewake",
    mode: RecordMode = "all",
    config: Config | None = None,
    task_id: str | None = None,
    **overrides: Any,
) -> Iterator[Session]:
    with _entered(name, mode, store, config, task_id, overrides) as s:
        yield s


@contextmanager
def replay(
    run_or_name: str,
    *,
    store: str | Path = ".tracewake",
    mode: RecordMode = "none",
    config: Config | None = None,
    strict: bool = False,
    **overrides: Any,
) -> Iterator[Session]:
    """Replay a run. Set strict=True to require full consumption on successful exit."""
    with _entered(run_or_name, mode, store, config, None, overrides) as s:
        yield s
        if strict and s.report.incomplete:
            raise ReplayMiss(f"incomplete replay. {s.report.summary()}")


@contextmanager
def session(
    name: str,
    *,
    store: str | Path = ".tracewake",
    mode: RecordMode = "once",
    config: Config | None = None,
    task_id: str | None = None,
    **overrides: Any,
) -> Iterator[Session]:
    with _entered(name, mode, store, config, task_id, overrides) as s:
        yield s
