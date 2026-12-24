package config

import (
	"testing"
	"time"
)

func TestParseLayersDefaultsToAll(t *testing.T) {
	for _, spec := range []string{"", "  "} {
		layers, err := ParseLayers(spec)
		if err != nil {
			t.Fatal(err)
		}
		if !layers[1] || !layers[2] || !layers[3] {
			t.Fatalf("empty spec %q must enable all layers", spec)
		}
	}
}

func TestParseLayersSubset(t *testing.T) {
	if layers, err := ParseLayers("1"); err != nil || !layers[1] || layers[2] || layers[3] {
		t.Fatalf("layers=1 -> %v err=%v", layers, err)
	}
	if layers, err := ParseLayers("1,3"); err != nil || !layers[1] || layers[2] || !layers[3] {
		t.Fatalf("layers=1,3 -> %v err=%v", layers, err)
	}
}

func TestParseLayersRejectsGarbage(t *testing.T) {
	for _, spec := range []string{"a,b", "4", "1,x"} {
		if _, err := ParseLayers(spec); err == nil {
			t.Fatalf("spec %q should fail", spec)
		}
	}
}

func TestLoadConfigRequiresToken(t *testing.T) {
	t.Setenv("NEWSY_API_TOKEN", "")
	if _, err := Load(Flags{}); err == nil {
		t.Fatal("expected ConfigError without token")
	}
}

func TestLoadConfigEnvAndOverrides(t *testing.T) {
	t.Setenv("NEWSY_API_TOKEN", "nsy_env")
	t.Setenv("NEWSY_BASE_URL", "http://newsy.local:8765/")
	t.Setenv("NEWSY_MCP_LAYERS", "1,2")
	t.Setenv("NEWSY_MCP_PORT", "9000")
	t.Setenv("NEWSY_MCP_HTTP_TOKEN", "sekrit")

	cfg, err := Load(Flags{})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.APIToken != "nsy_env" || cfg.BaseURL != "http://newsy.local:8765" {
		t.Fatalf("cfg = %+v", cfg)
	}
	if !cfg.Layers[1] || !cfg.Layers[2] || cfg.Layers[3] {
		t.Fatalf("layers = %v", cfg.Layers)
	}
	if cfg.Port != 9000 || cfg.HTTPToken != "sekrit" {
		t.Fatalf("port/http token = %d/%q", cfg.Port, cfg.HTTPToken)
	}

	// Flags win over env.
	cfg2, err := Load(Flags{Layers: "3", APIToken: "nsy_cli"})
	if err != nil {
		t.Fatal(err)
	}
	if cfg2.Layers[3] != true || cfg2.Layers[1] || cfg2.APIToken != "nsy_cli" {
		t.Fatalf("cfg2 = %+v", cfg2)
	}
}

func TestLoadConfigDefaults(t *testing.T) {
	t.Setenv("NEWSY_API_TOKEN", "nsy_x")
	cfg, err := Load(Flags{})
	if err != nil {
		t.Fatal(err)
	}
	if cfg.BaseURL != DefaultBaseURL || cfg.Host != DefaultHost || cfg.Port != DefaultPort {
		t.Fatalf("cfg = %+v", cfg)
	}
	if cfg.Timeout != 90*time.Second {
		t.Fatalf("timeout = %v", cfg.Timeout)
	}
}
