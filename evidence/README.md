# Operational evidence

The operational evidence harness produces current measurements on demand. Run
it with:

```sh
uv run python -m evidence --output evidence/results
uv run pytest evidence/test_results.py
```

The tests read the generated measurements and telemetry. Set `TRACEWAKE_EVIDENCE_DIR` to match a custom output directory.

The harness needs `go`, `uv`, and a local PostgreSQL 17 installation
(`initdb`, `pg_ctl`, `psql`, `pg_dump`, `pg_restore`) on `PATH`. It needs no
AWS account, no network access, and no credentials. It builds the control
plane, initialises a throwaway database under `.tracewake/evidence`, starts the
control plane and a Python worker, and drives them through every scenario
below before tearing the whole thing down.

Runs take roughly ten minutes. Several scenarios wait out real timers — a
60-second attempt lease, 5- and 30-second retry backoffs — because shortening
them would measure a different system than the one that gets deployed.

The output directory receives `measurements.json` and the two raw telemetry
streams. These are run artifacts, not inputs required by the application, so
generate them again when you need measurements for a specific commit.

## What each scenario measures

| Scenario | What it does | What it establishes |
| --- | --- | --- |
| `ingestion` | Uploads bundles and waits for mandatory validation | A run is not analysable until Python has validated its bytes |
| `analysis_load` | Submits a batch of `align-v1` diffs over distinct run pairs | Throughput and end-to-end job latency under a burst |
| `soak` | Holds a steady submission rate | Latency does not drift between the first and second half |
| `hosted_matches_local` | Compares a hosted timeline with a local export | Hosted analysis agrees byte-for-byte with local Tracewake |
| `idempotent_replay` | Repeats one request with its original key | The same logical job comes back, not a second one |
| `worker_recovery` | SIGKILLs the process group holding an attempt | Lease expiry, fencing, retry, and one authoritative result |
| `late_completion` | Heartbeats stop; the fenced attempt then tries to commit | A stale attempt cannot report progress or commit |
| `retry_exhaustion` | Fails every allowed attempt retryably | Terminal `retry_exhausted` with no artifacts registered |
| `artifact_mismatch` | Contradicts an artifact declaration at upload and at commit | Neither boundary lets a wrong object become authoritative |
| `outbox_backlog` | Leaves a notification unconsumed | The backlog age an operator alarms on becomes visible |
| `service_resumes` | Submits normal work after the faults | Injected faults leave no lasting damage |
| `reconciler_failure` | Stops PostgreSQL under a running control plane | The reconciler reports failure instead of guessing |
| `tenant_isolation` | Reads the first workspace's records as a second workspace | No run, job, or audit record crosses the boundary |
| `backup_and_restore` | Dumps, drops, and reloads the database | Authoritative state survives a restore |
| `migration` | Migrates an empty database twice | Migrations apply in order and the second pass is a no-op |
| `local_independence` | Records and replays with no service running | Local Tracewake needs none of this |

## Output

* `scenarios` — the raw observations, one key per scenario above.
* `latency` — percentiles over server-side durations. Durations come from
  database timestamps rather than from when the harness polled.
* `telemetry` — span and metric counts, including how many traces span both
  the Go control plane and the Python worker.
* `alarms` — every alarm in `deploy/aws/alarms.json` evaluated against the
  metric stream this run produced.

`control-plane.jsonl` and `worker.jsonl` are the complete telemetry streams the
two services emit, so a measurement summary can be recomputed from the same
run. Use `--quick` to validate the harness; its shortened timings are not
publication-quality performance evidence.

### Lifecycle coverage

The full evidence run exercises this complete lifecycle.

| Step | Recorded observation |
| --- | --- |
| Upload a deterministic bundle | `ingestion` |
| Observe mandatory validation before it is usable | `ingestion` |
| Submit an idempotent align-v1 diff | `analysis_load` |
| Observe a claimed attempt reporting progress | `worker_recovery.progress_while_running` |
| Kill the active worker and wait for fencing | `worker_recovery.kill_to_fence_seconds` |
| Observe retry and the replacement result | `worker_recovery.succeeded_attempts` |
| Send a late completion from the old worker | `late_completion.stale_attempt_requests` |
| Repeat the idempotent request | `idempotent_replay` |
| Inspect artifact identity, provenance, and audit | `result_provenance` |
| Attempt a cross-workspace read | `tenant_isolation` |
| Record and replay with no service running | `local_independence` |

## What this does not measure

Alarm evaluation here applies the deployed thresholds to the metrics the
services actually emitted. It does not exercise CloudWatch's evaluation engine,
and alarms on platform metrics — queue depth, task counts, database storage —
are reported as not observable locally, because nothing local publishes them.

Object-store latency, autoscaling behaviour, and cost need a deployed
environment and are not measured or published.

Local notification delivery polls the outbox once a second, so queue latency
measured here is dominated by that interval rather than by the work. A hosted
deployment uses SQS long-polling instead.

Deployed measurements are not committed here. If a deployment result is
published separately, retain the source commit and image tag with it.
