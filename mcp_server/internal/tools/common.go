// Package tools implements the 41 Newsy MCP tools across three layers.
package tools

import (
	"encoding/json"
	"fmt"
	"strconv"

	"github.com/modelcontextprotocol/go-sdk/mcp"
)

// RuleGrammarNote documents the search grammar (embedded in search_articles' description).
const RuleGrammarNote = "Supports the Newsy rule grammar: AND/OR/NOT (or -), parentheses, " +
	"\"exact phrases\", field scopes title:/description:/source:/category:, " +
	"and BM25 full-text ranking on ParadeDB deployments."

var discoveryModes = []string{"smart", "website", "youtube", "reddit"}

// jsonText builds a CallToolResult carrying pretty-printed JSON text — the
// same client-visible shape the Python server produced for dict returns.
func jsonText(v any) (*mcp.CallToolResult, any, error) {
	data, err := json.MarshalIndent(v, "", "  ")
	if err != nil {
		return nil, nil, err
	}
	return &mcp.CallToolResult{Content: []mcp.Content{&mcp.TextContent{Text: string(data)}}}, nil, nil
}

// compactValue recursively drops nil map entries and nil list elements
// (parity with the Python compact() helper).
func compactValue(v any) any {
	switch t := v.(type) {
	case map[string]any:
		out := make(map[string]any, len(t))
		for k, val := range t {
			if val == nil {
				continue
			}
			out[k] = compactValue(val)
		}
		return out
	case []any:
		out := make([]any, 0, len(t))
		for _, val := range t {
			if val == nil {
				continue
			}
			out = append(out, compactValue(val))
		}
		return out
	default:
		return v
	}
}

func compact(v map[string]any) map[string]any {
	return compactValue(v).(map[string]any)
}

// truncate cuts a string by runes and appends the same marker as the Python server.
func truncate(s string, max int) string {
	runes := []rune(s)
	if len(runes) <= max {
		return s
	}
	return string(runes[:max]) + "…[truncated]"
}

// defaultInt substitutes def when the LLM omitted the argument (zero value).
func defaultInt(v, def int) int {
	if v == 0 {
		return def
	}
	return v
}

func asString(v any) string {
	s, _ := v.(string)
	return s
}

func asBool(v any) bool {
	b, _ := v.(bool)
	return b
}

func asFloat(v any) float64 {
	f, _ := v.(float64)
	return f
}

func asStringSlice(v any) []string {
	items, _ := v.([]any)
	out := make([]string, 0, len(items))
	for _, item := range items {
		out = append(out, asString(item))
	}
	return out
}

func boolParam(b bool) string { return strconv.FormatBool(b) }

func intParam(i int) string { return strconv.Itoa(i) }

func errf(format string, args ...any) error { return fmt.Errorf(format, args...) }

func itemsOf(v map[string]any) []any {
	items, _ := v["items"].([]any)
	return items
}
