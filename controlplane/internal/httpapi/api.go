package httpapi

import (
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"

	"github.com/amln19/tracewake/controlplane/internal/artifacts"
	"github.com/amln19/tracewake/controlplane/internal/controlplane"
	"github.com/amln19/tracewake/controlplane/internal/telemetry"
)

type API struct {
	service    *controlplane.Service
	artifacts  artifacts.Store
	baseURL    string
	metrics    *telemetry.Metrics
	eventsDone <-chan struct{}
}

func New(service *controlplane.Service, store artifacts.Store, baseURL string) *API {
	return &API{service: service, artifacts: store, baseURL: baseURL, metrics: telemetry.NoMetrics()}
}

// UseTelemetry replaces the recorder this surface reports requests to.
func (a *API) UseTelemetry(metrics *telemetry.Metrics) { a.metrics = metrics }

// StopEventsWhen lets open progress streams finish during graceful shutdown.
func (a *API) StopEventsWhen(done <-chan struct{}) { a.eventsDone = done }

func (a *API) Handler() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/runs/uploads", a.createUpload)
	mux.HandleFunc("POST /v1/runs/uploads/{runID}/complete", a.completeUpload)
	mux.HandleFunc("GET /v1/runs", a.listRuns)
	mux.HandleFunc("GET /v1/runs/{runID}", a.getRun)
	mux.HandleFunc("DELETE /v1/runs/{runID}", a.deleteRun)
	mux.HandleFunc("POST /v1/jobs", a.createJob)
	mux.HandleFunc("GET /v1/jobs/{jobID}", a.getJob)
	mux.HandleFunc("POST /v1/jobs/{jobID}/cancel", a.cancelJob)
	mux.HandleFunc("GET /v1/jobs/{jobID}/events", a.events)
	mux.HandleFunc("GET /v1/artifacts/{artifactID}/download", a.download)
	mux.HandleFunc("GET /v1/audit", a.audit)
	return securityHeaders(a.metrics.Instrument("public", mux))
}

func authError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, controlplane.ErrForbidden):
		errorJSON(w, http.StatusForbidden, "forbidden")
	case errors.Is(err, controlplane.ErrUnauthenticated):
		errorJSON(w, http.StatusUnauthorized, "unauthenticated")
	default:
		errorJSON(w, http.StatusInternalServerError, "internal")
	}
}

func (a *API) completeUpload(w http.ResponseWriter, r *http.Request) {
	principal, ok := a.principal(w, r, "runs:write")
	if !ok {
		return
	}
	var body struct {
		ObjectVersion string `json:"object_version"`
		Digest        string `json:"digest"`
		Size          *int64 `json:"size"`
	}
	if decode(w, r, &body) != nil || body.Size == nil || *body.Size < 0 || *body.Size > 256*1024*1024 ||
		len(body.ObjectVersion) == 0 || len(body.ObjectVersion) > 256 {
		errorJSON(w, http.StatusBadRequest, "invalid_request")
		return
	}
	upload, err := a.service.UploadFor(r.Context(), principal, r.PathValue("runID"))
	if err != nil {
		resourceError(w, err)
		return
	}
	if body.Digest != upload.Digest || *body.Size != upload.Size {
		errorJSON(w, http.StatusConflict, "conflict")
		return
	}
	if upload.State != "pending" {
		if upload.Version == nil || *upload.Version != body.ObjectVersion {
			errorJSON(w, http.StatusConflict, "conflict")
			return
		}
		writeJSON(w, http.StatusOK, map[string]any{"run_id": upload.RunID, "state": upload.State})
		return
	}
	object, err := a.artifacts.Commit(r.Context(), upload.Key, body.ObjectVersion, upload.Digest, upload.Size)
	if err != nil {
		errorJSON(w, http.StatusConflict, "conflict")
		return
	}
	if err := a.service.CompleteUpload(r.Context(), principal, upload.RunID, object.Version, object.Digest, object.Size); err != nil {
		uploadDeclarationError(w, err)
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{"run_id": upload.RunID, "state": "validating"})
}
func (a *API) createUpload(w http.ResponseWriter, r *http.Request) {
	principal, ok := a.principal(w, r, "runs:write")
	if !ok {
		return
	}
	var body struct {
		BundleFormatVersion int    `json:"bundle_format_version"`
		BundleDigest        string `json:"bundle_digest"`
		BundleSize          *int64 `json:"bundle_size"`
	}
	if decode(w, r, &body) != nil || body.BundleFormatVersion != 1 || body.BundleSize == nil {
		errorJSON(w, http.StatusBadRequest, "invalid_request")
		return
	}
	upload, err := a.service.CreateUpload(r.Context(), principal, body.BundleDigest, *body.BundleSize)
	if err != nil {
		uploadDeclarationError(w, err)
		return
	}
	grant, err := a.artifacts.PutGrant(r.Context(), upload.Key, upload.Digest, upload.Size, "application/x-tar")
	if err != nil {
		errorJSON(w, http.StatusConflict, "conflict")
		return
	}
	writeJSON(w, http.StatusCreated, map[string]any{
		"upload_id":       upload.RunID,
		"run_id":          upload.RunID,
		"required_digest": upload.Digest,
		"required_size":   upload.Size,
		"upload_url":      artifacts.Absolute(a.baseURL, grant.URL),
		"upload_headers":  grant.Headers,
		"expires_at":      grant.ExpiresAt,
	})
}

func uploadDeclarationError(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, controlplane.ErrInvalidRequest):
		errorJSON(w, http.StatusBadRequest, "invalid_request")
	case errors.Is(err, controlplane.ErrConflict):
		errorJSON(w, http.StatusConflict, "conflict")
	default:
		errorJSON(w, http.StatusInternalServerError, "internal")
	}
}

func (a *API) principal(w http.ResponseWriter, r *http.Request, scope string) (controlplane.Principal, bool) {
	token, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	if !ok || token == "" {
		errorJSON(w, http.StatusUnauthorized, "unauthenticated")
		return controlplane.Principal{}, false
	}
	p, err := a.service.Authenticate(r.Context(), token, scope)
	if err != nil {
		authError(w, err)
		return controlplane.Principal{}, false
	}
	return p, true
}

func (a *API) listRuns(w http.ResponseWriter, r *http.Request) {
	p, ok := a.principal(w, r, "runs:read")
	if !ok {
		return
	}
	cursor, limit, err := listParameters(r)
	if err != nil {
		errorJSON(w, 400, "invalid_request")
		return
	}
	page, err := a.service.ListRunPage(r.Context(), p, cursor, limit)
	if err != nil {
		if errors.Is(err, controlplane.ErrInvalidRequest) {
			errorJSON(w, 400, "invalid_request")
		} else {
			errorJSON(w, 500, "internal")
		}
		return
	}
	writeJSON(w, 200, map[string]any{"runs": page.Items, "next_cursor": page.NextCursor})
}
func (a *API) getRun(w http.ResponseWriter, r *http.Request) {
	p, ok := a.principal(w, r, "runs:read")
	if !ok {
		return
	}
	item, err := a.service.GetRun(r.Context(), p, r.PathValue("runID"))
	if err != nil {
		resourceError(w, err)
		return
	}
	writeJSON(w, 200, item)
}

// deleteRun answers a tenant deletion request. The run stops being readable
// and analysable immediately; the stored bytes go with the next cleanup pass.
func (a *API) deleteRun(w http.ResponseWriter, r *http.Request) {
	principal, ok := a.principal(w, r, "runs:write")
	if !ok {
		return
	}
	if err := a.service.DeleteRun(r.Context(), principal, r.PathValue("runID")); err != nil {
		resourceError(w, err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func (a *API) createJob(w http.ResponseWriter, r *http.Request) {
	p, ok := a.principal(w, r, "jobs:write")
	if !ok {
		return
	}
	var body controlplane.JobRequest
	if decode(w, r, &body) != nil {
		errorJSON(w, 400, "invalid_request")
		return
	}
	job, reused, err := a.service.CreateJob(r.Context(), p, r.Header.Get("Idempotency-Key"), body)
	if err != nil {
		switch {
		case errors.Is(err, controlplane.ErrUnsupported):
			errorJSON(w, http.StatusUnprocessableEntity, "unsupported_version")
		case errors.Is(err, controlplane.ErrInvalidRequest):
			errorJSON(w, http.StatusBadRequest, "invalid_request")
		case errors.Is(err, controlplane.ErrIdempotencyConflict):
			errorJSON(w, http.StatusConflict, "idempotency_conflict")
		case errors.Is(err, controlplane.ErrConflict):
			errorJSON(w, http.StatusConflict, "conflict")
		default:
			errorJSON(w, http.StatusInternalServerError, "internal")
		}
		return
	}
	status := http.StatusCreated
	if reused {
		status = http.StatusOK
	}
	writeJSON(w, status, map[string]any{"job_id": job.ID, "state": job.State})
}
func (a *API) getJob(w http.ResponseWriter, r *http.Request) {
	p, ok := a.principal(w, r, "jobs:read")
	if !ok {
		return
	}
	job, err := a.service.GetJob(r.Context(), p, r.PathValue("jobID"))
	if err != nil {
		resourceError(w, err)
		return
	}
	writeJSON(w, 200, job)
}
func (a *API) cancelJob(w http.ResponseWriter, r *http.Request) {
	p, ok := a.principal(w, r, "jobs:write")
	if !ok {
		return
	}
	jobID := r.PathValue("jobID")
	// Check public visibility before any mutation. Mandatory validation jobs
	// are internal and remain claimable even if a tenant supplies their ID.
	if _, err := a.service.GetJob(r.Context(), p, jobID); err != nil {
		resourceError(w, err)
		return
	}
	if err := a.service.RequestCancellation(r.Context(), p, jobID); err != nil {
		resourceError(w, err)
		return
	}
	job, err := a.service.GetJob(r.Context(), p, jobID)
	if err != nil {
		resourceError(w, err)
		return
	}
	writeJSON(w, 200, job)
}

func resourceError(w http.ResponseWriter, err error) {
	if errors.Is(err, controlplane.ErrNotFound) {
		errorJSON(w, http.StatusNotFound, "not_found")
		return
	}
	errorJSON(w, http.StatusInternalServerError, "internal")
}
func (a *API) events(w http.ResponseWriter, r *http.Request) {
	p, ok := a.principal(w, r, "jobs:read")
	if !ok {
		return
	}
	if _, err := a.service.GetJob(r.Context(), p, r.PathValue("jobID")); err != nil {
		resourceError(w, err)
		return
	}
	flusher, ok := w.(http.Flusher)
	if !ok {
		errorJSON(w, 500, "internal")
		return
	}
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	var sentAttempt int
	var sentSequence int64
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	for {
		progress, err := a.service.CurrentProgress(r.Context(), p, r.PathValue("jobID"))
		if err == nil && progressIsNewer(progress, sentAttempt, sentSequence) {
			data, _ := json.Marshal(progress)
			if _, err := fmt.Fprintf(w, "id: %d:%d\nevent: progress\ndata: %s\n\n", progress.AttemptNumber, progress.Sequence, data); err != nil {
				return
			}
			flusher.Flush()
			sentAttempt, sentSequence = progress.AttemptNumber, progress.Sequence
		}
		select {
		case <-r.Context().Done():
			return
		case <-a.eventsDone:
			return
		case <-ticker.C:
		}
	}
}

func progressIsNewer(progress controlplane.Progress, attempt int, sequence int64) bool {
	return progress.AttemptNumber > attempt || (progress.AttemptNumber == attempt && progress.Sequence > sequence)
}
func (a *API) download(w http.ResponseWriter, r *http.Request) {
	p, ok := a.principal(w, r, "artifacts:read")
	if !ok {
		return
	}
	artifact, err := a.service.GetArtifact(r.Context(), p, r.PathValue("artifactID"))
	if err != nil {
		resourceError(w, err)
		return
	}
	grant, err := a.artifacts.GetGrant(r.Context(), artifact.Key, artifact.Version, artifact.MediaType)
	if err != nil {
		errorJSON(w, 500, "internal")
		return
	}
	writeJSON(w, 200, map[string]any{
		"artifact_id":  artifact.ID,
		"download_url": artifacts.Absolute(a.baseURL, grant.URL),
		"expires_at":   grant.ExpiresAt,
		"digest":       artifact.Digest,
		"size":         artifact.Size,
		"media_type":   artifact.MediaType,
	})
}
func (a *API) audit(w http.ResponseWriter, r *http.Request) {
	p, ok := a.principal(w, r, "audit:read")
	if !ok {
		return
	}
	cursor, limit, err := listParameters(r)
	if err != nil {
		errorJSON(w, 400, "invalid_request")
		return
	}
	page, err := a.service.ListAuditPage(r.Context(), p, cursor, limit)
	if err != nil {
		if errors.Is(err, controlplane.ErrInvalidRequest) {
			errorJSON(w, 400, "invalid_request")
		} else {
			errorJSON(w, 500, "internal")
		}
		return
	}
	writeJSON(w, 200, map[string]any{"records": page.Items, "next_cursor": page.NextCursor})
}
func listParameters(r *http.Request) (string, int, error) {
	limit := 100
	if value := r.URL.Query().Get("limit"); value != "" {
		parsed, err := strconv.Atoi(value)
		if err != nil || parsed < 1 || parsed > 100 {
			return "", 0, errors.New("invalid list limit")
		}
		limit = parsed
	}
	return r.URL.Query().Get("cursor"), limit, nil
}
func decode(w http.ResponseWriter, r *http.Request, value any) error {
	decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1<<20))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(value); err != nil {
		return err
	}
	var extra any
	if err := decoder.Decode(&extra); err != io.EOF {
		return errors.New("request must contain one JSON value")
	}
	return nil
}
func writeJSON(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(value)
}
func errorJSON(w http.ResponseWriter, status int, code string) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(map[string]any{"error": map[string]string{"code": code, "message": "request could not be completed", "request_id": requestID()}})
}

func securityHeaders(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'; base-uri 'none'")
		w.Header().Set("Cross-Origin-Opener-Policy", "same-origin")
		w.Header().Set("Referrer-Policy", "no-referrer")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		next.ServeHTTP(w, r)
	})
}

func requestID() string {
	var value [16]byte
	if _, err := rand.Read(value[:]); err != nil {
		return "00000000-0000-4000-8000-000000000000"
	}
	value[6] = value[6]&0x0f | 0x40
	value[8] = value[8]&0x3f | 0x80
	return fmt.Sprintf("%08x-%04x-%04x-%04x-%012x", value[:4], value[4:6], value[6:8], value[8:10], value[10:])
}
