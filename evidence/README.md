# Operational evidence

Run the harness from the repository root to measure the local control plane
and worker.

```sh
uv sync --locked
uv run --locked python -m evidence --output evidence/results
uv run --locked pytest evidence/test_results.py
```

The tests read the generated measurements and telemetry. Set `TRACEWAKE_EVIDENCE_DIR` to match a custom output directory.

Install Git, uv, Go (see [go.mod](../controlplane/go.mod)), and PostgreSQL 17.
Put `initdb`, `pg_ctl`, `pg_isready`, `createdb`, `psql`, `pg_dump`, and
`pg_restore` on `PATH`. The first build may download dependencies. The harness
runs locally with its own credentials and needs no AWS account. It uses
separate loopback ports and a private PostgreSQL socket for each run.

The harness builds the control plane, starts a disposable PostgreSQL database
and a Python worker, then stops all three services on exit. Each run creates a
private subdirectory under `.tracewake/evidence` or the parent selected with
`--work`. It removes only that subdirectory on exit. Use `--keep` to retain
the working files, including the local credentials and database dump.

Runs take roughly ten minutes. Several scenarios wait out real timers — a
60-second attempt lease, 5- and 30-second retry backoffs — because shortening
them would measure a different system than the one that gets deployed.

The output directory receives `measurements.json` and the two raw telemetry
streams. These are run artifacts, not inputs required by the application, so
generate them again when you need measurements for a specific commit.
The summary records the commit and whether the working tree had local changes.

## What each scenario measures

| Scenario | What it does | What it establishes |
| --- | --- | --- |
| `ingestion` | Uploads bundles and waits for mandatory validation | A run is not analysable until Python has validated its bytes |
| `analysis_load` | Submits a batch of `align-v1` diffs over distinct run pairs | Throughput and end-to-end job latency under a burst |
| `soak` | Submits jobs at a steady rate | Mean latency in each half of the run |
| `hosted_matches_local` | Renders the same timeline locally and through the worker | Whether the HTML bytes and event counts match |
| `idempotent_replay` | Repeats one request with its original key | The same logical job comes back, not a second one |
| `worker_recovery` | SIGKILLs the process group holding an attempt | Lease expiry, fencing, retry, and one authoritative result |
| `result_provenance` | Downloads the recovered job’s JSON and HTML reports and reads its audit trail | Artifact hashes, sizes, input digests, and the worker build that produced the reports |
| `late_completion` | Heartbeats stop; the fenced attempt then tries to commit | A stale attempt cannot report progress or commit |
| `retry_exhaustion` | Fails every allowed attempt retryably | Terminal `retry_exhausted` with no artifacts registered |
| `artifact_mismatch` | Contradicts an artifact declaration at upload and at commit | Neither boundary lets a wrong object become authoritative |
| `outbox_backlog` | Leaves a notification unconsumed | The backlog age an operator alarms on becomes visible |
| `service_resumes` | Submits normal work after the faults | Injected faults leave no lasting damage |
| `reconciler_failure` | Stops PostgreSQL under a running control plane | The reconciler reports failure instead of guessing |
| `tenant_isolation` | Reads the first workspace's records as a second workspace | No run, job, or audit record crosses the boundary |
| `backup_and_restore` | Stops both services, dumps and restores PostgreSQL, then restarts the control plane | Row counts before and after restore, plus the recovered run and job states |
| `migration` | Migrates an empty database twice | Migrations apply in order and the second pass is a no-op |
| `local_independence` | Records and replays with no service running | Local Tracewake needs none of this |

## Output

* `scenarios` — the raw observations, one key per scenario above.
* `latency` — percentiles over server-side durations. Durations come from
  database timestamps rather than from when the harness polled.
* `telemetry` — span and metric counts, including how many traces span both
  the Go control plane and the Python worker.
* `alarms` — thresholds from [alarms.json](../deploy/aws/alarms.json) compared
  with the matching metric samples across the whole run.

`control-plane.jsonl` and `worker.jsonl` are the complete telemetry streams the
two services emit, so a measurement summary can be recomputed from the same
run. Use `--quick` for the same checks as [CI](../.github/workflows/ci.yml).
It reduces the workload and skips `outbox_backlog`. Use the full run for
performance measurements.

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

The alarm summary aggregates samples across the run. CloudWatch evaluates
individual periods and applies its own missing-data policy. The local summary
marks platform metrics such as queue depth, task counts and database storage
as unavailable. Quick runs omit the outbox backlog from the tested conditions.

Object-store latency, autoscaling behaviour, and cost need a deployed
environment and are not measured or published.

Local notification delivery polls the outbox once a second, so queue latency
measured here is dominated by that interval rather than by the work. A hosted
deployment uses SQS long-polling instead.

Deployed measurements are not committed here. If a deployment result is
published separately, retain the source commit and image tag with it.
