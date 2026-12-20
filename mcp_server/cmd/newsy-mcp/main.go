// Command newsy-mcp exposes a Newsy instance to MCP clients.
//
// stdio (default) — spawned by an MCP client (ZCode, Claude Desktop, …)
// with NEWSY_BASE_URL and NEWSY_API_TOKEN in the environment.
//
// http — runs a streamable-http service (default 127.0.0.1:8766) for remote
// clients; protect it with NEWSY_MCP_HTTP_TOKEN (clients send
// "Authorization: Bearer <token>") and/or a TLS reverse proxy.
package main

import (
	"context"
	"flag"
	"fmt"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"

	"github.com/krishna/newsy-mcp/internal/config"
	"github.com/krishna/newsy-mcp/internal/newsy"
	"github.com/krishna/newsy-mcp/internal/server"
)

func main() {
	os.Exit(run())
}

func run() int {
	flags := config.Flags{}
	flag.StringVar(&flags.Transport, "transport", "stdio", "stdio for local MCP clients (default); http runs a streamable-http service")
	flag.StringVar(&flags.Host, "host", "", "HTTP listen host (default 127.0.0.1)")
	flag.IntVar(&flags.Port, "port", 0, "HTTP listen port (default 8766)")
	flag.StringVar(&flags.BaseURL, "base-url", "", "Newsy base URL (default NEWSY_BASE_URL)")
	flag.StringVar(&flags.APIToken, "api-token", "", "Newsy API token (default NEWSY_API_TOKEN)")
	flag.StringVar(&flags.Layers, "layers", "", "Enabled tool layers, comma-separated 1-3 (default NEWSY_MCP_LAYERS or all)")
	flag.StringVar(&flags.HTTPToken, "http-token", "", "Bearer token required by HTTP transport clients (default NEWSY_MCP_HTTP_TOKEN)")
	flag.Float64Var(&flags.Timeout, "timeout", 0, "Per-request timeout to Newsy in seconds (default 90)")
	flag.Parse()

	// stdio transport must own stdout; keep logging on stderr only.
	logger := slog.New(slog.NewTextHandler(os.Stderr, &slog.HandlerOptions{Level: slog.LevelInfo}))
	slog.SetDefault(logger)

	cfg, err := config.Load(flags)
	if err != nil {
		fmt.Fprintf(os.Stderr, "error: %s\n", err)
		return 2
	}

	ctx := context.Background()
	client := newsy.NewClient(cfg.BaseURL, cfg.APIToken, cfg.Timeout)
	srv := server.Build(cfg, client)

	switch flags.Transport {
	case "stdio":
		if err := srv.Run(ctx, &mcp.StdioTransport{}); err != nil {
			logger.Error("stdio server failed", "err", err)
			return 1
		}
	case "http":
		auth := "NONE — protect with TLS/reverse proxy"
		if cfg.HTTPToken != "" {
			auth = "bearer"
		}
		logger.Info("Newsy MCP HTTP service",
			"addr", fmt.Sprintf("%s:%d", cfg.Host, cfg.Port),
			"layers", layerKeys(cfg),
			"auth", auth)
		httpServer := &http.Server{
			Addr:              fmt.Sprintf("%s:%d", cfg.Host, cfg.Port),
			Handler:           server.HTTPHandler(srv, cfg.HTTPToken),
			ReadHeaderTimeout: 10 * time.Second,
		}
		if err := httpServer.ListenAndServe(); err != nil && err != http.ErrServerClosed {
			logger.Error("http server failed", "err", err)
			return 1
		}
	default:
		fmt.Fprintf(os.Stderr, "error: unknown transport %q (use stdio or http)\n", flags.Transport)
		return 2
	}
	return 0
}

func layerKeys(cfg *config.Config) string {
	var enabled []string
	for _, layer := range []int{1, 2, 3} {
		if cfg.Layers[layer] {
			enabled = append(enabled, fmt.Sprint(layer))
		}
	}
	return strings.Join(enabled, ",")
}
