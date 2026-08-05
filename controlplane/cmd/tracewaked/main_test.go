package main

import (
	"context"
	"errors"
	"net"
	"net/http"
	"net/http/httptest"
	"testing"
	"time"
)

func TestServeFailsBeforeStartingMaintenanceWhenPortIsOccupied(t *testing.T) {
	occupied, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer occupied.Close()
	ctx, stop := context.WithTimeout(t.Context(), 5*time.Second)
	defer stop()
	servers := []*http.Server{{Addr: "127.0.0.1:0"}, {Addr: occupied.Addr().String()}}
	started := false
	err = serve(ctx, stop, servers, func() { started = true })
	var bindError *net.OpError
	if !errors.As(err, &bindError) || started {
		t.Fatalf("serve error=%v maintenance started=%v", err, started)
	}
}

func TestServeWaitsForMaintenanceOnShutdown(t *testing.T) {
	ctx, stop := context.WithTimeout(t.Context(), 5*time.Second)
	defer stop()
	servers := []*http.Server{{Addr: "127.0.0.1:0"}, {Addr: "127.0.0.1:0"}}
	finished := make(chan struct{})
	err := serve(ctx, stop, servers, func() {
		stop()
		close(finished)
	})
	if err != nil {
		t.Fatal(err)
	}
	select {
	case <-finished:
	default:
		t.Fatal("serve returned before background work finished")
	}
}

func TestKeyRingReadsCurrentAndPreviousVersions(t *testing.T) {
	t.Setenv("TEST_PEPPER", "current-pepper-material-at-least-32-bytes")
	t.Setenv("TEST_PEPPER_VERSION", "2")
	t.Setenv("TEST_PEPPER_PREVIOUS", "previous-pepper-material-at-least-32-bytes")
	ring, err := keyRingFromEnvironment("TEST_PEPPER")
	if err != nil {
		t.Fatal(err)
	}
	if ring.CurrentVersion != 2 || string(ring.Previous) != "previous-pepper-material-at-least-32-bytes" {
		t.Fatalf("ring=%+v", ring)
	}
}

func TestKeyRingRejectsInvalidRotationConfiguration(t *testing.T) {
	t.Setenv("TEST_PEPPER", "current-pepper-material-at-least-32-bytes")
	t.Setenv("TEST_PEPPER_VERSION", "1")
	t.Setenv("TEST_PEPPER_PREVIOUS", "previous-pepper-material-at-least-32-bytes")
	if _, err := keyRingFromEnvironment("TEST_PEPPER"); err == nil {
		t.Fatal("a previous pepper was accepted at version 1")
	}
}

func TestReadinessDistinguishesDependencyAvailability(t *testing.T) {
	for _, test := range []struct {
		name string
		err  error
		want int
	}{
		{name: "ready", want: http.StatusNoContent},
		{name: "unavailable", err: errors.New("database unavailable"), want: http.StatusServiceUnavailable},
	} {
		t.Run(test.name, func(t *testing.T) {
			response := httptest.NewRecorder()
			readinessHandler(func(context.Context) error { return test.err }).ServeHTTP(response, httptest.NewRequest(http.MethodGet, "/readyz", nil))
			if response.Code != test.want {
				t.Fatalf("status=%d want=%d", response.Code, test.want)
			}
		})
	}
}
