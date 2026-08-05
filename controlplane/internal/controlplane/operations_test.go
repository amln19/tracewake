package controlplane_test

import (
	"context"
	"errors"
	"os"
	"sync"
	"testing"
	"time"

	"github.com/amln19/tracewake/controlplane/internal/controlplane"
	"github.com/amln19/tracewake/controlplane/internal/store"
	"github.com/jackc/pgx/v5/pgxpool"
)

// Keep lifecycle assertions in sync with every supported operation.
type operationCase struct {
	name      string
	kind      string
	companion string
	media     string
}

func operations() []operationCase {
	return []operationCase{
		{name: "validate", kind: "validation_json"},
		{name: "diff", kind: "diff_json", companion: "diff_html", media: "text/html; charset=utf-8"},
		{name: "show", kind: "timeline_json", companion: "timeline_html", media: "text/html; charset=utf-8"},
	}
}

type fixture struct {
	service   *controlplane.Service
	pool      *pgxpool.Pool
	principal controlplane.Principal
	workspace string
	worker    string
}

func newFixture(t *testing.T) *fixture {
	t.Helper()
	databaseURL := os.Getenv("TRACEWAKE_TEST_DATABASE_URL")
	if databaseURL == "" {
		t.Skip("TRACEWAKE_TEST_DATABASE_URL is not set")
	}
	ctx := context.Background()
	database, err := store.Open(ctx, databaseURL)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(database.Close)
	if err := database.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	ring := controlplane.KeyRing{CurrentVersion: 1, Current: []byte("operation-test-pepper-material!!")}
	service, err := controlplane.New(database.Pool(), ring, ring)
	if err != nil {
		t.Fatal(err)
	}
	workspace, token, err := service.CreateWorkspace(ctx, "operations", []string{"runs:read", "runs:write", "jobs:read", "jobs:write"})
	if err != nil {
		t.Fatal(err)
	}
	principal, err := service.Authenticate(ctx, token, "jobs:write")
	if err != nil {
		t.Fatal(err)
	}
	worker, _, err := service.CreateWorkerCredential(ctx)
	if err != nil {
		t.Fatal(err)
	}
	return &fixture{service: service, pool: database.Pool(), principal: principal, workspace: workspace, worker: worker}
}

func (f *fixture) readyRun(t *testing.T) string {
	t.Helper()
	run := testID(t)
	_, err := f.pool.Exec(context.Background(), `INSERT INTO runs(id,workspace_id,state,declared_bundle_format,declared_bundle_digest,declared_bundle_size,bundle_object_key,bundle_object_version,validated_bundle_format,cassette_format_version,event_schema_version,logical_run_digest,event_count,ready_at)
        VALUES($1,$2,'ready',1,$3,1,$4,$5,1,1,1,$6,1,transaction_timestamp())`,
		run, f.workspace, digest("bundle-"+run), "workspaces/"+f.workspace+"/runs/"+run+"/bundle.tar", digest("version-"+run), digest("logical-"+run))
	if err != nil {
		t.Fatal(err)
	}
	return run
}

// job creates one job of the given operation. Mandatory validation is not a
// public operation, so it is created the way an upload creates it.
func (f *fixture) job(t *testing.T, operation, key string) (string, string) {
	t.Helper()
	ctx := context.Background()
	if operation == "validate" {
		bundleDigest := digest("bundle-" + key)
		upload, err := f.service.CreateUpload(ctx, f.principal, bundleDigest, 1)
		if err != nil {
			t.Fatal(err)
		}
		if err := f.service.CompleteUpload(ctx, f.principal, upload.RunID, digest("version-"+key), bundleDigest, 1); err != nil {
			t.Fatal(err)
		}
		var jobID string
		if err := f.pool.QueryRow(ctx, `SELECT j.id FROM jobs j JOIN job_inputs i ON i.id=j.input_id WHERE i.run_a_id=$1`, upload.RunID).Scan(&jobID); err != nil {
			t.Fatal(err)
		}
		return jobID, bundleDigest
	}
	request := controlplane.JobRequest{Operation: operation, RunIDs: []string{f.readyRun(t)}}
	if operation == "diff" {
		profile := "align-v1"
		request.RunIDs = append(request.RunIDs, f.readyRun(t))
		request.Profile = &profile
	} else if operation == "show" {
		profile := "timeline-v1"
		request.Profile = &profile
	}
	job, _, err := f.service.CreateJob(ctx, f.principal, key, request)
	if err != nil {
		t.Fatal(err)
	}
	return job.ID, ""
}

func (f *fixture) completion(t *testing.T, jobID string, attempt int, operation operationCase, bundleDigest string) controlplane.Completion {
	t.Helper()
	prefix := "workspaces/" + f.workspace + "/jobs/" + jobID + "/attempts/1/"
	if attempt != 1 {
		prefix = "workspaces/" + f.workspace + "/jobs/" + jobID + "/attempts/2/"
	}
	resultDigest := digest("result-" + jobID)
	completion := controlplane.Completion{
		ArtifactID:    testID(t),
		Kind:          operation.kind,
		ObjectKey:     prefix + operation.kind,
		ObjectVersion: resultDigest,
		Digest:        resultDigest,
		Size:          64,
		MediaType:     "application/json",
		SchemaName:    "result-envelope",
		SchemaVersion: 1,
	}
	if operation.companion != "" {
		companionDigest := digest("companion-" + jobID)
		completion.Companions = []controlplane.CompanionArtifact{{
			ArtifactID:    testID(t),
			Kind:          operation.companion,
			ObjectKey:     prefix + operation.companion,
			ObjectVersion: companionDigest,
			Digest:        companionDigest,
			Size:          128,
			MediaType:     operation.media,
		}}
	}
	if operation.name == "validate" {
		completion.BundleDigest = bundleDigest
		completion.LogicalDigest = digest("logical-" + jobID)
		completion.EventCount = 1
		completion.BundleFormat = 1
		completion.CassetteFormat = 1
		completion.EventSchema = 1
	}
	return completion
}

// fenceAndRetry expires the current attempt's lease and returns the claim the
// reconciler's scheduled retry hands to the next worker.
func (f *fixture) fenceAndRetry(t *testing.T, jobID string) controlplane.Claim {
	t.Helper()
	ctx := context.Background()
	if _, err := f.pool.Exec(ctx, "UPDATE job_attempts SET lease_expires_at=transaction_timestamp()-interval '1 second' WHERE job_id=$1", jobID); err != nil {
		t.Fatal(err)
	}
	if _, err := f.service.Reconcile(ctx, 100); err != nil {
		t.Fatal(err)
	}
	assertAuditEvents(t, f.pool, jobID, "attempt.fenced", "job.retry_scheduled")
	if _, err := f.pool.Exec(ctx, "UPDATE jobs SET retry_at=transaction_timestamp()-interval '1 second' WHERE id=$1", jobID); err != nil {
		t.Fatal(err)
	}
	if _, err := f.service.Reconcile(ctx, 100); err != nil {
		t.Fatal(err)
	}
	assertAuditEvents(t, f.pool, jobID, "job.retry_enqueued")
	claim, err := f.service.Claim(ctx, f.worker, jobID)
	if err != nil {
		t.Fatal(err)
	}
	return claim
}

func assertAuditEvents(t *testing.T, pool *pgxpool.Pool, jobID string, wanted ...string) {
	t.Helper()
	rows, err := pool.Query(context.Background(), "SELECT event_type FROM audit_records WHERE aggregate_type='job' AND aggregate_id=$1", jobID)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	seen := map[string]bool{}
	for rows.Next() {
		var event string
		if err := rows.Scan(&event); err != nil {
			t.Fatal(err)
		}
		seen[event] = true
	}
	if err := rows.Err(); err != nil {
		t.Fatal(err)
	}
	for _, event := range wanted {
		if !seen[event] {
			t.Fatalf("audit for job %s lacks %q: %v", jobID, event, seen)
		}
	}
}

func TestHeartbeatCannotRenewLeaseExpiredWhileWaitingForLock(t *testing.T) {
	f := newFixture(t)
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	jobID, _ := f.job(t, "show", "blocked-heartbeat")
	claim, err := f.service.Claim(ctx, f.worker, jobID)
	if err != nil {
		t.Fatal(err)
	}
	tx, err := f.pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	if _, err := tx.Exec(ctx, "SELECT 1 FROM job_attempts WHERE job_id=$1 FOR UPDATE", jobID); err != nil {
		t.Fatal(err)
	}
	result := make(chan error, 1)
	go func() {
		_, err := f.service.Heartbeat(ctx, jobID, claim.Attempt, claim.AttemptToken)
		result <- err
	}()
	// Wait for the heartbeat to start its transaction and block on our job.
	for {
		var blocked bool
		err := tx.QueryRow(ctx, "SELECT EXISTS(SELECT 1 FROM pg_locks WHERE NOT granted AND pg_backend_pid()=ANY(pg_blocking_pids(pid)))").Scan(&blocked)
		if err != nil {
			t.Fatal(err)
		}
		if blocked {
			break
		}
		time.Sleep(5 * time.Millisecond)
	}
	if _, err := tx.Exec(ctx, "UPDATE job_attempts SET lease_expires_at=clock_timestamp() WHERE job_id=$1", jobID); err != nil {
		t.Fatal(err)
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	if err := <-result; !errors.Is(err, controlplane.ErrLeaseLost) {
		t.Fatalf("heartbeat after lease expiry: %v, want ErrLeaseLost", err)
	}
}

func TestEveryOperationRetriesFencesAndCommitsOneResult(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	for _, operation := range operations() {
		t.Run(operation.name, func(t *testing.T) {
			jobID, bundleDigest := f.job(t, operation.name, "retry-"+operation.name)
			first, err := f.service.Claim(ctx, f.worker, jobID)
			if err != nil {
				t.Fatal(err)
			}
			if err := f.service.UpdateProgress(ctx, jobID, 1, first.AttemptToken, controlplane.Progress{Sequence: 1, Stage: "analyzing", Message: "working"}); err != nil {
				t.Fatal(err)
			}
			second := f.fenceAndRetry(t, jobID)
			if second.Attempt != 2 {
				t.Fatalf("retry attempt=%d", second.Attempt)
			}
			if second.Operation != operation.name {
				t.Fatalf("claim operation=%q", second.Operation)
			}

			if _, err := f.service.Heartbeat(ctx, jobID, 1, first.AttemptToken); !errors.Is(err, controlplane.ErrLeaseLost) {
				t.Fatalf("stale heartbeat: %v", err)
			}
			if err := f.service.UpdateProgress(ctx, jobID, 1, first.AttemptToken, controlplane.Progress{Sequence: 2, Stage: "uploading", Message: "late"}); !errors.Is(err, controlplane.ErrLeaseLost) {
				t.Fatalf("stale progress: %v", err)
			}
			stale := f.completion(t, jobID, 1, operation, bundleDigest)
			if err := f.service.CompleteAttempt(ctx, jobID, 1, first.AttemptToken, stale); !errors.Is(err, controlplane.ErrLeaseLost) {
				t.Fatalf("stale completion: %v", err)
			}

			mismatched := f.completion(t, jobID, 2, operation, bundleDigest)
			mismatched.Kind = "unexpected_result"
			if err := f.service.CompleteAttempt(ctx, jobID, 2, second.AttemptToken, mismatched); err == nil {
				t.Fatal("a result of the wrong kind completed the job")
			}
			outside := f.completion(t, jobID, 2, operation, bundleDigest)
			outside.ObjectKey = "workspaces/" + f.workspace + "/jobs/" + jobID + "/attempts/1/" + operation.kind
			if err := f.service.CompleteAttempt(ctx, jobID, 2, second.AttemptToken, outside); err == nil {
				t.Fatal("a result outside the current attempt completed the job")
			}

			if err := f.service.CompleteAttempt(ctx, jobID, 2, second.AttemptToken, f.completion(t, jobID, 2, operation, bundleDigest)); err != nil {
				t.Fatal(err)
			}
			var kinds []string
			if err := f.pool.QueryRow(ctx, "SELECT array_agg(kind::text ORDER BY kind) FROM artifacts WHERE job_id=$1", jobID).Scan(&kinds); err != nil {
				t.Fatal(err)
			}
			expected := 1
			if operation.companion != "" {
				expected = 2
			}
			if len(kinds) != expected {
				t.Fatalf("registered artifacts=%v", kinds)
			}
			var state, resultKind string
			if err := f.pool.QueryRow(ctx, `SELECT j.state,a.kind::text FROM jobs j JOIN artifacts a ON a.id=j.result_artifact_id WHERE j.id=$1`, jobID).Scan(&state, &resultKind); err != nil {
				t.Fatal(err)
			}
			if state != "succeeded" || resultKind != operation.kind {
				t.Fatalf("job state=%q result kind=%q", state, resultKind)
			}
		})
	}
}

func TestReconcilerAuditsRetryExhaustionAndInvalidatesValidationRun(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	jobID, _ := f.job(t, "validate", "retry-exhaustion")
	first, err := f.service.Claim(ctx, f.worker, jobID)
	if err != nil {
		t.Fatal(err)
	}
	second := f.fenceAndRetry(t, jobID)
	third := f.fenceAndRetry(t, jobID)
	if first.Attempt != 1 || second.Attempt != 2 || third.Attempt != 3 {
		t.Fatalf("attempt numbers = %d, %d, %d", first.Attempt, second.Attempt, third.Attempt)
	}
	if _, err = f.pool.Exec(ctx, "UPDATE job_attempts SET lease_expires_at=transaction_timestamp()-interval '1 second' WHERE job_id=$1 AND attempt_number=3", jobID); err != nil {
		t.Fatal(err)
	}
	if _, err = f.service.Reconcile(ctx, 100); err != nil {
		t.Fatal(err)
	}
	assertAuditEvents(t, f.pool, jobID, "attempt.failed")
	var runID string
	if err = f.pool.QueryRow(ctx, "SELECT run_a_id FROM job_inputs WHERE id=(SELECT input_id FROM jobs WHERE id=$1)", jobID).Scan(&runID); err != nil {
		t.Fatal(err)
	}
	var state string
	if err = f.pool.QueryRow(ctx, "SELECT state FROM runs WHERE id=$1", runID).Scan(&state); err != nil || state != "invalid" {
		t.Fatalf("validation run state=%q err=%v", state, err)
	}
	var invalidAudits int
	if err = f.pool.QueryRow(ctx, "SELECT count(*) FROM audit_records WHERE aggregate_type='run' AND aggregate_id=$1 AND event_type='run.invalid' AND actor_type='reconciler'", runID).Scan(&invalidAudits); err != nil || invalidAudits != 1 {
		t.Fatalf("run invalid audits=%d err=%v", invalidAudits, err)
	}
}

func TestRepeatedRequestsProduceOneJobPerOperation(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	for _, operation := range operations() {
		t.Run(operation.name, func(t *testing.T) {
			if operation.name == "validate" {
				// Ingestion has no public request; the upload that queues it is
				// what a client repeats.
				bundleDigest := digest("repeat-validate")
				upload, err := f.service.CreateUpload(ctx, f.principal, bundleDigest, 1)
				if err != nil {
					t.Fatal(err)
				}
				version := digest("repeat-validate-version")
				if err := f.service.CompleteUpload(ctx, f.principal, upload.RunID, version, bundleDigest, 1); err != nil {
					t.Fatal(err)
				}
				// A second caller may already have checked the pending upload
				// before the first completed it.
				if err := f.service.CompleteUpload(ctx, f.principal, upload.RunID, version, bundleDigest, 1); err != nil {
					t.Fatalf("identical completion: %v", err)
				}
				recorded, err := f.service.UploadFor(ctx, f.principal, upload.RunID)
				if err != nil || recorded.State == "pending" || recorded.Version == nil || *recorded.Version != version {
					t.Fatalf("recorded upload=%#v err=%v", recorded, err)
				}
				var jobs int
				if err := f.pool.QueryRow(ctx, `SELECT count(*) FROM jobs j JOIN job_inputs i ON i.id=j.input_id WHERE i.run_a_id=$1`, upload.RunID).Scan(&jobs); err != nil {
					t.Fatal(err)
				}
				if jobs != 1 {
					t.Fatalf("validation jobs=%d", jobs)
				}
				if err := f.service.CompleteUpload(ctx, f.principal, upload.RunID, "other-version", bundleDigest, 1); !errors.Is(err, controlplane.ErrConflict) {
					t.Fatalf("changed object identity: %v", err)
				}
				return
			}
			runs := []string{f.readyRun(t)}
			request := controlplane.JobRequest{Operation: operation.name, RunIDs: runs}
			if operation.name == "diff" {
				profile := "align-v1"
				request.RunIDs = append(request.RunIDs, f.readyRun(t))
				request.Profile = &profile
			} else if operation.name == "show" {
				profile := "timeline-v1"
				request.Profile = &profile
			}
			key := "idempotent-" + operation.name
			first, reused, err := f.service.CreateJob(ctx, f.principal, key, request)
			if err != nil || reused {
				t.Fatalf("create: %v reused=%v", err, reused)
			}
			second, reused, err := f.service.CreateJob(ctx, f.principal, key, request)
			if err != nil || !reused || second.ID != first.ID {
				t.Fatalf("replay: %#v reused=%v err=%v", second, reused, err)
			}
			changed := request
			changed.RunIDs = []string{f.readyRun(t)}
			if operation.name == "diff" {
				changed.RunIDs = append(changed.RunIDs, request.RunIDs[0])
			}
			if _, _, err := f.service.CreateJob(ctx, f.principal, key, changed); !errors.Is(err, controlplane.ErrIdempotencyConflict) {
				t.Fatalf("changed reuse: %v", err)
			}
		})
	}
}

func TestExpiredIdempotencyKeyCanBeReusedBeforeTheSweep(t *testing.T) {
	f := newFixture(t)
	ctx := t.Context()
	profile := "timeline-v1"
	request := controlplane.JobRequest{Operation: "show", RunIDs: []string{f.readyRun(t)}, Profile: &profile}
	key := "expired-" + testID(t)
	first, _, err := f.service.CreateJob(ctx, f.principal, key, request)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.pool.Exec(ctx, `UPDATE idempotency_records SET created_at=transaction_timestamp()-interval '25 hours',
		expires_at=transaction_timestamp()-interval '1 hour' WHERE response_id=$1`, first.ID); err != nil {
		t.Fatal(err)
	}
	second, reused, err := f.service.CreateJob(ctx, f.principal, key, request)
	if err != nil || reused || second.ID == first.ID {
		t.Fatalf("expired key: reused=%v err=%v", reused, err)
	}
}

func TestDistinctIdempotencyKeysCreateDistinctJobsForTheSameInput(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	profile := "align-v1"
	request := controlplane.JobRequest{
		Operation: "diff",
		RunIDs:    []string{f.readyRun(t), f.readyRun(t)},
		Profile:   &profile,
	}
	first, reused, err := f.service.CreateJob(ctx, f.principal, "first-key", request)
	if err != nil || reused {
		t.Fatalf("first job=%#v reused=%v err=%v", first, reused, err)
	}
	second, reused, err := f.service.CreateJob(ctx, f.principal, "second-key", request)
	if err != nil || reused {
		t.Fatalf("second job=%#v reused=%v err=%v", second, reused, err)
	}
	if second.ID == first.ID {
		t.Fatal("a distinct idempotency key reused the first job")
	}
	var jobs, inputs, notifications, audits, idempotencyRecords int
	if err := f.pool.QueryRow(ctx, `SELECT
		(SELECT count(*) FROM jobs WHERE id IN($1,$2)),
		(SELECT count(DISTINCT input_id) FROM jobs WHERE id IN($1,$2)),
		(SELECT count(*) FROM outbox WHERE aggregate_id IN($1,$2) AND topic='job.created'),
		(SELECT count(*) FROM audit_records WHERE aggregate_id IN($1,$2) AND event_type='job.created'),
		(SELECT count(*) FROM idempotency_records WHERE response_id IN($1,$2))`,
		first.ID, second.ID).Scan(&jobs, &inputs, &notifications, &audits, &idempotencyRecords); err != nil {
		t.Fatal(err)
	}
	if jobs != 2 || inputs != 1 || notifications != 2 || audits != 2 || idempotencyRecords != 2 {
		t.Fatalf("jobs=%d inputs=%d notifications=%d audits=%d idempotency=%d", jobs, inputs, notifications, audits, idempotencyRecords)
	}
}

func TestConcurrentJobRequests(t *testing.T) {
	t.Run("same key", func(t *testing.T) { checkConcurrentJobRequests(t, [2]string{"same", "same"}) })
	t.Run("distinct keys", func(t *testing.T) { checkConcurrentJobRequests(t, [2]string{"first", "second"}) })
}

func checkConcurrentJobRequests(t *testing.T, keys [2]string) {
	t.Helper()
	f := newFixture(t)
	ctx := context.Background()
	profile := "timeline-v1"
	request := controlplane.JobRequest{Operation: "show", Profile: &profile, RunIDs: []string{f.readyRun(t)}}
	start := make(chan struct{})
	jobs := make([]controlplane.Job, 2)
	reused := make([]bool, 2)
	errors := make([]error, 2)
	var wait sync.WaitGroup
	for index, key := range keys {
		wait.Add(1)
		go func() {
			defer wait.Done()
			<-start
			jobs[index], reused[index], errors[index] = f.service.CreateJob(ctx, f.principal, key, request)
		}()
	}
	close(start)
	wait.Wait()
	for index := range jobs {
		if errors[index] != nil {
			t.Fatalf("job %d=%#v reused=%v err=%v", index, jobs[index], reused[index], errors[index])
		}
	}
	if keys[0] == keys[1] {
		if jobs[0].ID != jobs[1].ID || reused[0] == reused[1] {
			t.Fatal("the same key must create one job and reuse it once")
		}
	} else if jobs[0].ID == jobs[1].ID || reused[0] || reused[1] {
		t.Fatal("different keys must create distinct jobs")
	}
	var inputs int
	if err := f.pool.QueryRow(ctx, `SELECT count(DISTINCT input_id) FROM jobs WHERE id IN($1,$2)`, jobs[0].ID, jobs[1].ID).Scan(&inputs); err != nil {
		t.Fatal(err)
	}
	if inputs != 1 {
		t.Fatalf("normalized inputs=%d", inputs)
	}
}

func TestPendingUploadIsRetryableAndDeletedDigestCanBeUploadedAgain(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	bundleDigest := digest("retryable-upload")
	first, err := f.service.CreateUpload(ctx, f.principal, bundleDigest, 123)
	if err != nil {
		t.Fatal(err)
	}
	retried, err := f.service.CreateUpload(ctx, f.principal, bundleDigest, 123)
	if err != nil || retried.RunID != first.RunID || retried.Key != first.Key {
		t.Fatalf("pending retry=%#v err=%v", retried, err)
	}
	if _, err := f.service.CreateUpload(ctx, f.principal, bundleDigest, 124); !errors.Is(err, controlplane.ErrConflict) {
		t.Fatalf("changed declaration reused: %v", err)
	}
	if err := f.service.DeleteRun(ctx, f.principal, first.RunID); err != nil {
		t.Fatal(err)
	}
	replacement, err := f.service.CreateUpload(ctx, f.principal, bundleDigest, 123)
	if err != nil {
		t.Fatal(err)
	}
	if replacement.RunID == first.RunID || replacement.Key == first.Key {
		t.Fatalf("deleted upload was resurrected: %#v", replacement)
	}
}

func TestEveryOperationResolvesCancellationAtTheDatabase(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	for _, operation := range operations() {
		t.Run(operation.name, func(t *testing.T) {
			jobID, bundleDigest := f.job(t, operation.name, "cancel-"+operation.name)
			claim, err := f.service.Claim(ctx, f.worker, jobID)
			if err != nil {
				t.Fatal(err)
			}
			if cancelled, err := f.service.Cancellation(ctx, jobID, 1, claim.AttemptToken); err != nil || cancelled {
				t.Fatalf("cancellation before any request=%v err=%v", cancelled, err)
			}
			if err := f.service.RequestCancellation(ctx, f.principal, jobID); err != nil {
				t.Fatal(err)
			}
			if cancelled, err := f.service.Cancellation(ctx, jobID, 1, claim.AttemptToken); err != nil || !cancelled {
				t.Fatalf("cancelled attempt observed=%v err=%v", cancelled, err)
			}
			if err := f.service.CompleteAttempt(ctx, jobID, 1, claim.AttemptToken, f.completion(t, jobID, 1, operation, bundleDigest)); !errors.Is(err, controlplane.ErrLeaseLost) {
				t.Fatalf("completion after cancellation: %v", err)
			}
			var state string
			var artifacts int
			if err := f.pool.QueryRow(ctx, "SELECT j.state,(SELECT count(*) FROM artifacts WHERE job_id=j.id) FROM jobs j WHERE j.id=$1", jobID).Scan(&state, &artifacts); err != nil {
				t.Fatal(err)
			}
			if state != "cancelled" || artifacts != 0 {
				t.Fatalf("job state=%q artifacts=%d", state, artifacts)
			}
			if operation.name == "validate" {
				var runState string
				if err := f.pool.QueryRow(ctx, `SELECT r.state::text FROM runs r JOIN job_inputs i ON i.run_a_id=r.id JOIN jobs j ON j.input_id=i.id WHERE j.id=$1`, jobID).Scan(&runState); err != nil {
					t.Fatal(err)
				}
				if runState != "invalid" {
					t.Fatalf("cancelled validation left run in state %q", runState)
				}
			}
		})
	}
}

func TestRunAndAuditListsReturnStableCursorPages(t *testing.T) {
	f := newFixture(t)
	ctx := context.Background()
	for range 4 {
		f.readyRun(t)
	}
	profile := "align-v1"
	request := controlplane.JobRequest{
		Operation: "diff",
		RunIDs:    []string{f.readyRun(t), f.readyRun(t)},
		Profile:   &profile,
	}
	if _, _, err := f.service.CreateJob(ctx, f.principal, "pagination", request); err != nil {
		t.Fatal(err)
	}
	for range 3 {
		if err := f.service.DeleteRun(ctx, f.principal, f.readyRun(t)); err != nil {
			t.Fatal(err)
		}
	}

	allRuns, err := f.service.ListRuns(ctx, f.principal, 100)
	if err != nil || len(allRuns) < 4 {
		t.Fatalf("all runs=%d err=%v", len(allRuns), err)
	}
	var pagedRuns []controlplane.RunView
	cursor := ""
	for {
		page, err := f.service.ListRunPage(ctx, f.principal, cursor, 2)
		if err != nil {
			t.Fatal(err)
		}
		pagedRuns = append(pagedRuns, page.Items...)
		cursor = page.NextCursor
		if cursor == "" {
			break
		}
	}
	if len(pagedRuns) != len(allRuns) {
		t.Fatalf("paged runs=%d all=%d", len(pagedRuns), len(allRuns))
	}
	for index := range allRuns {
		if pagedRuns[index].ID != allRuns[index].ID {
			t.Fatalf("run order differs at %d: %s != %s", index, pagedRuns[index].ID, allRuns[index].ID)
		}
	}
	firstRuns, err := f.service.ListRunPage(ctx, f.principal, "", 2)
	if err != nil || firstRuns.NextCursor == "" {
		t.Fatalf("first run page=%#v err=%v", firstRuns, err)
	}
	foreign := f.principal
	foreign.WorkspaceID = "00000000-0000-4000-8000-000000000099"
	if _, err := f.service.ListRunPage(ctx, foreign, firstRuns.NextCursor, 2); !errors.Is(err, controlplane.ErrInvalidRequest) {
		t.Fatalf("foreign cursor error=%v", err)
	}

	allAudit, err := f.service.ListAudit(ctx, f.principal, 100)
	if err != nil || len(allAudit) < 4 {
		t.Fatalf("all audit=%d err=%v", len(allAudit), err)
	}
	var pagedAudit []controlplane.AuditView
	cursor = ""
	for {
		page, err := f.service.ListAuditPage(ctx, f.principal, cursor, 2)
		if err != nil {
			t.Fatal(err)
		}
		pagedAudit = append(pagedAudit, page.Items...)
		cursor = page.NextCursor
		if cursor == "" {
			break
		}
	}
	if len(pagedAudit) != len(allAudit) {
		t.Fatalf("paged audit=%d all=%d", len(pagedAudit), len(allAudit))
	}
	for index := range allAudit {
		if pagedAudit[index].ID != allAudit[index].ID {
			t.Fatalf("audit order differs at %d: %d != %d", index, pagedAudit[index].ID, allAudit[index].ID)
		}
	}
}
