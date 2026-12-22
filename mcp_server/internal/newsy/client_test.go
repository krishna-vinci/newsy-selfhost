package newsy

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestHintForError(t *testing.T) {
	cases := []struct {
		name       string
		status     int
		detail     string
		wantSubstr string
	}{
		{"401", 401, "Unauthorized", "NEWSY_API_TOKEN"},
		{"403 write", 403, "External API write operations are disabled for this account", "Allow write operations"},
		{"403 disabled", 403, "External API is disabled for this account", "disabled for this account"},
		{"404 router-level", 404, "Not Found", "not available on the Newsy server"},
		{"404 router-level empty", 404, "", "not available on the Newsy server"},
		{"404 article passthrough", 404, "Article not found", "Article not found"},
		{"generic", 500, "boom", "Newsy API error (500): boom"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := HintForError(tc.status, tc.detail)
			if !strings.Contains(got, tc.wantSubstr) {
				t.Fatalf("hint %q does not contain %q", got, tc.wantSubstr)
			}
		})
	}
}

func TestGetErrorHints(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/api/external/unauthorized":
			w.WriteHeader(http.StatusUnauthorized)
			_ = json.NewEncoder(w).Encode(map[string]string{"detail": "Unauthorized"})
		case "/api/external/nowrite":
			w.WriteHeader(http.StatusForbidden)
			_ = json.NewEncoder(w).Encode(map[string]string{"detail": "External API write operations are disabled for this account"})
		case "/api/external/disabled":
			w.WriteHeader(http.StatusForbidden)
			_ = json.NewEncoder(w).Encode(map[string]string{"detail": "External API is disabled for this account"})
		case "/api/external/nothing":
			w.WriteHeader(http.StatusNotFound)
			_ = json.NewEncoder(w).Encode(map[string]string{"detail": "Not Found"})
		case "/api/external/missing-article":
			w.WriteHeader(http.StatusNotFound)
			_ = json.NewEncoder(w).Encode(map[string]string{"detail": "Article not found"})
		default:
			t.Errorf("unexpected path %s", r.URL.Path)
		}
	}))
	defer srv.Close()

	c := NewClient(srv.URL, "nsy_test", 0)
	for _, tc := range []struct{ path, want string }{
		{"/unauthorized", "NEWSY_API_TOKEN"},
		{"/nowrite", "Allow write operations"},
		{"/disabled", "enable the external API"},
		{"/nothing", "not available on the Newsy server"},
		{"/missing-article", "Article not found"},
	} {
		_, err := c.Get(tc.path, nil)
		if err == nil {
			t.Fatalf("GET %s: expected error", tc.path)
		}
		if !strings.Contains(err.Error(), tc.want) {
			t.Fatalf("GET %s: error %q missing %q", tc.path, err.Error(), tc.want)
		}
	}
}

func TestConnectionErrorHint(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {}))
	base := srv.URL
	srv.Close() // now unreachable

	c := NewClient(base, "nsy_test", 0)
	_, err := c.Get("/categories", nil)
	if err == nil {
		t.Fatal("expected connection error")
	}
	if !strings.Contains(err.Error(), "Could not reach Newsy at") {
		t.Fatalf("unexpected error: %v", err)
	}
}

func TestParamsAndBodyForwarded(t *testing.T) {
	var gotQuery, gotPath, gotAuth string
	var gotBody map[string]any
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotQuery = r.URL.RawQuery
		gotPath = r.URL.Path
		gotAuth = r.Header.Get("Authorization")
		_ = json.NewDecoder(r.Body).Decode(&gotBody)
		_ = json.NewEncoder(w).Encode(map[string]any{"items": []any{}})
	}))
	defer srv.Close()

	c := NewClient(srv.URL, "nsy_test", 0)
	if _, err := c.Get("/articles", map[string]string{
		"q": "tesla", "since": "", "limit": "5", // empty since must be dropped
	}); err != nil {
		t.Fatal(err)
	}
	if gotQuery != "limit=5&q=tesla" {
		t.Fatalf("query = %q, want empty param dropped", gotQuery)
	}
	if gotPath != "/api/external/articles" {
		t.Fatalf("path = %q", gotPath)
	}
	if gotAuth != "Bearer nsy_test" {
		t.Fatalf("auth = %q", gotAuth)
	}

	if _, err := c.Post("/articles/5/star", map[string]any{"starred": true}); err != nil {
		t.Fatal(err)
	}
	if gotBody["starred"] != true {
		t.Fatalf("body = %v", gotBody)
	}
}

func TestEmptyBodyAndTrailingSlashBase(t *testing.T) {
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = w.Write(nil) // empty body
	}))
	defer srv.Close()

	c := NewClient(srv.URL+"/", "nsy_test", 0) // trailing slash must be stripped
	result, err := c.Get("/categories", nil)
	if err != nil {
		t.Fatal(err)
	}
	if len(result) != 0 {
		t.Fatalf("expected empty map, got %v", result)
	}
}
