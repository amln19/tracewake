package controlplane_test

import (
	"context"
	"encoding/json"
	"errors"
	"testing"

	"github.com/amln19/tracewake/controlplane/internal/awstest"
	"github.com/amln19/tracewake/controlplane/internal/controlplane"
	"github.com/amln19/tracewake/controlplane/internal/notify"
)

type failingNotifier struct{ published int }

func (f *failingNotifier) Publish(context.Context, []byte) error {
	f.published++
	return errors.New("queue is unavailable")
}

type discardNotifier struct{}

func (discardNotifier) Publish(context.Context, []byte) error { return nil }

type interruptedNotifier struct {
	failJob    string
	deliveries map[string]int
}

func (n *interruptedNotifier) Publish(_ context.Context, raw []byte) error {
	var payload struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal(raw, &payload); err != nil {
		return err
	}
	if payload.JobID == n.failJob {
		return errors.New("queue unavailable after first delivery")
	}
	n.deliveries[payload.JobID]++
	return nil
}

func TestOutboxRetainsSuccessfulDeliveriesAfterPartialFailure(t *testing.T) {
	f := newFixture(t)
	ctx := t.Context()
	drainOutbox(ctx, t, f.service)
	first, _ := f.job(t, "show", "partial-first")
	second, _ := f.job(t, "show", "partial-second")
	// Other packages may enqueue jobs concurrently in the shared database.
	// Fail only the second job under test, irrespective of interleaved rows.
	notifier := &interruptedNotifier{failJob: second, deliveries: map[string]int{}}
	count, err := f.service.PublishOutbox(ctx, notifier, 100)
	if err == nil || count < 1 || notifier.deliveries[first] != 1 {
		t.Fatalf("published=%d deliveries=%v err=%v", count, notifier.deliveries, err)
	}
	var firstPublished, secondPublished bool
	err = f.pool.QueryRow(ctx, `SELECT
		(SELECT published_at IS NOT NULL FROM outbox WHERE aggregate_id=$1),
		(SELECT published_at IS NOT NULL FROM outbox WHERE aggregate_id=$2)`, first, second).Scan(&firstPublished, &secondPublished)
	if err != nil || !firstPublished || secondPublished {
		t.Fatalf("first published=%v second published=%v err=%v", firstPublished, secondPublished, err)
	}
	notifier.failJob = ""
	if _, err := f.service.PublishOutbox(ctx, notifier, 100); err != nil {
		t.Fatal(err)
	}
	if notifier.deliveries[first] != 1 || notifier.deliveries[second] != 1 {
		t.Fatalf("retry delivered first=%d second=%d", notifier.deliveries[first], notifier.deliveries[second])
	}
}

// drainOutbox empties the backlog so the row a test creates next is the only
// one in flight. Nothing but these tests publishes, so unpublished rows
// accumulate across packages and across runs against a persistent database.
// Past a hundred of them a LIMIT-100 batch stops reaching the row under test,
// and the failure reads as a lost or duplicated notification rather than as a
// full batch of someone else's.
func drainOutbox(ctx context.Context, t *testing.T, service *controlplane.Service) {
	t.Helper()
	for {
		published, err := service.PublishOutbox(ctx, discardNotifier{}, 100)
		if err != nil {
			t.Fatal(err)
		}
		if published == 0 {
			return
		}
	}
}

func TestOutboxPublishesToQueueAndSurvivesFailure(t *testing.T) {
	service, pool, workspace := newTestService(t)
	ctx := context.Background()
	queue := awstest.NewSQS()
	defer queue.Close()
	publisher, err := notify.NewSQS(awstest.Config(queue.Server.URL), queue.QueueURL)
	if err != nil {
		t.Fatal(err)
	}
	drainOutbox(ctx, t, service)
	runA, runB := readyRun(t, pool, workspace), readyRun(t, pool, workspace)
	principal := controlplane.Principal{WorkspaceID: workspace, Scopes: map[string]bool{"jobs:write": true}}
	profile := "align-v1"
	job, _, err := service.CreateJob(ctx, principal, "outbox-"+runA, controlplane.JobRequest{Operation: "diff", RunIDs: []string{runA, runB}, Profile: &profile})
	if err != nil {
		t.Fatal(err)
	}

	broken := &failingNotifier{}
	if _, err := service.PublishOutbox(ctx, broken, 100); err == nil {
		t.Fatal("queue outage reported as success")
	}
	var unpublished int
	if err := pool.QueryRow(ctx, "SELECT count(*) FROM outbox WHERE aggregate_id=$1 AND published_at IS NULL", job.ID).Scan(&unpublished); err != nil {
		t.Fatal(err)
	}
	if unpublished != 1 {
		t.Fatalf("failed publication marked the row published: unpublished=%d", unpublished)
	}

	if _, err := service.PublishOutbox(ctx, publisher, 100); err != nil {
		t.Fatal(err)
	}
	var delivered []string
	for _, body := range queue.Bodies() {
		var payload struct {
			ProtocolVersion int    `json:"protocol_version"`
			JobID           string `json:"job_id"`
			Operation       string `json:"operation"`
		}
		if err := json.Unmarshal([]byte(body), &payload); err != nil {
			t.Fatal(err)
		}
		if payload.ProtocolVersion != 1 || payload.Operation == "" {
			t.Fatalf("payload=%s", body)
		}
		delivered = append(delivered, payload.JobID)
	}
	if len(delivered) == 0 {
		t.Fatal("no notification reached the queue")
	}

	// The count is scoped to this job: the test database is shared, so another
	// test's unpublished row would otherwise look like a republication.
	deliveries := func() int {
		total := 0
		for _, delivered := range delivered {
			if delivered == job.ID {
				total++
			}
		}
		return total
	}
	before := deliveries()
	if _, err := service.PublishOutbox(ctx, publisher, 100); err != nil {
		t.Fatal(err)
	}
	delivered = nil
	for _, body := range queue.Bodies() {
		var payload struct {
			JobID string `json:"job_id"`
		}
		if err := json.Unmarshal([]byte(body), &payload); err != nil {
			t.Fatal(err)
		}
		delivered = append(delivered, payload.JobID)
	}
	if deliveries() != before {
		t.Fatalf("this job was delivered %d times, then %d", before, deliveries())
	}
}

func TestDuplicateDeliveryCreatesOneAttempt(t *testing.T) {
	service, pool, workspace := newTestService(t)
	ctx := context.Background()
	queue := awstest.NewSQS()
	defer queue.Close()
	publisher, err := notify.NewSQS(awstest.Config(queue.Server.URL), queue.QueueURL)
	if err != nil {
		t.Fatal(err)
	}
	drainOutbox(ctx, t, service)
	runA, runB := readyRun(t, pool, workspace), readyRun(t, pool, workspace)
	principal := controlplane.Principal{WorkspaceID: workspace, Scopes: map[string]bool{"jobs:write": true}}
	profile := "align-v1"
	job, _, err := service.CreateJob(ctx, principal, "duplicate-"+runA, controlplane.JobRequest{Operation: "diff", RunIDs: []string{runA, runB}, Profile: &profile})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := service.PublishOutbox(ctx, publisher, 100); err != nil {
		t.Fatal(err)
	}
	// A publisher crash after sending but before recording publication makes the
	// same notification arrive twice.
	if _, err := pool.Exec(ctx, "UPDATE outbox SET published_at=NULL WHERE aggregate_id=$1", job.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := service.PublishOutbox(ctx, publisher, 100); err != nil {
		t.Fatal(err)
	}
	if len(queue.Bodies()) < 2 {
		t.Fatalf("expected a duplicate delivery, got %d", len(queue.Bodies()))
	}
	worker, _, err := service.CreateWorkerCredential(ctx)
	if err != nil {
		t.Fatal(err)
	}
	var version int64
	if err := pool.QueryRow(ctx, "SELECT row_version FROM jobs WHERE id=$1", job.ID).Scan(&version); err != nil {
		t.Fatal(err)
	}
	if _, err := service.ClaimNotification(ctx, worker, job.ID, version, "diff", ""); err != nil {
		t.Fatal(err)
	}
	if _, err := service.ClaimNotification(ctx, worker, job.ID, version, "diff", ""); !errors.Is(err, controlplane.ErrConflict) {
		t.Fatalf("duplicate delivery claimed twice: %v", err)
	}
	var attempts int
	if err := pool.QueryRow(ctx, "SELECT count(*) FROM job_attempts WHERE job_id=$1", job.ID).Scan(&attempts); err != nil {
		t.Fatal(err)
	}
	if attempts != 1 {
		t.Fatalf("attempts=%d", attempts)
	}
}

func TestRetriedAttemptReportsProgressFromItsOwnSequence(t *testing.T) {
	service, pool, workspace := newTestService(t)
	ctx := context.Background()
	runA, runB := readyRun(t, pool, workspace), readyRun(t, pool, workspace)
	principal := controlplane.Principal{WorkspaceID: workspace, Scopes: map[string]bool{"jobs:write": true}}
	profile := "align-v1"
	job, _, err := service.CreateJob(ctx, principal, "progress-"+runA, controlplane.JobRequest{Operation: "diff", RunIDs: []string{runA, runB}, Profile: &profile})
	if err != nil {
		t.Fatal(err)
	}
	worker, _, err := service.CreateWorkerCredential(ctx)
	if err != nil {
		t.Fatal(err)
	}
	first, err := service.Claim(ctx, worker, job.ID)
	if err != nil {
		t.Fatal(err)
	}
	for _, sequence := range []int64{1, 2} {
		if err := service.UpdateProgress(ctx, job.ID, 1, first.AttemptToken, controlplane.Progress{Sequence: sequence, Stage: "analyzing", Message: "working"}); err != nil {
			t.Fatal(err)
		}
	}
	if _, err := pool.Exec(ctx, "UPDATE job_attempts SET lease_expires_at=transaction_timestamp()-interval '1 second' WHERE job_id=$1 AND attempt_number=1", job.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := service.Reconcile(ctx, 100); err != nil {
		t.Fatal(err)
	}
	if _, err := pool.Exec(ctx, "UPDATE jobs SET retry_at=transaction_timestamp()-interval '1 second' WHERE id=$1", job.ID); err != nil {
		t.Fatal(err)
	}
	if _, err := service.Reconcile(ctx, 100); err != nil {
		t.Fatal(err)
	}
	second, err := service.Claim(ctx, worker, job.ID)
	if err != nil {
		t.Fatal(err)
	}
	if err := service.UpdateProgress(ctx, job.ID, second.Attempt, second.AttemptToken, controlplane.Progress{Sequence: 1, Stage: "downloading", Message: "downloading immutable inputs"}); err != nil {
		t.Fatalf("retried attempt could not report progress: %v", err)
	}
	view, err := service.GetJob(ctx, principal, job.ID)
	if err != nil {
		t.Fatal(err)
	}
	if view.Progress == nil || view.Progress.AttemptNumber != second.Attempt || view.Progress.Sequence != 1 {
		t.Fatalf("progress=%#v", view.Progress)
	}
	if err := service.UpdateProgress(ctx, job.ID, 1, first.AttemptToken, controlplane.Progress{Sequence: 3, Stage: "analyzing", Message: "stale"}); !errors.Is(err, controlplane.ErrLeaseLost) {
		t.Fatalf("stale attempt reported progress: %v", err)
	}
}

func TestOutboxPayloadsCarryNoSensitiveContent(t *testing.T) {
	service, pool, workspace := newTestService(t)
	ctx := context.Background()
	runA, runB := readyRun(t, pool, workspace), readyRun(t, pool, workspace)
	principal := controlplane.Principal{WorkspaceID: workspace, Scopes: map[string]bool{"jobs:write": true}}
	profile := "align-v1"
	job, _, err := service.CreateJob(ctx, principal, "payload-"+runA, controlplane.JobRequest{Operation: "diff", RunIDs: []string{runA, runB}, Profile: &profile})
	if err != nil {
		t.Fatal(err)
	}
	var payload map[string]any
	if err := pool.QueryRow(ctx, "SELECT payload FROM outbox WHERE aggregate_id=$1", job.ID).Scan(&payload); err != nil {
		t.Fatal(err)
	}
	allowed := map[string]bool{"protocol_version": true, "job_id": true, "job_version": true, "operation": true}
	for field := range payload {
		if !allowed[field] {
			t.Fatalf("notification carries %q", field)
		}
	}
}
