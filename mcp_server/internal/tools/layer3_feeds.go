package tools

import (
	"context"
	"fmt"

	"github.com/modelcontextprotocol/go-sdk/mcp"

	"github.com/krishna/newsy-mcp/internal/newsy"
)

// Agent-oriented category + bulk feed management. The server enforces the
// limits (25 feeds per bulk add, 100 per bulk categorise/status call) and
// account scoping; dry_run previews work without the write toggle.

const (
	maxBulkAdd   = 25
	maxBulkFeeds = 100
)

const dryRunNote = "\n\nSet dry_run=true first to preview per-item results with no changes (works without write access)."

type categoryNameInput struct {
	Name   string `json:"name" jsonschema:"Category name (max 100 chars). Matched case-insensitively against existing categories."`
	DryRun bool   `json:"dry_run,omitempty" jsonschema:"Preview only; change nothing."`
}

type renameCategoryInput struct {
	CategoryID int    `json:"category_id" jsonschema:"Category id from list_categories."`
	Name       string `json:"name" jsonschema:"New name; must not clash (case-insensitively) with another category."`
	DryRun     bool   `json:"dry_run,omitempty" jsonschema:"Preview only; change nothing."`
}

type categoryIDInput struct {
	CategoryID int `json:"category_id" jsonschema:"Category id from list_categories."`
}

type bulkFeedItem struct {
	URL                  string   `json:"url" jsonschema:"RSS/Atom feed URL (http/https), e.g. from discover_feeds."`
	Category             string   `json:"category,omitempty" jsonschema:"Existing category name or a new one; falls back to default_category."`
	Name                 string   `json:"name,omitempty" jsonschema:"Optional display name."`
	PollingIntervalHours *float64 `json:"polling_interval_hours,omitempty" jsonschema:"Polling cadence in hours."`
	FetchFullContent     *bool    `json:"fetch_full_content,omitempty" jsonschema:"Extract full article text on fetch."`
}

type bulkAddFeedsInput struct {
	Feeds           []bulkFeedItem `json:"feeds" jsonschema:"1-25 feeds to add."`
	DefaultCategory string         `json:"default_category,omitempty" jsonschema:"Category for items that don't set their own."`
	DryRun          bool           `json:"dry_run,omitempty" jsonschema:"Preview only; change nothing."`
}

type feedAssignment struct {
	FeedID   int    `json:"feed_id" jsonschema:"Feed id from list_feeds."`
	Category string `json:"category" jsonschema:"Target category name: an existing one (case-insensitive) or a new name to create."`
}

type categorizeFeedsInput struct {
	Assignments []feedAssignment `json:"assignments" jsonschema:"1-100 {feed_id, category} pairs."`
	DryRun      bool             `json:"dry_run,omitempty" jsonschema:"Preview only; change nothing."`
}

type feedIDsInput struct {
	FeedIDs []int `json:"feed_ids" jsonschema:"1-100 feed ids from list_feeds."`
	DryRun  bool  `json:"dry_run,omitempty" jsonschema:"Preview only; change nothing."`
}

func registerFeedManagement(s *mcp.Server, c *newsy.Client) {
	mcp.AddTool(s, &mcp.Tool{
		Name: "create_category",
		Description: "Create a category by name, or return the existing one (idempotent, case-insensitive). " +
			"Use list_categories first and prefer an existing category when one fits." + dryRunNote,
	}, func(ctx context.Context, req *mcp.CallToolRequest, in categoryNameInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Post("/categories", map[string]any{"name": in.Name, "dry_run": in.DryRun})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name: "rename_category",
		Description: "Rename a category. Its feeds, articles and report schedules are updated together so names stay consistent. " +
			"Fails (400) if another category already has that name." + dryRunNote,
	}, func(ctx context.Context, req *mcp.CallToolRequest, in renameCategoryInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Put(fmt.Sprintf("/categories/%d", in.CategoryID), map[string]any{"name": in.Name, "dry_run": in.DryRun})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name: "remove_empty_category",
		Description: "Remove a category ONLY if it is empty (no feeds, articles, report schedules or filters, and not the default). " +
			"Never deletes feeds or articles; a non-empty category returns 409 — move its feeds first with categorize_feeds.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in categoryIDInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Delete(fmt.Sprintf("/categories/%d", in.CategoryID))
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name: "bulk_add_feeds",
		Description: fmt.Sprintf("Add up to %d feeds in one call (e.g. results from discover_feeds), each with a category chosen from list_categories or a new name. ", maxBulkAdd) +
			"Duplicates (already subscribed, or repeated in the request) and invalid URLs are reported per item, never fail the batch. " +
			"Added feeds get an initial fetch. Returns {summary, results[]} with a status per item: would_add/added/duplicate/duplicate_in_request/invalid/failed." + dryRunNote,
	}, func(ctx context.Context, req *mcp.CallToolRequest, in bulkAddFeedsInput) (*mcp.CallToolResult, any, error) {
		if len(in.Feeds) == 0 || len(in.Feeds) > maxBulkAdd {
			return nil, nil, errf("feeds must contain 1-%d items, got %d", maxBulkAdd, len(in.Feeds))
		}
		feeds := make([]map[string]any, 0, len(in.Feeds))
		for _, f := range in.Feeds {
			item := map[string]any{"url": f.URL}
			if f.Category != "" {
				item["category"] = f.Category
			}
			if f.Name != "" {
				item["name"] = f.Name
			}
			if f.PollingIntervalHours != nil {
				item["polling_interval_hours"] = *f.PollingIntervalHours
			}
			if f.FetchFullContent != nil {
				item["fetch_full_content"] = *f.FetchFullContent
			}
			feeds = append(feeds, item)
		}
		body := map[string]any{"feeds": feeds, "dry_run": in.DryRun}
		if in.DefaultCategory != "" {
			body["default_category"] = in.DefaultCategory
		}
		result, err := c.Post("/feeds/bulk-add", body)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name: "categorize_feeds",
		Description: fmt.Sprintf("Move up to %d existing feeds to categories by name in one call. Each assignment's category may be an existing one or a new name (created). ", maxBulkFeeds) +
			"Feeds and their articles move together. Unknown/foreign feed ids are reported not_found; already-correct feeds are 'unchanged'. " +
			"Returns {summary, results[]}: would_move/moved/unchanged/not_found/invalid/duplicate_in_request." + dryRunNote,
	}, func(ctx context.Context, req *mcp.CallToolRequest, in categorizeFeedsInput) (*mcp.CallToolResult, any, error) {
		if len(in.Assignments) == 0 || len(in.Assignments) > maxBulkFeeds {
			return nil, nil, errf("assignments must contain 1-%d items, got %d", maxBulkFeeds, len(in.Assignments))
		}
		items := make([]map[string]any, 0, len(in.Assignments))
		for _, a := range in.Assignments {
			items = append(items, map[string]any{"feed_id": a.FeedID, "category": a.Category})
		}
		result, err := c.Post("/feeds/bulk-categorize", map[string]any{"assignments": items, "dry_run": in.DryRun})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	for _, spec := range []struct {
		name, desc string
		active     bool
	}{
		{"pause_feeds", "Pause polling for up to %d feeds (keeps feeds and articles; reversible with resume_feeds).", false},
		{"resume_feeds", "Resume polling for up to %d paused feeds.", true},
	} {
		spec := spec
		mcp.AddTool(s, &mcp.Tool{
			Name: spec.name,
			Description: fmt.Sprintf(spec.desc, maxBulkFeeds) +
				" Returns {summary, results[]} per feed (changed/unchanged/not_found/duplicate_in_request)." + dryRunNote,
		}, func(ctx context.Context, req *mcp.CallToolRequest, in feedIDsInput) (*mcp.CallToolResult, any, error) {
			if len(in.FeedIDs) == 0 || len(in.FeedIDs) > maxBulkFeeds {
				return nil, nil, errf("feed_ids must contain 1-%d ids, got %d", maxBulkFeeds, len(in.FeedIDs))
			}
			result, err := c.Post("/feeds/bulk-status", map[string]any{
				"feed_ids": in.FeedIDs, "is_active": spec.active, "dry_run": in.DryRun,
			})
			if err != nil {
				return nil, nil, err
			}
			return jsonText(compact(result))
		})
	}
}
