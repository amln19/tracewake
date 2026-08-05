from __future__ import annotations

import json
import shlex
import subprocess
import sys
from pathlib import Path

import tracewake
from tracewake import DecodeParams, Message, ModelResponse, Store, Usage
from tracewake.config import Config
from tracewake.redaction import Redactor


def _scrubbed(parts: list[str]) -> list[str]:
    redactor = Redactor(Config(redact=True))
    return [redactor.text(part) for part in parts]

SCRIPT = """\
import tracewake
from tracewake import Message, ModelResponse, Usage


def create(model_id, messages, params):
    return ModelResponse(text="from the script", finish_reason="end_turn", usage=Usage())


with tracewake.record("ignored-under-the-wrapper") as rec:
    model = rec.model(provider="p", model_id="m", create_fn=create)
    print(model.create(messages=[Message(role="user", content="hi")]).response.text)
    rec.outcome(status="ok")
"""


def _tracewake(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "tracewake", *args], capture_output=True,
        text=True,
        check=False,
    )


def _create(model_id: str, messages: list[Message], params: DecodeParams) -> ModelResponse:
    return ModelResponse(text="hello", finish_reason="end_turn", usage=Usage())


def _record(store: Path, name: str = "demo") -> str:
    with tracewake.record(name, store=store) as rec:
        model = rec.model(provider="acme", model_id="acme-1", create_fn=_create)
        model.create(messages=[Message(role="user", content="hi")])
        rec.outcome(status="ok")
        return rec.run_id


def _record_wrapped(tmp_path: Path, store: Path, source: str = SCRIPT) -> str:
    """Record a script under the wrapper and hand back the run id it opened."""
    script = tmp_path / "agent.py"
    script.write_text(source)
    result = _tracewake("record", "--store", str(store), "--name", "wrapped", "--", sys.executable, str(script))
    assert result.returncode == 0, result.stderr
    db = Store(store)
    try:
        return db.resolve("wrapped").run_id
    finally:
        db.close()


def test_diff_text_only_runs_shows_prompt_and_response_changes(tmp_path: Path) -> None:
    for name, prompt, reply in (("before", "Give me a title", "Sun"), ("after", "Give me a name", "Rain")):
        with tracewake.record(name, store=tmp_path) as rec:
            model = rec.model(
                provider="p", model_id="local",
                create_fn=lambda *args, text=reply: ModelResponse(text=text, finish_reason="stop"),
            )
            model.create(messages=[Message(role="system", content="Be brief"), Message(role="user", content=prompt)])
    diff = _tracewake("diff", "before", "after", "--store", str(tmp_path))
    assert diff.returncode == 0, diff.stderr
    assert "baseline step 0 → comparison step 0" in diff.stdout
    assert "prompt 2 (user)" in diff.stdout and "-Give me a title\n+Give me a name" in diff.stdout
    assert "response" in diff.stdout and "-Sun\n+Rain" in diff.stdout
    assert "Be brief" not in diff.stdout
    same = _tracewake("diff", "before", "before", "--store", str(tmp_path))
    assert same.returncode == 0, same.stderr
    assert "No prompt or response changes" in same.stdout


def test_show_compact_and_html_use_the_same_steps(tmp_path: Path) -> None:
    store = tmp_path / "store"
    with tracewake.record("scan", store=store) as rec:
        model = rec.model(provider="p", model_id="local", create_fn=_create)
        turn = model.create(messages=[Message(role="user", content="long prompt " * 1000)])
        request = tracewake.ToolCallRequest(id="t", name="run_tests", args={}, batch_index=0)
        rec.tools(lambda name, args: tracewake.ToolOutcome(
            content="full test output", status="error", error="suite failed\nsecond line"
        )).call(turn.call_id, request)
        rec.outcome(status="error")
    result = _tracewake("show", "scan", "--store", str(store))
    assert result.returncode == 0, result.stderr
    lines = result.stdout.splitlines()
    assert len(lines) == 5
    assert "local" in lines[2] and "ms" in lines[2]
    assert "run_tests · error" in lines[3] and "suite failed" in lines[3]
    assert lines[4] == "2  outcome · error"
    assert "long prompt" not in result.stdout and "full test output" not in result.stdout
    html = tmp_path / "report.html"
    result = _tracewake("show", "scan", "--store", str(store), "--out", str(html))
    assert result.returncode == 0, result.stderr
    assert "long prompt" in html.read_text() and "full test output" in html.read_text()


def test_show_tool_write_links_the_prior_read_and_tool_result(tmp_path: Path) -> None:
    store = tmp_path / "store"
    target = tmp_path / "source.py"
    target.write_text("n = 1\n")
    with tracewake.record("edit", store=store) as rec:
        rec.fs.read_text(target)
        request = tracewake.ToolCallRequest(id="t", name="edit", args={"n": 2}, batch_index=0)

        def dispatch(name, args):
            rec.fs.write_text(target, "n = 2\n")
            return tracewake.ToolOutcome(content="changed source")

        rec.tools(dispatch).call("parent", request)
        rec.fs.write_text(tmp_path / "new.py", "new file")
    for step in ("1", "2"):
        result = _tracewake("show", "edit", "--store", str(store), "--step", step)
        assert result.returncode == 0, result.stderr
        assert "Compared with recorded read at step 0" in result.stdout
        assert "-n = 1" in result.stdout and "+n = 2" in result.stdout
        assert 'Tool arguments: {"n": 2}' in result.stdout
        assert "Tool result:\nchanged source" in result.stdout
        assert "new file" not in result.stdout
    result = _tracewake("show", "edit", "--store", str(store), "--step", "3")
    assert "Previous contents unknown" in result.stdout


def test_show_one_write_uses_recorded_contents_and_omits_other_steps(tmp_path: Path) -> None:
    store = tmp_path / "store"
    path = tmp_path / "source.py"
    path.write_text("n = 1\n")
    with tracewake.record("edit", store=store) as rec:
        rec.fs.read_text(path)
        rec.fs.write_text(path, "n = 2\n")
        rec.outcome(status="ok", test_summary="suite passed")
    path.write_text("n = 99\n")
    db = Store(store)
    step = next(item.seq for item in db.events(rec.run_id) if item.event.type == "fs_write")
    db.close()
    result = _tracewake("show", "edit", "--store", str(store), "--step", str(step))
    assert result.returncode == 0, result.stderr
    assert "-n = 1" in result.stdout and "+n = 2" in result.stdout
    assert "n = 99" not in result.stdout
    assert "suite passed" not in result.stdout


def test_ls_lists_runs_newest_first(tmp_path: Path) -> None:
    _record(tmp_path, "older")
    _record(tmp_path, "newer")
    result = _tracewake("ls", "--store", str(tmp_path))
    assert result.returncode == 0, result.stderr
    lines = result.stdout.strip().split("\n")
    assert lines[0].endswith("newer") and lines[1].endswith("older")
    assert "acme-1" in lines[0]


def test_ls_says_so_when_there_is_nothing(tmp_path: Path) -> None:
    assert "no runs in" in _tracewake("ls", "--store", str(tmp_path)).stdout


def test_export_and_import_move_a_run_between_stores(tmp_path: Path) -> None:
    source, target = tmp_path / "a", tmp_path / "b"
    run_id = _record(source)

    exported = _tracewake("export", run_id, "-o", str(tmp_path / "cassette"), "--store", str(source))
    assert exported.returncode == 0, exported.stderr
    assert "exported" in exported.stdout

    imported = _tracewake("import", str(tmp_path / "cassette"), "--store", str(target))
    assert imported.returncode == 0, imported.stderr
    assert run_id in imported.stdout

    db = Store(target)
    assert db.run(run_id).name == "demo"
    db.close()


def test_export_check_matches_export_without_creating_or_replacing_files(tmp_path: Path) -> None:
    store = tmp_path / "source"
    with tracewake.record("sample", store=store) as rec:
        rec.fs.write_text(tmp_path / "one", "shared content")
        rec.fs.write_text(tmp_path / "two", "shared content")
        rec.outcome(status="ok")
    before = {p: p.read_bytes() for p in store.rglob("*") if p.is_file()}
    dest = tmp_path / "new" / "cassette"
    args = ("export", "sample", "--store", str(store))
    preview = _tracewake(*args, "--check")
    assert preview.returncode == 0, preview.stderr
    assert "3 events · 1 unique blob" in preview.stdout
    assert "2  File writes" in preview.stdout
    assert "shared content" not in preview.stdout
    assert _tracewake(*args, "--check", "-o", str(dest)).returncode == 0
    assert not dest.parent.exists()
    assert {p: p.read_bytes() for p in store.rglob("*") if p.is_file()} == before

    assert _tracewake(*args, "-o", str(dest)).returncode == 0
    size = sum(p.stat().st_size for p in dest.rglob("*") if p.is_file())
    assert f"{size:,} bytes" in preview.stdout
    assert tracewake.read_header(dest).digest[:12] in preview.stdout
    marker = dest / "keep"
    marker.write_text("untouched")
    replacement = _tracewake(*args, "--check", "-o", str(dest))
    assert "replace the entire directory" in replacement.stdout
    assert marker.read_text() == "untouched"
    assert _tracewake(*args, "--check", "-o", str(marker)).returncode != 0
    assert _tracewake(*args).returncode != 0


def test_export_check_reads_active_store_and_does_not_create_missing_store(tmp_path: Path) -> None:
    store = tmp_path / "missing"
    args = ("export", "sample", "--check", "--store", str(store))
    assert _tracewake(*args).returncode != 0
    assert not store.exists()
    with tracewake.record("sample", store=store, redact=False) as rec:
        rec.outcome(status="ok")
        result = _tracewake(*args)
        assert result.returncode == 0, result.stderr
        assert "1  Run outcomes" in result.stdout
        assert "recording redaction was disabled" in result.stdout


def test_export_check_blocks_credentials_without_printing_them(tmp_path: Path, monkeypatch) -> None:
    secret = "synthetic-preview-token"
    monkeypatch.setenv("DEMO_API_KEY", secret)
    with tracewake.record("sample", store=tmp_path, redact=False) as rec:
        rec.fs.write_text(tmp_path / "file", secret)
    dest = tmp_path / "export"
    for flag in ("--check", "--out"):
        args = (flag,) if flag == "--check" else (flag, str(dest))
        result = _tracewake("export", "sample", "--store", str(tmp_path), *args)
        assert result.returncode != 0
        assert "known secret" in result.stderr and "blob" in result.stderr
        assert secret not in result.stdout + result.stderr
        assert not dest.exists()


def test_verify_accepts_a_valid_cassette_without_opening_a_store(tmp_path: Path) -> None:
    source = tmp_path / "source"
    run_id = _record(source)
    cassette = tmp_path / "cassette"
    assert _tracewake("export", run_id, "-o", str(cassette), "--store", str(source)).returncode == 0

    result = _tracewake("verify", str(cassette))

    assert result.returncode == 0, result.stderr
    assert "verified" in result.stdout
    assert "events" in result.stdout and "blobs" in result.stdout
    assert not (cassette / ".tracewake").exists()


def test_verify_returns_nonzero_for_corruption(tmp_path: Path) -> None:
    source = tmp_path / "source"
    run_id = _record(source)
    cassette = tmp_path / "cassette"
    _tracewake("export", run_id, "-o", str(cassette), "--store", str(source))
    path = cassette / "cassette.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    header = json.loads(lines[0])
    header["event_count"] += 1
    lines[0] = json.dumps(header)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    result = _tracewake("verify", str(cassette))

    assert result.returncode != 0
    assert "wrong event count" in result.stderr
    assert "Traceback" not in result.stderr


def test_export_accepts_a_cassette_name(tmp_path: Path) -> None:
    _record(tmp_path / "a", "by-name")
    result = _tracewake(
        "export", "by-name", "-o", str(tmp_path / "cassette"), "--store", str(tmp_path / "a")
    )
    assert result.returncode == 0, result.stderr


def test_an_unknown_run_lists_what_exists(tmp_path: Path) -> None:
    _record(tmp_path, "demo")
    result = _tracewake("export", "nope", "-o", str(tmp_path / "c"), "--store", str(tmp_path))
    assert result.returncode != 0
    assert "demo" in result.stderr + result.stdout


def test_an_error_is_a_message_not_a_traceback(tmp_path: Path) -> None:
    _record(tmp_path, "demo")
    result = _tracewake("export", "nope", "-o", str(tmp_path / "c"), "--store", str(tmp_path))
    assert result.stderr.startswith("tracewake: no run or cassette named 'nope'")
    assert "Traceback" not in result.stderr
    assert "KeyError" not in result.stderr


def test_the_id_that_ls_prints_is_accepted_back(tmp_path: Path) -> None:
    store = tmp_path / "store"
    _record_wrapped(tmp_path, store)

    listed = _tracewake("ls", "--store", str(store)).stdout.split()[0]
    result = _tracewake("replay", listed, "--store", str(store))
    assert result.returncode == 0, result.stderr
    assert "from the script" in result.stdout


def test_an_ambiguous_run_id_prefix_says_so(tmp_path: Path) -> None:
    db = Store(tmp_path)
    for suffix in ("aa", "bb"):
        db.create_run(
            tracewake.RunHeader(
                run_id=f"beef{suffix}", name=f"run-{suffix}", started_at=1.0, status="ok"
            )
        )
    db.close()
    result = _tracewake("export", "beef", "-o", str(tmp_path / "c"), "--store", str(tmp_path))
    assert result.returncode != 0
    assert "matches more than one run" in result.stderr


def test_the_wrapper_records_a_script_that_opens_its_own_session(tmp_path: Path) -> None:
    script = tmp_path / "agent.py"
    script.write_text(SCRIPT)
    store = tmp_path / "store"

    result = _tracewake(
        "record", "--store", str(store), "--name", "wrapped", "--", sys.executable, str(script)
    )
    assert result.returncode == 0, result.stderr
    assert "from the script" in result.stdout

    db = Store(store)
    header = db.latest_named("wrapped")
    # The wrapper owns the run, so the script's own cassette name is not used.
    assert header.name == "wrapped"
    assert header.command == _scrubbed([sys.executable, str(script)])
    assert len(db.runs()) == 1
    db.close()


def test_once_replay_does_not_rewrite_the_recording(tmp_path: Path) -> None:
    store = tmp_path / "store"
    marker = tmp_path / "second"
    script = tmp_path / "agent.py"
    script.write_text(
        "import os, tracewake\n"
        f"marker = {str(marker)!r}\n"
        "s = tracewake.current()\n"
        "s.clock.time()\n"
        "if os.path.exists(marker):\n"
        "    s.clock.time()\n"
        "s.outcome(status='ok')\n"
    )

    first = _tracewake(
        "record",
        "--store",
        str(store),
        "--name",
        "demo",
        "--mode",
        "once",
        "--",
        sys.executable,
        str(script),
    )
    assert first.returncode == 0, first.stderr
    db = Store(store)
    recorded = db.latest_named("demo")
    finished_at = recorded.finished_at
    assert recorded.status == "ok"
    db.close()

    marker.write_text("x")
    second = _tracewake(
        "record",
        "--store",
        str(store),
        "--name",
        "demo",
        "--mode",
        "once",
        "--",
        sys.executable,
        str(script),
    )
    assert second.returncode != 0

    db = Store(store)
    after = db.run(recorded.run_id)
    db.close()
    assert after.status == "ok"
    assert after.finished_at == finished_at


def test_python_command_replays_automatic_runtime_inputs(tmp_path: Path) -> None:
    source = "import time, random, uuid; print(time.time(), random.random(), uuid.uuid4())"
    recorded = _tracewake("record", "--name", "inline", "--store", str(tmp_path), "--", sys.executable, "-c", source)
    assert recorded.returncode == 0, recorded.stderr
    replayed = _tracewake("replay", "inline", "--store", str(tmp_path))
    assert replayed.returncode == 0, replayed.stderr
    assert replayed.stdout.splitlines()[0] == recorded.stdout.splitlines()[0]
    assert "unused runtime" not in replayed.stdout


def test_replay_reruns_the_recorded_command_without_being_told_it(tmp_path: Path) -> None:
    store = tmp_path / "store"
    run_id = _record_wrapped(tmp_path, store)

    result = _tracewake("replay", run_id, "--store", str(store))
    assert result.returncode == 0, result.stderr
    assert "from the script" in result.stdout


def test_replay_says_how_many_calls_it_answered_from_the_log(tmp_path: Path) -> None:
    store = tmp_path / "store"
    run_id = _record_wrapped(tmp_path, store)

    result = _tracewake("replay", run_id, "--store", str(store))
    assert result.returncode == 0, result.stderr
    assert "1 matched, 0 missed" in result.stdout


def test_replay_warns_on_endpoint_change_and_can_require_a_match(tmp_path: Path) -> None:
    store = tmp_path / "store"
    source = SCRIPT.replace("model_id=", 'endpoint="http://localhost:11434/v1", model_id=')
    run = _record_wrapped(tmp_path, store, source)
    script = tmp_path / "agent.py"
    script.write_text(source.replace("11434", "1234"))
    result = _tracewake("replay", run, "--store", str(store))
    assert result.returncode == 0, result.stderr
    assert "EndpointChanged" in result.stderr
    assert "11434" in result.stderr and "1234" in result.stderr
    strict = _tracewake("replay", run, "--store", str(store), "--strict-endpoint")
    assert strict.returncode != 0
    assert "step 0 · model endpoint changed" in strict.stdout
    assert "from the script" not in strict.stdout


def test_replay_evidence_distinguishes_checked_edits_from_recorded_results(tmp_path: Path) -> None:
    store = tmp_path / "store"
    source = """import sys
from pathlib import Path
import tracewake

with tracewake.record("example") as rec:
    fs = rec.fs.rooted(Path(__file__).parent)
    model = rec.model(provider="p", model_id="m", create_fn=lambda *args: tracewake.ModelResponse(
        text="edit", finish_reason="end_turn"
    ))
    turn = model.create(messages=[tracewake.Message(role="user", content="edit")])

    def edit(fs, args):
        fs.write_text("out.txt", sys.argv[1] if len(sys.argv) > 1 else "original")

    def dispatch(name, args):
        fs.read_text("input.txt")
        edit(fs, args)
        return tracewake.ToolOutcome(content="saved")

    request = tracewake.ToolCallRequest(id="t", name="edit", args={}, batch_index=0)
    rec.tools(dispatch).call(turn.call_id, request, verify_write=edit)
    rec.outcome(status="ok")
"""
    (tmp_path / "input.txt").write_text("input")
    run = _record_wrapped(tmp_path, store, source)
    (tmp_path / "input.txt").unlink()
    result = _tracewake("replay", run, "--store", str(store), "--evidence")
    assert result.returncode == 0, result.stderr
    assert "matched request · recorded response" in result.stdout
    assert "1  content input.txt  |  skipped" in result.stdout
    assert "2  write out.txt  |  recomputed · matched bytes" in result.stdout
    assert "3  edit · ok  |  matched arguments · recorded result" in result.stdout
    assert "4  outcome · ok  |  matched status" in result.stdout

    changed = _tracewake(
        "replay", run, "--store", str(store), "--evidence", "--", sys.executable, str(tmp_path / "agent.py"), "new"
    )
    assert changed.returncode != 0
    assert "2  write out.txt  |  recomputed · mismatch" in changed.stdout
    assert "3  edit · ok  |  skipped" in changed.stdout
    assert (tmp_path / "out.txt").read_text() == "original"


def test_recording_afresh_reports_no_replay_counts(tmp_path: Path) -> None:
    script = tmp_path / "agent.py"
    script.write_text(SCRIPT)
    store = tmp_path / "store"
    result = _tracewake(
        "record", "--store", str(store), "--name", "wrapped", "--", sys.executable, str(script)
    )
    assert result.returncode == 0, result.stderr
    assert "matched" not in result.stdout


def test_a_replay_the_agent_walked_away_from_reports_the_miss(tmp_path: Path) -> None:
    store = tmp_path / "my store"
    source = SCRIPT.replace('content="hi"', 'content="unchanged\\n" * 500 + "hi"')
    run_id = _record_wrapped(tmp_path, store, source)

    # Same shape, different prompt: the request no longer hashes to a recorded
    # one. The child dies on the miss, so this also proves the counts survive a
    # child that exits non-zero.
    drifted = tmp_path / "drifted.py"
    drifted.write_text(source.replace('"hi"', '"different"'))
    result = _tracewake("replay", run_id, "--store", str(store), "--", sys.executable, str(drifted))
    assert result.returncode != 0
    assert "0 matched, 1 missed, 1 recorded call unused" in result.stdout
    assert "line 501, column 1\n-hi\n+different" in result.stdout
    assert "unchanged" not in result.stdout + result.stderr
    assert "Traceback" not in result.stderr
    command = shlex.split(result.stdout.splitlines()[-1])
    assert command[:2] == ["tracewake", "show"]
    inspection = _tracewake(*command[1:])
    assert inspection.returncode == 0, inspection.stderr
    assert "unchanged" in inspection.stdout and "from the script" in inspection.stdout


def test_replay_needs_a_command_when_the_run_was_recorded_from_the_library(
    tmp_path: Path,
) -> None:
    run_id = _record(tmp_path)
    result = _tracewake("replay", run_id, "--store", str(tmp_path))
    assert result.returncode != 0
    assert "no command to re-run" in result.stderr + result.stdout


def test_a_failing_program_is_recorded_as_a_failed_run(tmp_path: Path) -> None:
    script = tmp_path / "boom.py"
    script.write_text(SCRIPT + "\nraise SystemExit(3)\n")
    store = tmp_path / "store"

    result = _tracewake(
        "record", "--store", str(store), "--name", "boom", "--", sys.executable, str(script)
    )
    assert result.returncode == 3
    db = Store(store)
    assert db.latest_named("boom").status == "error"
    db.close()


def test_redaction_is_on_unless_the_escape_hatch_is_used(tmp_path: Path) -> None:
    script = tmp_path / "agent.py"
    script.write_text(SCRIPT)

    default_store, open_store = tmp_path / "default", tmp_path / "open"
    default = _tracewake("record", "--store", str(default_store), "--", sys.executable, str(script))
    plain = _tracewake(
        "record", "--no-redact", "--store", str(open_store), "--", sys.executable, str(script)
    )
    assert default.returncode == 0, default.stderr
    assert plain.returncode == 0, plain.stderr
    for path, expected in ((default_store, True), (open_store, False)):
        db = Store(path)
        try:
            assert db.runs()[0].redacted is expected
        finally:
            db.close()


def test_an_unknown_mode_is_rejected_before_anything_runs(tmp_path: Path) -> None:
    result = _tracewake(
        "record", "--store", str(tmp_path), "--mode", "sometimes", "--", sys.executable, "-c", ""
    )
    assert result.returncode != 0
    assert "unknown mode" in result.stderr + result.stdout


def test_replay_rejects_missing_runtime_inputs_and_outcomes(tmp_path: Path) -> None:
    store = tmp_path / "store"
    source = """import random, sys, tracewake
session = tracewake.current()
if "skip-draw" not in sys.argv:
    random.random()
if "skip-outcome" not in sys.argv:
    session.outcome(status="ok")
"""
    run = _record_wrapped(tmp_path, store, source)
    for flag, step, message in (
        ("skip-draw", 0, "1 unused runtime input"),
        ("skip-outcome", 1, "recorded outcome unused"),
    ):
        result = _tracewake(
            "replay", run, "--store", str(store), "--", sys.executable, str(tmp_path / "agent.py"), flag
        )
        assert result.returncode != 0
        assert message in result.stdout
        assert f"tracewake show {run} --step {step}" in result.stdout


def test_replay_fails_when_the_program_stops_early(tmp_path: Path) -> None:
    store = tmp_path / "store"
    run = _record_wrapped(tmp_path, store)
    result = _tracewake("replay", run, "--store", str(store), "--", sys.executable, "-c", "pass")
    assert result.returncode != 0
    assert "1 recorded call unused" in result.stdout
    assert f"tracewake show {run} --step " in result.stdout


def test_replay_rejects_a_skipped_direct_write(tmp_path: Path) -> None:
    store = tmp_path / "store"
    source = f"import tracewake\ntracewake.current().fs.write_text({str(tmp_path / 'out.txt')!r}, 'data')"
    run = _record_wrapped(tmp_path, store, source)
    result = _tracewake("replay", run, "--store", str(store), "--", sys.executable, "-c", "pass")
    assert result.returncode != 0
    assert "1 unused filesystem operation, first write" in result.stdout
    assert "out.txt" in result.stdout


def test_failed_bootstrap_stops_before_the_script_runs(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    store = tmp_path / "store"
    store.write_text("invalid store")
    result = _tracewake(
        "record", "--store", str(store), "--", sys.executable, "-c", f"open({str(marker)!r}, 'w')"
    )
    assert result.returncode != 0
    assert "Tracewake startup failed" in result.stderr
    assert not marker.exists()


def test_subprocess_does_not_replace_the_agent_recording(tmp_path: Path) -> None:
    store = tmp_path / "store"
    source = SCRIPT + "\nimport subprocess, sys\nsubprocess.run([sys.executable, '-c', 'pass'], check=True)\n"
    run = _record_wrapped(tmp_path, store, source)
    db = Store(store)
    assert len(db.runs()) == 1
    assert db.run(run).models[0].model_id == "m"
    db.close()
    assert _tracewake("replay", run, "--store", str(store)).returncode == 0
