// Package server assembles the Newsy MCP Server with layer-gated tools.
package server

import (
	"github.com/modelcontextprotocol/go-sdk/mcp"

	"github.com/krishna/newsy-mcp/internal/config"
	"github.com/krishna/newsy-mcp/internal/newsy"
	"github.com/krishna/newsy-mcp/internal/tools"
)

// Instructions is sent to clients during initialize (parity with the Python server).
const Instructions = `Tools for a self-hosted Newsy news aggregator, layered:

Layer 1 (essential reads): browse categories/feeds, search articles with the
rule grammar (AND/OR/NOT, "phrases", title:/source: fields), fetch/extract
full text, manage saved searches.

Layer 2 (personal intelligence): trending topics, a personalized "For you"
ranking with reasons, updates-since counts, notifications, AI summaries,
plus star / mark-read writes (opt-in on the account).

Layer 3 (management): discover new feeds, add/update/delete feeds, manage
rule/mute/keep/AI filters with match statistics, and read/schedule Markdown
reports.

Typical flows: briefings (for_you_feed + get_trending), research
(search_articles -> get_article/extract_article), curation (star_article,
mark_articles_read, create_filter), and onboarding (discover_feeds ->
add_feed). Errors explain which Newsy setting to enable when a call is
rejected.`

// Build creates the MCP server with tools registered for the enabled layers.
func Build(cfg *config.Config, client *newsy.Client) *mcp.Server {
	s := mcp.NewServer(
		&mcp.Implementation{Name: "newsy", Version: "0.1.0"},
		&mcp.ServerOptions{Instructions: Instructions},
	)
	if cfg.Layers[1] {
		tools.RegisterLayer1(s, client)
	}
	if cfg.Layers[2] {
		tools.RegisterLayer2(s, client)
	}
	if cfg.Layers[3] {
		tools.RegisterLayer3(s, client)
	}
	return s
}
