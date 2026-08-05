from __future__ import annotations

import argparse
import gzip
import json
import tempfile
from pathlib import Path

from tracewake.bundle import build_bundle
from tracewake.cassette import CassetteHeader, _line
from tracewake.contracts import (
    AlignmentColumn,
    ArtifactCommit,
    ArtifactRef,
    Claim,
    ClaimRequest,
    DiffResult,
    Failure,
    FailureCode,
    Heartbeat,
    JobNotification,
    Progress,
    PublicJobRequest,
    ResultEnvelope,
    ResultProvenance,
    RunProvenance,
    TimelineResult,
    UploadDeclaration,
    ValidationResult,
)
from tracewake.events import (
    BlobRef,
    EventMeta,
    OutcomeEvent,
    StoredEvent,
    run_digest,
    sha256_hex,
)

RUN_ID = "018f7f28-df62-7bc4-9f45-6e6c32a19484"
JOB_ID = "018f7f28-df62-7bc4-9f45-6e6c32a19485"
WORKER_ID = "018f7f28-df62-7bc4-9f45-6e6c32a19486"
ARTIFACT_ID = "018f7f28-df62-7bc4-9f45-6e6c32a19487"
SECOND_RUN_ID = "018f7f28-df62-7bc4-9f45-6e6c32a19488"
COMPANION_ID = "018f7f28-df62-7bc4-9f45-6e6c32a19489"
NOW = "2026-08-06T12:00:00Z"
TRACEPARENT = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"


def _json(value: object) -> bytes:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return (
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    ).encode("utf-8")


def _run_provenance(run_id: str, bundle_digest: str, logical_digest: str) -> RunProvenance:
    return RunProvenance(
        run_id=run_id,
        logical_run_digest=logical_digest,
        bundle_digest=bundle_digest,
        bundle_object_key=f"workspaces/w/runs/{run_id}/bundle",
        bundle_object_version="version-1",
        event_schema_version=1,
        cassette_format_version=1,
        bundle_format_version=1,
    )


def _provenance(
    bundle_digest: str, logical_digest: str, *, profile: str = "bundle-validation-v1", inputs: int = 1
) -> ResultProvenance:
    identities = [RUN_ID, SECOND_RUN_ID][:inputs]
    return ResultProvenance(
        inputs=[_run_provenance(run, bundle_digest, logical_digest) for run in identities],
        analysis_profile=profile,
        tracewake_version="0.1.0",
        worker_build="fixture-build",
        produced_at=NOW,
    )


def _fixed_bundle(root: Path) -> tuple[bytes, str, str]:
    cassette = root / "cassette"
    blob = b"fixed bundle blob\n"
    blob_digest = sha256_hex(blob)
    event = StoredEvent(
        run_id=RUN_ID,
        seq=0,
        event=OutcomeEvent(
            meta=EventMeta(recorded_at=1_700_000_000.0),
            status="ok",
            patch=BlobRef(digest=blob_digest, size=len(blob)),
        ),
    )
    logical = run_digest([event])
    header = CassetteHeader(
        tracewake_version="0.1.0",
        schema_version=1,
        run_id=RUN_ID,
        name="contract-fixture",
        recorded_at=1_700_000_000.0,
        finished_at=1_700_000_001.0,
        status="ok",
        models=[],
        event_count=1,
        digest=logical,
    )
    cassette.mkdir()
    (cassette / "cassette.jsonl").write_text(
        header.model_dump_json() + "\n" + _line(event) + "\n", encoding="utf-8"
    )
    blob_path = cassette / "blobs" / blob_digest[:2] / blob_digest[2:4] / blob_digest
    blob_path.parent.mkdir(parents=True)
    blob_path.write_bytes(blob)
    bundle = build_bundle(cassette, root / "bundle-v1.tar").read_bytes()
    return bundle, sha256_hex(bundle), logical


def fixture_bytes() -> tuple[dict[str, bytes], list[dict[str, object]]]:
    with tempfile.TemporaryDirectory() as temporary:
        bundle, bundle_digest, logical_digest = _fixed_bundle(Path(temporary))

    artifact = ArtifactRef(
        artifact_id=ARTIFACT_ID,
        object_key=f"workspaces/w/jobs/{JOB_ID}/attempts/1/result.json",
        object_version="version-1",
        digest="4" * 64,
        size=123,
        media_type="application/json",
        schema_name="validation-result",
        schema_version=1,
    )

    def companion(kind: str, media_type: str) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=COMPANION_ID,
            object_key=f"workspaces/w/jobs/{JOB_ID}/attempts/1/{kind}",
            object_version="version-1",
            digest="5" * 64,
            size=4096,
            media_type=media_type,
        )

    notification = JobNotification(
        protocol_version=1,
        job_id=JOB_ID,
        job_version=1,
        operation="validate",
    )
    accepted: dict[str, tuple[str, bytes]] = {
        "accepted/artifact-commit-validation.json": (
            "artifact-commit",
            _json(
                ArtifactCommit(
                    protocol_version=1,
                    attempt_number=1,
                    artifact_id=ARTIFACT_ID,
                    kind="validation_json",
                    object_key=f"workspaces/w/jobs/{JOB_ID}/attempts/1/validation_json",
                    object_version="version-1",
                    digest="6" * 64,
                    size=123,
                    media_type="application/json",
                    schema_name="result-envelope",
                    schema_version=1,
                    logical_run_digest=logical_digest,
                    bundle_digest=bundle_digest,
                    event_count=1,
                    bundle_format_version=1,
                    cassette_format_version=1,
                    event_schema_version=1,
                    companions=[],
                )
            ),
        ),
        "accepted/artifact-commit-show.json": (
            "artifact-commit",
            _json(
                ArtifactCommit(
                    protocol_version=1,
                    attempt_number=1,
                    artifact_id=ARTIFACT_ID,
                    kind="timeline_json",
                    object_key=f"workspaces/w/jobs/{JOB_ID}/attempts/1/timeline_json",
                    object_version="version-1",
                    digest="6" * 64,
                    size=123,
                    media_type="application/json",
                    schema_name="result-envelope",
                    schema_version=1,
                    logical_run_digest="",
                    bundle_digest="",
                    event_count=0,
                    bundle_format_version=0,
                    cassette_format_version=0,
                    event_schema_version=0,
                    companions=[
                        {
                            **companion("timeline_html", "text/html; charset=utf-8").model_dump(
                                mode="json"
                            ),
                            "kind": "timeline_html",
                        }
                    ],
                )
            ),
        ),
        "accepted/bundle-v1.tar": ("bundle", bundle),
        "accepted/heartbeat.json": (
            "heartbeat",
            _json(Heartbeat(protocol_version=1, attempt_number=1, observed_lease_expires_at=NOW)),
        ),
        "accepted/failure.json": (
            "failure",
            _json(
                Failure(
                    schema_version=1,
                    code=FailureCode.INVALID_BUNDLE,
                    message="manifest digest mismatch",
                    retryable=False,
                )
            ),
        ),
        "accepted/failure-retry-exhausted.json": (
            "failure",
            _json(
                Failure(
                    schema_version=1,
                    code=FailureCode.RETRY_EXHAUSTED,
                    message="retry limit reached",
                    retryable=False,
                )
            ),
        ),
        "accepted/job-notification.json": ("job-notification", _json(notification)),
        "accepted/job-notification-show.json": (
            "job-notification",
            _json(
                JobNotification(
                    protocol_version=1,
                    job_id=JOB_ID,
                    job_version=1,
                    operation="show",
                    traceparent=None,
                )
            ),
        ),
        "accepted/job-notification-traced.json": (
            "job-notification",
            _json(notification.model_copy(update={"traceparent": TRACEPARENT})),
        ),
        "accepted/claim-request.json": (
            "claim-request",
            _json(
                ClaimRequest(
                    protocol_version=1,
                    notification=notification,
                    worker_id=WORKER_ID,
                )
            ),
        ),
        "accepted/claim.json": (
            "claim",
            _json(
                Claim(
                    protocol_version=1,
                    job_id=JOB_ID,
                    attempt_number=1,
                    attempt_token="a" * 43,
                    lease_expires_at="2026-08-06T12:01:00Z",
                    input_artifacts=[artifact],
                    operation="validate",
                )
            ),
        ),
        "accepted/progress.json": (
            "progress",
            _json(
                Progress(
                    protocol_version=1,
                    attempt_number=1,
                    sequence=1,
                    stage="validating",
                    message="validating bundle",
                )
            ),
        ),
        "accepted/progress-unicode-limit.json": (
            "progress",
            _json(Progress(
                protocol_version=1, attempt_number=1, sequence=1,
                stage="validating", message="é" * 512,
            )),
        ),
        "accepted/public-job-request.json": (
            "public-job-request",
            _json(
                PublicJobRequest(
                    operation="diff",
                    run_ids=[RUN_ID, SECOND_RUN_ID],
                    profile="align-v1",
                )
            ),
        ),
        "accepted/result-envelope.json": (
            "result-envelope",
            _json(
                ResultEnvelope(
                    protocol_version=1,
                    status="succeeded",
                    result=ValidationResult(
                        schema_version=1,
                        valid=True,
                        run_id=RUN_ID,
                        event_count=1,
                        logical_run_digest=logical_digest,
                        bundle_digest=bundle_digest,
                        provenance=_provenance(bundle_digest, logical_digest),
                    ),
                )
            ),
        ),
        "accepted/result-envelope-diff.json": (
            "result-envelope",
            _json(
                ResultEnvelope(
                    protocol_version=1,
                    status="succeeded",
                    result=DiffResult(
                        schema_version=1,
                        profile="align-v1",
                        score=0.75,
                        good_step_count=3,
                        bad_step_count=3,
                        alignment=[
                            AlignmentColumn(agree=True, good_index=0, bad_index=0, similarity=1.0),
                            AlignmentColumn(agree=False, good_index=1, bad_index=None, similarity=None),
                        ],
                        provenance=_provenance(
                            bundle_digest, logical_digest, profile="align-v1", inputs=2
                        ),
                        html=companion("diff_html", "text/html; charset=utf-8"),
                    ),
                )
            ),
        ),
        "accepted/result-envelope-show.json": (
            "result-envelope",
            _json(
                ResultEnvelope(
                    protocol_version=1,
                    status="succeeded",
                    result=TimelineResult(
                        schema_version=1,
                        profile="timeline-v1",
                        event_count=1,
                        provenance=_provenance(
                            bundle_digest, logical_digest, profile="timeline-v1"
                        ),
                        html=companion("timeline_html", "text/html; charset=utf-8"),
                    ),
                )
            ),
        ),
        "accepted/public-job-request-show.json": (
            "public-job-request",
            _json(
                PublicJobRequest(
                    operation="show",
                    run_ids=[RUN_ID],
                    profile="timeline-v1",
                )
            ),
        ),
        "accepted/upload-declaration.json": (
            "upload-declaration",
            _json(
                UploadDeclaration(
                    bundle_format_version=1,
                    bundle_digest=bundle_digest,
                    bundle_size=len(bundle),
                )
            ),
        ),
    }
    show_commit = json.loads(accepted["accepted/artifact-commit-show.json"][1])
    diff_envelope = json.loads(accepted["accepted/result-envelope-diff.json"][1])
    show_envelope = json.loads(accepted["accepted/result-envelope-show.json"][1])
    rejected: dict[str, tuple[str, str, bytes]] = {
        "rejected/artifact-commit-missing-event-count.json": (
            "artifact-commit", "invalid_message",
            _json({key: value for key, value in show_commit.items() if key != "event_count"}),
        ),
        "rejected/artifact-commit-oversized-companion.json": (
            "artifact-commit", "invalid_message",
            _json({**show_commit, "companions": [{**show_commit["companions"][0], "size": 64 * 1024 * 1024 + 1}]}),
        ),
        "rejected/heartbeat-missing-expiry.json": (
            "heartbeat", "invalid_message",
            _json({"protocol_version": 1, "attempt_number": 1}),
        ),
        "rejected/heartbeat-numeric-expiry.json": (
            "heartbeat", "invalid_message",
            _json({"protocol_version": 1, "attempt_number": 1, "observed_lease_expires_at": 1_700_000_000}),
        ),
        "rejected/failure-string-retryable.json": (
            "failure", "invalid_message",
            _json({"schema_version": 1, "code": "invalid_bundle", "message": "invalid", "retryable": "false"}),
        ),
        "rejected/failure-boolean-version.json": (
            "failure", "invalid_message",
            _json({"schema_version": True, "code": "invalid_bundle", "message": "invalid", "retryable": False}),
        ),
        "rejected/result-missing-score.json": (
            "result-envelope", "invalid_message",
            _json({
                **diff_envelope,
                "result": {key: value for key, value in diff_envelope["result"].items() if key != "score"},
            }),
        ),
        "rejected/result-empty-column.json": (
            "result-envelope", "invalid_message",
            _json({
                **diff_envelope,
                "result": {
                    **diff_envelope["result"],
                    "alignment": [{"agree": False, "good_index": None, "bad_index": None}],
                },
            }),
        ),
        "rejected/result-invalid-produced-at.json": (
            "result-envelope", "invalid_message",
            _json({
                **show_envelope,
                "result": {
                    **show_envelope["result"],
                    "provenance": {**show_envelope["result"]["provenance"], "produced_at": "tomorrow"},
                },
            }),
        ),
        "rejected/result-mismatched-profile.json": (
            "result-envelope", "invalid_message",
            _json({
                **show_envelope,
                "result": {
                    **show_envelope["result"],
                    "provenance": {**show_envelope["result"]["provenance"], "analysis_profile": "align-v1"},
                },
            }),
        ),
        "rejected/upload-unknown-version.json": (
            "upload-declaration", "unsupported_version",
            _json({"bundle_format_version": 2, "bundle_digest": bundle_digest, "bundle_size": len(bundle)}),
        ),
        "rejected/upload-string-size.json": (
            "upload-declaration", "invalid_message",
            _json({"bundle_format_version": 1, "bundle_digest": bundle_digest, "bundle_size": "0"}),
        ),
        "rejected/artifact-commit-wrong-companion.json": (
            "artifact-commit",
            "invalid_message",
            _json(
                {
                    "protocol_version": 1,
                    "attempt_number": 1,
                    "artifact_id": ARTIFACT_ID,
                    "kind": "timeline_json",
                    "object_key": f"workspaces/w/jobs/{JOB_ID}/attempts/1/timeline_json",
                    "object_version": "version-1",
                    "digest": "6" * 64,
                    "size": 123,
                    "media_type": "application/json",
                    "schema_name": "result-envelope",
                    "schema_version": 1,
                    "logical_run_digest": "",
                    "bundle_digest": "",
                    "event_count": 0,
                    "bundle_format_version": 0,
                    "cassette_format_version": 0,
                    "event_schema_version": 0,
                    "companions": [
                        {
                            **companion("diff_html", "text/html; charset=utf-8").model_dump(
                                mode="json"
                            ),
                            "kind": "diff_html",
                        }
                    ],
                }
            ),
        ),
        "rejected/compressed-bundle-v1.tar.gz": (
            "bundle",
            "invalid_archive",
            gzip.compress(bundle, mtime=0),
        ),
        "rejected/bundle-extra-padding.tar": ("bundle", "invalid_archive", bundle + bytes(512)),
        "rejected/bundle-noncanonical-manifest.tar": (
            "bundle", "invalid_archive",
            # Preserve the member length while removing the manifest's required LF.
            bundle.replace(b'"run_id":"' + RUN_ID.encode() + b'"}\n', b'"run_id":"' + RUN_ID.encode() + b'"} ', 1),
        ),
        "rejected/claim-invalid-expiry.json": (
            "claim", "invalid_message",
            _json({**json.loads(accepted["accepted/claim.json"][1]), "lease_expires_at": "tomorrow"}),
        ),
        "rejected/claim-incomplete-schema.json": (
            "claim", "invalid_message",
            _json({
                **json.loads(accepted["accepted/claim.json"][1]),
                "input_artifacts": [{**artifact.model_dump(mode="json"), "schema_version": None}],
            }),
        ),
        "rejected/claim-diff-one-input.json": (
            "claim", "invalid_message",
            _json({**json.loads(accepted["accepted/claim.json"][1]), "operation": "diff", "profile": "align-v1"}),
        ),
        "rejected/failure-missing-retryable.json": (
            "failure", "invalid_message",
            _json({"schema_version": 1, "code": "invalid_bundle", "message": "missing retry policy"}),
        ),
        "rejected/failure-extra-field.json": (
            "failure",
            "invalid_message",
            _json(
                {
                    "schema_version": 1,
                    "code": "invalid_bundle",
                    "message": "invalid",
                    "retryable": False,
                    "secret": "unexpected",
                }
            ),
        ),
        "rejected/job-notification-bad-traceparent.json": (
            "job-notification",
            "invalid_message",
            _json(
                {
                    "protocol_version": 1,
                    "job_id": JOB_ID,
                    "job_version": 1,
                    "operation": "validate",
                    "traceparent": "01-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
                }
            ),
        ),
        "rejected/progress-unknown-version.json": (
            "progress",
            "unsupported_version",
            _json(
                {
                    "protocol_version": 2,
                    "attempt_number": 1,
                    "sequence": 1,
                    "stage": "validating",
                    "message": "invalid version",
                }
            ),
        ),
        "rejected/public-job-duplicate-run.json": (
            "public-job-request",
            "invalid_request",
            _json(
                {
                    "operation": "diff",
                    "run_ids": [RUN_ID, RUN_ID],
                    "profile": "align-v1",
                }
            ),
        ),
        "rejected/public-job-duplicate-run-case.json": (
            "public-job-request", "invalid_request",
            _json({"operation": "diff", "run_ids": [RUN_ID, RUN_ID.upper()], "profile": "align-v1"}),
        ),
        "rejected/public-job-show-two-runs.json": (
            "public-job-request",
            "invalid_request",
            _json(
                {
                    "operation": "show",
                    "run_ids": [RUN_ID, SECOND_RUN_ID],
                    "profile": "timeline-v1",
                }
            ),
        ),
        "rejected/public-job-show-wrong-profile.json": (
            "public-job-request",
            "invalid_request",
            _json(
                {
                    "operation": "show",
                    "run_ids": [RUN_ID],
                    "profile": "align-v1",
                }
            ),
        ),
        "rejected/result-conflicting-outcomes.json": (
            "result-envelope",
            "invalid_message",
            _json(
                {
                    "protocol_version": 1,
                    "status": "failed",
                    "result": {
                        "kind": "validation",
                        "schema_version": 1,
                        "valid": True,
                        "run_id": RUN_ID,
                        "event_count": 1,
                        "logical_run_digest": logical_digest,
                        "bundle_digest": bundle_digest,
                        "provenance": _provenance(
                            bundle_digest, logical_digest
                        ).model_dump(mode="json"),
                    },
                    "failure": {
                        "schema_version": 1,
                        "code": "invalid_bundle",
                        "message": "conflict",
                        "retryable": False,
                    },
                }
            ),
        ),
        "rejected/result-negative-index.json": (
            "result-envelope", "invalid_message",
            _json({
                "protocol_version": 1, "status": "succeeded",
                "result": {
                    **diff_envelope["result"],
                    "alignment": [{"agree": False, "good_index": -1, "bad_index": 0}],
                },
            }),
        ),
        "rejected/result-unknown-kind.json": (
            "result-envelope",
            "invalid_message",
            _json({"protocol_version": 1, "status": "succeeded", "result": {"kind": "unknown"}}),
        ),
        "rejected/result-show-without-html.json": (
            "result-envelope",
            "invalid_message",
            _json(
                {
                    "protocol_version": 1,
                    "status": "succeeded",
                    "result": {
                        "kind": "show",
                        "profile": "timeline-v1",
                        "schema_version": 1,
                        "event_count": 4,
                        "provenance": _provenance(
                            bundle_digest, logical_digest, profile="timeline-v1"
                        ).model_dump(mode="json"),
                    },
                }
            ),
        ),
        "rejected/upload-missing-size.json": (
            "upload-declaration", "invalid_message",
            _json({"bundle_format_version": 1, "bundle_digest": bundle_digest}),
        ),
        "rejected/upload-invalid-digest.json": (
            "upload-declaration",
            "invalid_digest",
            _json(
                {
                    "bundle_format_version": 1,
                    "bundle_digest": "not-a-digest",
                    "bundle_size": len(bundle),
                }
            ),
        ),
    }
    files = {path: data for path, (_, data) in accepted.items()}
    files.update({path: data for path, (_, _, data) in rejected.items()})
    manifest: list[dict[str, object]] = []
    for path, (validator, data) in sorted(accepted.items()):
        manifest.append(
            {
                "path": path,
                "validator": validator,
                "accepted": True,
                "error_code": None,
                "sha256": sha256_hex(data),
            }
        )
    for path, (validator, error, data) in sorted(rejected.items()):
        manifest.append(
            {
                "path": path,
                "validator": validator,
                "accepted": False,
                "error_code": error,
                "sha256": sha256_hex(data),
            }
        )
    files["manifest.json"] = _json({"fixture_version": 1, "fixtures": manifest})
    return files, manifest


def write_fixtures(root: Path, *, check: bool) -> None:
    expected, _ = fixture_bytes()
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise SystemExit(f"expected a fixture directory at {root}")
    actual = {}
    for path in root.rglob("*"):
        relative = path.relative_to(root).as_posix()
        if path.is_symlink() or (not path.is_dir() and relative not in expected):
            raise SystemExit(f"unexpected entry in fixture directory: {path}")
        if path.is_file():
            actual[relative] = path.read_bytes()
    if check:
        if actual != expected:
            raise SystemExit(f"generated fixtures differ from committed files in {root}")
        return
    for relative, data in expected.items():
        if actual.get(relative) == data:
            continue
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate shared Tracewake contract fixtures")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    write_fixtures(args.output, check=args.check)


if __name__ == "__main__":
    main()
