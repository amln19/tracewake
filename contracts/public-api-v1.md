# Public API v1

The API base is `/v1`. JSON requests and responses use UTF-8 and reject unknown
fields. Timestamps are RFC 3339 with an offset. IDs are UUIDs. Digests are
lowercase SHA-256 hexadecimal strings. A caller never supplies a workspace ID;
the server resolves it from authentication.

## Authentication

Tenant requests use `Authorization: Bearer <token>` over HTTPS. A token contains
a non-secret prefix and a 256-bit random secret. The database stores the prefix,
a key-version identifier, and `HMAC-SHA-256(pepper, token)`; comparison is
constant-time. New tokens use the current pepper. During rotation the server
accepts the current and immediately previous pepper until every retained token
is migrated or revoked. Peppers live outside PostgreSQL.

Invalid credentials return HTTP 401. A valid token without the required scope
returns HTTP 403. Unknown and cross-workspace resources receive the same
response for a given operation. Scopes are `runs:read`,
`runs:write`, `jobs:read`, `jobs:write`, `artifacts:read`, and `audit:read`.

The API accepts bearer tokens only. Session cookies cannot authorize requests.

## Errors

Errors have this shape:

```json
{"error":{"code":"invalid_request","message":"bounded safe text","request_id":"uuid"}}
```

Codes are `invalid_request`, `unauthenticated`, `forbidden`, `not_found`,
`conflict`, `idempotency_conflict`, `unsupported_version`, `rate_limited`, and
`internal`. Messages are at most 512 characters and exclude object keys,
private paths, URLs, tokens, prompts, source, blobs, and stack traces.
The deployed edge returns HTTP 429 with the same bounded `rate_limited` code
but no `request_id`, because it rejects the request before the application can
create one. Its per-source-IP count and evaluation window are explicit
deployment inputs rather than part of API version 1.

## Runs and mandatory ingestion

`POST /v1/runs/uploads` with `runs:write` creates an upload in `pending` state.
The request declares bundle format, exact byte size, and exact bundle digest.
The response supplies a server-generated upload identity, object key hidden
behind a short-lived upload URL, required checksum, any headers that URL's
signature covers, and expiry. Maximum size is the bundle v1 limit. Bytes go to
the object store, never through the API.
Repeating the same digest and size while that workspace's upload remains
`pending` returns the same upload identity and a fresh grant. A changed
declaration conflicts. Once a run is deleted, its digest no longer reserves an
active run identity and the same bytes may be uploaded as a new run.

`POST /v1/runs/uploads/{upload_id}/complete` records the immutable object
version and queues mandatory validation transactionally. It is idempotent for
the same object identity. It rejects a changed identity. The run progresses
through `pending`, `validating`, then `ready` or `invalid`. Only the validation
worker can read the bundle during ingestion. Analysis requires a ready run.
The workspace reserves the digest until the run is deleted. A new declaration
for an existing nonpending run conflicts.

`DELETE /v1/runs/{run_id}` with `runs:write` is a tenant deletion request. It
answers `204` once the run and every artifact derived from it have stopped
being readable, listable, analysable, and retained; object cleanup then removes
the stored bytes. Jobs and audit records survive as the record that the work
happened, with nothing left to download. A run that is already deleted or is
not owned by the workspace returns `not_found`.

`GET /v1/runs` returns a cursor page of workspace-owned run summaries.
`GET /v1/runs/{run_id}` returns ingestion state, bundle format, cassette and
event schema versions when known, logical and bundle digests, event count, bounded failure,
creation time, readiness time, and retention deadline. Cross-workspace and
unknown IDs both return `not_found`.

## Jobs

`POST /v1/jobs` requires `jobs:write` and `Idempotency-Key` of 1–255 visible
ASCII characters. The body is the generated `public-job-request` schema.
`diff` requires two distinct ready run IDs and the `align-v1` profile.
`show` requires one ready run ID and the `timeline-v1` profile. An operation or
analysis profile this deployment does not implement returns HTTP 422
`unsupported_version` and is never replaced by a supported one; a malformed
request returns HTTP 400 `invalid_request`; a run that is unknown, owned by
another workspace, expired, or not yet `ready` returns HTTP 409 `conflict`. Normalization binds
operation, ordered run IDs, and profile. Each run ID identifies one immutable bundle. An
identical key within 24 hours returns the original job with HTTP 200; a new key
creates the job with HTTP 201; changed reuse returns HTTP 409
`idempotency_conflict`.

`GET /v1/jobs/{job_id}` with `jobs:read` returns normalized inputs, state,
current attempt number, attempt summaries, current bounded progress, cancel
request time, terminal failure, authoritative artifact references, and timestamps.
Provenance is in the result JSON. States are `queued`, `running`, `retry_wait`, `succeeded`,
`failed`, and `cancelled`.

`POST /v1/jobs/{job_id}/cancel` with `jobs:write` records an idempotent
cancellation request. It returns the current job. A terminal job is unchanged.
Cancellation resolution follows the lifecycle conditional transition rather
than response arrival order.

`GET /v1/jobs/{job_id}/events` serves SSE with `jobs:read`. Events are bounded
progress snapshots, carry monotonic per-job sequence IDs,
encoded as `<attempt_number>:<attempt_sequence>`, and contain no source or tool
content. The pair is ordered first by attempt and then by its sequence, so a
retry's sequence reset cannot suppress its events. SSE is not durable authority. After
reconnect or refresh, clients reconstruct state with `GET /v1/jobs/{job_id}`.

## Artifacts and audit

A successful job registers one authoritative result artifact holding the
canonical `result-envelope` JSON, plus the companion the analysis produced:
`diff_json` with `diff_html` and `timeline_json` with `timeline_html`. The envelope names its companion's exact
object identity, digest, and size. Each artifact is at most 64 MiB.

`GET /v1/artifacts/{artifact_id}/download` with `artifacts:read` checks current
workspace ownership and retention, then returns a download URL valid for at
most 15 minutes. The URL serves the artifact as an attachment rather than
inline. The URL is never included in logs, audit payloads, or SSE.

`GET /v1/audit?cursor=...&limit=...` with `audit:read` returns at most 100
workspace-scoped lifecycle records per page. Each record includes the ID,
aggregate type and ID, event type, actor type, and timestamp. Heartbeats and
routine progress are excluded.

All list cursors are opaque, stable within the requested order, and scoped to
the authenticated workspace. Requested deletion makes affected runs and
artifacts unavailable through the API immediately. Previously issued download
grants can remain valid until they expire. Cleanup removes unretained versions
on a scheduled pass once they are at least 24 hours old.

## Retention

Retention deadlines are visible on every run and artifact the API returns.
Authoritative input bundles and result artifacts are retained 90 days, failed
uploads and orphan attempt outputs 24 hours, idempotency records 24 hours, and
audit records 365 days. The control plane enforces those windows on its own
schedule.

Past its deadline an artifact stops appearing on its job and stops being
downloadable, and a run stops being readable, listable, and analysable. Rows a
successful job depends on are not removed: the artifact row remains the record
of exactly what that job committed, including its digest, size, and object
version, after the bytes are gone.
