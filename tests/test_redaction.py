from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import pytest

import tracewake
from tracewake import (
    DecodeParams,
    Message,
    ModelResponse,
    Store,
    ToolCallRequest,
    ToolOutcome,
    Usage,
    export_cassette,
    import_cassette,
)
from tracewake.cassette import _validate_cassette

SECRET = "sk-test-0123456789-super-secret"


def _create(model_id: str, messages: list[Message], params: DecodeParams) -> ModelResponse:
    return ModelResponse(text="done", finish_reason="end_turn", usage=Usage())


def _dispatch(name: str, args: dict[str, Any]) -> ToolOutcome:
    return ToolOutcome(content=f"the key is {SECRET} and home is {Path.home()}")


def _record(store: Path, output: Path | None = None, **overrides: Any) -> str:
    output = output or store.parent / "out.txt"
    with tracewake.record("redact", store=store, **overrides) as rec:
        model = rec.model(provider="p", model_id="m", create_fn=_create)
        completion = model.create(
            messages=[
                Message(role="system", content=f"Authorization: Bearer {SECRET}"),
                Message(role="user", content=f"read {Path.home()}/notes.txt"),
            ]
        )
        rec.tools(_dispatch).call(
            completion.call_id,
            ToolCallRequest(
                id="t0",
                name="http",
                args={"url": "https://x", "headers": {"authorization": f"Bearer {SECRET}"}},
                batch_index=0,
            ),
        )
        rec.fs.write_text(output, f"wrote {SECRET}")
        rec.outcome(status="ok")
        return rec.run_id


def _store_bytes(store: Path) -> bytes:
    return b"".join(p.read_bytes() for p in sorted(store.rglob("*")) if p.is_file())


def test_no_secret_reaches_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    store = tmp_path / "store"
    _record(store)

    written = _store_bytes(store)
    assert SECRET.encode() not in written
    assert str(Path.home()).encode() not in written
    assert b"[REDACTED]" in written


def test_the_file_the_agent_wrote_still_has_the_real_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redaction scrubs the log, not the work. The agent's own output is untouched."""
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    store = tmp_path / "store"
    _record(store, output=tmp_path / "out.txt")
    assert SECRET in (tmp_path / "out.txt").read_text()


def test_a_header_key_is_scrubbed_even_when_the_value_is_unknown(tmp_path: Path) -> None:
    store = tmp_path / "store"
    run_id = _record(store)
    db = Store(store)
    (tool,) = [e.event for e in db.events(run_id) if e.event.type == "tool_call"]
    db.close()
    assert tool.args["headers"]["authorization"] == tracewake.REDACTED
    assert tool.args["url"] == "https://x"


def test_disabling_redaction_leaves_the_secret_in_the_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    store = tmp_path / "store"
    _record(store, redact=False)
    assert SECRET.encode() in _store_bytes(store)


def test_export_blocks_an_encoded_secret_without_replacing_the_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "token/with spaces+"
    monkeypatch.setenv("DEMO_API_KEY", secret)
    store = tmp_path / "store"
    with tracewake.record("encoded", store=store) as rec:
        rec.fs.write_text(tmp_path / "result", quote_plus(secret))
    destination = tmp_path / "cassette"
    destination.mkdir()
    (destination / "original").write_text("keep")
    db = Store(store)
    try:
        with pytest.raises(ValueError, match="known secret") as caught:
            export_cassette(db, "encoded", destination)
    finally:
        db.close()
    assert secret not in str(caught.value) and quote_plus(secret) not in str(caught.value)
    assert (destination / "original").read_text() == "keep"


def test_a_cassette_replays_where_the_same_variable_holds_a_different_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both machines scrub their own credential to the same placeholder, so the
    request hashes agree and the cassette is portable."""
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    store = tmp_path / "store"
    run_id = _record(store)

    other = "sk-live-9876543210-different-secret"
    monkeypatch.setenv("DEMO_API_KEY", other)
    with tracewake.replay(run_id, store=store) as rep:
        model = rep.model(provider="p", model_id="m")
        completion = model.create(
            messages=[
                Message(role="system", content=f"Authorization: Bearer {other}"),
                Message(role="user", content=f"read {Path.home()}/notes.txt"),
            ]
        )
        assert completion.response.text == "done"
        assert rep.report.matched == 1


def test_a_redacted_run_survives_export_verify_and_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Redaction rewrites tool arguments, so the hash that identifies the call has
    to be taken over the scrubbed form. Hashing the raw arguments instead left
    every cassette carrying a home path or a credential in a tool argument
    exporting cleanly and then failing its own validation."""
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    store = tmp_path / "store"
    run_id = _record(store)

    db = Store(store)
    export_cassette(db, run_id, tmp_path / "cassette")
    db.close()

    _validate_cassette(tmp_path / "cassette")
    into = Store(tmp_path / "into")
    assert import_cassette(tmp_path / "cassette", into).run_id == run_id
    into.close()


def test_a_tool_call_replays_where_home_is_somewhere_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool path is portable for the same reason the model path is: both
    machines scrub their own home to the same placeholder, so the recorded and
    the replayed arguments hash alike even though the raw paths cannot."""
    store = tmp_path / "store"
    recorded_home = tmp_path / "home-a"
    replayed_home = tmp_path / "home-b"

    monkeypatch.setenv("HOME", str(recorded_home))
    with tracewake.record("tool-home", store=store) as rec:
        model = rec.model(provider="p", model_id="m", create_fn=_create)
        completion = model.create(messages=[Message(role="user", content="go")])
        rec.tools(_dispatch).call(
            completion.call_id,
            ToolCallRequest(
                id="t0",
                name="read_file",
                args={"path": f"{recorded_home}/notes.txt"},
                batch_index=0,
            ),
        )
        rec.outcome(status="ok")
        run_id = rec.run_id

    db = Store(store)
    (tool,) = [e.event for e in db.events(run_id) if e.event.type == "tool_call"]
    db.close()
    assert tool.args["path"] == "<HOME>/notes.txt"

    monkeypatch.setenv("HOME", str(replayed_home))
    with tracewake.replay(run_id, store=store) as rep:
        model = rep.model(provider="p", model_id="m")
        completion = model.create(messages=[Message(role="user", content="go")])
        outcome = rep.tools().call(
            completion.call_id,
            ToolCallRequest(
                id="t0",
                name="read_file",
                args={"path": f"{replayed_home}/notes.txt"},
                batch_index=0,
            ),
        )
        assert outcome.status == "ok"
        assert rep.report.tool_calls_replayed == 1
        rep.outcome(status="ok")


def test_a_secret_too_short_to_be_one_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHORT_TOKEN", "abc")
    store = tmp_path / "store"
    with tracewake.record("short", store=store) as rec:
        model = rec.model(provider="p", model_id="m", create_fn=_create)
        model.create(messages=[Message(role="user", content="abc is a normal word")])
        rec.outcome(status="ok")
    assert b"abc is a normal word" in _store_bytes(store)


def test_an_unredacted_cassette_still_replays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cassette records how it was written, so the match path scrubs the same
    way it did. Otherwise every call would miss."""
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    store = tmp_path / "store"
    run_id = _record(store, redact=False)

    with tracewake.replay(run_id, store=store) as rep:
        model = rep.model(provider="p", model_id="m")
        completion = model.create(
            messages=[
                Message(role="system", content=f"Authorization: Bearer {SECRET}"),
                Message(role="user", content=f"read {Path.home()}/notes.txt"),
            ]
        )
        assert completion.response.text == "done"
        assert rep.report.matched == 1


def test_a_home_path_is_scrubbed_in_the_log_but_usable_on_replay(tmp_path: Path) -> None:
    """An environment variable is an input the agent acts on, so replaying HOME
    as the placeholder would hand it a path that cannot be opened."""
    import os

    store = tmp_path / "store"
    with tracewake.record("home", store=store) as rec:
        assert os.environ["HOME"] == str(Path.home())
        rec.outcome(status="ok")
        run_id = rec.run_id

    db = Store(store)
    (event,) = [e.event for e in db.events(run_id) if e.event.type == "environment"]
    db.close()
    assert event.value == "<HOME>"
    assert str(Path.home()) not in _store_bytes(store).decode("utf-8", "replace")

    with tracewake.replay(run_id, store=store) as rep:
        assert os.environ["HOME"] == str(Path.home())
        rep.outcome(status="ok")


def test_configure_sets_the_process_default(tmp_path: Path) -> None:
    original = tracewake.current_config()
    try:
        tracewake.configure(filter_values=("a-hardcoded-secret-value",))
        store = tmp_path / "store"
        with tracewake.record("configured", store=store) as rec:
            model = rec.model(provider="p", model_id="m", create_fn=_create)
            model.create(
                messages=[Message(role="user", content="key is a-hardcoded-secret-value")]
            )
            rec.outcome(status="ok")
        assert b"a-hardcoded-secret-value" not in _store_bytes(store)
    finally:
        tracewake.configure(**{f: getattr(original, f) for f in type(original).__dataclass_fields__})


def test_before_record_can_drop_an_event(tmp_path: Path) -> None:
    store = tmp_path / "store"
    with tracewake.record(
        "hook",
        store=store,
        before_record=lambda ev: None if ev.type == "environment" else ev,
    ) as rec:
        rec.clock.time()
        rec.outcome(status="ok")
        run_id = rec.run_id

    db = Store(store)
    kinds = [e.event.type for e in db.events(run_id)]
    db.close()
    assert "environment" not in kinds and "outcome" in kinds


def test_the_run_header_command_is_scrubbed(tmp_path: Path) -> None:
    home = str(Path.home())
    secret = "sk-live-9d2f4a7b1c8e0356"
    command = ["python", f"{home}/work/agent.py", "--api-key", secret]

    with tracewake._open_session(
        "demo", store=tmp_path / "s", mode="all", command=command, filter_values=(secret,)
    ) as s:
        s.outcome(status="ok")
        run_id = s.run_id

    db = Store(tmp_path / "s")
    header = db.run(run_id)
    db.close()
    assert home not in (header.command or [])
    assert secret not in (header.command or [])
    assert any("<HOME>" in part for part in header.command or [])
    assert tracewake.REDACTED in (header.command or [])


def test_header_metadata_is_scrubbed_and_model_identity_still_matches(tmp_path: Path) -> None:
    with tracewake.record("metadata", store=tmp_path, task_id=SECRET, filter_values=(SECRET,)) as rec:
        model = rec.model(provider="p", model_id="m", model_version=SECRET, create_fn=_create)
        model.create(messages=[])
    assert SECRET.encode() not in _store_bytes(tmp_path)
    with tracewake.replay("metadata", store=tmp_path, strict=True, filter_values=(SECRET,)) as rep:
        assert rep.header.task_id == tracewake.REDACTED
        assert rep.header.models[0].model_version == tracewake.REDACTED
        rep.model(provider="p", model_id="m", model_version=SECRET).create(messages=[])


def test_missing_secret_stays_missing_during_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    monkeypatch.delenv("DEMO_API_KEY", raising=False)
    with tracewake.record("missing", store=tmp_path):
        assert os.getenv("DEMO_API_KEY") is None
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    with tracewake.replay("missing", store=tmp_path, strict=True):
        assert os.getenv("DEMO_API_KEY") is None


def test_stop_sequences_match_after_redaction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_API_KEY", SECRET)
    with tracewake.record("stop", store=tmp_path) as rec:
        rec.model(provider="p", model_id="m", create_fn=_create).create(messages=[], stop=[SECRET])
    monkeypatch.setenv("DEMO_API_KEY", "new-secret-value")
    with tracewake.replay("stop", store=tmp_path, strict=True) as rep:
        rep.model(provider="p", model_id="m").create(messages=[], stop=["new-secret-value"])
    with tracewake.replay("stop", store=tmp_path) as rep:
        with pytest.raises(tracewake.ReplayMiss, match="stop"):
            rep.model(provider="p", model_id="m").create(messages=[], stop=["different"])


def test_an_env_var_named_like_a_secret_is_redacted_by_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SOMETHING_TOKEN", "a-value-nobody-would-guess")
    store = tmp_path / "store"
    with tracewake.record("env", store=store) as rec:
        import os

        assert os.environ["SOMETHING_TOKEN"] == "a-value-nobody-would-guess"
        rec.outcome(status="ok")
        run_id = rec.run_id

    db = Store(store)
    (event,) = [e.event for e in db.events(run_id) if e.event.type == "environment"]
    db.close()
    assert event.key == "SOMETHING_TOKEN"
    assert event.value == tracewake.REDACTED
