package tools

import (
	"context"
	"fmt"

	"github.com/modelcontextprotocol/go-sdk/mcp"

	"github.com/krishna/newsy-mcp/internal/newsy"
)

// --- Layer 2 input types -------------------------------------------------

type getTrendingInput struct {
	Category string `json:"category,omitempty" jsonschema:"Optional category name to scope the terms."`
	Limit    int    `json:"limit,omitempty" jsonschema:"Max terms to return, 1-50 (default 12)."`
}

type forYouFeedInput struct {
	Category string `json:"category,omitempty" jsonschema:"Optional category name."`
	FeedURL  string `json:"feed_url,omitempty" jsonschema:"Optional feed URL to scope the ranking."`
	Limit    int    `json:"limit,omitempty" jsonschema:"Max articles, 1-50 (default 20)."`
}

type checkUpdatesInput struct {
	Since string `json:"since" jsonschema:"ISO 8601 timestamp, e.g. 2026-09-07T00:00:00Z."`
}

type listNotificationsInput struct {
	Limit      int  `json:"limit,omitempty" jsonschema:"Page size, 1-100 (default 40)."`
	Offset     int  `json:"offset,omitempty" jsonschema:"Pagination offset."`
	UnreadOnly bool `json:"unread_only,omitempty" jsonschema:"Only unread notifications."`
}

type summarizeArticleInput struct {
	ArticleID int `json:"article_id" jsonschema:"The article id."`
}

type starArticleInput struct {
	ArticleID int   `json:"article_id" jsonschema:"The article id."`
	Starred   *bool `json:"starred,omitempty" jsonschema:"true to star (default), false to unstar."`
}

type markArticlesReadInput struct {
	ArticleIDs []int `json:"article_ids" jsonschema:"Up to 200 article ids to mark read."`
}

// --- Layer 2 registration ------------------------------------------------

func RegisterLayer2(s *mcp.Server, c *newsy.Client) {
	mcp.AddTool(s, &mcp.Tool{
		Name:        "get_trending",
		Description: "Get trending topics (terms spiking in the last hours vs a 7-day baseline).\n\nArgs:\n    category: Optional category name to scope the terms.\n    limit: Max terms to return (1-50).",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in getTrendingInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Get("/trending", map[string]string{
			"category": in.Category,
			"limit":    intParam(defaultInt(in.Limit, 12)),
		})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "for_you_feed",
		Description: "Get the personalized \"For you\" ranking of recent unread articles.\n\nEach item carries a score and human-readable reasons (\"Fresh\", \"Trending\", \"Matches your interests\", …) derived from the token owner's reading history — a great basis for a briefing.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in forYouFeedInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Get("/for-you", map[string]string{
			"category": in.Category,
			"feed_url": in.FeedURL,
			"limit":    intParam(defaultInt(in.Limit, 20)),
		})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "check_updates",
		Description: "Count articles published since a timestamp, total and per category.\n\nArgs:\n    since: ISO 8601 timestamp, e.g. \"2026-09-07T00:00:00Z\".",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in checkUpdatesInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Get("/updates", map[string]string{"since": in.Since})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "list_notifications",
		Description: "List in-app notifications (filter matches, batch alerts, system).",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in listNotificationsInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Get("/notifications", map[string]string{
			"limit":       intParam(defaultInt(in.Limit, 40)),
			"offset":      intParam(in.Offset),
			"unread_only": boolParam(in.UnreadOnly),
		})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "summarize_article",
		Description: "Generate a server-side AI summary of an article (3-5 sentences).\n\nRequires the Newsy server to have an OpenCode API key configured.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in summarizeArticleInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Post(fmt.Sprintf("/articles/%d/summarize", in.ArticleID), nil)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "star_article",
		Description: "Star (save) or unstar an article. Requires write operations enabled.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in starArticleInput) (*mcp.CallToolResult, any, error) {
		starred := true
		if in.Starred != nil {
			starred = *in.Starred
		}
		result, err := c.Post(fmt.Sprintf("/articles/%d/star", in.ArticleID),
			map[string]any{"starred": starred})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "mark_articles_read",
		Description: "Mark up to 200 articles read by id. Requires write operations enabled.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in markArticlesReadInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Post("/articles/mark-read", map[string]any{"article_ids": in.ArticleIDs})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})
}
