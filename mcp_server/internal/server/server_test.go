package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// TestLayerGatingAndCounts checks tool sets served through the real Build path.
func TestLayerGatingAndCounts(t *testing.T) {
	cases := []struct {
		layers  string
		wantLen int
		must    string
		mustNot string
	}{
		{"1", 11, "search_articles", "add_feed"},
		{"1,2", 18, "for_you_feed", "add_feed"},
		{"", 41, "add_feed", ""},
	}
	for _, tc := range cases {
		t.Run("layers="+tc.layers, func(t *testing.T) {
			t.Setenv("NEWSY_MCP_LAYERS", tc.layers)
			cfg := mustConfig(t)
			srv := Build(cfg, newNoopClient(t, cfg))
			res := listTools(t, srv)
			if len(res.Tools) != tc.wantLen {
				t.Fatalf("got %d tools, want %d", len(res.Tools), tc.wantLen)
			}
			names := map[string]bool{}
			for _, tool := range res.Tools {
				names[tool.Name] = true
			}
			if !names[tc.must] {
				t.Fatalf("missing %q", tc.must)
			}
			if tc.mustNot != "" && names[tc.mustNot] {
				t.Fatalf("must not expose %q", tc.mustNot)
			}
		})
	}
}

// TestHTTPBearerAndHealthz exercises the HTTP service surface.
func TestHTTPBearerAndHealthz(t *testing.T) {
	cfg := mustConfig(t)
	srv := Build(cfg, newNoopClient(t, cfg))
	ts := httptest.NewServer(HTTPHandler(srv, "sekrit"))
	defer ts.Close()

	// /healthz without auth.
	resp, err := http.Get(ts.URL + "/healthz")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		t.Fatalf("healthz = %d", resp.StatusCode)
	}

	// /mcp without token -> 401.
	resp2, err := http.Get(ts.URL + "/mcp")
	if err != nil {
		t.Fatal(err)
	}
	resp2.Body.Close()
	if resp2.StatusCode != http.StatusUnauthorized {
		t.Fatalf("/mcp without token = %d, want 401", resp2.StatusCode)
	}

	// Full MCP session with the bearer token.
	session := connectHTTP(t, ts.URL+"/mcp", "sekrit")
	defer session.Close()
	res, err := session.ListTools(context.Background(), nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(res.Tools) != 41 {
		t.Fatalf("got %d tools, want 41", len(res.Tools))
	}
}

// TestStdioE2E spawns the real binary over stdio against a fake Newsy backend.
func TestStdioE2E(t *testing.T) {
	if testing.Short() {
		t.Skip("skipping binary build in -short mode")
	}
	fake := newFakeNewsyBackend(t)

	bin := buildBinary(t)
	cmd := exec.Command(bin)
	cmd.Env = append(os.Environ(),
		"NEWSY_BASE_URL="+fake.URL,
		"NEWSY_API_TOKEN=nsy_e2e",
		"NEWSY_MCP_LAYERS=1,2",
	)

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()

	client := mcp.NewClient(&mcp.Implementation{Name: "e2e-test"}, nil)
	session, err := client.Connect(ctx, &mcp.CommandTransport{Command: cmd}, nil)
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer session.Close()

	listed, err := session.ListTools(ctx, nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(listed.Tools) != 18 {
		t.Fatalf("got %d tools, want 18 (layers 1,2)", len(listed.Tools))
	}

	res, err := session.CallTool(ctx, &mcp.CallToolParams{
		Name: "newsy_status", Arguments: map[string]any{},
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.IsError {
		t.Fatalf("newsy_status errored: %v", res.Content)
	}
	text, ok := res.Content[0].(*mcp.TextContent)
	if !ok {
		t.Fatalf("unexpected content %T", res.Content[0])
	}
	var payload struct {
		Authenticated bool   `json:"authenticated"`
		BaseURL       string `json:"base_url"`
		TotalUnread   int    `json:"total_unread"`
	}
	if err := json.Unmarshal([]byte(text.Text), &payload); err != nil {
		t.Fatal(err)
	}
	if !payload.Authenticated || payload.BaseURL != fake.URL || payload.TotalUnread != 5 {
		t.Fatalf("payload = %+v", payload)
	}
}

// TestHTTPE2E spawns the real binary in HTTP mode and drives a tool call.
func TestHTTPE2E(t *testing.T) {
	if testing.Short() {
		t.Skip("skipping binary build in -short mode")
	}
	fake := newFakeNewsyBackend(t)
	bin := buildBinary(t)

	cmd := exec.Command(bin, "--transport", "http", "--host", "127.0.0.1", "--port", "8791",
		"--http-token", "sekrit")
	cmd.Env = append(os.Environ(),
		"NEWSY_BASE_URL="+fake.URL,
		"NEWSY_API_TOKEN=nsy_e2e",
	)
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cmd.Process.Kill(); _, _ = cmd.Process.Wait() })

	// Wait for readiness via /healthz.
	deadline := time.Now().Add(10 * time.Second)
	for {
		resp, err := http.Get("http://127.0.0.1:8791/healthz")
		if err == nil {
			resp.Body.Close()
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("server never became healthy: %v", err)
		}
		time.Sleep(100 * time.Millisecond)
	}

	session := connectHTTP(t, "http://127.0.0.1:8791/mcp", "sekrit")
	defer session.Close()
	res, err := session.CallTool(context.Background(), &mcp.CallToolParams{
		Name: "get_trending", Arguments: map[string]any{"limit": 5},
	})
	if err != nil {
		t.Fatal(err)
	}
	if res.IsError {
		t.Fatalf("get_trending errored: %v", res.Content)
	}
	text := res.Content[0].(*mcp.TextContent).Text
	if !strings.Contains(text, "glpm") {
		t.Fatalf("unexpected trending payload: %s", text)
	}
}

// mustConfig / newNoopClient / listTools / newFakeNewsyBackend / connectHTTP
// live in helpers_test.go.

func buildBinary(t *testing.T) string {
	t.Helper()
	bin := filepath.Join(t.TempDir(), "newsy-mcp")
	cmd := exec.Command(goToolchain(), "build", "-o", bin, "./cmd/newsy-mcp")
	cmd.Dir = moduleRoot(t)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("build binary: %v\n%s", err, out)
	}
	return bin
}

// goToolchain prefers /usr/local/go/bin/go (PATH go may be too old).
func goToolchain() string {
	if _, err := os.Stat("/usr/local/go/bin/go"); err == nil {
		return "/usr/local/go/bin/go"
	}
	return "go"
}

func moduleRoot(t *testing.T) string {
	t.Helper()
	wd, err := os.Getwd()
	if err != nil {
		t.Fatal(err)
	}
	// internal/server -> module root is two levels up.
	return filepath.Clean(wd + "/../..")
}
