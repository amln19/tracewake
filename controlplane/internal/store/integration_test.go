package store_test

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"os"
	"slices"
	"strings"
	"testing"

	"github.com/amln19/tracewake/controlplane/internal/store"
	"github.com/jackc/pgx/v5/pgxpool"
)

func TestFreshSchemaIsIdempotent(t *testing.T) {
	databaseURL := os.Getenv("TRACEWAKE_TEST_DATABASE_URL")
	if databaseURL == "" {
		t.Skip("TRACEWAKE_TEST_DATABASE_URL is not set")
	}
	ctx := context.Background()
	admin, err := pgxpool.New(ctx, databaseURL)
	if err != nil {
		t.Fatal(err)
	}
	defer admin.Close()
	var random [8]byte
	if _, err := rand.Read(random[:]); err != nil {
		t.Fatal(err)
	}
	schema := "migration_" + hex.EncodeToString(random[:])
	if _, err := admin.Exec(ctx, "CREATE SCHEMA "+schema); err != nil {
		t.Fatal(err)
	}
	defer func() { _, _ = admin.Exec(ctx, "DROP SCHEMA "+schema+" CASCADE") }()
	schemaURL := databaseURL
	separator := "?"
	if strings.Contains(schemaURL, "?") {
		separator = "&"
	}
	schemaURL += separator + "search_path=" + schema
	database, err := store.Open(ctx, schemaURL)
	if err != nil {
		t.Fatal(err)
	}
	defer database.Close()
	if err := database.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	if err := database.Migrate(ctx); err != nil {
		t.Fatal(err)
	}
	var versions []int
	if err := database.Pool().QueryRow(ctx, "SELECT array_agg(version ORDER BY version) FROM schema_migrations").Scan(&versions); err != nil {
		t.Fatal(err)
	}
	expected := []int{1}
	if !slices.Equal(versions, expected) {
		t.Fatalf("versions=%v, want %v", versions, expected)
	}
	var activeDigestIndex string
	if err := database.Pool().QueryRow(ctx, `SELECT indexdef FROM pg_indexes
		WHERE schemaname=current_schema() AND indexname='runs_workspace_active_digest_idx'`).Scan(&activeDigestIndex); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(activeDigestIndex, "WHERE (state <> 'deleted'::ingestion_state)") {
		t.Fatalf("active digest index=%q", activeDigestIndex)
	}
	var prefixWidths []int
	if err := database.Pool().QueryRow(ctx, `SELECT array_agg(character_maximum_length ORDER BY table_name)
		FROM information_schema.columns
		WHERE table_schema=current_schema() AND column_name='prefix'
		AND table_name IN ('api_tokens','worker_credentials')`).Scan(&prefixWidths); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(prefixWidths, []int{26, 26}) {
		t.Fatalf("token prefix widths=%v", prefixWidths)
	}
	var labels []string
	if err := database.Pool().QueryRow(ctx, "SELECT enum_range(NULL::job_operation)::text[]").Scan(&labels); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(labels, []string{"validate", "show", "diff"}) {
		t.Fatalf("job operations=%v", labels)
	}
	var kinds []string
	if err := database.Pool().QueryRow(ctx, "SELECT enum_range(NULL::artifact_kind)::text[]").Scan(&kinds); err != nil {
		t.Fatal(err)
	}
	if !slices.Equal(kinds, []string{"validation_json", "timeline_json", "timeline_html", "diff_json", "diff_html"}) {
		t.Fatalf("artifact kinds=%v", kinds)
	}
	if _, err := database.Pool().Exec(ctx, "INSERT INTO schema_migrations(version) VALUES(99)"); err != nil {
		t.Fatal(err)
	}
	if err := database.Migrate(ctx); err == nil {
		t.Fatal("future schema version was accepted")
	}
}
