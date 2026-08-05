from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

import tracewake
from tracewake import DecodeParams, Message, ModelResponse, Usage
from tracewake.matching import text_difference

SYSTEM = Message(role="system", content="You are a coding agent.")


def _backend(texts: list[str]) -> Any:
    calls = iter(texts)

    def create(model_id: str, messages: list[Message], params: DecodeParams) -> ModelResponse:
        return ModelResponse(text=next(calls), finish_reason="end_turn", usage=Usage())

    return create


def _record(store: Path, tools: list[str] | None = None) -> str:
    with tracewake.record("match", store=store) as rec:
        model = rec.model(
            provider="p", model_id="m", create_fn=_backend(["first", "second"])
        )
        model.create(messages=[SYSTEM, Message(role="user", content="one")], tools=tools)
        model.create(messages=[SYSTEM, Message(role="user", content="two")], tools=tools)
        rec.outcome(status="ok")
        return rec.run_id


def _replay(store: Path, run_id: str, contents: list[str], **overrides: Any) -> list[str]:
    out: list[str] = []
    with tracewake.replay(run_id, store=store, **overrides) as rep:
        model = rep.model(provider="p", model_id="m")
        for content in contents:
            out.append(
                model.create(
                    messages=[SYSTEM, Message(role="user", content=content)],
                    tools=overrides.pop("tools", None),
                ).response.text
            )
        out.append(rep.report.summary())
    return out


def test_first_difference_is_bounded_even_on_a_long_line() -> None:
    prefix = "a" * 5000
    diff = text_difference(prefix + "old", prefix + "new")
    assert "column 5001" in diff
    assert "old" in diff and "new" in diff
    assert len(diff) < 200
    assert "no line" in text_difference("a\n", "a\nb")
    assert r"\n" in text_difference("a", "a\n")


def test_the_default_matches_strictly_on_model_and_messages(tmp_path: Path) -> None:
    run_id = _record(tmp_path)
    assert _replay(tmp_path, run_id, ["one", "two"])[:2] == ["first", "second"]


def test_a_divergent_request_misses_under_the_default(tmp_path: Path) -> None:
    run_id = _record(tmp_path)
    with pytest.raises(tracewake.ReplayMiss, match="model call"):
        _replay(tmp_path, run_id, ["something else"])


def test_replay_checks_tool_names_and_decode_settings(tmp_path: Path) -> None:
    run_id = _record(tmp_path, tools=["read_file"])
    with pytest.raises(tracewake.ReplayMiss, match="tools"):
        _replay(tmp_path, run_id, ["one"])
    with pytest.raises(tracewake.ReplayMiss, match="temperature"):
        with tracewake.replay(run_id, store=tmp_path) as rep:
            rep.model(provider="p", model_id="m").create(
                messages=[SYSTEM, Message(role="user", content="one")],
                tools=["read_file"], temperature=1.0,
            )


def test_replay_checks_declared_model_version(tmp_path: Path) -> None:
    with tracewake.record("version", store=tmp_path) as rec:
        model = rec.model(provider="p", model_id="m", model_version="a", create_fn=_backend(["answer"]))
        model.create(messages=[])
    with pytest.raises(tracewake.ReplayMiss, match="model_version.*expected 'a', got 'b'"):
        with tracewake.replay("version", store=tmp_path) as rep:
            rep.model(provider="p", model_id="m", model_version="b").create(messages=[])


def test_replay_rejects_out_of_order_calls(tmp_path: Path) -> None:
    run_id = _record(tmp_path)
    with pytest.raises(tracewake.ReplayMiss, match="messages"):
        _replay(tmp_path, run_id, ["two", "one"])
