package controlplane

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"strings"
	"time"

	"github.com/amln19/tracewake/controlplane/internal/telemetry"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"go.opentelemetry.io/otel/attribute"
	"go.opentelemetry.io/otel/trace"
)

const (
	leaseDuration = 60 * time.Second
	firstBackoff  = 5 * time.Second
	secondBackoff = 30 * time.Second
)

var (
	ErrConflict            = errors.New("conflict")
	ErrIdempotencyConflict = errors.New("idempotency conflict")
	ErrInvalidRequest      = errors.New("invalid request")
	// ErrUnsupported names work this deployment does not implement, which no
	// change of state can make acceptable.
	ErrUnsupported = errors.New("unsupported")
	ErrLeaseLost   = errors.New("lease lost")
	ErrNotFound    = errors.New("not found")
)

type JobRequest struct {
	Operation string   `json:"operation"`
	RunIDs    []string `json:"run_ids"`
	Profile   *string  `json:"profile"`
}

type Job struct {
	ID      string
	State   string
	Attempt *int
}

type Claim struct {
	JobID        string
	Attempt      int
	AttemptToken string
	LeaseExpires time.Time
	Operation    string
	Profile      *string
	Inputs       []InputArtifact
}

type InputArtifact struct {
	ArtifactID    string  `json:"artifact_id"`
	ObjectKey     string  `json:"object_key"`
	ObjectVersion string  `json:"object_version"`
	Digest        string  `json:"digest"`
	Size          int64   `json:"size"`
	MediaType     string  `json:"media_type"`
	SchemaName    *string `json:"schema_name"`
	SchemaVersion *int    `json:"schema_version"`
}

type Upload struct {
	RunID, Key, Digest string
	Size               int64
	State              string
	Version            *string
}

func (s *Service) CreateUpload(ctx context.Context, principal Principal, digest string, size int64) (Upload, error) {
	if !validDigest(digest) || size < 0 || size > 256*1024*1024 {
		return Upload{}, fmt.Errorf("%w: upload declaration is invalid", ErrInvalidRequest)
	}
	runID, err := newID()
	if err != nil {
		return Upload{}, err
	}
	key := "workspaces/" + principal.WorkspaceID + "/runs/" + runID + "/bundle.tar"
	if _, err := s.pool.Exec(ctx, `INSERT INTO runs (id,workspace_id,declared_bundle_format,declared_bundle_digest,declared_bundle_size,bundle_object_key)
        VALUES ($1,$2,1,$3,$4,$5)`, runID, principal.WorkspaceID, digest, size, key); err != nil {
		var databaseError *pgconn.PgError
		if !errors.As(err, &databaseError) || databaseError.Code != "23505" || databaseError.ConstraintName != "runs_workspace_active_digest_idx" {
			return Upload{}, fmt.Errorf("create upload: %w", err)
		}
		var existing Upload
		err = s.pool.QueryRow(ctx, `SELECT id,bundle_object_key,declared_bundle_digest,declared_bundle_size,state,bundle_object_version
			FROM runs WHERE workspace_id=$1 AND declared_bundle_digest=$2 AND declared_bundle_size=$3 AND state='pending' AND retention_expires_at>transaction_timestamp()`,
			principal.WorkspaceID, digest, size).Scan(&existing.RunID, &existing.Key, &existing.Digest, &existing.Size, &existing.State, &existing.Version)
		if errors.Is(err, pgx.ErrNoRows) {
			return Upload{}, ErrConflict
		}
		if err != nil {
			return Upload{}, fmt.Errorf("reuse pending upload: %w", err)
		}
		return existing, nil
	}
	return Upload{RunID: runID, Key: key, Digest: digest, Size: size}, nil
}

func (s *Service) CompleteUpload(ctx context.Context, principal Principal, runID, version, digest string, size int64) error {
	if !validID(runID) || version == "" || len(version) > 256 || !validDigest(digest) || size < 0 || size > 256*1024*1024 {
		return ErrInvalidRequest
	}
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback(ctx) }()
	command, err := tx.Exec(ctx, `UPDATE runs SET state='validating',bundle_object_version=$3,uploaded_at=transaction_timestamp(),row_version=row_version+1
        WHERE id=$1 AND workspace_id=$2 AND state='pending' AND retention_expires_at>transaction_timestamp() AND declared_bundle_digest=$4 AND declared_bundle_size=$5`, runID, principal.WorkspaceID, version, digest, size)
	if err != nil {
		return fmt.Errorf("complete upload: %w", err)
	}
	if command.RowsAffected() != 1 {
		// A concurrent request may have recorded this exact object while
		// this caller was verifying the bytes. Avoid a second validation job.
		var identical bool
		err := tx.QueryRow(ctx, `SELECT EXISTS (
			SELECT 1 FROM runs WHERE id=$1 AND workspace_id=$2 AND state IN ('validating','ready','invalid')
			AND retention_expires_at>transaction_timestamp() AND bundle_object_version=$3
			AND declared_bundle_digest=$4 AND declared_bundle_size=$5
		)`, runID, principal.WorkspaceID, version, digest, size).Scan(&identical)
		if err != nil {
			return fmt.Errorf("check repeated upload completion: %w", err)
		}
		if identical {
			return nil
		}
		return ErrConflict
	}
	inputID, err := newID()
	if err != nil {
		return err
	}
	jobID, err := newID()
	if err != nil {
		return err
	}
	normalized, err := normalizedValidationDigest(runID)
	if err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `INSERT INTO job_inputs (id,workspace_id,operation,run_a_id,normalized_digest) VALUES ($1,$2,'validate',$3,$4)`, inputID, principal.WorkspaceID, runID, normalized); err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, "INSERT INTO jobs (id,workspace_id,input_id) VALUES ($1,$2,$3)", jobID, principal.WorkspaceID, inputID); err != nil {
		return err
	}
	payload, err := notificationPayload(ctx, jobID, 1, "validate")
	if err != nil {
		return err
	}
	if _, err := tx.Exec(ctx, `INSERT INTO outbox (aggregate_type,aggregate_id,aggregate_version,topic,payload) VALUES ('job',$1,1,'job.created',$2)`, jobID, payload); err != nil {
		return err
	}
	if err := tx.Commit(ctx); err != nil {
		return err
	}
	s.metrics.JobCreated(ctx, "validate")
	return nil
}

func (s *Service) UploadFor(ctx context.Context, principal Principal, runID string) (Upload, error) {
	if !validID(runID) {
		return Upload{}, ErrNotFound
	}
	var upload Upload
	err := s.pool.QueryRow(ctx, `SELECT id,bundle_object_key,declared_bundle_digest,declared_bundle_size,state,bundle_object_version FROM runs WHERE id=$1 AND workspace_id=$2 AND state<>'deleted' AND retention_expires_at>transaction_timestamp()`, runID, principal.WorkspaceID).Scan(&upload.RunID, &upload.Key, &upload.Digest, &upload.Size, &upload.State, &upload.Version)
	if errors.Is(err, pgx.ErrNoRows) {
		return Upload{}, ErrNotFound
	}
	if err != nil {
		return Upload{}, fmt.Errorf("read upload: %w", err)
	}
	return upload, nil
}

// The profile each analysis operation must name, and how many runs it consumes.
// Mirrors REQUIRED_PROFILE and REQUIRED_RUNS in tracewake/contracts.py; Python
// is authoritative and this table must not drift from it.
var analysisOperations = map[string]struct {
	profile string
	runs    int
}{
	"diff": {profile: "align-v1", runs: 2},
	"show": {profile: "timeline-v1", runs: 1},
}

func normalizedDigest(request JobRequest) (string, error) {
	shape, ok := analysisOperations[request.Operation]
	if !ok {
		return "", fmt.Errorf("%w: job operation %q", ErrUnsupported, request.Operation)
	}
	expected := shape.runs
	if request.Profile == nil || *request.Profile != shape.profile {
		return "", fmt.Errorf("%w: %s requires analysis profile %s", ErrUnsupported, request.Operation, shape.profile)
	}
	if len(request.RunIDs) != expected {
		return "", fmt.Errorf("%w: job has invalid run identities", ErrInvalidRequest)
	}
	if request.RunIDs[0] == "" || (expected == 2 && (request.RunIDs[1] == "" || request.RunIDs[0] == request.RunIDs[1])) {
		return "", fmt.Errorf("%w: job has invalid run identities", ErrInvalidRequest)
	}
	encoded, err := json.Marshal(request)
	if err != nil {
		return "", fmt.Errorf("encode normalized job input: %w", err)
	}
	digest := sha256.Sum256(encoded)
	return hex.EncodeToString(digest[:]), nil
}

func normalizedValidationDigest(runID string) (string, error) {
	data, err := json.Marshal(struct {
		Operation string `json:"operation"`
		RunID     string `json:"run_id"`
	}{"validate", runID})
	if err != nil {
		return "", err
	}
	digest := sha256.Sum256(data)
	return hex.EncodeToString(digest[:]), nil
}

func (s *Service) CreateJob(ctx context.Context, principal Principal, key string, request JobRequest) (Job, bool, error) {
	if !validIdempotencyKey(key) {
		return Job{}, false, fmt.Errorf("%w: idempotency key must contain 1 to 255 visible ASCII characters", ErrInvalidRequest)
	}
	// PostgreSQL and Python treat differently cased UUIDs as the same ID.
	// Normalize before the distinctness check and idempotency digest.
	request.RunIDs = append([]string(nil), request.RunIDs...)
	for index, runID := range request.RunIDs {
		if !validID(runID) {
			return Job{}, false, fmt.Errorf("%w: job has invalid run identities", ErrInvalidRequest)
		}
		request.RunIDs[index] = strings.ToLower(runID)
	}
	digest, err := normalizedDigest(request)
	if err != nil {
		return Job{}, false, err
	}
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return Job{}, false, fmt.Errorf("begin job transaction: %w", err)
	}
	defer func() { _ = tx.Rollback(ctx) }()
	// Reserve the key before creating any work. A concurrent caller waits for
	// the winner, and an expired key can be replaced before the retention sweep.
	jobID, err := newID()
	if err != nil {
		return Job{}, false, err
	}
	reservation, err := tx.Exec(ctx, `INSERT INTO idempotency_records (workspace_id,operation,idempotency_key,request_digest,response_kind,response_id)
		VALUES ($1,'create_job',$2,$3,'job',$4)
		ON CONFLICT (workspace_id,operation,idempotency_key) DO UPDATE
		SET request_digest=EXCLUDED.request_digest,response_id=EXCLUDED.response_id,
			created_at=EXCLUDED.created_at,expires_at=EXCLUDED.expires_at
		WHERE idempotency_records.expires_at<=transaction_timestamp()`, principal.WorkspaceID, key, digest, jobID)
	if err != nil {
		return Job{}, false, fmt.Errorf("reserve idempotency key: %w", err)
	}
	if reservation.RowsAffected() == 0 {
		var responseID, existingDigest string
		err = tx.QueryRow(ctx, `SELECT response_id, request_digest FROM idempotency_records
			WHERE workspace_id=$1 AND operation='create_job' AND idempotency_key=$2`, principal.WorkspaceID, key).Scan(&responseID, &existingDigest)
		if err != nil {
			return Job{}, false, fmt.Errorf("read idempotency record: %w", err)
		}
		if existingDigest != digest {
			return Job{}, false, ErrIdempotencyConflict
		}
		job, err := getJob(ctx, tx, principal.WorkspaceID, responseID)
		return job, true, err
	}
	for _, runID := range request.RunIDs {
		var ready bool
		err := tx.QueryRow(ctx, "SELECT state = 'ready' FROM runs WHERE id=$1 AND workspace_id=$2 AND retention_expires_at>transaction_timestamp() FOR SHARE", runID, principal.WorkspaceID).Scan(&ready)
		if errors.Is(err, pgx.ErrNoRows) {
			return Job{}, false, ErrConflict
		}
		if err != nil {
			return Job{}, false, fmt.Errorf("check input readiness: %w", err)
		}
		if !ready {
			return Job{}, false, ErrConflict
		}
	}
	inputID, err := newID()
	if err != nil {
		return Job{}, false, err
	}
	var runB *string
	if len(request.RunIDs) == 2 {
		runB = &request.RunIDs[1]
	}
	command, err := tx.Exec(ctx, `INSERT INTO job_inputs (id,workspace_id,operation,run_a_id,run_b_id,analysis_profile,normalized_digest)
		VALUES ($1,$2,$3,$4,$5,$6,$7) ON CONFLICT (workspace_id,normalized_digest) DO NOTHING`, inputID, principal.WorkspaceID, request.Operation, request.RunIDs[0], runB, request.Profile, digest)
	if err != nil {
		return Job{}, false, fmt.Errorf("insert job input: %w", err)
	}
	if command.RowsAffected() == 0 {
		if err := tx.QueryRow(ctx, `SELECT id FROM job_inputs WHERE workspace_id=$1 AND normalized_digest=$2`, principal.WorkspaceID, digest).Scan(&inputID); err != nil {
			return Job{}, false, fmt.Errorf("reuse normalized job input: %w", err)
		}
	}
	if _, err := tx.Exec(ctx, "INSERT INTO jobs (id,workspace_id,input_id) VALUES ($1,$2,$3)", jobID, principal.WorkspaceID, inputID); err != nil {
		return Job{}, false, fmt.Errorf("insert job: %w", err)
	}
	payload, err := notificationPayload(ctx, jobID, 1, request.Operation)
	if err != nil {
		return Job{}, false, err
	}
	if _, err := tx.Exec(ctx, `INSERT INTO outbox (aggregate_type,aggregate_id,aggregate_version,topic,payload)
        VALUES ('job',$1,1,'job.created',$2)`, jobID, payload); err != nil {
		return Job{}, false, fmt.Errorf("insert job outbox: %w", err)
	}
	if _, err := tx.Exec(ctx, `INSERT INTO audit_records (workspace_id,aggregate_type,aggregate_id,event_type,actor_type,payload)
        VALUES ($1,'job',$2,'job.created','tenant',$3)`, principal.WorkspaceID, jobID, []byte(`{"state":"queued"}`)); err != nil {
		return Job{}, false, fmt.Errorf("audit job creation: %w", err)
	}
	if err := tx.Commit(ctx); err != nil {
		return Job{}, false, fmt.Errorf("commit job transaction: %w", err)
	}
	s.metrics.JobCreated(ctx, request.Operation)
	return Job{ID: jobID, State: "queued"}, false, nil
}

func validIdempotencyKey(key string) bool {
	if len(key) == 0 || len(key) > 255 {
		return false
	}
	for index := range len(key) {
		if key[index] < '!' || key[index] > '~' {
			return false
		}
	}
	return true
}

func validDigest(digest string) bool {
	if len(digest) != 64 {
		return false
	}
	for index := range len(digest) {
		if (digest[index] < '0' || digest[index] > '9') && (digest[index] < 'a' || digest[index] > 'f') {
			return false
		}
	}
	return true
}

func (s *Service) Claim(ctx context.Context, workerID, jobID string) (Claim, error) {
	return s.claim(ctx, workerID, jobID, 0, "", "")
}

// ClaimNotification starts an attempt for one delivered notification. The
// notification's trace context, when present, continues the trace that created
// the job instead of beginning a disconnected one.
func (s *Service) ClaimNotification(ctx context.Context, workerID, jobID string, jobVersion int64, operation, parent string) (Claim, error) {
	if !validID(jobID) || jobVersion < 1 || operation == "" {
		return Claim{}, ErrInvalidRequest
	}
	return s.claim(ctx, workerID, jobID, jobVersion, operation, parent)
}

func (s *Service) claim(ctx context.Context, workerID, jobID string, expectedVersion int64, expectedOperation, parent string) (Claim, error) {
	ctx, span := telemetry.Span(telemetry.Continue(ctx, parent), "job.claim", trace.SpanKindConsumer)
	defer span.End()
	span.SetAttributes(attribute.String("tracewake.job_id", jobID))
	transaction, err := s.pool.Begin(ctx)
	if err != nil {
		return Claim{}, fmt.Errorf("begin claim: %w", err)
	}
	defer func() { _ = transaction.Rollback(ctx) }()
	var state, operation string
	var profile *string
	var next int
	var rowVersion int64
	var workspaceID string
	var queuedSeconds float64
	var fencedSeconds *float64
	err = transaction.QueryRow(ctx, `SELECT j.state, i.operation, i.analysis_profile, COALESCE((SELECT max(a.attempt_number) FROM job_attempts a WHERE a.job_id=j.id),0)+1,j.row_version,j.workspace_id,
        EXTRACT(EPOCH FROM (transaction_timestamp()-j.created_at)),
        EXTRACT(EPOCH FROM (transaction_timestamp()-(SELECT max(a.finished_at) FROM job_attempts a WHERE a.job_id=j.id)))
        FROM jobs j JOIN job_inputs i ON i.id=j.input_id
		WHERE j.id=$1 FOR UPDATE OF j`, jobID).Scan(&state, &operation, &profile, &next, &rowVersion, &workspaceID, &queuedSeconds, &fencedSeconds)
	if errors.Is(err, pgx.ErrNoRows) {
		return Claim{}, ErrConflict
	}
	if err != nil {
		return Claim{}, fmt.Errorf("lock job: %w", err)
	}
	if expectedOperation != "" && operation != expectedOperation {
		return Claim{}, ErrInvalidRequest
	}
	if state != "queued" || next > 3 || (expectedVersion > 0 && expectedVersion != rowVersion) {
		return Claim{}, ErrConflict
	}
	prefix, err := randomPrefix("attempt")
	if err != nil {
		return Claim{}, err
	}
	token, verifier, err := s.workers.NewToken(prefix)
	if err != nil {
		return Claim{}, err
	}
	var lease time.Time
	if err := transaction.QueryRow(ctx, "SELECT statement_timestamp() + $1::interval", leaseDuration.String()).Scan(&lease); err != nil {
		return Claim{}, fmt.Errorf("read database lease time: %w", err)
	}
	if _, err := transaction.Exec(ctx, `INSERT INTO job_attempts (job_id,attempt_number,worker_id,token_verifier,token_pepper_version,lease_expires_at)
		VALUES ($1,$2,$3,$4,$5,$6)`, jobID, next, workerID, verifier, s.workers.CurrentVersion, lease); err != nil {
		return Claim{}, fmt.Errorf("insert attempt: %w", err)
	}
	if _, err := transaction.Exec(ctx, `UPDATE jobs SET state='running',current_attempt_number=$2,retry_at=NULL,updated_at=transaction_timestamp(),row_version=row_version+1
        WHERE id=$1 AND state='queued'`, jobID, next); err != nil {
		return Claim{}, fmt.Errorf("mark job running: %w", err)
	}
	if _, err := transaction.Exec(ctx, `INSERT INTO audit_records(workspace_id,aggregate_type,aggregate_id,event_type,actor_type,actor_id,payload) VALUES($1,'job',$2,'attempt.claimed','worker',$3,jsonb_build_object('attempt',$4::integer))`, workspaceID, jobID, workerID, next); err != nil {
		return Claim{}, fmt.Errorf("audit claim: %w", err)
	}
	rows, err := transaction.Query(ctx, `SELECT r.id,r.bundle_object_key,r.bundle_object_version,r.declared_bundle_digest,r.declared_bundle_size FROM jobs j JOIN job_inputs i ON i.id=j.input_id JOIN runs r ON r.id IN(i.run_a_id,i.run_b_id) WHERE j.id=$1 AND r.retention_expires_at>transaction_timestamp() AND ((i.operation='validate' AND r.state='validating') OR (i.operation<>'validate' AND r.state='ready')) ORDER BY CASE WHEN r.id=i.run_a_id THEN 0 ELSE 1 END`, jobID)
	if err != nil {
		return Claim{}, err
	}
	var inputs []InputArtifact
	for rows.Next() {
		var value InputArtifact
		if err := rows.Scan(&value.ArtifactID, &value.ObjectKey, &value.ObjectVersion, &value.Digest, &value.Size); err != nil {
			rows.Close()
			return Claim{}, err
		}
		value.MediaType = "application/x-tar"
		inputs = append(inputs, value)
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return Claim{}, fmt.Errorf("read claim inputs: %w", err)
	}
	expectedInputs := 1
	if shape, ok := analysisOperations[operation]; ok {
		expectedInputs = shape.runs
	}
	if len(inputs) != expectedInputs {
		return Claim{}, ErrConflict
	}
	if err := transaction.Commit(ctx); err != nil {
		return Claim{}, fmt.Errorf("commit claim: %w", err)
	}
	span.SetAttributes(attribute.Int("tracewake.attempt", next), attribute.String("tracewake.operation", operation))
	var recovered time.Duration
	if fencedSeconds != nil {
		recovered = time.Duration(*fencedSeconds * float64(time.Second))
	}
	s.metrics.AttemptClaimed(ctx, operation, next, time.Duration(queuedSeconds*float64(time.Second)), recovered)
	return Claim{JobID: jobID, Attempt: next, AttemptToken: token, LeaseExpires: lease, Operation: operation, Profile: profile, Inputs: inputs}, nil
}

func getJob(ctx context.Context, q interface {
	QueryRow(context.Context, string, ...any) pgx.Row
}, workspaceID, jobID string) (Job, error) {
	var job Job
	if err := q.QueryRow(ctx, "SELECT id,state,current_attempt_number FROM jobs WHERE id=$1 AND workspace_id=$2", jobID, workspaceID).Scan(&job.ID, &job.State, &job.Attempt); err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return Job{}, ErrConflict
		}
		return Job{}, fmt.Errorf("read job: %w", err)
	}
	return job, nil
}
