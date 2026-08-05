from __future__ import annotations

import argparse
import json
import re
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Final, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StringConstraints,
    model_validator,
)

CONTRACT_SCHEMA_VERSION: Final = 1
WORKER_PROTOCOL_VERSION: Final = 1


def _integer_version(value: object) -> object:
    # Literal[1] alone also accepts True and 1.0.
    if type(value) is not int:
        raise ValueError("version must be a JSON integer")
    return value


# PEP 586 excludes named constants from Literal, but Pydantic uses their values.
SchemaVersion = Annotated[Literal[CONTRACT_SCHEMA_VERSION], BeforeValidator(_integer_version)]  # type: ignore[valid-type]
ProtocolVersion = Annotated[Literal[WORKER_PROTOCOL_VERSION], BeforeValidator(_integer_version)]  # type: ignore[valid-type]

Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
TraceParent = Annotated[str, StringConstraints(pattern=r"^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$")]
ObjectKey = Annotated[str, StringConstraints(min_length=1, max_length=512)]
BoundedMessage = Annotated[str, StringConstraints(min_length=1, max_length=512)]


def _timestamp(value: object) -> object:
    # AwareDatetime also accepts Unix timestamps, which the wire format excludes.
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})",
        value,
    ):
        raise ValueError("timestamp must be RFC 3339 with an offset")
    return value


Timestamp = Annotated[AwareDatetime, BeforeValidator(_timestamp)]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FailureCode(StrEnum):
    INVALID_BUNDLE = "invalid_bundle"
    UNSUPPORTED_VERSION = "unsupported_version"
    INVALID_RESULT = "invalid_result"
    UNAUTHORIZED_INPUT = "unauthorized_input"
    CANCELLED = "cancelled"
    LEASE_LOST = "lease_lost"
    ARTIFACT_COMMIT_FAILED = "artifact_commit_failed"
    TRANSIENT_DEPENDENCY = "transient_dependency"
    INTERNAL = "internal"
    RETRY_EXHAUSTED = "retry_exhausted"


class Failure(ContractModel):
    schema_version: SchemaVersion
    code: FailureCode
    message: BoundedMessage
    retryable: StrictBool


class ArtifactRef(ContractModel):
    artifact_id: UUID
    object_key: ObjectKey
    object_version: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    digest: Digest
    size: StrictInt = Field(ge=0)
    media_type: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    schema_name: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    schema_version: StrictInt | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _schema_identity(self) -> ArtifactRef:
        if (self.schema_name is None) != (self.schema_version is None):
            raise ValueError("schema name and version must be supplied together")
        return self


FormatVersion = Annotated[StrictInt, Field(ge=1, le=1)]


class RunProvenance(ContractModel):
    run_id: UUID
    logical_run_digest: Digest
    bundle_digest: Digest
    bundle_object_key: ObjectKey
    bundle_object_version: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    event_schema_version: FormatVersion
    cassette_format_version: FormatVersion
    bundle_format_version: FormatVersion


class ResultProvenance(ContractModel):
    inputs: list[RunProvenance] = Field(min_length=1, max_length=2)
    analysis_profile: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    tracewake_version: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    worker_build: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    produced_at: Timestamp


class ValidationResult(ContractModel):
    kind: Literal["validation"] = "validation"
    schema_version: SchemaVersion
    valid: Literal[True]
    run_id: UUID
    event_count: StrictInt = Field(ge=0, le=100_000)
    logical_run_digest: Digest
    bundle_digest: Digest
    provenance: ResultProvenance

    @model_validator(mode="after")
    def _matches_input(self) -> ValidationResult:
        if self.valid is not True:
            raise ValueError("validation results must be valid")
        source = self.provenance.inputs[0]
        if (self.run_id, self.logical_run_digest, self.bundle_digest) != (
            source.run_id, source.logical_run_digest, source.bundle_digest
        ):
            raise ValueError("validation identity must match its input")
        return self


class AlignmentColumn(ContractModel):
    model_config = ConfigDict(
        json_schema_extra={
            "anyOf": [
                {"required": [key], "properties": {key: {"type": "integer"}}}
                for key in ("good_index", "bad_index")
            ]
        }
    )

    good_index: StrictInt | None = Field(default=None, ge=0)
    bad_index: StrictInt | None = Field(default=None, ge=0)
    agree: StrictBool
    similarity: StrictFloat | None = Field(default=None, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _has_a_side(self) -> AlignmentColumn:
        if self.good_index is None and self.bad_index is None:
            raise ValueError("an alignment column must contain at least one side")
        return self


class DiffResult(ContractModel):
    kind: Literal["diff"] = "diff"
    schema_version: SchemaVersion
    profile: Literal["align-v1"]
    score: StrictFloat = Field(allow_inf_nan=False)
    good_step_count: StrictInt = Field(ge=0)
    bad_step_count: StrictInt = Field(ge=0)
    alignment: list[AlignmentColumn]
    provenance: ResultProvenance
    html: ArtifactRef


class TimelineResult(ContractModel):
    kind: Literal["show"] = "show"
    schema_version: SchemaVersion
    profile: Literal["timeline-v1"]
    event_count: StrictInt = Field(ge=0, le=100_000)
    html: ArtifactRef
    provenance: ResultProvenance


SemanticResult = Annotated[
    ValidationResult | DiffResult | TimelineResult,
    Field(discriminator="kind"),
]


class ResultEnvelope(ContractModel):
    protocol_version: ProtocolVersion
    status: Literal["succeeded", "failed"]
    result: SemanticResult | None = None
    failure: Failure | None = None

    @model_validator(mode="after")
    def _one_outcome(self) -> ResultEnvelope:
        if self.status == "succeeded" and (self.result is None or self.failure is not None):
            raise ValueError("a succeeded envelope requires only result")
        if self.status == "failed" and (self.failure is None or self.result is not None):
            raise ValueError("a failed envelope requires only failure")
        if self.result is not None:
            provenance = self.result.provenance
            profile = "bundle-validation-v1" if self.result.kind == "validation" else self.result.profile
            if provenance.analysis_profile != profile:
                raise ValueError("result and provenance profiles must match")
            if len(provenance.inputs) != (2 if self.result.kind == "diff" else 1):
                raise ValueError("incorrect input count for result")
        return self


class AnalysisProfile(ContractModel):
    name: Literal["align-v1"]
    version: Annotated[Literal[1], BeforeValidator(_integer_version)]
    token_pattern: Literal[r"[A-Za-z0-9_./-]+"]
    case: Literal["lower"]
    blank_token: Literal["."]
    weights: dict[Literal["tool", "args", "reasoning", "files"], float]
    argument_weights: dict[Literal["target", "rest"], float]
    # PEP 586 does not allow float literals in Literal[...], so mypy rejects
    # these even though Pydantic's own runtime validator enforces them exactly
    # -- tests/test_profiles.py pins all three. Widening the annotation to
    # plain float would satisfy mypy but also weaken that runtime enforcement,
    # since Pydantic derives its validator from this same annotation.
    line_falloff: Literal[50.0]  # type: ignore[valid-type]
    gap_open: Literal[-1.0]  # type: ignore[valid-type]
    gap_extend: Literal[-0.2]  # type: ignore[valid-type]
    score_transform: Literal["2*s-1"]
    agreement: Literal["tool-args-results"]


WorkerOperation = Literal["validate", "diff", "show"]
PublicOperation = Literal["diff", "show"]
AnalysisProfileName = Literal["align-v1", "timeline-v1"]
REQUIRED_PROFILE = {"diff": "align-v1", "show": "timeline-v1"}
REQUIRED_RUNS = {"diff": 2, "show": 1}


class JobNotification(ContractModel):
    protocol_version: ProtocolVersion
    job_id: UUID
    job_version: StrictInt = Field(ge=1)
    operation: WorkerOperation
    # Carrying the W3C trace context in the notification is what lets one trace
    # span the transition the queue makes asynchronous.
    traceparent: TraceParent | None = None


class ClaimRequest(ContractModel):
    protocol_version: ProtocolVersion
    notification: JobNotification
    worker_id: UUID


class Claim(ContractModel):
    protocol_version: ProtocolVersion
    job_id: UUID
    attempt_number: StrictInt = Field(ge=1, le=3)
    attempt_token: Annotated[str, StringConstraints(min_length=43, max_length=256)]
    lease_expires_at: Timestamp
    input_artifacts: list[ArtifactRef] = Field(min_length=1, max_length=2)
    operation: WorkerOperation
    profile: AnalysisProfileName | None = None

    @model_validator(mode="after")
    def _operation_shape(self) -> Claim:
        if len(self.input_artifacts) != REQUIRED_RUNS.get(self.operation, 1):
            raise ValueError(f"incorrect input count for {self.operation}")
        if self.profile != REQUIRED_PROFILE.get(self.operation):
            raise ValueError(f"incorrect profile for {self.operation}")
        return self


class Heartbeat(ContractModel):
    protocol_version: ProtocolVersion
    attempt_number: StrictInt = Field(ge=1, le=3)
    observed_lease_expires_at: Timestamp


class Progress(ContractModel):
    protocol_version: ProtocolVersion
    attempt_number: StrictInt = Field(ge=1, le=3)
    sequence: StrictInt = Field(ge=1)
    stage: Literal[
        "claiming",
        "downloading",
        "validating",
        "analyzing",
        "uploading",
        "committing",
    ]
    message: BoundedMessage


class CommittedCompanion(ArtifactRef):
    size: StrictInt = Field(ge=0, le=64 * 1024 * 1024)
    kind: Literal["diff_html", "timeline_html"]


class ArtifactCommit(ArtifactRef):
    protocol_version: ProtocolVersion
    attempt_number: StrictInt = Field(ge=1, le=3)
    kind: Literal[
        "validation_json",
        "diff_json",
        "timeline_json",
    ]
    size: StrictInt = Field(ge=0, le=64 * 1024 * 1024)
    media_type: Literal["application/json"]
    schema_name: Literal["result-envelope"]
    schema_version: SchemaVersion
    logical_run_digest: Digest | Literal[""]
    bundle_digest: Digest | Literal[""]
    event_count: StrictInt = Field(ge=0, le=100_000)
    bundle_format_version: StrictInt = Field(ge=0, le=1)
    cassette_format_version: StrictInt = Field(ge=0, le=1)
    event_schema_version: StrictInt = Field(ge=0, le=1)
    companions: list[CommittedCompanion] = Field(max_length=1)

    @model_validator(mode="after")
    def _operation_shape(self) -> ArtifactCommit:
        expected_companion = {
            "validation_json": None,
            "diff_json": "diff_html",
            "timeline_json": "timeline_html",
        }[self.kind]
        if expected_companion is None:
            if self.companions:
                raise ValueError("validation does not commit a companion artifact")
            if not self.logical_run_digest or not self.bundle_digest:
                raise ValueError("validation requires the validated run identity")
            if min(
                self.bundle_format_version,
                self.cassette_format_version,
                self.event_schema_version,
            ) < 1:
                raise ValueError("validation requires positive format versions")
        else:
            if len(self.companions) != 1 or self.companions[0].kind != expected_companion:
                raise ValueError(f"{self.kind} requires companion {expected_companion}")
            if (
                self.logical_run_digest
                or self.bundle_digest
                or self.event_count
                or self.bundle_format_version
                or self.cassette_format_version
                or self.event_schema_version
            ):
                raise ValueError("analysis completion cannot update run validation fields")
        for companion in self.companions:
            if companion.schema_name is not None or companion.schema_version is not None:
                raise ValueError("companion artifacts do not carry a semantic schema")
            expected_media_type = {
                "diff_html": "text/html; charset=utf-8",
                "timeline_html": "text/html; charset=utf-8",
            }[companion.kind]
            if companion.media_type != expected_media_type:
                raise ValueError(f"{companion.kind} requires media type {expected_media_type}")
        return self


class PublicJobRequest(ContractModel):
    operation: PublicOperation
    run_ids: list[UUID] = Field(min_length=1, max_length=2)
    profile: AnalysisProfileName | None = None

    @model_validator(mode="after")
    def _operation_shape(self) -> PublicJobRequest:
        expected = REQUIRED_RUNS[self.operation]
        if len(self.run_ids) != expected:
            raise ValueError(f"{self.operation} requires {expected} run id(s)")
        if len(set(self.run_ids)) != len(self.run_ids):
            raise ValueError("run ids must be distinct")
        required = REQUIRED_PROFILE[self.operation]
        if self.profile != required:
            raise ValueError(f"{self.operation} requires profile {required}")
        return self


class UploadDeclaration(ContractModel):
    bundle_format_version: Annotated[Literal[1], BeforeValidator(_integer_version)]
    bundle_digest: Digest
    bundle_size: StrictInt = Field(ge=0, le=256 * 1024 * 1024)


class UploadGrant(ContractModel):
    upload_id: UUID
    run_id: UUID
    required_digest: Digest
    required_size: StrictInt = Field(ge=0, le=256 * 1024 * 1024)
    upload_url: Annotated[str, StringConstraints(min_length=1, max_length=4096)]
    # Object stores bind checksum and content-type headers into the signature,
    # so the client must send exactly what the grant names.
    upload_headers: dict[
        Annotated[str, StringConstraints(min_length=1, max_length=64)],
        Annotated[str, StringConstraints(min_length=1, max_length=256)],
    ] = Field(default_factory=dict, max_length=8)
    expires_at: Timestamp


class UploadCompletion(ContractModel):
    object_version: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    digest: Digest
    size: StrictInt = Field(ge=0, le=256 * 1024 * 1024)


class PublicArtifact(ContractModel):
    artifact_id: UUID
    kind: Literal[
        "diff_json",
        "diff_html",
        "timeline_json",
        "timeline_html",
    ]
    digest: Digest
    size: StrictInt = Field(ge=0)
    media_type: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    schema_name: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None
    schema_version: StrictInt | None = Field(default=None, ge=1)
    retention_expires_at: Timestamp


class RunView(ContractModel):
    run_id: UUID
    state: Literal["pending", "validating", "ready", "invalid", "deleted"]
    bundle_format_version: FormatVersion
    bundle_digest: Digest
    logical_run_digest: Digest | None = None
    cassette_format_version: FormatVersion | None = None
    event_schema_version: FormatVersion | None = None
    event_count: StrictInt | None = Field(default=None, ge=0, le=100_000)
    failure: Failure | None = None
    created_at: Timestamp
    ready_at: Timestamp | None = None
    retention_expires_at: Timestamp

    @model_validator(mode="after")
    def _ready_shape(self) -> RunView:
        validated = (
            self.logical_run_digest,
            self.cassette_format_version,
            self.event_schema_version,
            self.event_count,
            self.ready_at,
        )
        if self.state == "ready" and (any(value is None for value in validated) or self.failure):
            raise ValueError("a ready run requires validated identity and no failure")
        if self.state == "invalid" and self.failure is None:
            raise ValueError("an invalid run requires a bounded failure")
        return self


class AttemptView(ContractModel):
    attempt_number: StrictInt = Field(ge=1, le=3)
    state: Literal["running", "succeeded", "failed", "fenced", "cancelled"]
    started_at: Timestamp
    finished_at: Timestamp | None = None
    failure: Failure | None = None


class JobView(ContractModel):
    job_id: UUID
    operation: PublicOperation
    run_ids: list[UUID] = Field(min_length=1, max_length=2)
    profile: AnalysisProfileName | None = None
    state: Literal["queued", "running", "retry_wait", "succeeded", "failed", "cancelled"]
    current_attempt_number: StrictInt | None = Field(default=None, ge=1, le=3)
    attempts: list[AttemptView] = Field(max_length=3)
    progress: Progress | None = None
    cancel_requested_at: Timestamp | None = None
    failure: Failure | None = None
    artifacts: list[PublicArtifact]
    created_at: Timestamp
    updated_at: Timestamp
    terminal_at: Timestamp | None = None


class PublicErrorDetail(ContractModel):
    code: Literal[
        "invalid_request",
        "unauthenticated",
        "forbidden",
        "not_found",
        "conflict",
        "idempotency_conflict",
        "unsupported_version",
        "rate_limited",
        "internal",
    ]
    message: BoundedMessage
    request_id: UUID


class PublicError(ContractModel):
    error: PublicErrorDetail


_SCHEMA_MODELS: dict[str, type[BaseModel]] = {
    "analysis-profile": AnalysisProfile,
    "artifact-commit": ArtifactCommit,
    "claim": Claim,
    "claim-request": ClaimRequest,
    "failure": Failure,
    "heartbeat": Heartbeat,
    "job-notification": JobNotification,
    "progress": Progress,
    "public-error": PublicError,
    "public-job": JobView,
    "public-job-request": PublicJobRequest,
    "public-run": RunView,
    "result-envelope": ResultEnvelope,
    "upload-completion": UploadCompletion,
    "upload-declaration": UploadDeclaration,
    "upload-grant": UploadGrant,
}


def schema_documents() -> dict[str, dict[str, object]]:
    return {
        f"{name}.schema.json": model.model_json_schema(mode="serialization")
        for name, model in sorted(_SCHEMA_MODELS.items())
    }


def write_schema_documents(root: Path, *, check: bool = False) -> None:
    expected = {
        name: json.dumps(schema, sort_keys=True, indent=2, ensure_ascii=False) + "\n"
        for name, schema in schema_documents().items()
    }
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        raise SystemExit(f"expected a schema directory at {root}")
    actual = {}
    for path in root.glob("*.json"):
        if path.name not in expected or path.is_symlink() or not path.is_file():
            raise SystemExit(f"unexpected entry in schema directory: {path}")
        actual[path.name] = path.read_text(encoding="utf-8")
    if check:
        if actual != expected:
            raise SystemExit(f"generated contract schemas differ from committed files in {root}")
        return
    root.mkdir(parents=True, exist_ok=True)
    for name, text in expected.items():
        if actual.get(name) != text:
            (root / name).write_text(text, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate Tracewake contract JSON Schemas")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    write_schema_documents(args.output, check=args.check)


if __name__ == "__main__":
    main()
