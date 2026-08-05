from __future__ import annotations

import atexit
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from types import TracebackType
from typing import Annotated

import typer

from .align import DiffResult, diff_runs, format_diff
from .cassette import (
    ExportPreview,
    _validate_cassette,
    export_cassette,
    import_cassette,
    preview_export,
    read_header,
)
from .config import RECORD_MODES, Config, RecordMode
from .events import RunHeader, StoredEvent
from .matching import ReplayReport
from .patches import TracewakeError
from .redaction import Redactor
from .remote import app as remote_app
from .report import PAYLOAD_BUDGET, write_report
from .store import Store
from .timeline import overview, render_html, replay_evidence, timeline

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Record an agent run once, replay it offline for free.",
)
app.add_typer(remote_app, name="remote")

BOOTSTRAP = """\
import os

# Only the target may claim the run. Its Python subprocesses inherit PYTHONPATH
# and must never overwrite the parent's run ID and replay report.
if os.environ.pop("TRACEWAKE_BOOTSTRAP", None) == "1":
    try:
        from tracewake.cli import bootstrap_from_env
        bootstrap_from_env()
    except Exception as exc:
        # Python normally ignores sitecustomize errors and runs the program anyway.
        raise SystemExit(f"Tracewake startup failed: {exc}") from exc
"""

StoreOption = Annotated[Path, typer.Option("--store", help="Store directory.")]


def bootstrap_from_env() -> None:
    """Open the wrapper's session inside the child process.

    Injected through `sitecustomize`, so the patches are live before the target
    program imports anything. A script that opens its own session joins this one
    rather than starting a second.
    """
    import tracewake

    stack = ExitStack()
    session = stack.enter_context(
        tracewake._open_session(
            os.environ["TRACEWAKE_TARGET"],
            store=os.environ["TRACEWAKE_STORE"],
            mode=os.environ["TRACEWAKE_MODE"],  # type: ignore[arg-type]
            command=json.loads(os.environ["TRACEWAKE_COMMAND"]),
            redact=os.environ["TRACEWAKE_REDACT"] == "1",
            strict_endpoint=os.environ["TRACEWAKE_STRICT_ENDPOINT"] == "1",
        )
    )
    tracewake._adopt(session)
    Path(os.environ["TRACEWAKE_RUN_ID_FILE"]).write_text(session.run_id, encoding="utf-8")
    # Read now, not at exit: the recorded program owns os.environ in between and
    # is free to clear it.
    report_path = Path(os.environ["TRACEWAKE_REPORT_FILE"])

    if session.can_replay and sys.excepthook is sys.__excepthook__:
        # The parent prints the first replay mismatch and its inspection command.
        # Preserve Python's normal traceback for exceptions raised by the agent.
        def report_exception(exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None) -> None:
            if not isinstance(exc, tracewake.ReplayMiss) or str(exc) != session.report.first_miss:
                sys.__excepthook__(exc_type, exc, tb)

        sys.excepthook = report_exception

    def finish() -> None:
        # The counts only settle once the session closes, and the parent cannot
        # see them at all — the run happens in this process. Hand them back over
        # the same file channel that carries the run id.
        try:
            stack.close()
        except TracewakeError as exc:
            # A recording that ended with an unfinished stream is invalid even
            # if the child exited successfully. Report it to the CLI parent.
            session.report.missed += 1
            session.report.first_miss = str(exc)
        if session.report.incomplete and not session.report.missed:
            session.report.inspect_step = session._first_unused_step()
        report_path.write_text(json.dumps(asdict(session.report)), encoding="utf-8")

    atexit.register(finish)


def _restore_command(command: list[str], *, redacted: bool) -> list[str]:
    """Put local home paths back into a recorded argv before exec.

    The header stores a scrubbed command so cassettes are safe to commit.
    Secrets stay scrubbed; only path placeholders are restored.
    """
    if not redacted:
        return command
    redactor = Redactor(Config(redact=True))
    return [redactor.restore_path(part) for part in command]


def _run_child(
    target: str,
    command: list[str],
    store: Path,
    mode: RecordMode,
    redact: bool = True,
    strict_endpoint: bool = False,
) -> tuple[int, str, ReplayReport | None]:
    with tempfile.TemporaryDirectory(prefix="tracewake-bootstrap-") as tmp:
        Path(tmp, "sitecustomize.py").write_text(BOOTSTRAP, encoding="utf-8")
        id_file = Path(tmp, "run-id")
        report_file = Path(tmp, "replay-report")
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join([tmp, *filter(None, [env.get("PYTHONPATH")])])
        # Set here rather than checked, because the interpreter fixes hash
        # randomization at startup and the child has not started yet.
        env["PYTHONHASHSEED"] = "0"
        env.update(
            TRACEWAKE_BOOTSTRAP="1",
            TRACEWAKE_TARGET=target,
            TRACEWAKE_STORE=str(store),
            TRACEWAKE_MODE=mode,
            TRACEWAKE_COMMAND=json.dumps(command),
            TRACEWAKE_RUN_ID_FILE=str(id_file),
            TRACEWAKE_REPORT_FILE=str(report_file),
            TRACEWAKE_REDACT="1" if redact else "0",
            TRACEWAKE_STRICT_ENDPOINT="1" if strict_endpoint else "0",
        )
        completed = subprocess.run(command, env=env, check=False)
        run_id = id_file.read_text(encoding="utf-8").strip() if id_file.exists() else ""
        # Absent when the child died before its atexit hooks ran. The counts are
        # then unknown, which is not the same as zero, so say nothing about them.
        report = (
            ReplayReport(**json.loads(report_file.read_text(encoding="utf-8")))
            if report_file.exists()
            else None
        )
        if report is not None:
            # JSON object keys are strings, but step numbers are integers.
            report.evidence = {int(step): label for step, label in report.evidence.items()}
    if not run_id:
        raise typer.BadParameter(
            f"{command[0]!r} exited without opening a Tracewake session. The wrapper injects "
            f"itself through sitecustomize, which only applies to Python programs."
        )
    code = completed.returncode
    if code == 0 and (report is None or report.incomplete):
        code = 1
    return code, run_id, report


def _report(store: Store, run_id: str, code: int) -> None:
    header = store.run(run_id)
    models = ", ".join(f"{m.provider}/{m.model_id}" for m in header.models) or "no model calls"
    typer.echo(f"run {run_id}  cassette {header.name!r}  {models}")
    if code != 0:
        typer.echo(f"the recorded program exited {code}", err=True)


def _finish_if_running(db: Store, run_id: str, code: int) -> None:
    """Close a run the child opened but did not finish.

    A still-running row means the child died before atexit (or never reached
    session close). A finished row is either a completed recording or an
    existing cassette under once/none replay — leave it alone.
    """
    if db.run(run_id).status == "running":
        db.finish_run(run_id, "ok" if code == 0 else "error", time.time())


def _echo_replay(replay: ReplayReport | None, run_id: str, store: Path) -> None:
    if replay is not None and not replay.can_record:
        typer.echo(replay.summary())
        if replay.first_miss:
            typer.echo(replay.first_miss)
        if replay.inspect_step is not None:
            command = ["tracewake", "show", run_id, "--step", str(replay.inspect_step)]
            if store != Path(".tracewake"):
                command.extend(["--store", str(store)])
            typer.echo(shlex.join(command))


@app.command()
def record(
    command: Annotated[list[str], typer.Argument(help="Program to run, after `--`.")],
    name: Annotated[str, typer.Option("--name", help="Cassette name.")] = "",
    store: StoreOption = Path(".tracewake"),
    mode: Annotated[str, typer.Option("--mode", help=f"One of {', '.join(RECORD_MODES)}.")] = "all",
    no_redact: Annotated[
        bool,
        typer.Option(
            "--no-redact",
            help="Write credentials and absolute home paths to the log unscrubbed.",
        ),
    ] = False,
) -> None:
    """Run a Python agent and record supported model, tool, file and runtime inputs."""
    if mode not in RECORD_MODES:
        raise typer.BadParameter(f"unknown mode {mode!r}; choose from {', '.join(RECORD_MODES)}.")
    target = name or Path(command[0]).name
    code, run_id, replay = _run_child(target, command, store, mode, redact=not no_redact)
    db = Store(store)
    # Pure replay must not rewrite the recording. When the child owned the run,
    # reconcile status with the process exit code (the session context only
    # sees Python exceptions). When the report is missing the child died before
    # atexit — finish only a still-running row so an existing once/none cassette
    # stays untouched.
    if replay is not None and not replay.can_record:
        pass
    elif replay is not None:
        db.finish_run(run_id, "ok" if code == 0 else "error", time.time())
    else:
        _finish_if_running(db, run_id, code)
    _report(db, run_id, code)
    if replay is not None and replay.can_record and replay.first_miss:
        typer.echo(replay.first_miss, err=True)
    _echo_replay(replay, run_id, store)
    db.close()
    raise typer.Exit(code)


@app.command()
def replay(
    run: Annotated[str, typer.Argument(help="Run id or cassette name.")],
    store: StoreOption = Path(".tracewake"),
    evidence: Annotated[bool, typer.Option("--evidence", help="Show what replay matched, reused, recomputed or skipped at each step.")] = False,
    strict_endpoint: Annotated[bool, typer.Option("--strict-endpoint", help="Fail if the configured model endpoint differs from the recording.")] = False,
    command: Annotated[list[str] | None, typer.Argument(help="Override the command.")] = None,
) -> None:
    """Re-run a recorded program against its log, with the network disabled."""
    db = Store(store)
    header = db.resolve(run)
    events = db.events(header.run_id) if evidence else []
    db.close()
    target = command or (
        _restore_command(header.command, redacted=header.redacted)
        if header.command is not None
        else None
    )
    if not target:
        raise typer.BadParameter(
            f"run {header.run_id} was not recorded through `tracewake record`, so it has no "
            f"command to re-run. Pass the program after the run id."
        )
    code, _, replay = _run_child(header.run_id, target, store, "none", strict_endpoint=strict_endpoint)
    if evidence and replay is not None:
        typer.echo("\n".join(replay_evidence(events, replay.evidence)))
    _echo_replay(replay, header.run_id, store)
    raise typer.Exit(code)


def _show_export_preview(preview: ExportPreview, out: Path | None) -> None:
    counts = preview.event_counts
    typer.echo(f"Export preview · run {preview.run_id} · digest {preview.digest[:12]}")
    events = sum(counts.values())
    event_label = "event" if events == 1 else "events"
    blob_label = "blob" if preview.blob_count == 1 else "blobs"
    typer.echo(f"{events} {event_label} · {preview.blob_count} unique {blob_label}")
    for kind, label in (
        ("model_call", "Model requests and responses"),
        ("tool_call", "Tool arguments and results"),
        ("fs_read", "File reads and checks"),
        ("fs_write", "File writes"),
        ("environment", "Runtime inputs"),
        ("outcome", "Run outcomes"),
    ):
        if counts.get(kind):
            typer.echo(f"  {counts[kind]}  {label}")
    if preview.has_command:
        typer.echo("  Recorded command included")
    total = preview.jsonl_bytes + preview.blob_bytes
    typer.echo(f"{total:,} bytes · {preview.jsonl_bytes:,} JSONL + {preview.blob_bytes:,} blobs")
    if out is not None:
        action = "replace the entire directory" if preview.replaces_existing else "create a directory"
        typer.echo(f"Would {action} at {out}")
    if not preview.redacted:
        typer.echo("Warning: recording redaction was disabled.")
    typer.echo("Request hashes and blobs verified. No known credentials found.")
    typer.echo("No export written.")
    typer.echo("Review the run for sensitive content before sharing.")


@app.command("export")
def export_(
    run: Annotated[str, typer.Argument(help="Run id or cassette name.")],
    out: Annotated[Path | None, typer.Option("--out", "-o", help="Destination directory. Optional with --check.")] = None,
    store: StoreOption = Path(".tracewake"),
    check: Annotated[bool, typer.Option("--check", help="Preview contents and check for export blockers without writing files.")] = False,
) -> None:
    """Export a portable cassette or preview it with --check."""
    if not check and out is None:
        raise typer.BadParameter("provide --out for an export or use --check to preview")
    if check:
        db = Store(store, read_only=True)
        try:
            preview = preview_export(db, run, out)
        finally:
            db.close()
        _show_export_preview(preview, out)
        return
    assert out is not None
    db = Store(store)
    try:
        destination = export_cassette(db, run, out)
        header = read_header(destination)
    finally:
        db.close()
    typer.echo(f"exported {header.event_count} events to {destination} ({header.digest[:12]})")


@app.command("import")
def import_(
    source: Annotated[Path, typer.Argument(help="Cassette directory.")],
    store: StoreOption = Path(".tracewake"),
) -> None:
    """Read a JSONL cassette into the working store."""
    db = Store(store)
    header = import_cassette(source, db)
    db.close()
    typer.echo(f"imported run {header.run_id} as cassette {header.name!r}")


@app.command()
def verify(
    source: Annotated[Path, typer.Argument(help="Cassette directory.")],
) -> None:
    """Check a cassette without changing the local store."""
    validated = _validate_cassette(source)
    typer.echo(
        f"verified {validated.header.event_count} events and {len(validated.blobs)} blobs "
        f"in {source} ({validated.header.digest[:12]})"
    )


@app.command("ls")
def ls(store: StoreOption = Path(".tracewake")) -> None:
    """List recorded runs, newest first."""
    db = Store(store)
    runs = db.runs()
    if not runs:
        typer.echo(f"no runs in {store}")
    for header in runs:
        models = ",".join(m.model_id for m in header.models) or "-"
        typer.echo(f"{header.run_id[:12]}  {header.status:<7}  {models:<24}  {header.name}")
    db.close()


@app.command()
def show(
    run: Annotated[str, typer.Argument(help="Run ID or cassette name.")],
    store: StoreOption = Path(".tracewake"),
    step: Annotated[int | None, typer.Option("--step", min=0, help="Inspect an event and its related tool and file activity.")] = None,
    out: Annotated[Path | None, typer.Option("--out", "-o", help="Write a standalone HTML report.")] = None,
) -> None:
    """List steps in a run. Use --step for details or --out for the full HTML report."""
    db = Store(store)
    try:
        header = db.resolve(run)
        events = db.events(header.run_id)
        if step is None and out is None:
            typer.echo("\n".join(overview(header, events)))
            return
        rows = timeline(header, events, db.blobs, step=step)
    finally:
        db.close()
    if out is not None:
        out.write_text(render_html(rows), encoding="utf-8")
        typer.echo(f"wrote {out}")
        return
    for label, detail in rows:
        typer.echo(f"{label}\n{detail}\n")


StoreBOption = Annotated[
    Path | None,
    typer.Option("--store-b", help="Store holding the second run, if it is not in --store."),
]


def _align_pair(
    db: Store,
    db_b: Store,
    good: str,
    bad: str,
) -> tuple[RunHeader, list[StoredEvent], RunHeader, list[StoredEvent], DiffResult]:
    good_header = db.resolve(good)
    bad_header = db_b.resolve(bad)
    good_events = db.events(good_header.run_id)
    bad_events = db_b.events(bad_header.run_id)

    result = diff_runs(good_events, bad_events)
    return good_header, good_events, bad_header, bad_events, result


@app.command("diff")
def diff_(
    good: Annotated[str, typer.Argument(help="Baseline run id or cassette name.")],
    bad: Annotated[str, typer.Argument(help="Comparison run id or cassette name.")],
    store: StoreOption = Path(".tracewake"),
    store_b: StoreBOption = None,
) -> None:
    """Compare prompts, responses, tool calls, results and file edits across two runs."""
    with ExitStack() as stack:
        db = Store(store)
        stack.callback(db.close)
        db_b = db
        if store_b is not None:
            db_b = Store(store_b)
            stack.callback(db_b.close)
        *_, result = _align_pair(db, db_b, good, bad)
        typer.echo(format_diff(result))


@app.command("view")
def view(
    good: Annotated[str, typer.Argument(help="Baseline run ID or cassette name.")],
    bad: Annotated[str, typer.Argument(help="Comparison run ID or cassette name.")],
    out: Annotated[
        Path, typer.Option("--out", "-o", help="Destination HTML file.")
    ] = Path("tracewake-report.html"),
    store: StoreOption = Path(".tracewake"),
    store_b: StoreBOption = None,
    max_bytes: Annotated[
        int,
        typer.Option("--max-bytes", help="Cap on the embedded comparison data."),
    ] = PAYLOAD_BUDGET,
) -> None:
    """Write a self-contained HTML report comparing two runs."""
    db = Store(store)
    db_b = Store(store_b) if store_b else db
    good_header, good_events, bad_header, bad_events, result = _align_pair(
        db, db_b, good, bad
    )
    payload = write_report(
        out,
        good_header,
        good_events,
        bad_header,
        bad_events,
        result,
        blobs=db.blobs,
        blobs_b=db_b.blobs,
        store_path=str(store),
        store_path_b=str(store_b) if store_b else None,
        budget=max_bytes,
    )
    if db_b is not db:
        db_b.close()
    db.close()

    size = out.stat().st_size
    typer.echo(f"wrote {out} ({size / 1e6:.2f} MB)")
    clipped = payload["truncation"]["blocks"]
    if clipped:
        typer.echo(
            f"clipped {clipped} context blocks to stay under the "
            f"{max_bytes / 1e6:.2f} MB embedded payload cap; full text is in {store}"
        )


def main() -> None:
    # A traceback is not a user interface. Tracewake raises these to say what failed
    # and what to do about it, so the CLI prints the message and nothing else.
    try:
        app()
    except (KeyError, ValueError, TracewakeError) as exc:
        message = exc.args[0] if exc.args else str(exc)
        if not isinstance(message, str) or len(message) < 12:
            message = f"{type(exc).__name__}: {message!r}"
        typer.echo(f"tracewake: {message}", err=True)
        sys.exit(1)
