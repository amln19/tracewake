"""Hosted analyses of a bundle against the same analyses run locally.

The worker reaches Tracewake through the Python APIs, so these tests replace only
the control plane and the object store: the semantics under test are the ones
the CLI uses.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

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
    worker,
)
from tracewake.align import diff_runs
from tracewake.bundle import build_bundle, validate_bundle
from tracewake.cassette import export_cassette
from tracewake.contracts import REQUIRED_PROFILE
from tracewake.timeline import render_html, timeline
from tracewake.worker import UnsupportedAnalysis, WorkerClient, run_once

JOB_ID = "00000000-0000-4000-8000-000000000002"
WORKER_ID = "00000000-0000-4000-8000-000000000001"
RUN_IDS = ("018f7f28-df62-7bc4-9f45-6e6c32a19484", "018f7f28-df62-7bc4-9f45-6e6c32a19488")


def _record(store: Path, *, second_tool: str) -> str:
    turn = 0
    script = [
        ("Reading the helper.", "read_file", {"path": "a.py"}, "file contents " * 40, Usage(input_tokens=100, output_tokens=10)),
        ("Changing it.", second_tool, {"path": "a.py"}, "done", Usage(input_tokens=250, output_tokens=20)),
    ]

    def create(model_id: str, messages: list[Message], params: DecodeParams) -> ModelResponse:
        nonlocal turn
        reasoning, tool, args, _, usage = script[turn]
        response = ModelResponse(
            text=reasoning,
            tool_calls=[ToolCallRequest(id=f"t{turn}", name=tool, args=args, batch_index=0)],
            finish_reason="tool_use",
            usage=usage,
        )
        turn += 1
        return response

    def dispatch(name: str, args: dict) -> ToolOutcome:
        for _, tool, tool_args, content, _ in script:
            if tool == name and tool_args == args:
                return ToolOutcome(content=content)
        raise AssertionError(f"unexpected tool {name} {args}")

    with tracewake.record(second_tool, store=store, task_id="win-off_by_one-1") as rec:
        model = rec.model(provider="acme", model_id="acme-1", create_fn=create)
        tools = rec.tools(dispatch_fn=dispatch)
        messages = [
            Message(role="system", content="sys " * 20, provenance="system_prompt"),
            Message(role="user", content="fix the bug", provenance="task_issue"),
        ]
        for _ in script:
            call = model.create(messages=messages)
            messages.append(Message(role="assistant", content=call.response.text, provenance="assistant_reasoning"))
            for request in call.response.tool_calls:
                outcome = tools.call(call.call_id, request)
                messages.append(
                    Message(role="tool", content=outcome.content, tool_call_id=request.id, provenance="tool_output")
                )
        rec.outcome(status="ok")
        return rec.run_id


class Recorded:
    """One recorded run, its local store view, and its deterministic bundle."""

    def __init__(self, root: Path, name: str, second_tool: str) -> None:
        self.store_path = root / f"store-{name}"
        self.run_id = _record(self.store_path, second_tool=second_tool)
        store = Store(self.store_path)
        try:
            self.header = store.run(self.run_id)
            self.events = store.events(self.run_id)
            cassette = export_cassette(store, self.run_id, root / f"cassette-{name}")
        finally:
            store.close()
        self.path = build_bundle(cassette, root / f"{name}.tracewake")
        self.raw = self.path.read_bytes()
        self.digest = hashlib.sha256(self.raw).hexdigest()
        self.validated = validate_bundle(self.path)


class FakeControlPlane(WorkerClient):
    """Answers the worker protocol without a control plane or object store."""

    def __init__(self, inputs: dict[str, bytes]) -> None:
        super().__init__("http://worker.invalid", WORKER_ID, "token")
        self.inputs = inputs
        self.declarations: list[dict[str, Any]] = []
        self.completions: list[dict[str, Any]] = []
        self.failures: list[dict[str, Any]] = []
        self.progress: list[dict[str, Any]] = []
        self.acked = False

    def request(self, method: str, path: str, **kwargs):  # type: ignore[no-untyped-def]
        if path.endswith("/ack"):
            self.acked = True
        return 204, b""

    def json(self, method: str, path: str, value: Any = None, **kwargs):  # type: ignore[no-untyped-def]
        if path.endswith("/artifacts"):
            self.declarations.append(value)
            key = f"workspaces/w/jobs/{JOB_ID}/attempts/1/{value['kind']}"
            return {
                "protocol_version": 1,
                "object_key": key,
                "upload_url": f"memory:{key}",
                "upload_method": "PUT",
                "upload_headers": {},
                "required_digest": value["digest"],
                "required_size": value["size"],
            }
        if "/inputs/" in path:
            artifact = path.rsplit("/", 1)[1]
            raw = self.inputs[artifact]
            return {
                "protocol_version": 1,
                "artifact_id": artifact,
                "object_key": f"workspaces/w/runs/{artifact}/bundle.tar",
                "object_version": "version-1",
                "download_url": f"memory:input:{artifact}",
                "digest": hashlib.sha256(raw).hexdigest(),
                "size": len(raw),
                "media_type": "application/x-tar",
            }
        if path.endswith("/progress"):
            self.progress.append(value)
        if path.endswith("/complete"):
            self.completions.append(value)
        if path.endswith("/fail"):
            self.failures.append(value)
        return None


@pytest.fixture
def objects(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    stored: dict[str, bytes] = {}

    def fetch(url: str) -> bytes:
        return stored[url]

    def store(grant: dict[str, Any], data: bytes) -> str:
        stored[grant["upload_url"]] = data
        return hashlib.sha256(data).hexdigest()

    monkeypatch.setattr(worker, "_fetch_object", fetch)
    monkeypatch.setattr(worker, "_store_object", store)
    return stored


@pytest.fixture
def good(tmp_path: Path) -> Recorded:
    return Recorded(tmp_path, "good", "edit_file")


@pytest.fixture
def bad(tmp_path: Path) -> Recorded:
    return Recorded(tmp_path, "bad", "delete_file")


def claim_for(operation: str, runs: list[Recorded], *, profile: str | None = None) -> dict[str, Any]:
    return {
        "job_id": JOB_ID,
        "attempt_number": 1,
        "attempt_token": "attempt",
        "lease_expires_at": "2026-08-06T12:01:00Z",
        "operation": operation,
        "profile": profile if profile is not None else REQUIRED_PROFILE.get(operation),
        "input_artifacts": [
            {
                "artifact_id": RUN_IDS[index],
                "object_key": f"workspaces/w/runs/{RUN_IDS[index]}/bundle.tar",
                "object_version": "version-1",
                "digest": run.digest,
                "size": len(run.raw),
                "media_type": "application/x-tar",
            }
            for index, run in enumerate(runs)
        ],
    }


def deploy(objects: dict[str, bytes], runs: list[Recorded]) -> FakeControlPlane:
    for index, run in enumerate(runs):
        objects[f"memory:input:{RUN_IDS[index]}"] = run.raw
    return FakeControlPlane({RUN_IDS[index]: run.raw for index, run in enumerate(runs)})


def companion(client: FakeControlPlane, objects: dict[str, bytes], output: dict[str, Any]) -> bytes:
    reference = output["companions"][0]
    return objects[f"memory:{reference['object_key']}"]


def result_of(output: dict[str, Any]) -> dict[str, Any]:
    return output["envelope"]["result"]


def test_hosted_timeline_matches_local_html(tmp_path: Path, objects, good: Recorded) -> None:
    client = deploy(objects, [good])
    output = worker._show(client, claim_for("show", [good]), tmp_path)
    local = timeline(good.header, good.events, worker._BundleBlobs(good.validated.blobs))
    assert companion(client, objects, output) == render_html(local).encode()
    assert result_of(output)["event_count"] == len(good.events)


def test_hosted_diff_matches_a_local_comparison(tmp_path: Path, objects, good: Recorded, bad: Recorded) -> None:
    client = deploy(objects, [good, bad])
    output = worker._diff(client, claim_for("diff", [good, bad]), tmp_path)

    local = diff_runs(good.events, bad.events)
    result = result_of(output)
    assert result["score"] == local.score
    assert result["good_step_count"] == len(local.good_steps)
    assert result["bad_step_count"] == len(local.bad_steps)
    assert [col["agree"] for col in result["alignment"]] == [True, False]
    html = companion(client, objects, output).decode("utf-8")
    assert html.startswith("<!DOCTYPE html>")
    assert "http://" not in html and "https://" not in html


@pytest.mark.parametrize("operation", ["validate", "diff", "show"])
@pytest.mark.parametrize(
    "field,expected_error",
    [("digest", "declared upload digest"), ("size", "expected")],
)
def test_every_hosted_operation_rejects_mismatched_input(
    tmp_path: Path,
    objects,
    good: Recorded,
    bad: Recorded,
    operation: str,
    field: str,
    expected_error: str,
) -> None:
    runs = [good, bad] if operation == "diff" else [good]
    claim = claim_for(operation, runs)
    if field == "digest":
        claim["input_artifacts"][0][field] = "0" * 64
    else:
        claim["input_artifacts"][0][field] += 1

    handler = {
        "validate": worker._validate,
        "diff": worker._diff,
        "show": worker._show,
    }[operation]
    with pytest.raises(ValueError, match=expected_error):
        handler(deploy(objects, runs), claim, tmp_path)


@pytest.mark.parametrize("operation", ["diff", "show"])
def test_analyses_are_deterministic_from_normalized_inputs(
    tmp_path: Path, objects, good: Recorded, bad: Recorded, operation: str
) -> None:
    runs = [good, bad] if operation == "diff" else [good]
    handler = {
        "diff": worker._diff,
        "show": worker._show,
    }[operation]
    client = deploy(objects, runs)
    for name in ("first", "second"):
        (tmp_path / name).mkdir()

    first = handler(client, claim_for(operation, runs), tmp_path / "first")
    second = handler(client, claim_for(operation, runs), tmp_path / "second")

    assert first["companions"][0]["digest"] == second["companions"][0]["digest"]
    assert companion(client, objects, first) == companion(client, objects, second)
    stable = {"analysis_profile", "inputs", "tracewake_version", "worker_build"}
    for value in (first, second):
        result = result_of(value)
        result.pop("artifact", None)
        result.pop("html", None)
        result["provenance"] = {k: v for k, v in result["provenance"].items() if k in stable}
    assert result_of(first) == result_of(second)


@pytest.mark.parametrize(
    "operation,profile",
    [
        ("diff", "unsupported-profile"),
        ("diff", None),
        ("show", "align-v1"),
        ("diff", "timeline-v1"),
        ("show", None),
        ("verify", None),
    ],
)
def test_unsupported_analysis_profiles_are_rejected(operation: str, profile: str | None) -> None:
    with pytest.raises(UnsupportedAnalysis):
        worker._operation({"operation": operation, "profile": profile})


def _run_claim(claim: dict[str, Any], inputs: dict[str, bytes]) -> FakeControlPlane:
    class Claiming(FakeControlPlane):
        def json(self, method: str, path: str, value: Any = None, **kwargs):  # type: ignore[no-untyped-def]
            if path.endswith("/claims"):
                return claim
            return super().json(method, path, value, **kwargs)

    client = Claiming(inputs)

    class Source:
        def next(self):
            return worker.Delivery(
                notification={"protocol_version": 1, "job_id": JOB_ID, "job_version": 1, "operation": claim["operation"]},
                acknowledge=lambda: setattr(client, "acked", True),
                extend_visibility=lambda _seconds: None,
            )

    assert run_once(client, Source())
    return client


def test_an_unsupported_profile_fails_permanently(objects, good: Recorded, bad: Recorded) -> None:
    claim = claim_for("diff", [good, bad], profile="unsupported-profile")
    client = _run_claim(claim, deploy(objects, [good, bad]).inputs)
    assert client.acked
    assert client.completions == []
    assert client.failures == [
        {
            "schema_version": 1,
            "code": "unsupported_version",
            "message": "requested analysis is not supported by this worker",
            "retryable": False,
        }
    ]


@pytest.mark.parametrize(
    ("error", "code", "retryable"),
    [
        (ValueError("invalid bundle"), "invalid_bundle", False),
        (OSError("object store unavailable"), "internal", True),
        (worker.LeaseLost("expired"), None, False),
    ],
)
def test_post_claim_failures_respect_lease_and_retry_policy(
    objects, good: Recorded, monkeypatch: pytest.MonkeyPatch,
    error: Exception, code: str | None, retryable: bool,
) -> None:
    def fail_download(url: str) -> bytes:
        raise error

    monkeypatch.setattr(worker, "_fetch_object", fail_download)
    client = _run_claim(claim_for("validate", [good]), deploy(objects, [good]).inputs)
    assert client.completions == []
    assert client.declarations == []
    if code is None:
        assert not client.acked
        assert client.failures == []
    else:
        assert client.acked
        (failure,) = client.failures
        assert failure["code"] == code
        assert failure["retryable"] is retryable


def test_an_oversized_output_is_refused_before_upload(objects, good: Recorded, monkeypatch: pytest.MonkeyPatch) -> None:
    client = deploy(objects, [good])
    monkeypatch.setattr(worker, "MAX_ARTIFACT_BYTES", 8)
    with pytest.raises(ValueError, match="limit is 8"):
        worker._upload(client, claim_for("show", [good]), "timeline_json", b"x" * 9, "application/json")
    assert client.declarations == []
