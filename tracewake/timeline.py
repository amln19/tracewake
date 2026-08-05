"""Render the same recorded events locally and in the hosted worker."""

from __future__ import annotations

import difflib
import json
from collections.abc import Sequence
from html import escape

from .events import (
    BlobRef,
    EnvironmentEvent,
    FsReadEvent,
    FsWriteEvent,
    ModelCallEvent,
    OutcomeEvent,
    RunHeader,
    StoredEvent,
    ToolCallEvent,
    Usage,
)
from .report import BlobSource


def _file_text(data: bytes) -> str:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return f"[binary file, {len(data)} bytes]"
    return text


def _edit(path: str, previous: bytes | None, current: bytes) -> str:
    if previous is None:
        return "Previous contents unknown\n" + _file_text(current)
    if previous == current:
        return "Unchanged"
    try:
        before = previous.decode().splitlines(keepends=True)
        after = current.decode().splitlines(keepends=True)
    except UnicodeDecodeError:
        return f"Binary content changed ({len(previous)} → {len(current)} bytes)"
    return "".join(difflib.unified_diff(before, after, f"a/{path}", f"b/{path}"))


def _tokens(count: int | None) -> str:
    return str(count) if count is not None else "unknown"


def _model_details(event: ModelCallEvent, *, show_chunks: bool = False) -> str:
    response = event.response
    lines = [f"{message.role}: {message.content}" for message in event.messages]
    lines.append(f"provider: {event.provider}")
    if event.endpoint:
        lines.append(f"endpoint: {event.endpoint}")
    if event.model_version:
        lines.append(f"model version: {event.model_version}")
    if response.reported_model:
        lines.append(f"reported model: {response.reported_model}")
    if response.system_fingerprint:
        lines.append(f"system fingerprint: {response.system_fingerprint}")
    params = event.params.model_dump(exclude_none=True)
    lines.append(f"settings: {json.dumps(params, ensure_ascii=False)}")
    if event.tools:
        lines.append(f"tools: {json.dumps(event.tools, ensure_ascii=False)}")
    if response.usage.cached_input_tokens is not None:
        lines.append(f"cached input tokens: {response.usage.cached_input_tokens}")
    if event.stream is not None:
        lines.append(f"stream chunks: {len(event.stream.chunks)}")
        if show_chunks:
            offsets = event.meta.chunk_offsets_ms or []
            for i, chunk in enumerate(event.stream.chunks):
                timing = f" +{offsets[i]:.1f} ms" if i < len(offsets) else ""
                parts = []
                if chunk.text_delta:
                    parts.append(f"text {chunk.text_delta!r}")
                if chunk.reasoning_delta:
                    parts.append(f"reasoning {chunk.reasoning_delta!r}")
                if chunk.tool_call_delta is not None:
                    parts.append("tool " + json.dumps(chunk.tool_call_delta, ensure_ascii=False))
                lines.append(f"  chunk {i}{timing} · " + " · ".join(parts))
    if response.reasoning:
        lines.append(f"reported reasoning: {response.reasoning}")
    if response.text:
        lines.append(f"response: {response.text}")
    for request in response.tool_calls:
        lines.append(f"requested {request.name} {json.dumps(request.args, ensure_ascii=False)}")
    if event.failure:
        lines.append(event.failure.describe())
    return "\n".join(lines)


def _belongs_to_step(event: object, selected: object) -> bool:
    if isinstance(selected, ModelCallEvent) and isinstance(event, (ToolCallEvent, FsReadEvent, FsWriteEvent)):
        return event.parent_call_id == selected.call_id and event.tool_call_id is not None
    if (
        isinstance(selected, (ToolCallEvent, FsReadEvent, FsWriteEvent))
        and selected.tool_call_id
        and isinstance(event, (ToolCallEvent, FsReadEvent, FsWriteEvent))
    ):
        return (event.parent_call_id, event.tool_call_id) == (selected.parent_call_id, selected.tool_call_id)
    return False


def _summary(header: RunHeader, events: Sequence[StoredEvent]) -> tuple[str, str]:
    calls = [e.event for e in events if isinstance(e.event, ModelCallEvent)]
    totals = Usage.total([c.response.usage for c in calls])
    inputs = _tokens(totals.input_tokens)
    outputs = _tokens(totals.output_tokens)
    # A bundle carries the run ID and events, but the local name and process
    # exit code are only available in SQLite. Use the agent's recorded outcome.
    outcome = next((e.event for e in reversed(events) if isinstance(e.event, OutcomeEvent)), None)
    title = header.run_id if outcome is None else f"{header.run_id} · {outcome.status}"
    return title, f"{len(calls)} model calls · {inputs} input tokens · {outputs} output tokens"


def _label(stored: StoredEvent, *, timing: bool = True) -> str:
    event = stored.event
    match event:
        case ModelCallEvent():
            usage = event.response.usage
            label = (
                f"{event.model_id} · {event.response.finish_reason} · "
                f"{_tokens(usage.input_tokens)} in / {_tokens(usage.output_tokens)} out"
            )
        case ToolCallEvent():
            label = f"{event.name} · {event.status}"
        case FsReadEvent():
            label = f"{event.kind} {event.path}"
        case FsWriteEvent():
            label = f"write {event.path}"
        case EnvironmentEvent():
            label = event.source + (f" {event.key}" if event.key else "")
        case OutcomeEvent():
            label = f"outcome · {event.status}"
        case _:
            label = event.type
    if timing and event.meta.duration_ms is not None:
        label += f" · {event.meta.duration_ms:.1f} ms"
    return f"{stored.seq}  {label}"


def replay_evidence(events: Sequence[StoredEvent], evidence: dict[int, str]) -> list[str]:
    """Show what this replay did, in the original recording's step order."""
    lines = ["Replay evidence"]
    for stored in sorted(events, key=lambda item: item.seq):
        label = " ".join(_label(stored, timing=False).splitlines())
        lines.append(f"{label}  |  {evidence.get(stored.seq, 'skipped')}")
    return lines


def overview(header: RunHeader, events: Sequence[StoredEvent]) -> list[str]:
    """Scan the event metadata without opening blobs or rendering repeated prompts."""
    title, summary = _summary(header, events)
    lines = [title, summary]
    for stored in sorted(events, key=lambda item: item.seq):
        event = stored.event
        detail = ""
        match event:
            case ModelCallEvent():
                if event.failure:
                    detail = event.failure.describe(include_location=False)
                elif event.response.tool_calls:
                    detail = "requested " + ", ".join(t.name for t in event.response.tool_calls)
            case ToolCallEvent():
                if event.failure:
                    detail = event.failure.describe(include_location=False)
                elif event.error:
                    detail = event.error
                elif event.result:
                    detail = f"{event.result.size} B"
            case FsReadEvent():
                if not event.exists:
                    detail = "missing"
                elif event.content:
                    detail = f"{event.content.size} B"
            case FsWriteEvent():
                detail = f"{event.content.size} B"
            case OutcomeEvent():
                detail = event.error or event.test_summary or ""
        line = " ".join(_label(stored).splitlines())
        if detail:
            preview = " ".join(detail[:120].split())
            line += " · " + preview + ("…" if len(detail) > 120 else "")
        lines.append(line)
    return lines


def timeline(
    header: RunHeader, events: Sequence[StoredEvent], blobs: BlobSource, *, step: int | None = None
) -> list[tuple[str, str]]:
    """Only use recorded file contents, including when the workspace has changed."""
    rows = [_summary(header, events)]
    selected = None
    if step is not None:
        selected = next((item.event for item in events if item.seq == step), None)
        if selected is None:
            raise ValueError(f"run {header.run_id} has no event numbered {step}")
    paths = {
        item.event.path for item in events
        if isinstance(item.event, FsWriteEvent)
        and (step is None or item.seq == step or _belongs_to_step(item.event, selected))
    }
    # Track the last observed version, even when its event is outside the
    # selected tool. Only load the baseline blob if we need to render a diff.
    files: dict[str, tuple[int, str, BlobRef | None]] = {}
    model_steps = {item.event.call_id: item.seq for item in events if isinstance(item.event, ModelCallEvent)}
    for stored in sorted(events, key=lambda item: item.seq):
        event = stored.event
        include = step is None or stored.seq == step or _belongs_to_step(event, selected)
        # Earlier reads and writes provide the baseline for a selected edit.
        if not include and (not isinstance(event, (FsReadEvent, FsWriteEvent)) or event.path not in paths):
            continue
        match event:
            case ModelCallEvent():
                detail = _model_details(event, show_chunks=step is not None)
            case ToolCallEvent():
                detail = "Tool arguments: " + json.dumps(event.args, ensure_ascii=False)
                if event.parent_call_id in model_steps:
                    detail += f"\nParent model call: step {model_steps[event.parent_call_id]}"
                if event.result:
                    detail += "\nTool result:\n" + blobs.get(event.result.digest).decode("utf-8")
                if event.failure:
                    detail += "\n" + event.failure.describe()
                if event.error:
                    detail += "\n" + event.error
            case FsReadEvent():
                detail = "exists" if event.exists else "missing"
                if event.content is not None and include:
                    detail = _file_text(blobs.get(event.content.digest))
                if event.path in paths:
                    if event.kind == "content" and event.content:
                        files[event.path] = (stored.seq, "read", event.content)
                    elif not event.exists:
                        files[event.path] = (stored.seq, "missing", None)
            case FsWriteEvent():
                previous = files.get(event.path)
                files[event.path] = (stored.seq, "write", event.content)
                if not include:
                    continue
                data = blobs.get(event.content.digest)
                if previous is None:
                    detail = _edit(event.path, None, data)
                else:
                    prior_step, source, ref = previous
                    if ref is None:
                        detail = f"Path reported missing at step {prior_step}\n" + _file_text(data)
                    else:
                        baseline = blobs.get(ref.digest)
                        detail = f"Compared with recorded {source} at step {prior_step}\n"
                        detail += _edit(event.path, baseline, data)
            case EnvironmentEvent():
                detail = json.dumps(event.value, ensure_ascii=False)
            case OutcomeEvent():
                detail = "\n".join(part for part in (event.test_summary, event.error) if part)
            case _:
                detail = event.model_dump_json(exclude={"meta"})
        if include:
            rows.append((_label(stored), detail))
        if stored.seq == step and not isinstance(selected, ModelCallEvent) and not event.tool_call_id:
            break
    return rows


def render_html(rows: Sequence[tuple[str, str]]) -> str:
    title, summary = rows[0]
    sections = "\n".join(
        f"<details><summary>{escape(label)}</summary><pre>{escape(text)}</pre></details>"
        for label, text in rows[1:]
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<title>{escape(title)}</title>
<style>
body {{ font: 16px/1.5 system-ui; margin: 3rem auto; padding: 0 1rem; max-width: 62rem; color-scheme: light dark; }}
h1 {{ font-size: 1.4rem; overflow-wrap: anywhere; }}
summary {{ cursor: pointer; padding: .65rem 0; font-family: monospace; }}
details {{ border-top: 1px solid #8886; }}
pre {{ white-space: pre-wrap; overflow-wrap: anywhere; padding: 1rem; background: #8881; }}
</style></head>
<body><h1>{escape(title)}</h1><p>{escape(summary)}</p>{sections}</body></html>
"""
