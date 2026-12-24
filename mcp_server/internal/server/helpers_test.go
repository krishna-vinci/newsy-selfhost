package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/modelcontextprotocol/go-sdk/mcp"

	"github.com/krishna/newsy-mcp/internal/config"
	"github.com/krishna/newsy-mcp/internal/newsy"
)

func mustConfig(t *testing.T) *config.Config {
	t.Helper()
	t.Setenv("NEWSY_API_TOKEN", "nsy_test")
	cfg, err := config.Load(config.Flags{})
	if err != nil {
		t.Fatal(err)
	}
	return cfg
}

func newNoopClient(t *testing.T, cfg *config.Config) *newsy.Client {
	t.Helper()
	return newsy.NewClient("http://127.0.0.1:1", cfg.APIToken, 0)
}

// listTools drives Build-ed servers over in-memory MCP transports.
func listTools(t *testing.T, srv *mcp.Server) *mcp.ListToolsResult {
	t.Helper()
	st, ct := mcp.NewInMemoryTransports()
	ctx := context.Background()
	if _, err := srv.Connect(ctx, st, nil); err != nil {
		t.Fatal(err)
	}
	session, err := mcp.NewClient(&mcp.Implementation{Name: "test"}, nil).Connect(ctx, ct, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = session.Close() })
	res, err := session.ListTools(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	return res
}

// newFakeNewsyBackend serves the minimal /api/external responses the E2E
// tests call (categories for newsy_status, trending for get_trending).
func newFakeNewsyBackend(t *testing.T) *httptest.Server {
	t.Helper()
	mux := http.NewServeMux()
	mux.HandleFunc("/api/external/categories", func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer nsy_e2e" {
			w.WriteHeader(http.StatusUnauthorized)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"items": [
			{"id": 1, "name": "Tech", "feed_count": 3, "article_count": 10, "unread_count": 4},
			{"id": 2, "name": "World", "feed_count": 1, "article_count": 5, "unread_count": 1}
		]}`))
	})
	mux.HandleFunc("/api/external/trending", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"items": [{"term": "glpm", "article_count": 9, "source_count": 4}]}`))
	})
	ts := httptest.NewServer(mux)
	t.Cleanup(ts.Close)
	return ts
}

type bearerRoundTripper struct{ token string }

func (b bearerRoundTripper) RoundTrip(req *http.Request) (*http.Response, error) {
	clone := req.Clone(req.Context())
	clone.Header.Set("Authorization", "Bearer "+b.token)
	return http.DefaultTransport.RoundTrip(clone)
}

func connectHTTP(t *testing.T, endpoint, token string) *mcp.ClientSession {
	t.Helper()
	transport := &mcp.StreamableClientTransport{
		Endpoint:   endpoint,
		HTTPClient: &http.Client{Transport: bearerRoundTripper{token: token}},
	}
	session, err := mcp.NewClient(&mcp.Implementation{Name: "e2e-http"}, nil).
		Connect(context.Background(), transport, nil)
	if err != nil {
		t.Fatalf("http connect: %v", err)
	}
	return session
}
