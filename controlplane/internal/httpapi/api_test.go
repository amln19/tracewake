package httpapi

import (
	"context"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/amln19/tracewake/controlplane/internal/controlplane"
)

func TestPublicAPIRequiresBearerAuthentication(t *testing.T) {
	handler := New(nil, nil, "http://localhost").Handler()
	for _, path := range []string{"/", "/v1/browser/session", "/v1/runs"} {
		req := httptest.NewRequest(http.MethodGet, path, nil)
		req.AddCookie(&http.Cookie{Name: "tracewake_session", Value: "old-session"})
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, req)
		want := http.StatusNotFound
		if path == "/v1/runs" {
			want = http.StatusUnauthorized
		}
		if response.Code != want {
			t.Fatalf("%s status=%d, want %d", path, response.Code, want)
		}
	}
}

func TestProgressCursorAdvancesAcrossAttemptSequenceReset(t *testing.T) {
	if !progressIsNewer(controlplane.Progress{AttemptNumber: 2, Sequence: 1}, 1, 50) {
		t.Fatal("the first progress snapshot from a retry was suppressed")
	}
	if progressIsNewer(controlplane.Progress{AttemptNumber: 1, Sequence: 51}, 2, 1) {
		t.Fatal("a stale attempt advanced the progress cursor")
	}
}

func TestListParametersValidateThePublicPageLimit(t *testing.T) {
	for _, test := range []struct {
		query      string
		wantCursor string
		wantLimit  int
		wantError  bool
	}{
		{query: "", wantLimit: 100},
		{query: "?cursor=opaque&limit=25", wantCursor: "opaque", wantLimit: 25},
		{query: "?limit=0", wantError: true},
		{query: "?limit=101", wantError: true},
		{query: "?limit=not-a-number", wantError: true},
	} {
		request := httptest.NewRequest(http.MethodGet, "/v1/runs"+test.query, nil)
		cursor, limit, err := listParameters(request)
		if (err != nil) != test.wantError {
			t.Fatalf("query=%q cursor=%q limit=%d err=%v", test.query, cursor, limit, err)
		}
		if err == nil && (cursor != test.wantCursor || limit != test.wantLimit) {
			t.Fatalf("query=%q cursor=%q limit=%d", test.query, cursor, limit)
		}
	}
}

func TestUploadDeclarationErrorDistinguishesMalformedInput(t *testing.T) {
	for _, test := range []struct {
		err        error
		wantStatus int
		wantCode   string
	}{
		{err: controlplane.ErrInvalidRequest, wantStatus: http.StatusBadRequest, wantCode: "invalid_request"},
		{err: controlplane.ErrConflict, wantStatus: http.StatusConflict, wantCode: "conflict"},
		{err: context.DeadlineExceeded, wantStatus: http.StatusInternalServerError, wantCode: "internal"},
	} {
		response := httptest.NewRecorder()
		uploadDeclarationError(response, test.err)
		if response.Code != test.wantStatus || !strings.Contains(response.Body.String(), `"code":"`+test.wantCode+`"`) {
			t.Fatalf("error=%v status=%d body=%s", test.err, response.Code, response.Body.String())
		}
	}
}
