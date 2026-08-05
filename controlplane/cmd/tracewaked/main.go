package main

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"strings"
	"syscall"
	"time"

	"github.com/amln19/tracewake/controlplane/internal/artifacts"
	"github.com/amln19/tracewake/controlplane/internal/controlplane"
	"github.com/amln19/tracewake/controlplane/internal/httpapi"
	"github.com/amln19/tracewake/controlplane/internal/notify"
	"github.com/amln19/tracewake/controlplane/internal/store"
	"github.com/amln19/tracewake/controlplane/internal/telemetry"
	"github.com/amln19/tracewake/controlplane/internal/workerapi"
	"github.com/aws/aws-sdk-go-v2/config"
)

func readinessHandler(check func(context.Context) error) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 2*time.Second)
		defer cancel()
		if err := check(ctx); err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		w.WriteHeader(http.StatusNoContent)
	}
}

func main() {
	if err := run(); err != nil {
		log.Fatal(err)
	}
}

func run() error {
	databaseURL := os.Getenv("TRACEWAKE_DATABASE_URL")
	if databaseURL == "" {
		return errors.New("TRACEWAKE_DATABASE_URL is required")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	database, err := store.Open(ctx, databaseURL)
	if err != nil {
		return err
	}
	defer database.Close()
	if err := database.Migrate(ctx); err != nil {
		return err
	}
	tokens, err := keyRingFromEnvironment("TRACEWAKE_TOKEN_PEPPER")
	if err != nil {
		return err
	}
	workers, err := keyRingFromEnvironment("TRACEWAKE_WORKER_PEPPER")
	if err != nil {
		return err
	}
	service, err := controlplane.New(database.Pool(), tokens, workers)
	if err != nil {
		return err
	}
	observability, err := startTelemetry(ctx)
	if err != nil {
		return err
	}
	defer func() {
		shutdown, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := observability.Shutdown(shutdown); err != nil {
			log.Printf("shut down telemetry: %v", err)
		}
	}()
	service.UseTelemetry(observability.Metrics())
	// A deployment backed by object storage never touches local disk, so the
	// filesystem store is built only when it is the selected one.
	var artifactStore artifacts.Store
	var localStore *artifacts.Filesystem
	if bucket := strings.TrimSpace(os.Getenv("TRACEWAKE_ARTIFACT_BUCKET")); bucket != "" {
		awsConfig, err := config.LoadDefaultConfig(ctx)
		if err != nil {
			return fmt.Errorf("load AWS configuration: %w", err)
		}
		if artifactStore, err = artifacts.NewS3(awsConfig, bucket); err != nil {
			return err
		}
	} else {
		localStore, err = artifacts.NewFilesystem(envOr("TRACEWAKE_ARTIFACT_ROOT", ".tracewake-hosted/artifacts"), objectSigningKey())
		if err != nil {
			return err
		}
		artifactStore = localStore
	}
	scopes := []string{"runs:read", "runs:write", "jobs:read", "jobs:write", "artifacts:read", "audit:read"}
	if len(os.Args) > 1 && os.Args[1] == "bootstrap" {
		workspace, token, err := service.CreateWorkspace(ctx, "local", scopes)
		if err != nil {
			return err
		}
		workerID, workerToken, err := service.CreateWorkerCredential(ctx)
		if err != nil {
			return err
		}
		fmt.Printf("workspace_id=%s\ntoken=%s\nworker_id=%s\nworker_token=%s\n", workspace, token, workerID, workerToken)
		return nil
	}
	if path := os.Getenv("TRACEWAKE_BOOTSTRAP_FILE"); path != "" {
		if _, err := os.Stat(path); errors.Is(err, os.ErrNotExist) {
			workspace, token, err := service.CreateWorkspace(ctx, "local", scopes)
			if err != nil {
				return err
			}
			workerID, workerToken, err := service.CreateWorkerCredential(ctx)
			if err != nil {
				return err
			}
			raw, err := json.Marshal(map[string]string{"workspace_id": workspace, "token": token, "worker_id": workerID, "worker_token": workerToken})
			if err != nil {
				return err
			}
			if err = os.WriteFile(path, raw, 0o600); err != nil {
				return err
			}
		} else if err != nil {
			return err
		}
	}
	if token := strings.TrimSpace(os.Getenv("TRACEWAKE_BOOTSTRAP_TOKEN")); token != "" {
		if _, err := service.EnsureWorkspaceToken(ctx, envOr("TRACEWAKE_BOOTSTRAP_WORKSPACE", "default"), token, scopes); err != nil {
			return err
		}
	}
	if token := strings.TrimSpace(os.Getenv("TRACEWAKE_WORKER_BOOTSTRAP_TOKEN")); token != "" {
		if _, err := service.EnsureWorkerCredential(ctx, token); err != nil {
			return err
		}
	}
	var publisher controlplane.Notifier
	if queueURL := strings.TrimSpace(os.Getenv("TRACEWAKE_JOB_QUEUE_URL")); queueURL != "" {
		awsConfig, err := config.LoadDefaultConfig(ctx)
		if err != nil {
			return fmt.Errorf("load AWS configuration: %w", err)
		}
		if publisher, err = notify.NewSQS(awsConfig, queueURL); err != nil {
			return err
		}
	}
	publicAddr := envOr("TRACEWAKE_LISTEN_ADDR", "127.0.0.1:8080")
	workerAddr := envOr("TRACEWAKE_WORKER_LISTEN_ADDR", "127.0.0.1:8081")
	publicBase := envOr("TRACEWAKE_PUBLIC_BASE_URL", reachableURL(publicAddr))
	workerBase := envOr("TRACEWAKE_WORKER_BASE_URL", reachableURL(workerAddr))
	publicMux := http.NewServeMux()
	publicMux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	publicMux.HandleFunc("GET /readyz", readinessHandler(service.Ready))
	publicAPI := httpapi.New(service, artifactStore, publicBase)
	publicAPI.StopEventsWhen(ctx.Done())
	publicAPI.UseTelemetry(observability.Metrics())
	publicMux.Handle("/", publicAPI.Handler())
	workerMux := http.NewServeMux()
	workerMux.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusNoContent) })
	workerMux.HandleFunc("GET /readyz", readinessHandler(service.Ready))
	resultSchema, err := os.ReadFile(envOr("TRACEWAKE_RESULT_SCHEMA", "/usr/share/tracewake/contracts/result-envelope.schema.json"))
	if err != nil {
		return fmt.Errorf("read result envelope schema: %w", err)
	}
	workerAPI, err := workerapi.New(service, artifactStore, workerBase, resultSchema)
	if err != nil {
		return err
	}
	workerAPI.UseTelemetry(observability.Metrics())
	workerMux.Handle("/", workerAPI.Handler())
	if localStore != nil {
		publicMux.Handle("/objects/", localStore.Handler())
		workerMux.Handle("/objects/", localStore.Handler())
	}
	publicServer := &http.Server{Addr: publicAddr, Handler: publicMux, ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 60 * time.Second}
	workerServer := &http.Server{Addr: workerAddr, Handler: workerMux, ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 60 * time.Second}
	return serve(ctx, stop, []*http.Server{publicServer, workerServer}, func() {
		ticker := time.NewTicker(time.Second)
		defer ticker.Stop()
		var lastRetention time.Time
		for {
			select {
			case <-ctx.Done():
				return
			case now := <-ticker.C:
				if _, err := service.Reconcile(ctx, 100); err != nil && !errors.Is(err, context.Canceled) {
					log.Printf("reconcile: %v", err)
				}
				if publisher != nil {
					if _, err := service.PublishOutbox(ctx, publisher, 100); err != nil && !errors.Is(err, context.Canceled) {
						log.Printf("publish notifications: %v", err)
					}
				}
				// Listing every stored object is cheap locally and billed in
				// object storage, so retention runs on its own slower cadence.
				if now.Sub(lastRetention) < retentionInterval {
					continue
				}
				lastRetention = now
				if _, err := service.EnforceRetention(ctx); err != nil && !errors.Is(err, context.Canceled) {
					log.Printf("enforce retention: %v", err)
				}
				if objects, err := service.RetainedObjects(ctx); err == nil {
					if _, err = artifactStore.Cleanup(ctx, objects, time.Now().Add(-24*time.Hour)); err != nil {
						log.Printf("artifact cleanup: %v", err)
					}
				} else if !errors.Is(err, context.Canceled) {
					log.Printf("artifact retention: %v", err)
				}
			}
		}
	})
}

func serve(ctx context.Context, stop context.CancelFunc, servers []*http.Server, maintain func()) error {
	// Bind both APIs before accepting traffic or starting background work.
	listeners := make([]net.Listener, 0, len(servers))
	for _, server := range servers {
		listener, err := net.Listen("tcp", server.Addr)
		if err != nil {
			return fmt.Errorf("listen on %s: %w", server.Addr, err)
		}
		defer listener.Close()
		listeners = append(listeners, listener)
	}

	results := make(chan error, len(servers))
	for i, server := range servers {
		go func() {
			err := server.Serve(listeners[i])
			if err != nil && !errors.Is(err, http.ErrServerClosed) {
				err = fmt.Errorf("serve %s: %w", server.Addr, err)
			} else {
				err = nil
			}
			results <- err
			stop()
		}()
	}
	maintenanceDone := make(chan struct{})
	go func() {
		defer close(maintenanceDone)
		maintain()
	}()

	<-ctx.Done()
	shutdown, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	shutdownErrors := make(chan error, len(servers))
	for _, server := range servers {
		go func() {
			err := server.Shutdown(shutdown)
			if err != nil {
				_ = server.Close()
				err = fmt.Errorf("shutdown %s: %w", server.Addr, err)
			}
			shutdownErrors <- err
		}()
	}
	var problems []error
	for range servers {
		problems = append(problems, <-results, <-shutdownErrors)
	}
	select {
	case <-maintenanceDone:
	case <-shutdown.Done():
		problems = append(problems, fmt.Errorf("stop background work: %w", shutdown.Err()))
	}
	return errors.Join(problems...)
}

const retentionInterval = 10 * time.Minute

// startTelemetry installs the operational trace and metric pipeline. Records
// go to standard output because the deployment already ships container output
// to its log service, which is also where embedded metrics become alarmable.
func startTelemetry(ctx context.Context) (*telemetry.Provider, error) {
	if strings.EqualFold(os.Getenv("TRACEWAKE_TELEMETRY"), "off") {
		return telemetry.Disabled(), nil
	}
	interval, err := time.ParseDuration(envOr("TRACEWAKE_TELEMETRY_INTERVAL", "60s"))
	if err != nil {
		return nil, fmt.Errorf("TRACEWAKE_TELEMETRY_INTERVAL must be a duration: %w", err)
	}
	return telemetry.Start(ctx, telemetry.Options{
		ServiceName:    "tracewake-control-plane",
		ServiceVersion: envOr("TRACEWAKE_SERVICE_VERSION", "unknown"),
		Environment:    envOr("TRACEWAKE_ENVIRONMENT", "local"),
		Namespace:      envOr("TRACEWAKE_METRIC_NAMESPACE", "Tracewake/ControlPlane"),
		MetricInterval: interval,
	})
}

// Signed object URLs are an extension of worker and tenant authentication, so
// they are derived from the worker pepper rather than configured separately.
func objectSigningKey() []byte {
	mac := hmac.New(sha256.New, []byte(os.Getenv("TRACEWAKE_WORKER_PEPPER")))
	_, _ = mac.Write([]byte("tracewake-object-url-v1"))
	return mac.Sum(nil)
}

func reachableURL(addr string) string {
	host, port, err := net.SplitHostPort(addr)
	if err != nil {
		return "http://" + addr
	}
	if host == "" || host == "0.0.0.0" || host == "::" {
		host = "127.0.0.1"
	}
	return "http://" + net.JoinHostPort(host, port)
}

func keyRingFromEnvironment(name string) (controlplane.KeyRing, error) {
	current := os.Getenv(name)
	if len(current) < 32 {
		return controlplane.KeyRing{}, fmt.Errorf("%s must contain at least 32 bytes", name)
	}
	version := int64(1)
	if raw := strings.TrimSpace(os.Getenv(name + "_VERSION")); raw != "" {
		parsed, err := strconv.ParseInt(raw, 10, 16)
		if err != nil || parsed < 1 {
			return controlplane.KeyRing{}, fmt.Errorf("%s_VERSION must be a positive 16-bit integer", name)
		}
		version = parsed
	}
	previous := os.Getenv(name + "_PREVIOUS")
	if previous != "" && (len(previous) < 32 || version < 2) {
		return controlplane.KeyRing{}, fmt.Errorf("%s_PREVIOUS requires at least 32 bytes and %s_VERSION of at least 2", name, name)
	}
	return controlplane.KeyRing{CurrentVersion: int16(version), Current: []byte(current), Previous: []byte(previous)}, nil
}

func envOr(name, fallback string) string {
	if value := strings.TrimSpace(os.Getenv(name)); value != "" {
		return value
	}
	return fallback
}
