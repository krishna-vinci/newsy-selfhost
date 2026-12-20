package tools

import (
	"context"
	"fmt"
	"strings"

	"github.com/modelcontextprotocol/go-sdk/mcp"

	"github.com/krishna/newsy-mcp/internal/newsy"
)

// --- Layer 1 input types -------------------------------------------------

type emptyInput struct{}

type listFeedsInput struct {
	Category string `json:"category,omitempty" jsonschema:"Filter to one category name (case-insensitive)."`
}

type searchArticlesInput struct {
	Query          string `json:"query,omitempty" jsonschema:"Search text; see the tool description for the rule grammar."`
	Category       string `json:"category,omitempty" jsonschema:"Filter by category name."`
	FeedURL        string `json:"feed_url,omitempty" jsonschema:"Filter by a specific feed's URL (see list_feeds)."`
	Since          string `json:"since,omitempty" jsonschema:"Only articles published after this ISO 8601 timestamp (e.g. 2026-09-07T00:00:00Z)."`
	Starred        bool   `json:"starred,omitempty" jsonschema:"When true, only starred/saved articles."`
	IncludeContent bool   `json:"include_content,omitempty" jsonschema:"Include extracted full content (large)."`
	Limit          int    `json:"limit,omitempty" jsonschema:"Page size, 1-200 (default 20)."`
	Offset         int    `json:"offset,omitempty" jsonschema:"Pagination offset (default 0)."`
}

type getArticleInput struct {
	ArticleID int `json:"article_id" jsonschema:"The article id."`
	MaxLength int `json:"max_length,omitempty" jsonschema:"Truncate full content to this many characters (default 20000)."`
}

type extractArticleInput struct {
	ArticleID    int  `json:"article_id" jsonschema:"The article id."`
	ForceRefresh bool `json:"force_refresh,omitempty" jsonschema:"Re-extract even if cached content exists."`
	MaxLength    int  `json:"max_length,omitempty" jsonschema:"Truncate full content to this many characters (default 30000)."`
}

type savedSearchIDInput struct {
	SearchID int `json:"search_id" jsonschema:"The saved search id."`
}

type createSavedSearchInput struct {
	Name      string `json:"name" jsonschema:"Display name (unique, max 100 chars)."`
	QueryText string `json:"query_text" jsonschema:"Rule-grammar query: AND/OR/NOT, \"phrases\", title:/source: fields."`
}

type updateSavedSearchInput struct {
	SearchID  int    `json:"search_id" jsonschema:"The saved search id."`
	Name      string `json:"name,omitempty" jsonschema:"New display name."`
	QueryText string `json:"query_text,omitempty" jsonschema:"New query (re-validated)."`
}

type runSavedSearchInput struct {
	NameOrID       any  `json:"name_or_id" jsonschema:"Saved search name (string) or id (number)."`
	Limit          int  `json:"limit,omitempty" jsonschema:"Page size (default 20)."`
	IncludeContent bool `json:"include_content,omitempty" jsonschema:"Include extracted full content."`
}

// --- Layer 1 registration ------------------------------------------------

func RegisterLayer1(s *mcp.Server, c *newsy.Client) {
	mcp.AddTool(s, &mcp.Tool{
		Name:        "newsy_status",
		Description: "Check connectivity and authentication to the Newsy server.\n\nReturns the base URL, number of categories and feeds, and total unread articles across categories. Use this first to verify the token works.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, _ emptyInput) (*mcp.CallToolResult, any, error) {
		categories, err := c.Get("/categories", nil)
		if err != nil {
			return nil, nil, err
		}
		items := itemsOf(categories)
		unread := 0.0
		for _, item := range items {
			unread += asFloat(item.(map[string]any)["unread_count"])
		}
		return jsonText(map[string]any{
			"authenticated": true,
			"base_url":      c.BaseURL,
			"categories":    len(items),
			"total_unread":  unread,
		})
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "list_categories",
		Description: "List all categories with feed, article, and unread counts.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, _ emptyInput) (*mcp.CallToolResult, any, error) {
		categories, err := c.Get("/categories", nil)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(categories))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "list_feeds",
		Description: "List the account's RSS feeds with activity, interval, and counts.\n\nOptionally filter by category name (case-insensitive match client-side).",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in listFeedsInput) (*mcp.CallToolResult, any, error) {
		feeds, err := c.Get("/feeds", nil)
		if err != nil {
			return nil, nil, err
		}
		items := itemsOf(feeds)
		wanted := strings.ToLower(strings.TrimSpace(in.Category))
		out := make([]any, 0, len(items))
		for _, item := range items {
			itemMap, ok := item.(map[string]any)
			if !ok {
				continue
			}
			if wanted != "" {
				cat, _ := itemMap["category"].(map[string]any)
				if !strings.EqualFold(strings.TrimSpace(asString(cat["name"])), wanted) {
					continue
				}
			}
			out = append(out, compact(itemMap))
		}
		return jsonText(map[string]any{"items": out, "total": len(out)})
	})

	mcp.AddTool(s, &mcp.Tool{
		Name: "search_articles",
		Description: "Search or browse articles. Newest first, paginated.\n\n" +
			"Args:\n    query: Search text. " + RuleGrammarNote + "\n" +
			"    category: Filter by category name.\n" +
			"    feed_url: Filter by a specific feed's URL (see list_feeds).\n" +
			"    since: Only articles published after this ISO 8601 timestamp (e.g. \"2026-09-07T00:00:00Z\").\n" +
			"    starred: When true, only starred/saved articles.\n" +
			"    include_content: Include extracted full content (large).\n" +
			"    limit: Page size, 1-200 (default 20).\n" +
			"    offset: Pagination offset.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in searchArticlesInput) (*mcp.CallToolResult, any, error) {
		result, err := searchArticles(c, in.Query, in.Category, in.FeedURL, in.Since,
			in.Starred, in.IncludeContent, in.Limit, in.Offset)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(result)
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "get_article",
		Description: "Get one article by id, including its full extracted content.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in getArticleInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Get(fmt.Sprintf("/articles/%d", in.ArticleID), nil)
		if err != nil {
			return nil, nil, err
		}
		item, ok := result["item"].(map[string]any)
		if !ok {
			item = result
		}
		maxLength := defaultInt(in.MaxLength, 20000)
		item["content"] = truncate(asString(item["content"]), maxLength)
		item["description"] = truncate(asString(item["description"]), 1000)
		return jsonText(compact(item))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "extract_article",
		Description: "Run on-demand readability extraction and return the article with full text.\n\nUse when get_article shows has_full_content=false. Set force_refresh to re-extract even if cached content exists.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in extractArticleInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Post(fmt.Sprintf("/articles/%d/extract", in.ArticleID),
			map[string]any{"force_refresh": in.ForceRefresh})
		if err != nil {
			return nil, nil, err
		}
		item, ok := result["item"].(map[string]any)
		if !ok {
			item = result
		}
		item["content"] = truncate(asString(item["content"]), defaultInt(in.MaxLength, 30000))
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "list_saved_searches",
		Description: "List saved searches (named rule queries) with unread counts.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, _ emptyInput) (*mcp.CallToolResult, any, error) {
		searches, err := c.Get("/saved-searches", nil)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(searches))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "create_saved_search",
		Description: "Create a saved search. query_text uses the rule grammar (AND/OR/NOT, \"phrases\", title:/source: fields). Max 20 saved searches; duplicate names are rejected with 409.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in createSavedSearchInput) (*mcp.CallToolResult, any, error) {
		created, err := c.Post("/saved-searches", map[string]any{
			"name": in.Name, "query_text": in.QueryText,
		})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(created))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "update_saved_search",
		Description: "Rename and/or rewrite a saved search's query (re-validated).",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in updateSavedSearchInput) (*mcp.CallToolResult, any, error) {
		body := map[string]any{}
		if in.Name != "" {
			body["name"] = in.Name
		}
		if in.QueryText != "" {
			body["query_text"] = in.QueryText
		}
		updated, err := c.Put(fmt.Sprintf("/saved-searches/%d", in.SearchID), body)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(updated))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "delete_saved_search",
		Description: "Delete a saved search by id.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in savedSearchIDInput) (*mcp.CallToolResult, any, error) {
		deleted, err := c.Delete(fmt.Sprintf("/saved-searches/%d", in.SearchID))
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(deleted))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "run_saved_search",
		Description: "Run a saved search by name or id and return matching articles.\n\nShorthand for list_saved_searches + search_articles with its query_text.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in runSavedSearchInput) (*mcp.CallToolResult, any, error) {
		searches, err := c.Get("/saved-searches", nil)
		if err != nil {
			return nil, nil, err
		}
		match, err := findSavedSearch(itemsOf(searches), in.NameOrID)
		if err != nil {
			return nil, nil, err
		}
		result, err := searchArticles(c, asString(match["query_text"]), "", "", "",
			false, in.IncludeContent, in.Limit, 0)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(result)
	})
}

// searchArticles is the shared core of search_articles and run_saved_search.
func searchArticles(c *newsy.Client, query, category, feedURL, since string,
	starred, includeContent bool, limit, offset int) (map[string]any, error) {
	result, err := c.Get("/articles", map[string]string{
		"q":               query,
		"category":        category,
		"feed_url":        feedURL,
		"since":           since,
		"starred":         boolParam(starred),
		"include_content": boolParam(includeContent),
		"limit":           intParam(defaultInt(limit, 20)),
		"offset":          intParam(offset),
	})
	if err != nil {
		return nil, err
	}
	if !includeContent {
		for _, item := range itemsOf(result) {
			itemMap, ok := item.(map[string]any)
			if !ok {
				continue
			}
			delete(itemMap, "content")
			itemMap["description"] = truncate(asString(itemMap["description"]), 400)
		}
	}
	return compact(result), nil
}

// findSavedSearch resolves a saved search by numeric id or case-insensitive name.
func findSavedSearch(items []any, nameOrID any) (map[string]any, error) {
	var names []string
	switch wanted := nameOrID.(type) {
	case float64: // JSON numbers arrive as float64
		for _, item := range items {
			m, ok := item.(map[string]any)
			if !ok {
				continue
			}
			if asFloat(m["id"]) == wanted {
				return m, nil
			}
			names = append(names, asString(m["name"]))
		}
	case string:
		wanted = strings.ToLower(strings.TrimSpace(wanted))
		for _, item := range items {
			m, ok := item.(map[string]any)
			if !ok {
				continue
			}
			name := asString(m["name"])
			if strings.ToLower(strings.TrimSpace(name)) == wanted {
				return m, nil
			}
			names = append(names, name)
		}
	default:
		return nil, errf("name_or_id must be a saved search name (string) or id (number)")
	}
	available := "none exist yet"
	if len(names) > 0 {
		available = strings.Join(names, ", ")
	}
	return nil, errf("No saved search named %v. Saved searches: %s", nameOrID, available)
}
