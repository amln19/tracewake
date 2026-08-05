# Worker protocol v1

The worker protocol is JSON over private HTTPS under `/internal/v1`. It is not
reachable through the public listener. Messages reject unknown fields and use
the generated version 1 schemas. Workers call Tracewake through Python APIs and
do not parse CLI output or connect to PostgreSQL.

## Authentication

Workers use a credential distinct from tenant tokens. The bearer secret is at
least 256 random bits, rotatable with overlapping current and previous keys,
and scoped to the worker endpoints. Its verifier is stored using a versioned
HMAC-SHA-256 server pepper and compared in constant time. The credential is
delivered through the runtime secret mechanism and sent only over private
HTTPS. A worker cannot name a workspace or choose arbitrary input objects.

Claim returns an additional random attempt token. Its verifier is stored on the
attempt row. Every attempt endpoint requires both worker authentication and
`Tracewake-Attempt-Token`. Attempt tokens are never returned again, logged,
audited, placed in queue payloads, or used for another attempt.

## Notification and claim

Queue payloads use `job-notification.schema.json` and contain the protocol
version, job ID, job version, operation, and optional W3C `traceparent`.
Local workers poll `GET /internal/v1/notifications/next` for a notification
and its outbox ID. HTTP 204 means no work is available. They acknowledge
delivery with `POST /internal/v1/notifications/{id}/ack`.

`POST /internal/v1/claims` accepts `claim-request.schema.json`. The authenticated
worker ID must match the body. A successful conditional claim returns
`claim.schema.json`, HTTP 201, normalized immutable input artifact references,
the attempt number and token, the database lease expiry, operation, and exact
profile. It never returns a workspace selector.

An artifact reference supplies `schema_name` and `schema_version` together or
leaves both absent or null. Timestamps are RFC 3339 strings with an offset.
Progress and failure messages are limited to 512 Unicode characters.

HTTP 409 `conflict` means the job cannot be claimed, including duplicate or
obsolete notifications. The worker may acknowledge that delivery. HTTP 422
`invalid_request` rejects an incompatible notification, including a nonpositive
version or an operation that differs from the job. The worker leaves it for
redelivery. HTTP 503 represents uncertainty and must not cause deletion.

## Attempt operations

All paths include the claim's job ID and attempt number:

* `PUT /internal/v1/jobs/{job}/attempts/{attempt}/heartbeat` accepts the
  heartbeat schema and returns the new database lease expiry in
  `Tracewake-Lease-Expires-At`. The worker sends a heartbeat every 20 seconds.
  It reports the claim's `lease_expires_at` on the first heartbeat and the
  previous response's lease expiry thereafter. The database decides whether
  the lease is current. HTTP 409 `lease_lost` stops work.
* `PUT /internal/v1/jobs/{job}/attempts/{attempt}/progress` accepts the progress
  schema. Sequences strictly increase. The control plane stores only the newest
  bounded snapshot. A duplicate sequence is idempotent only when stage and message match;
  a changed duplicate is invalid.
* `GET /internal/v1/jobs/{job}/attempts/{attempt}/cancellation` returns
  `{"protocol_version":1,"cancel_requested":boolean}`. A worker also stops on
  lease loss without waiting for cancellation.
* `POST /internal/v1/jobs/{job}/attempts/{attempt}/artifacts` declares kind,
  media type, and expected digest and size. It returns a server-created
  attempt-scoped key, required SHA-256 checksum, short-lived upload URL and
  method, any headers the URL's signature covers, and expiry. The worker cannot
  supply or alter the key. It reports the immutable object version the store
  returns; a local deployment reports the content digest. Each artifact is
  limited to 64 MiB. An oversized declaration returns HTTP 413.
* `GET /internal/v1/jobs/{job}/attempts/{attempt}/inputs/{artifact}` returns the
  immutable input reference and a short-lived download URL for it. Input bytes
  never pass through the control plane.
* `GET /internal/v1/identity` returns the authenticated worker ID for claims,
  so a worker that received only a credential needs no second configured value.
* `POST /internal/v1/jobs/{job}/attempts/{attempt}/complete` accepts the
  flattened `artifact-commit` schema after upload. It names the authoritative
  result artifact, any companion artifact, and validation metadata when the
  operation is bundle validation. Analysis commits must include the validation
  fields with empty digests and zero counts and versions. Validation commits
  must include an empty `companions` array. The control plane verifies immutable object
  version, digest, size, semantic schema, and canonical result before the
  single success transition. Result canonicalization is the Python 3.13
  worker encoding: recursively sorted object keys, `,` and `:` separators, JSON
  ASCII escapes for non-ASCII code points, shortest round-trippable finite
  number spellings, and exactly one trailing LF.
* `POST /internal/v1/jobs/{job}/attempts/{attempt}/fail` accepts the failure
  schema. The worker must send `retryable` as a JSON boolean. It is true for
  `artifact_commit_failed`, `transient_dependency`, and `internal`, and false
  for `invalid_bundle`, `unsupported_version`, `invalid_result`,
  `unauthorized_input`, and `cancelled`. The control plane records
  `lease_lost` and `retry_exhausted` itself.

Progress and heartbeat return HTTP 204 on success. Completion returns HTTP 200
with `{"protocol_version":1,"status":"succeeded"}`. The stored JSON artifact
contains the result described by `result-envelope.schema.json`. Failure returns
HTTP 202 with `{"state":"retry_wait"}` or HTTP 200 with `{"state":"failed"}`.
Stale, expired, superseded, cancelled, or terminal attempts cannot mutate job
state. The cancellation endpoint can still return `cancel_requested: true` to
the cancelled attempt. A lost lease returns HTTP 409 `lease_lost`. A failed
artifact verification returns HTTP 409 `artifact_commit_failed`.

Result provenance lists the inputs in claim order. Validation uses one input
and `bundle-validation-v1`, show uses one input and `timeline-v1`, and diff
uses two inputs and `align-v1`. The provenance profile must match the result.
Each alignment column has at least one non-null index.

## Acknowledgement and shutdown

The worker deletes a notification only after observing the corresponding
durable fact in the acknowledgement matrix. It renews queue visibility only
while heartbeat proves the database lease current. On shutdown it stops new
claims, cancels active semantic work, reports a bounded retryable failure when
the lease remains valid, and otherwise abandons the message for redelivery.

Credentials and attempt tokens travel in authentication headers. Only the
claim response supplies the attempt token. Object grants carry short-lived URLs.
Workers keep these values out of logs, notifications, progress, and errors.
Failure messages are bounded summaries.
