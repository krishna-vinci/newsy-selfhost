// Package newsy provides a minimal REST client for the Newsy external API
// with action-oriented error hints, so the LLM using the MCP server can tell
// the user exactly which setting to fix.
package newsy

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"time"
)

// APIError is a failed call to the Newsy external API with a user-facing hint.
type APIError struct {
	Message    string
	StatusCode int
}

func (e *APIError) Error() string { return e.Message }

// Client talks to /api/external/* with a Bearer token.
type Client struct {
	BaseURL string
	http    *http.Client
}

// NewClient creates a client; timeout <= 0 means no explicit timeout.
func NewClient(baseURL, token string, timeout time.Duration) *Client {
	return &Client{
		BaseURL: strings.TrimRight(baseURL, "/"),
		http: &http.Client{
			Timeout: timeout,
			Transport: &bearerTransport{
				token: token,
				next:  http.DefaultTransport,
			},
		},
	}
}

type bearerTransport struct {
	token string
	next  http.RoundTripper
}

func (t *bearerTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	clone := req.Clone(req.Context())
	clone.Header.Set("Authorization", "Bearer "+t.token)
	return t.next.RoundTrip(clone)
}

// HintForError turns an HTTP failure into an actionable message (parity with
// the Python client's _hint_for_error).
func HintForError(statusCode int, detail string) string {
	lower := strings.ToLower(detail)
	switch {
	case statusCode == http.StatusUnauthorized:
		return "Authentication failed (401). The NEWSY_API_TOKEN is invalid or revoked — " +
			"create a new token (nsy_...) in Newsy under Settings -> External API."
	case statusCode == http.StatusForbidden && strings.Contains(lower, "write operations"):
		return "Write operations are disabled for this account (403). In Newsy, go to " +
			"Settings -> External API and enable 'Allow write operations'."
	case statusCode == http.StatusForbidden:
		return "The dedicated external API is disabled for this account (403). In Newsy, " +
			"go to Settings -> External API and enable the external API."
	case statusCode == http.StatusNotFound && (lower == "not found" || strings.TrimSpace(detail) == ""):
		return "This endpoint is not available on the Newsy server (404) — it was added " +
			"in a newer version of Newsy. Update the Newsy deployment and try again."
	default:
		if detail == "" {
			detail = "no detail provided"
		}
		return fmt.Sprintf("Newsy API error (%d): %s", statusCode, detail)
	}
}

// Get performs GET with optional query params (empty values are dropped).
func (c *Client) Get(path string, params map[string]string) (map[string]any, error) {
	return c.do(http.MethodGet, path, params, nil)
}

// Post performs POST with an optional JSON body (nil = no body).
func (c *Client) Post(path string, body map[string]any) (map[string]any, error) {
	return c.do(http.MethodPost, path, nil, body)
}

// Put performs PUT with a JSON body.
func (c *Client) Put(path string, body map[string]any) (map[string]any, error) {
	return c.do(http.MethodPut, path, nil, body)
}

// Delete performs DELETE.
func (c *Client) Delete(path string) (map[string]any, error) {
	return c.do(http.MethodDelete, path, nil, nil)
}

func (c *Client) do(method, path string, params map[string]string, body map[string]any) (map[string]any, error) {
	target := c.BaseURL + "/api/external" + path
	if len(params) > 0 {
		values := url.Values{}
		for k, v := range params {
			if v != "" {
				values.Set(k, v)
			}
		}
		target += "?" + values.Encode()
	}

	var reqBody io.Reader
	if body != nil {
		encoded, err := json.Marshal(body)
		if err != nil {
			return nil, fmt.Errorf("encode request body: %w", err)
		}
		reqBody = bytes.NewReader(encoded)
	}

	req, err := http.NewRequest(method, target, reqBody)
	if err != nil {
		return nil, err
	}
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return nil, &APIError{
			Message: fmt.Sprintf("Could not reach Newsy at %s (%T). "+
				"Check that the server is running and NEWSY_BASE_URL is correct.", c.BaseURL, err),
		}
	}
	defer resp.Body.Close()

	raw, err := io.ReadAll(io.LimitReader(resp.Body, 64<<20))
	if err != nil {
		return nil, &APIError{Message: fmt.Sprintf("Newsy API error (%d): failed reading response", resp.StatusCode)}
	}

	if resp.StatusCode >= 400 {
		detail := detailFrom(raw)
		if detail == "" && len(raw) > 0 {
			detail = string(raw[:min(len(raw), 200)])
		}
		return nil, &APIError{
			Message:    HintForError(resp.StatusCode, detail),
			StatusCode: resp.StatusCode,
		}
	}

	if len(raw) == 0 {
		return map[string]any{}, nil
	}
	var parsed map[string]any
	if err := json.Unmarshal(raw, &parsed); err != nil {
		return nil, fmt.Errorf("decode Newsy response: %w", err)
	}
	return parsed, nil
}

func detailFrom(raw []byte) string {
	var envelope struct {
		Detail any `json:"detail"`
	}
	if err := json.Unmarshal(raw, &envelope); err != nil {
		return ""
	}
	switch v := envelope.Detail.(type) {
	case string:
		return v
	case nil:
		return ""
	default:
		return fmt.Sprint(v)
	}
}
