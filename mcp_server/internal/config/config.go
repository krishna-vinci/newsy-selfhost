// Package config resolves the MCP server configuration from CLI flags and
// environment variables (flags win), mirroring the original Python server.
package config

import (
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"
)

const (
	DefaultBaseURL = "http://localhost:8765"
	DefaultHost    = "127.0.0.1"
	DefaultPort    = 8766
	DefaultTimeout = 90 * time.Second
)

// ConfigError is returned for missing or malformed configuration.
type ConfigError struct{ msg string }

func (e *ConfigError) Error() string { return e.msg }

func errf(format string, args ...any) *ConfigError {
	return &ConfigError{msg: fmt.Sprintf(format, args...)}
}

// ParseLayers parses a layer spec like "1" or "1,3" (empty means all).
func ParseLayers(value string) (map[int]bool, error) {
	value = strings.TrimSpace(value)
	if value == "" {
		return map[int]bool{1: true, 2: true, 3: true}, nil
	}
	layers := map[int]bool{}
	for _, part := range strings.Split(value, ",") {
		part = strings.TrimSpace(part)
		if part == "" {
			return nil, errf("At least one layer must be enabled")
		}
		n, err := strconv.Atoi(part)
		if err != nil || n < 1 || n > 3 {
			return nil, errf("Invalid layers spec %s: use comma-separated numbers 1-3", value)
		}
		layers[n] = true
	}
	if len(layers) == 0 {
		return nil, errf("At least one layer must be enabled")
	}
	return layers, nil
}

// Flags are the CLI flag values (zero = unset = fall back to env/default).
type Flags struct {
	Transport string
	Host      string
	Port      int
	BaseURL   string
	APIToken  string
	Layers    string
	HTTPToken string
	Timeout   float64
}

// Config is the fully resolved server configuration.
type Config struct {
	BaseURL   string
	APIToken  string
	Layers    map[int]bool
	Host      string
	Port      int
	HTTPToken string
	Timeout   time.Duration
}

// Load resolves configuration: flag value, then env var, then default.
func Load(flags Flags) (*Config, error) {
	baseURL := firstNonEmpty(flags.BaseURL, os.Getenv("NEWSY_BASE_URL"), DefaultBaseURL)
	baseURL = strings.TrimRight(baseURL, "/")

	token := firstNonEmpty(flags.APIToken, os.Getenv("NEWSY_API_TOKEN"))
	if token == "" {
		return nil, errf("NEWSY_API_TOKEN is required. Create a token (nsy_...) in Newsy under " +
			"Settings -> External API and pass it via the environment or --api-token.")
	}

	layers, err := ParseLayers(firstNonEmpty(flags.Layers, os.Getenv("NEWSY_MCP_LAYERS"), ""))
	if err != nil {
		return nil, err
	}

	port := DefaultPort
	if raw := firstNonEmpty(intFlag(flags.Port), os.Getenv("NEWSY_MCP_PORT")); raw != "" {
		port, err = strconv.Atoi(raw)
		if err != nil {
			return nil, errf("Port must be an integer")
		}
	}

	timeout := DefaultTimeout
	if raw := firstNonEmpty(floatFlag(flags.Timeout), os.Getenv("NEWSY_MCP_TIMEOUT")); raw != "" {
		secs, err := strconv.ParseFloat(raw, 64)
		if err != nil {
			return nil, errf("Timeout must be a number (seconds)")
		}
		timeout = time.Duration(secs * float64(time.Second))
	}

	return &Config{
		BaseURL:   baseURL,
		APIToken:  token,
		Layers:    layers,
		Host:      firstNonEmpty(flags.Host, os.Getenv("NEWSY_MCP_HOST"), DefaultHost),
		Port:      port,
		HTTPToken: firstNonEmpty(flags.HTTPToken, os.Getenv("NEWSY_MCP_HTTP_TOKEN")),
		Timeout:   timeout,
	}, nil
}

func firstNonEmpty(values ...string) string {
	for _, v := range values {
		if v != "" {
			return v
		}
	}
	return ""
}

func intFlag(v int) string {
	if v == 0 {
		return ""
	}
	return strconv.Itoa(v)
}

func floatFlag(v float64) string {
	if v == 0 {
		return ""
	}
	return strconv.FormatFloat(v, 'g', -1, 64)
}
