from __future__ import annotations

import fnmatch
import json
import os
from bisect import bisect_right
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from pydantic import JsonValue

from .config import Config, current_config
from .events import (
    EVENT_ADAPTER,
    AnyEvent,
    DecodeParams,
    Message,
    ModelCallEvent,
    ModelTools,
)

REDACTED = "[REDACTED]"
HOME_PLACEHOLDER = "<HOME>"

# A short value is not a credential and is very likely to occur inside unrelated
# text, where replacing it would corrupt the log rather than protect anything.
MIN_SECRET_LENGTH = 8


def check_for_secrets(entries: Iterable[tuple[str, bytes]], *, extra: Iterable[str] = ()) -> None:
    """Refuse to share a known credential, even if recording redaction was disabled."""
    values = set(Redactor(current_config())._values)
    values.update(value for value in extra if len(value) >= MIN_SECRET_LENGTH)
    patterns: set[bytes] = set()
    for value in values:
        forms = {
            value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1],
            quote(value), quote(value, safe=""), quote_plus(value),
        }
        patterns.update(form.encode("utf-8") for form in forms)
    for location, data in entries:
        if any(pattern in data for pattern in patterns):
            raise ValueError(
                f"sharing blocked: a known secret was found in {location}. "
                "Remove the credential and record again."
            )


class Redactor:
    """Scrubs secrets out of everything on its way to disk.

    Also runs on the replay match path. Redaction rewrites message content, so a
    hash taken before it and a hash taken after it disagree; running it on both
    sides is what keeps a redacted cassette matchable. It is idempotent, so
    applying it twice to the same value is safe.

    Values are collected from the local environment rather than guessed from
    shape. Two machines with different credentials in the same variable both
    scrub to the same placeholder, so a cassette recorded on one replays on the
    other; pattern-matching key formats would neither generalize nor be safe
    against false positives.
    """

    def __init__(self, config: Config) -> None:
        self.enabled = config.redact
        self._before_record = config.before_record
        self._header_globs = tuple(g.lower() for g in config.filter_headers)
        self._env_globs = tuple(g.upper() for g in config.filter_env)
        self._values = self._collect_values(config)
        self._paths = self._collect_paths() if config.filter_paths else ()

    def _collect_values(self, config: Config) -> tuple[str, ...]:
        found = {v for v in config.filter_values if len(v) >= MIN_SECRET_LENGTH}
        for name, value in os.environ.items():
            if self.is_secret_env(name) and len(value) >= MIN_SECRET_LENGTH:
                found.add(value)
        # Longest first, so a secret that contains another secret as a prefix is
        # replaced whole rather than leaving a fragment behind.
        return tuple(sorted(found, key=len, reverse=True))

    def _collect_paths(self) -> tuple[tuple[str, str], ...]:
        home = str(Path.home())
        if not home or home == "/":
            return ()
        return ((home, HOME_PLACEHOLDER),)

    def is_secret_env(self, name: str | None) -> bool:
        if name is None:
            return False
        upper = name.upper()
        return any(fnmatch.fnmatchcase(upper, g) for g in self._env_globs)

    def _is_filtered_key(self, key: str) -> bool:
        lower = key.lower()
        return any(fnmatch.fnmatchcase(lower, g) for g in self._header_globs)

    def text(self, value: str) -> str:
        if not self.enabled:
            return value
        for secret in self._values:
            if secret in value:
                value = value.replace(secret, REDACTED)
        for raw, placeholder in self._paths:
            if raw in value:
                value = value.replace(raw, placeholder)
        return value

    def restore_path(self, value: Any) -> Any:
        """Put the local home directory back into a value replay hands the agent.

        An environment variable is an input the agent acts on, so replaying
        `HOME` as the literal placeholder would hand it a path that cannot be
        opened. Recorded message and tool content is an observation rather than
        an input and is reproduced exactly as stored.
        """
        if not self.enabled or not isinstance(value, str):
            return value
        for raw, placeholder in self._paths:
            if placeholder in value:
                value = value.replace(placeholder, raw)
        return value

    def blob(self, data: bytes) -> bytes:
        if not self.enabled:
            return data
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            # Binary content has no text to scrub and re-encoding would corrupt it.
            return data
        return self.text(text).encode("utf-8")

    def _walk(self, value: Any, key: str | None = None) -> Any:
        if key is not None and self._is_filtered_key(key):
            return REDACTED
        match value:
            case str():
                return self.text(value)
            case dict():
                return {k: self._walk(v, k) for k, v in value.items()}
            case list():
                return [self._walk(v) for v in value]
            case _:
                return value

    def messages(self, messages: list[Message]) -> list[Message]:
        if not self.enabled:
            return list(messages)
        return [Message.model_validate(self._walk(m.model_dump(mode="json"))) for m in messages]

    def tools(self, tools: ModelTools | None) -> ModelTools | None:
        if not self.enabled:
            return tools
        scrubbed: ModelTools | None = self._walk(tools)
        return scrubbed

    def params(self, params: DecodeParams) -> DecodeParams:
        if not self.enabled or not params.stop:
            return params
        return params.model_copy(update={"stop": [self.text(value) for value in params.stop]})

    def args(self, args: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """Tool arguments as they will be stored, for hashing before they are.

        The counterpart to `messages` on the tool side: an argument value carries
        home paths and credentials just as message content does, so the hash that
        identifies a call has to be taken over the scrubbed form on both the
        record and the replay path.
        """
        if not self.enabled:
            return dict(args)
        walked: dict[str, JsonValue] = self._walk(args)
        return walked

    def _scrub_fragments(self, fragments: list[dict[str, Any]], key: str) -> None:
        """Replace secrets spanning chunks, keeping the placeholder in the first chunk."""
        if len(fragments) < 2:
            return
        for raw, replacement in (
            *((secret, REDACTED) for secret in self._values), *self._paths
        ):
            text = "".join(part[key] for part in fragments)
            if raw not in text:
                continue
            starts = []
            offset = 0
            for part in fragments:
                starts.append(offset)
                offset += len(part[key])
            # Work backwards so the original offsets stay valid.
            matches = []
            offset = text.find(raw)
            while offset >= 0:
                matches.append(offset)
                offset = text.find(raw, offset + len(raw))
            for start in reversed(matches):
                end = start + len(raw)
                first = bisect_right(starts, start) - 1
                last = bisect_right(starts, end - 1) - 1
                prefix = fragments[first][key][:start - starts[first]]
                suffix = fragments[last][key][end - starts[last]:]
                for part in fragments[first:last + 1]:
                    part[key] = ""
                fragments[first][key] = prefix + replacement
                fragments[last][key] += suffix

    def _scrub_stream(self, chunks: list[dict[str, Any]]) -> None:
        for key in ("text_delta", "reasoning_delta"):
            self._scrub_fragments(chunks, key)
        arguments: dict[int, list[dict[str, Any]]] = {}
        for chunk in chunks:
            delta = chunk["tool_call_delta"]
            if delta and isinstance(delta.get("arguments"), str):
                arguments.setdefault(delta.get("index", 0), []).append(delta)
        for parts in arguments.values():
            # The wire format embeds JSON as a string. Apply the same key filters
            # as the assembled tool call, even when a key spans several chunks.
            raw = "".join(part["arguments"] for part in parts)
            try:
                parsed = json.loads(raw)
            except (ValueError, RecursionError):
                # An interrupted call may end in the middle of a credential.
                # Keep the chunk positions but discard the unparseable payload.
                clean = REDACTED
            else:
                filtered = self._walk(parsed)
                if filtered == parsed:
                    self._scrub_fragments(parts, "arguments")
                    continue
                clean = json.dumps(filtered, ensure_ascii=False)
            offset = 0
            for part in parts[:-1]:
                end = offset + len(part["arguments"])
                part["arguments"] = clean[offset:end]
                offset = end
            parts[-1]["arguments"] = clean[offset:]

    def event(self, event: AnyEvent) -> AnyEvent | None:
        if self.enabled:
            data = event.model_dump(mode="json")
            if isinstance(event, ModelCallEvent) and event.stream is not None:
                self._scrub_stream(data["stream"]["chunks"])
            if (
                data.get("type") == "environment"
                and data.get("source") == "env"
                and data.get("value") is not None
                and self.is_secret_env(data.get("key"))
            ):
                data["value"] = REDACTED
            meta = data.pop("meta")
            data = self._walk(data)
            data["meta"] = meta
            event = EVENT_ADAPTER.validate_python(data)
        if self._before_record is not None:
            return self._before_record(event)
        return event
