from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any

from .events import (
    DecodeParams,
    Message,
    ModelCallEvent,
    ModelTools,
    canonical_json,
    hash_messages,
)


@dataclass
class ReplayReport:
    recorded_calls: int = 0
    matched: int = 0
    missed: int = 0
    recorded_tools: int = 0
    tool_calls_replayed: int = 0
    can_record: bool = True
    unused_fs: int = 0
    first_unused_fs: str | None = None
    unused_runtime: int = 0
    unused_outcome: bool = False
    unfinished_streams: list[int] = dataclasses.field(default_factory=list)
    first_miss: str | None = None
    inspect_step: int | None = None
    # Only steps reached during this replay have evidence. A skipped tool's
    # internal reads, for example, never supply data to the replaying agent.
    evidence: dict[int, str] = dataclasses.field(default_factory=dict)

    @property
    def unconsumed(self) -> int:
        return self.recorded_calls - self.matched

    @property
    def incomplete(self) -> bool:
        return bool(
            self.missed or self.unconsumed or self.unused_fs or self.unused_runtime or self.unused_outcome
            or self.recorded_tools != self.tool_calls_replayed or self.unfinished_streams
        )

    def summary(self) -> str:
        parts = [f"{self.matched} matched", f"{self.missed} missed"]
        if self.unconsumed:
            plural = "s" if self.unconsumed != 1 else ""
            parts.append(f"{self.unconsumed} recorded call{plural} unused")
        unused_tools = self.recorded_tools - self.tool_calls_replayed
        if unused_tools:
            plural = "s" if unused_tools != 1 else ""
            parts.append(f"{unused_tools} tool call{plural} unused")
        if self.unused_fs:
            plural = "s" if self.unused_fs != 1 else ""
            parts.append(f"{self.unused_fs} unused filesystem operation{plural}, first {self.first_unused_fs}")
        if self.unused_runtime:
            plural = "s" if self.unused_runtime != 1 else ""
            parts.append(f"{self.unused_runtime} unused runtime input{plural}")
        if self.unused_outcome:
            parts.append("recorded outcome unused")
        if self.unfinished_streams:
            parts.append(f"unfinished stream at step {self.unfinished_streams[0]}")
        return ", ".join(parts)


def _excerpt(value: str | None, column: int, *, show_ending: bool) -> str:
    if value is None:
        return "[no line]"
    start, end = max(0, column - 45), column + 100
    text = value[start:end]
    text = repr(text) if show_ending else text.rstrip("\r\n")
    return ("…" if start else "") + text + ("…" if end < len(value) else "")


def text_difference(before: str, after: str) -> str:
    """Show the first changed line, centered on the first different character."""
    for number, (old, new) in enumerate(
        zip_longest(before.splitlines(keepends=True), after.splitlines(keepends=True)), 1
    ):
        if old == new:
            continue
        left, right = old or "", new or ""
        column = next((i for i, (a, b) in enumerate(zip(left, right)) if a != b), min(len(left), len(right)))
        show_ending = left.rstrip("\r\n") == right.rstrip("\r\n")
        expected = _excerpt(old, column, show_ending=show_ending)
        actual = _excerpt(new, column, show_ending=show_ending)
        return f"line {number}, column {column + 1}\n-{expected}\n+{actual}"
    return "different text"


def value_difference(field: str, expected: Any, actual: Any) -> str:
    if isinstance(expected, str) and isinstance(actual, str) and (
        "\n" in expected or "\n" in actual or max(len(expected), len(actual)) > 120
    ):
        return f"{field}, {text_difference(expected, actual)}"
    if isinstance(expected, dict) and isinstance(actual, dict):
        for key in sorted(expected.keys() | actual.keys()):
            if key not in expected or key not in actual:
                return f"{field}.{key} was {'added' if key in actual else 'removed'}"
            if canonical_json(expected[key]) != canonical_json(actual[key]):
                return value_difference(f"{field}.{key}", expected[key], actual[key])
    return f"{field}: expected {expected!r}, got {actual!r}"[:500]


def request_mismatch(
    call: ModelCallEvent,
    provider: str,
    model_id: str,
    model_version: str | None,
    messages: list[Message],
    tools: ModelTools | None,
    params: DecodeParams,
) -> str | None:
    """Compare the next recorded request, including the settings sent to the model."""
    for field, expected, actual in (
        ("provider", call.provider, provider),
        ("model", call.model_id, model_id),
        ("model_version", call.model_version, model_version),
    ):
        if expected != actual:
            return value_difference(field, expected, actual)
    if canonical_json(call.tools) != canonical_json(tools):
        for index, (old_tool, new_tool) in enumerate(zip(call.tools or [], tools or [])):
            if canonical_json(old_tool) != canonical_json(new_tool):
                return value_difference(f"tools[{index}]", old_tool, new_tool)
        if len(call.tools or []) == len(tools or []):
            return value_difference("tools", call.tools, tools)
        return value_difference("tools count", len(call.tools or []), len(tools or []))
    for field, value in call.params.model_dump().items():
        actual = getattr(params, field)
        if value != actual:
            return value_difference(field, value, actual)
    if hash_messages(messages) != call.messages_hash:
        for index, (before, after) in enumerate(zip(call.messages, messages)):
            for field in ("role", "tool_call_id", "content"):
                expected, actual = getattr(before, field), getattr(after, field)
                if expected != actual:
                    label = f"messages[{index}].{field}"
                    if field == "content":
                        return f"{label} ({before.role}), {text_difference(expected, actual)}"
                    return value_difference(label, expected, actual)
        return value_difference("messages count", len(call.messages), len(messages))
    return None
