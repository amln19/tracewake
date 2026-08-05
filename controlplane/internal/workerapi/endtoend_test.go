package workerapi_test

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"

	"github.com/amln19/tracewake/controlplane/internal/artifacts"
	"github.com/amln19/tracewake/controlplane/internal/awstest"
	"github.com/amln19/tracewake/controlplane/internal/controlplane"
	"github.com/amln19/tracewake/controlplane/internal/httpapi"
	"github.com/amln19/tracewake/controlplane/internal/store"
	"github.com/amln19/tracewake/controlplane/internal/workerapi"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/jackc/pgx/v5/pgxpool"
)

type deployment struct {
	service     *controlplane.Service
	pool        *pgxpool.Pool
	artifacts   artifacts.Store
	public      *httptest.Server
	private     *httptest.Server
	workspace   string
	token       string
	workerID    string
	workerToken string
}

func hexDigest(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

// newDeployment starts the public and private APIs over either local storage
// or object storage, so one lifecycle test proves both deployments.
func newDeployment(t *testing.T, hosted bool) *deployment {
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
	ring := controlplane.KeyRing{CurrentVersion: 1, Current: []byte("end-to-end-test-pepper-material!!")}
	service, err := controlplane.New(database.Pool(), ring, ring)
	if err != nil {
		t.Fatal(err)
	}
	local, err := artifacts.NewFilesystem(t.TempDir(), []byte("object-url-signing-key-for-tests!"))
	if err != nil {
		t.Fatal(err)
	}
	var artifactStore artifacts.Store = local
	if hosted {
		fake := awstest.NewS3("tracewake-artifacts")
		t.Cleanup(fake.Close)
		artifactStore, err = artifacts.NewS3(awstest.Config(fake.Server.URL), fake.Bucket, func(options *s3.Options) {
			options.UsePathStyle = true
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	publicMux := http.NewServeMux()
	privateMux := http.NewServeMux()
	if !hosted {
		publicMux.Handle("/objects/", local.Handler())
		privateMux.Handle("/objects/", local.Handler())
	}
	public := httptest.NewServer(publicMux)
	private := httptest.NewServer(privateMux)
	t.Cleanup(public.Close)
	t.Cleanup(private.Close)
	publicMux.Handle("/", httpapi.New(service, artifactStore, public.URL).Handler())
	resultSchema, err := os.ReadFile("../../../contracts/schemas/v1/result-envelope.schema.json")
	if err != nil {
		t.Fatal(err)
	}
	workerAPI, err := workerapi.New(service, artifactStore, private.URL, resultSchema)
	if err != nil {
		t.Fatal(err)
	}
	privateMux.Handle("/", workerAPI.Handler())
	workspace, token, err := service.CreateWorkspace(ctx, "end-to-end", []string{"runs:read", "runs:write", "jobs:read", "jobs:write", "artifacts:read", "audit:read"})
	if err != nil {
		t.Fatal(err)
	}
	workerID, workerToken, err := service.CreateWorkerCredential(ctx)
	if err != nil {
		t.Fatal(err)
	}
	return &deployment{
		service: service, pool: database.Pool(), artifacts: artifactStore, public: public, private: private,
		workspace: workspace, token: token, workerID: workerID, workerToken: workerToken,
	}
}

// notificationFor reads the queued notification this run's mandatory
// validation job created, ignoring unrelated work in the shared test database.
func (d *deployment) notificationFor(t *testing.T, runID string) map[string]any {
	t.Helper()
	var payload map[string]any
	err := d.pool.QueryRow(context.Background(), `SELECT o.payload FROM outbox o
        JOIN jobs j ON j.id=o.aggregate_id JOIN job_inputs i ON i.id=j.input_id
        WHERE i.run_a_id=$1 AND o.topic='job.created' ORDER BY o.id DESC LIMIT 1`, runID).Scan(&payload)
	if err != nil {
		t.Fatal(err)
	}
	return payload
}

func (d *deployment) call(t *testing.T, method, url, token string, body any, headers map[string]string) (int, map[string]any) {
	t.Helper()
	var payload io.Reader
	if body != nil {
		raw, err := json.Marshal(body)
		if err != nil {
			t.Fatal(err)
		}
		payload = bytes.NewReader(raw)
	}
	request, err := http.NewRequest(method, url, payload)
	if err != nil {
		t.Fatal(err)
	}
	request.Header.Set("Authorization", "Bearer "+token)
	if body != nil {
		request.Header.Set("Content-Type", "application/json")
	}
	for name, value := range headers {
		request.Header.Set(name, value)
	}
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	defer response.Body.Close()
	raw, _ := io.ReadAll(response.Body)
	decoded := map[string]any{}
	if len(raw) > 0 {
		_ = json.Unmarshal(raw, &decoded)
	}
	return response.StatusCode, decoded
}

func transfer(t *testing.T, method, url string, headers map[string]any, body []byte) *http.Response {
	t.Helper()
	var payload io.Reader
	if body != nil {
		payload = bytes.NewReader(body)
	}
	request, err := http.NewRequest(method, url, payload)
	if err != nil {
		t.Fatal(err)
	}
	for name, value := range headers {
		if text, ok := value.(string); ok {
			request.Header.Set(name, text)
		}
	}
	response, err := http.DefaultClient.Do(request)
	if err != nil {
		t.Fatal(err)
	}
	return response
}

func objectVersion(t *testing.T, response *http.Response) string {
	t.Helper()
	version := response.Header.Get("x-amz-version-id")
	if version == "" {
		version = response.Header.Get("Tracewake-Object-Version")
	}
	if version == "" {
		t.Fatal("object store reported no immutable version")
	}
	return version
}

// declare asks for an attempt-scoped object key the way a worker does.
func (d *deployment) declare(t *testing.T, jobID, kind, mediaType string, body []byte, headers map[string]string) (int, map[string]any) {
	t.Helper()
	return d.call(t, "POST", d.private.URL+"/internal/v1/jobs/"+jobID+"/attempts/1/artifacts", d.workerToken,
		map[string]any{"protocol_version": 1, "attempt_number": 1, "kind": kind, "media_type": mediaType, "digest": hexDigest(body), "size": len(body)}, headers)
}

func TestMissingRequiredFieldsDoNotBecomeZeroValues(t *testing.T) {
	deployed := newDeployment(t, false)
	digest := hexDigest(nil)
	uploads := deployed.public.URL + "/v1/runs/uploads"
	for _, size := range []any{nil, 0} {
		request := map[string]any{"bundle_format_version": 1, "bundle_digest": digest}
		if size != nil {
			request["bundle_size"] = size
		}
		status, _ := deployed.call(t, "POST", uploads, deployed.token, request, nil)
		want := http.StatusBadRequest
		if size != nil {
			want = http.StatusCreated
		}
		if status != want {
			t.Errorf("bundle_size=%v: status=%d, want %d", size, status, want)
		}
	}

	principal := controlplane.Principal{WorkspaceID: deployed.workspace}
	upload, err := deployed.service.CreateUpload(t.Context(), principal, hexDigest([]byte("test")), 4)
	if err != nil {
		t.Fatal(err)
	}
	if err := deployed.service.CompleteUpload(t.Context(), principal, upload.RunID, "v1", upload.Digest, upload.Size); err != nil {
		t.Fatal(err)
	}
	status, claim := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/claims", deployed.workerToken,
		map[string]any{"protocol_version": 1, "worker_id": deployed.workerID, "notification": deployed.notificationFor(t, upload.RunID)}, nil)
	if status != http.StatusCreated {
		t.Fatal(claim)
	}
	job := claim["job_id"].(string)
	base := deployed.private.URL + "/internal/v1/jobs/" + job + "/attempts/1"
	headers := map[string]string{"Tracewake-Attempt-Token": claim["attempt_token"].(string)}
	for _, request := range []struct {
		method, path string
		body         map[string]any
	}{
		{"PUT", "/heartbeat", map[string]any{"protocol_version": 1, "attempt_number": 1}},
		{"POST", "/artifacts", map[string]any{"protocol_version": 1, "attempt_number": 1, "kind": "validation_json", "media_type": "application/json", "digest": digest}},
		{"POST", "/fail", map[string]any{"schema_version": 1, "code": "invalid_bundle", "message": "invalid"}},
	} {
		status, _ := deployed.call(t, request.method, base+request.path, deployed.workerToken, request.body, headers)
		if status != http.StatusBadRequest {
			t.Errorf("%s: status=%d, want 400", request.path, status)
		}
	}
	var state string
	if err := deployed.pool.QueryRow(t.Context(), "SELECT state FROM jobs WHERE id=$1", job).Scan(&state); err != nil || state != "running" {
		t.Fatalf("job state=%s err=%v", state, err)
	}
}

func TestTenantCannotCancelMandatoryValidation(t *testing.T) {
	deployed := newDeployment(t, false)
	principal := controlplane.Principal{WorkspaceID: deployed.workspace}
	upload, err := deployed.service.CreateUpload(t.Context(), principal, hexDigest([]byte("test")), 4)
	if err != nil {
		t.Fatal(err)
	}
	if err := deployed.service.CompleteUpload(t.Context(), principal, upload.RunID, "v1", upload.Digest, upload.Size); err != nil {
		t.Fatal(err)
	}
	notification := deployed.notificationFor(t, upload.RunID)
	job := notification["job_id"].(string)
	status, _ := deployed.call(t, "POST", deployed.public.URL+"/v1/jobs/"+job+"/cancel", deployed.token, nil, nil)
	if status != http.StatusNotFound {
		t.Fatalf("validation cancellation status=%d", status)
	}
	status, claim := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/claims", deployed.workerToken,
		map[string]any{"protocol_version": 1, "worker_id": deployed.workerID, "notification": notification}, nil)
	if status != http.StatusCreated {
		t.Fatalf("validation was no longer claimable after the 404: status=%d body=%v", status, claim)
	}
}

func TestClaimRequiresAValidNotificationMatchingTheJob(t *testing.T) {
	deployed := newDeployment(t, false)
	principal := controlplane.Principal{WorkspaceID: deployed.workspace}
	upload, err := deployed.service.CreateUpload(t.Context(), principal, hexDigest([]byte("test")), 4)
	if err != nil {
		t.Fatal(err)
	}
	if err := deployed.service.CompleteUpload(t.Context(), principal, upload.RunID, "v1", upload.Digest, upload.Size); err != nil {
		t.Fatal(err)
	}
	notification := deployed.notificationFor(t, upload.RunID)
	for _, invalid := range []struct {
		field string
		value any
	}{
		{"job_version", 0},
		{"operation", "show"},
		{"traceparent", "invalid"},
	} {
		original := notification[invalid.field]
		notification[invalid.field] = invalid.value
		status, _ := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/claims", deployed.workerToken,
			map[string]any{"protocol_version": 1, "worker_id": deployed.workerID, "notification": notification}, nil)
		if status != http.StatusUnprocessableEntity {
			t.Fatalf("invalid %s: status=%d, want 422", invalid.field, status)
		}
		notification[invalid.field] = original
	}
	status, body := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/claims", deployed.workerToken,
		map[string]any{"protocol_version": 1, "worker_id": deployed.workerID, "notification": notification}, nil)
	if status != http.StatusCreated || body["attempt_number"] != float64(1) {
		t.Fatalf("valid notification: status=%d body=%v", status, body)
	}
}

func TestSingleRunAnalysisCommitsItsResultAndCompanion(t *testing.T) {
	deployed := newDeployment(t, false)
	ctx := context.Background()
	run := newID(t)
	_, err := deployed.pool.Exec(ctx, `INSERT INTO runs(id,workspace_id,state,declared_bundle_format,declared_bundle_digest,declared_bundle_size,bundle_object_key,bundle_object_version,validated_bundle_format,cassette_format_version,event_schema_version,logical_run_digest,event_count,ready_at)
        VALUES($1,$2,'ready',1,$3,1,$4,'version-1',1,1,1,$5,1,transaction_timestamp())`,
		run, deployed.workspace, hexDigest([]byte("bundle")), "workspaces/"+deployed.workspace+"/runs/"+run+"/bundle.tar", hexDigest([]byte("logical")))
	if err != nil {
		t.Fatal(err)
	}

	key := map[string]string{"Idempotency-Key": "show-" + run}
	status, created := deployed.call(t, "POST", deployed.public.URL+"/v1/jobs", deployed.token, map[string]any{"operation": "show", "profile": "timeline-v1", "run_ids": []string{run}}, key)
	if status != http.StatusCreated {
		t.Fatalf("job creation status=%d body=%v", status, created)
	}
	jobID := created["job_id"].(string)
	status, replayed := deployed.call(t, "POST", deployed.public.URL+"/v1/jobs", deployed.token, map[string]any{"operation": "show", "profile": "timeline-v1", "run_ids": []string{run}}, key)
	if status != http.StatusOK || replayed["job_id"] != jobID {
		t.Fatalf("idempotent replay status=%d body=%v", status, replayed)
	}

	// An analysis profile this deployment does not implement is refused
	// outright rather than quietly replaced with the one it does.
	for _, request := range []map[string]any{
		{"operation": "show", "run_ids": []string{run}, "profile": "align-v1"},
		{"operation": "diff", "run_ids": []string{run, run}, "profile": "mlx-community/bge-small-en-v1.5-bf16"},
		{"operation": "flamegraph", "run_ids": []string{run}},
	} {
		status, body := deployed.call(t, "POST", deployed.public.URL+"/v1/jobs", deployed.token, request, map[string]string{"Idempotency-Key": "unsupported-" + run})
		if status != http.StatusUnprocessableEntity || body["error"].(map[string]any)["code"] != "unsupported_version" {
			t.Fatalf("unsupported request %v status=%d body=%v", request, status, body)
		}
	}

	status, claim := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/claims", deployed.workerToken,
		map[string]any{"protocol_version": 1, "worker_id": deployed.workerID, "notification": map[string]any{"protocol_version": 1, "job_id": jobID, "job_version": 1, "operation": "show"}}, nil)
	if status != http.StatusCreated {
		t.Fatalf("claim status=%d body=%v", status, claim)
	}
	attemptToken := map[string]string{"Tracewake-Attempt-Token": claim["attempt_token"].(string)}

	oversized, _ := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/jobs/"+jobID+"/attempts/1/artifacts", deployed.workerToken,
		map[string]any{"protocol_version": 1, "attempt_number": 1, "kind": "timeline_html", "media_type": "text/html; charset=utf-8", "digest": hexDigest([]byte("large")), "size": artifacts.MaxResultSize + 1}, attemptToken)
	if oversized != http.StatusRequestEntityTooLarge {
		t.Fatalf("oversized declaration status=%d", oversized)
	}

	report := []byte(`<!doctype html><p>timeline</p>`)
	invalidEnvelope := []byte(`{"protocol_version":1,"status":"succeeded"}`)
	mismatchedEnvelope, err := os.ReadFile("../../../contracttest/fixtures/v1/accepted/result-envelope-show.json")
	if err != nil {
		t.Fatal(err)
	}
	uploaded := map[string]map[string]any{}
	for kind, body := range map[string][]byte{"timeline_html": report, "timeline_json": invalidEnvelope} {
		mediaType := "application/json"
		if kind == "timeline_html" {
			mediaType = "text/html; charset=utf-8"
		}
		status, declaration := deployed.declare(t, jobID, kind, mediaType, body, attemptToken)
		if status != http.StatusCreated {
			t.Fatalf("%s declaration status=%d body=%v", kind, status, declaration)
		}
		headers, _ := declaration["upload_headers"].(map[string]any)
		stored := transfer(t, declaration["upload_method"].(string), declaration["upload_url"].(string), headers, body)
		stored.Body.Close()
		if stored.StatusCode/100 != 2 {
			t.Fatalf("%s upload status=%d", kind, stored.StatusCode)
		}
		uploaded[kind] = map[string]any{"object_key": declaration["object_key"], "object_version": objectVersion(t, stored), "digest": hexDigest(body), "size": len(body)}
	}

	completion := map[string]any{
		"protocol_version": 1, "attempt_number": 1,
		"artifact_id": newID(t), "kind": "timeline_json", "object_key": uploaded["timeline_json"]["object_key"],
		"object_version": uploaded["timeline_json"]["object_version"], "digest": hexDigest(invalidEnvelope),
		"media_type": "application/json", "schema_name": "result-envelope", "size": len(invalidEnvelope), "schema_version": 1,
		"logical_run_digest": "", "bundle_digest": "", "event_count": 0,
		"bundle_format_version": 0, "cassette_format_version": 0, "event_schema_version": 0,
		"companions": []any{map[string]any{
			"artifact_id": newID(t), "kind": "timeline_html", "object_key": uploaded["timeline_html"]["object_key"],
			"object_version": uploaded["timeline_html"]["object_version"], "digest": hexDigest(report),
			"size": len(report), "media_type": "text/html; charset=utf-8", "schema_name": nil, "schema_version": nil,
		}},
	}
	completeURL := deployed.private.URL + "/internal/v1/jobs/" + jobID + "/attempts/1/complete"
	for _, field := range []string{"event_count", "bundle_digest", "event_schema_version"} {
		value := completion[field]
		delete(completion, field)
		status, _ := deployed.call(t, "POST", completeURL, deployed.workerToken, completion, attemptToken)
		if status != http.StatusBadRequest {
			t.Errorf("missing %s: status=%d, want 400", field, status)
		}
		completion[field] = value
	}
	status, rejected := deployed.call(t, "POST", completeURL, deployed.workerToken, completion, attemptToken)
	if status != http.StatusConflict || rejected["error"].(map[string]any)["code"] != "artifact_commit_failed" {
		t.Fatalf("invalid result completion status=%d body=%v", status, rejected)
	}
	status, declaration := deployed.declare(t, jobID, "timeline_json", "application/json", mismatchedEnvelope, attemptToken)
	if status != http.StatusCreated {
		t.Fatalf("valid result declaration status=%d body=%v", status, declaration)
	}
	headers, _ := declaration["upload_headers"].(map[string]any)
	stored := transfer(t, declaration["upload_method"].(string), declaration["upload_url"].(string), headers, mismatchedEnvelope)
	stored.Body.Close()
	if stored.StatusCode/100 != 2 {
		t.Fatalf("valid result upload status=%d", stored.StatusCode)
	}
	completion["object_version"] = objectVersion(t, stored)
	completion["digest"] = hexDigest(mismatchedEnvelope)
	completion["size"] = len(mismatchedEnvelope)
	status, rejected = deployed.call(t, "POST", deployed.private.URL+"/internal/v1/jobs/"+jobID+"/attempts/1/complete", deployed.workerToken, completion, attemptToken)
	if status != http.StatusConflict || rejected["error"].(map[string]any)["code"] != "artifact_commit_failed" {
		t.Fatalf("mismatched result completion status=%d body=%v", status, rejected)
	}

	companion := completion["companions"].([]any)[0].(map[string]any)
	var matchingDocument map[string]any
	if err = json.Unmarshal(mismatchedEnvelope, &matchingDocument); err != nil {
		t.Fatal(err)
	}
	result := matchingDocument["result"].(map[string]any)
	result["html"] = map[string]any{
		"artifact_id": companion["artifact_id"], "object_key": companion["object_key"],
		"object_version": companion["object_version"], "digest": companion["digest"], "size": companion["size"],
		"media_type": companion["media_type"], "schema_name": nil, "schema_version": nil,
	}
	provenance := result["provenance"].(map[string]any)
	provenance["inputs"] = []any{map[string]any{
		"run_id": run, "logical_run_digest": hexDigest([]byte("logical")), "bundle_digest": hexDigest([]byte("bundle")),
		"bundle_object_key": "workspaces/" + deployed.workspace + "/runs/" + run + "/bundle.tar", "bundle_object_version": "version-1",
		"bundle_format_version": 1, "cassette_format_version": 1, "event_schema_version": 1,
	}}
	envelope, err := json.Marshal(matchingDocument)
	if err != nil {
		t.Fatal(err)
	}
	envelope = append(envelope, '\n')
	status, declaration = deployed.declare(t, jobID, "timeline_json", "application/json", envelope, attemptToken)
	if status != http.StatusCreated {
		t.Fatalf("matching result declaration status=%d body=%v", status, declaration)
	}
	headers, _ = declaration["upload_headers"].(map[string]any)
	stored = transfer(t, declaration["upload_method"].(string), declaration["upload_url"].(string), headers, envelope)
	stored.Body.Close()
	if stored.StatusCode/100 != 2 {
		t.Fatalf("matching result upload status=%d", stored.StatusCode)
	}
	completion["object_version"] = objectVersion(t, stored)
	completion["digest"] = hexDigest(envelope)
	completion["size"] = len(envelope)
	status, completed := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/jobs/"+jobID+"/attempts/1/complete", deployed.workerToken, completion, attemptToken)
	if status != http.StatusOK {
		t.Fatalf("completion status=%d body=%v", status, completed)
	}

	status, view := deployed.call(t, "GET", deployed.public.URL+"/v1/jobs/"+jobID, deployed.token, nil, nil)
	if status != http.StatusOK || view["state"] != "succeeded" {
		t.Fatalf("job view status=%d state=%v", status, view["state"])
	}
	registered := map[string]string{}
	for _, value := range view["artifacts"].([]any) {
		artifact := value.(map[string]any)
		registered[artifact["kind"].(string)] = artifact["artifact_id"].(string)
	}
	if len(registered) != 2 || registered["timeline_json"] == "" || registered["timeline_html"] == "" {
		t.Fatalf("registered artifacts=%v", registered)
	}

	// The companion has to come back byte for byte, or the recorded digest
	// proves nothing about what a tenant can download.
	status, download := deployed.call(t, "GET", deployed.public.URL+"/v1/artifacts/"+registered["timeline_html"]+"/download", deployed.token, nil, nil)
	if status != http.StatusOK {
		t.Fatalf("download status=%d", status)
	}
	fetched := transfer(t, "GET", download["download_url"].(string), nil, nil)
	body, _ := io.ReadAll(fetched.Body)
	fetched.Body.Close()
	if !bytes.Equal(body, report) || hexDigest(body) != download["digest"] {
		t.Fatalf("downloaded %q with digest %v", body, download["digest"])
	}

}

func newID(t *testing.T) string {
	t.Helper()
	var value [16]byte
	if _, err := rand.Read(value[:]); err != nil {
		t.Fatal(err)
	}
	value[6] = value[6]&0x0f | 0x40
	value[8] = value[8]&0x3f | 0x80
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x", value[:4], value[4:6], value[6:8], value[8:10], value[10:])
}

func TestHostedRoundTripCommitsExactArtifactIdentity(t *testing.T) {
	for _, hosted := range []bool{false, true} {
		name := "filesystem"
		if hosted {
			name = "object storage"
		}
		t.Run(name, func(t *testing.T) {
			deployed := newDeployment(t, hosted)
			ctx := context.Background()
			bundle := []byte("tracewake deterministic bundle bytes")

			status, grant := deployed.call(t, "POST", deployed.public.URL+"/v1/runs/uploads", deployed.token,
				map[string]any{"bundle_format_version": 1, "bundle_digest": hexDigest(bundle), "bundle_size": len(bundle)}, nil)
			if status != http.StatusCreated {
				t.Fatalf("upload declaration status=%d body=%v", status, grant)
			}
			runID, _ := grant["run_id"].(string)
			headers, _ := grant["upload_headers"].(map[string]any)
			upload := transfer(t, "PUT", grant["upload_url"].(string), headers, bundle)
			upload.Body.Close()
			if upload.StatusCode/100 != 2 {
				t.Fatalf("bundle upload status=%d", upload.StatusCode)
			}
			bundleVersion := objectVersion(t, upload)

			status, _ = deployed.call(t, "POST", deployed.public.URL+"/v1/runs/uploads/"+runID+"/complete", deployed.token,
				map[string]any{"object_version": bundleVersion, "digest": hexDigest(bundle), "size": len(bundle)}, nil)
			if status != http.StatusOK {
				t.Fatalf("upload completion status=%d", status)
			}
			status, _ = deployed.call(t, "POST", deployed.public.URL+"/v1/runs/uploads/"+runID+"/complete", deployed.token,
				map[string]any{"object_version": bundleVersion, "digest": hexDigest(bundle), "size": len(bundle)}, nil)
			if status != http.StatusOK {
				t.Fatalf("repeated completion status=%d", status)
			}
			status, _ = deployed.call(t, "POST", deployed.public.URL+"/v1/runs/uploads/"+runID+"/complete", deployed.token,
				map[string]any{"object_version": "forged-version", "digest": hexDigest(bundle), "size": len(bundle)}, nil)
			if status != http.StatusConflict {
				t.Fatalf("changed object identity status=%d", status)
			}

			status, claim := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/claims", deployed.workerToken,
				map[string]any{"protocol_version": 1, "worker_id": deployed.workerID, "notification": deployed.notificationFor(t, runID)}, nil)
			if status != http.StatusCreated {
				t.Fatalf("claim status=%d body=%v", status, claim)
			}
			jobID := claim["job_id"].(string)
			attemptToken := map[string]string{"Tracewake-Attempt-Token": claim["attempt_token"].(string)}
			inputs := claim["input_artifacts"].([]any)
			input := inputs[0].(map[string]any)
			declared, err := deployed.service.InputArtifact(ctx, jobID, 1, claim["attempt_token"].(string), input["artifact_id"].(string))
			if err != nil {
				t.Fatalf("service input artifact: %v", err)
			}
			if _, err = deployed.artifacts.GetGrant(ctx, declared.ObjectKey, declared.ObjectVersion, declared.MediaType); err != nil {
				t.Fatalf("input grant: key=%q version=%q error=%v", declared.ObjectKey, declared.ObjectVersion, err)
			}

			status, reference := deployed.call(t, "GET", deployed.private.URL+"/internal/v1/jobs/"+jobID+"/attempts/1/inputs/"+input["artifact_id"].(string), deployed.workerToken, nil, attemptToken)
			if status != http.StatusOK {
				t.Fatalf("input reference status=%d", status)
			}
			download := transfer(t, "GET", reference["download_url"].(string), nil, nil)
			fetched, _ := io.ReadAll(download.Body)
			download.Body.Close()
			if !bytes.Equal(fetched, bundle) {
				t.Fatalf("worker downloaded %q", fetched)
			}

			result, err := os.ReadFile("../../../contracttest/fixtures/v1/accepted/result-envelope.json")
			if err != nil {
				t.Fatal(err)
			}
			var resultDocument map[string]any
			if err = json.Unmarshal(result, &resultDocument); err != nil {
				t.Fatal(err)
			}
			validation := resultDocument["result"].(map[string]any)
			validation["run_id"] = runID
			validation["logical_run_digest"] = hexDigest([]byte("logical"))
			validation["bundle_digest"] = hexDigest(bundle)
			validation["provenance"].(map[string]any)["inputs"] = []any{map[string]any{
				"run_id": runID, "logical_run_digest": hexDigest([]byte("logical")), "bundle_digest": hexDigest(bundle),
				"bundle_object_key": "workspaces/" + deployed.workspace + "/runs/" + runID + "/bundle.tar", "bundle_object_version": bundleVersion,
				"bundle_format_version": 1, "cassette_format_version": 1, "event_schema_version": 1,
			}}
			result, err = json.Marshal(resultDocument)
			if err != nil {
				t.Fatal(err)
			}
			result = append(result, '\n')
			status, declaration := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/jobs/"+jobID+"/attempts/1/artifacts", deployed.workerToken,
				map[string]any{"protocol_version": 1, "attempt_number": 1, "kind": "validation_json", "media_type": "application/json", "digest": hexDigest(result), "size": len(result)}, attemptToken)
			if status != http.StatusCreated {
				t.Fatalf("artifact declaration status=%d body=%v", status, declaration)
			}
			headers, _ = declaration["upload_headers"].(map[string]any)
			stored := transfer(t, declaration["upload_method"].(string), declaration["upload_url"].(string), headers, result)
			stored.Body.Close()
			if stored.StatusCode/100 != 2 {
				t.Fatalf("result upload status=%d", stored.StatusCode)
			}
			resultVersion := objectVersion(t, stored)

			completion := map[string]any{
				"protocol_version": 1, "attempt_number": 1,
				"artifact_id": newID(t), "kind": "validation_json", "object_key": declaration["object_key"],
				"object_version": resultVersion, "digest": hexDigest(result), "media_type": "application/json",
				"schema_name": "result-envelope", "size": len(result), "schema_version": 1,
				"logical_run_digest": hexDigest([]byte("logical")), "bundle_digest": hexDigest(bundle),
				"event_count": 1, "bundle_format_version": 1, "cassette_format_version": 1, "event_schema_version": 1,
				"companions": []any{},
			}
			status, _ = deployed.call(t, "POST", deployed.private.URL+"/internal/v1/jobs/"+jobID+"/attempts/1/complete", deployed.workerToken, completion, attemptToken)
			if status != http.StatusOK {
				t.Fatalf("completion status=%d", status)
			}

			var storedKey, storedVersion string
			if err := deployed.pool.QueryRow(ctx, `SELECT a.object_key,a.object_version FROM artifacts a JOIN jobs j ON j.result_artifact_id=a.id WHERE j.id=$1`, jobID).Scan(&storedKey, &storedVersion); err != nil {
				t.Fatal(err)
			}
			if storedVersion != resultVersion || storedKey != declaration["object_key"] {
				t.Fatalf("committed identity key=%q version=%q", storedKey, storedVersion)
			}

			status, run := deployed.call(t, "GET", deployed.public.URL+"/v1/runs/"+runID, deployed.token, nil, nil)
			if status != http.StatusOK || run["state"] != "ready" {
				t.Fatalf("run state=%v status=%d", run["state"], status)
			}

			_, other, err := deployed.service.CreateWorkspace(ctx, "other", []string{"runs:read", "artifacts:read"})
			if err != nil {
				t.Fatal(err)
			}
			if status, _ := deployed.call(t, "GET", deployed.public.URL+"/v1/runs/"+runID, other, nil, nil); status != http.StatusNotFound {
				t.Fatalf("cross-workspace run read status=%d", status)
			}
			var artifactID string
			if err := deployed.pool.QueryRow(ctx, "SELECT result_artifact_id FROM jobs WHERE id=$1", jobID).Scan(&artifactID); err != nil {
				t.Fatal(err)
			}
			if status, _ := deployed.call(t, "GET", deployed.public.URL+"/v1/artifacts/"+artifactID+"/download", other, nil, nil); status != http.StatusNotFound {
				t.Fatalf("cross-workspace artifact download status=%d", status)
			}
		})
	}
}

func TestDeletionRemovesATenantRunThroughThePublicAPI(t *testing.T) {
	deployed := newDeployment(t, false)
	ctx := context.Background()
	run := newID(t)
	_, err := deployed.pool.Exec(ctx, `INSERT INTO runs(id,workspace_id,state,declared_bundle_format,declared_bundle_digest,declared_bundle_size,bundle_object_key,bundle_object_version,validated_bundle_format,cassette_format_version,event_schema_version,logical_run_digest,event_count,ready_at)
        VALUES($1,$2,'ready',1,$3,1,$4,'version-1',1,1,1,$5,1,transaction_timestamp())`,
		run, deployed.workspace, hexDigest([]byte("delete-bundle")), "workspaces/"+deployed.workspace+"/runs/"+run+"/bundle.tar", hexDigest([]byte("delete-logical")))
	if err != nil {
		t.Fatal(err)
	}
	if status, _ := deployed.call(t, "GET", deployed.public.URL+"/v1/runs/"+run, deployed.token, nil, nil); status != http.StatusOK {
		t.Fatalf("the run is not readable before deletion: %d", status)
	}

	other, otherToken, err := deployed.service.CreateWorkspace(ctx, "deletion-neighbour", []string{"runs:write"})
	if err != nil {
		t.Fatal(err)
	}
	if status, _ := deployed.call(t, "DELETE", deployed.public.URL+"/v1/runs/"+run, otherToken, nil, nil); status != http.StatusNotFound {
		t.Fatalf("a second workspace deleted another workspace's run: %d", status)
	}
	var state string
	if err := deployed.pool.QueryRow(ctx, "SELECT state FROM runs WHERE id=$1", run).Scan(&state); err != nil || state != "ready" {
		t.Fatalf("a cross-workspace delete changed the run: state=%q err=%v (neighbour %s)", state, err, other)
	}

	if status, _ := deployed.call(t, "DELETE", deployed.public.URL+"/v1/runs/"+run, deployed.token, nil, nil); status != http.StatusNoContent {
		t.Fatalf("deletion status=%d", status)
	}
	if status, _ := deployed.call(t, "GET", deployed.public.URL+"/v1/runs/"+run, deployed.token, nil, nil); status != http.StatusNotFound {
		t.Fatalf("a deleted run is still readable: %d", status)
	}
	status, refused := deployed.call(t, "POST", deployed.public.URL+"/v1/jobs", deployed.token,
		map[string]any{"operation": "show", "profile": "timeline-v1", "run_ids": []string{run}}, map[string]string{"Idempotency-Key": "deleted-" + run})
	if status != http.StatusConflict {
		t.Fatalf("a deleted run was accepted for analysis: %d %v", status, refused)
	}
	if status, _ := deployed.call(t, "DELETE", deployed.public.URL+"/v1/runs/"+run, deployed.token, nil, nil); status != http.StatusNotFound {
		t.Fatalf("deleting twice did not report the run as gone: %d", status)
	}
}

// TestCompleteAuthorizesBeforeReadingAWorkerSuppliedKey ensures lease
// authorization precedes object-store reads and keeps supplied keys scoped to
// the current attempt.
func TestCompleteAuthorizesBeforeReadingAWorkerSuppliedKey(t *testing.T) {
	deployed := newDeployment(t, false)
	ctx := context.Background()
	run := newID(t)
	_, err := deployed.pool.Exec(ctx, `INSERT INTO runs(id,workspace_id,state,declared_bundle_format,declared_bundle_digest,declared_bundle_size,bundle_object_key,bundle_object_version,validated_bundle_format,cassette_format_version,event_schema_version,logical_run_digest,event_count,ready_at)
        VALUES($1,$2,'ready',1,$3,1,$4,'version-1',1,1,1,$5,1,transaction_timestamp())`,
		run, deployed.workspace, hexDigest([]byte("bundle")), "workspaces/"+deployed.workspace+"/runs/"+run+"/bundle.tar", hexDigest([]byte("logical")))
	if err != nil {
		t.Fatal(err)
	}
	status, created := deployed.call(t, "POST", deployed.public.URL+"/v1/jobs", deployed.token,
		map[string]any{"operation": "show", "profile": "timeline-v1", "run_ids": []string{run}}, map[string]string{"Idempotency-Key": "ordering-" + run})
	if status != http.StatusCreated {
		t.Fatalf("job creation status=%d body=%v", status, created)
	}
	jobID := created["job_id"].(string)
	status, claim := deployed.call(t, "POST", deployed.private.URL+"/internal/v1/claims", deployed.workerToken,
		map[string]any{"protocol_version": 1, "worker_id": deployed.workerID, "notification": map[string]any{"protocol_version": 1, "job_id": jobID, "job_version": 1, "operation": "show"}}, nil)
	if status != http.StatusCreated {
		t.Fatalf("claim status=%d body=%v", status, claim)
	}

	envelope := []byte(`{"protocol_version":1,"status":"succeeded"}`)
	completion := func(key string) map[string]any {
		return map[string]any{
			"protocol_version": 1, "attempt_number": 1,
			"artifact_id": newID(t), "kind": "timeline_json", "object_key": key,
			"object_version": hexDigest(envelope), "digest": hexDigest(envelope),
			"media_type": "application/json", "schema_name": "result-envelope",
			"size": len(envelope), "schema_version": 1,
			"logical_run_digest": "", "bundle_digest": "", "event_count": 0,
			"bundle_format_version": 0, "cassette_format_version": 0, "event_schema_version": 0,
			"companions": []any{map[string]any{
				"artifact_id": newID(t), "kind": "timeline_html",
				"object_key":     "workspaces/" + deployed.workspace + "/jobs/" + jobID + "/attempts/1/timeline_html",
				"object_version": hexDigest([]byte("companion")), "digest": hexDigest([]byte("companion")),
				"size": 1, "media_type": "text/html; charset=utf-8", "schema_name": nil, "schema_version": nil,
			}},
		}
	}
	url := deployed.private.URL + "/internal/v1/jobs/" + jobID + "/attempts/1/complete"
	attemptKey := "workspaces/" + deployed.workspace + "/jobs/" + jobID + "/attempts/1/timeline_json"

	// No live attempt: the token decides, whatever key the body names.
	status, refused := deployed.call(t, "POST", url, deployed.workerToken, completion(attemptKey),
		map[string]string{"Tracewake-Attempt-Token": "attempt.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"})
	if code := refused["error"].(map[string]any)["code"]; status != http.StatusConflict || code != "lease_lost" {
		t.Fatalf("a completion with no live attempt was answered status=%d code=%v; the attempt token must be judged before the named object is read", status, code)
	}

	// A live attempt still cannot name a key outside itself.
	foreign := "workspaces/" + deployed.workspace + "/runs/" + run + "/bundle.tar"
	status, outside := deployed.call(t, "POST", url, deployed.workerToken, completion(foreign),
		map[string]string{"Tracewake-Attempt-Token": claim["attempt_token"].(string)})
	if status/100 == 2 {
		t.Fatalf("a completion committed a key outside its own attempt: %v", outside)
	}
}
