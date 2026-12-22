package tools

import (
	"context"
	"fmt"
	"math"
	"strings"

	"github.com/modelcontextprotocol/go-sdk/mcp"

	"github.com/krishna/newsy-mcp/internal/newsy"
)

// --- Layer 3 input types -------------------------------------------------

type discoverFeedsInput struct {
	Query        string `json:"query" jsonschema:"Topic, site URL, channel/subreddit name — depends on mode."`
	Mode         string `json:"mode,omitempty" jsonschema:"smart (auto-detect, default), website, youtube, or reddit."`
	PreviewLimit int    `json:"preview_limit,omitempty" jsonschema:"Recent-item previews per result, 1-20 (default 4)."`
}

type addFeedInput struct {
	URL                  string   `json:"url" jsonschema:"The RSS/Atom feed URL."`
	Category             string   `json:"category" jsonschema:"Category name; created if it doesn't exist."`
	Name                 string   `json:"name,omitempty" jsonschema:"Optional display name (defaults to the feed's title)."`
	PollingIntervalHours *float64 `json:"polling_interval_hours,omitempty" jsonschema:"Polling cadence in hours (default: server default)."`
	FetchFullContent     *bool    `json:"fetch_full_content,omitempty" jsonschema:"Extract full article text on fetch."`
}

type updateFeedInput struct {
	FeedID               int      `json:"feed_id" jsonschema:"The feed id."`
	Name                 string   `json:"name,omitempty" jsonschema:"New display name."`
	CategoryID           *int     `json:"category_id,omitempty" jsonschema:"Move the feed to this category id."`
	Category             string   `json:"category,omitempty" jsonschema:"Move the feed to this category by name (existing, or created). Use instead of category_id."`
	PollingIntervalHours *float64 `json:"polling_interval_hours,omitempty" jsonschema:"New polling cadence in hours."`
	FetchFullContent     *bool    `json:"fetch_full_content,omitempty" jsonschema:"Extract full article text on fetch."`
	IsActive             *bool    `json:"is_active,omitempty" jsonschema:"Activate or pause the feed."`
}

type feedIDInput struct {
	FeedID int `json:"feed_id" jsonschema:"The feed id."`
}

type listFiltersInput struct {
	CategoryID *int `json:"category_id,omitempty" jsonschema:"Only filters scoped to this category (plus global ones)."`
	FeedID     *int `json:"feed_id,omitempty" jsonschema:"Only filters scoped to this feed."`
}

type createFilterInput struct {
	Name        string `json:"name" jsonschema:"Display name."`
	FilterType  string `json:"filter_type" jsonschema:"keyword (rule grammar), topic (AI prompt), or mute."`
	FilterValue string `json:"filter_value" jsonschema:"Rule expression (keyword), AI prompt (topic), or plain terms (mute)."`
	Mode        string `json:"mode,omitempty" jsonschema:"For mute-type filters: mute (default) or keep (keep-only)."`
	CategoryID  *int   `json:"category_id,omitempty" jsonschema:"Scope to a category; null/omitted means all feeds."`
	FeedID      *int   `json:"feed_id,omitempty" jsonschema:"Scope to a single feed."`
	AutoStar    *bool  `json:"auto_star,omitempty" jsonschema:"Auto-star matching articles."`
	AutoNotify  *bool  `json:"auto_notify,omitempty" jsonschema:"Send a notification on match."`
	Enabled     *bool  `json:"enabled,omitempty" jsonschema:"Start active (default true)."`
}

type updateFilterInput struct {
	FilterID    int    `json:"filter_id" jsonschema:"The filter id."`
	Name        string `json:"name,omitempty" jsonschema:"New display name."`
	FilterValue string `json:"filter_value,omitempty" jsonschema:"New rule/prompt/terms value."`
	Mode        string `json:"mode,omitempty" jsonschema:"mute or keep (mute-type filters only)."`
	FeedID      *int   `json:"feed_id,omitempty" jsonschema:"Rewrite the feed scope (send null to make it global)."`
	AutoStar    *bool  `json:"auto_star,omitempty" jsonschema:"Auto-star matching articles."`
	AutoNotify  *bool  `json:"auto_notify,omitempty" jsonschema:"Send a notification on match."`
	Enabled     *bool  `json:"enabled,omitempty" jsonschema:"Active state."`
}

type filterIDInput struct {
	FilterID int `json:"filter_id" jsonschema:"The filter id."`
}

type filterStatisticsInput struct {
	FilterID *int `json:"filter_id,omitempty" jsonschema:"One filter's statistics; omit for all filters."`
	Days     int  `json:"days,omitempty" jsonschema:"Window in days (default 30)."`
}

type reportFileInput struct {
	Filename  string `json:"filename" jsonschema:"Report filename (from list_report_files)."`
	MaxLength int    `json:"max_length,omitempty" jsonschema:"Truncate content to this many characters (default 40000)."`
}

type createReportScheduleInput struct {
	Category       string `json:"category" jsonschema:"Category name to report on."`
	ScheduleType   string `json:"schedule_type,omitempty" jsonschema:"daily (default) or weekly."`
	ScheduleHour   *int   `json:"schedule_hour,omitempty" jsonschema:"Local generation hour 0-23 (default 8)."`
	ScheduleMinute int    `json:"schedule_minute,omitempty" jsonschema:"Local generation minute 0-59 (default 0)."`
	Enabled        *bool  `json:"enabled,omitempty" jsonschema:"Start active (default true)."`
}

type updateReportScheduleInput struct {
	ScheduleID     int    `json:"schedule_id" jsonschema:"The schedule id."`
	Category       string `json:"category,omitempty" jsonschema:"New category name."`
	ScheduleType   string `json:"schedule_type,omitempty" jsonschema:"daily or weekly."`
	ScheduleHour   *int   `json:"schedule_hour,omitempty" jsonschema:"Local generation hour 0-23."`
	ScheduleMinute *int   `json:"schedule_minute,omitempty" jsonschema:"Local generation minute 0-59."`
	Enabled        *bool  `json:"enabled,omitempty" jsonschema:"Active state."`
}

type scheduleIDInput struct {
	ScheduleID int `json:"schedule_id" jsonschema:"The schedule id."`
}

// --- Layer 3 registration ------------------------------------------------

func RegisterLayer3(s *mcp.Server, c *newsy.Client) {
	registerFeedManagement(s, c)

	mcp.AddTool(s, &mcp.Tool{
		Name:        "discover_feeds",
		Description: "Discover RSS feeds for a topic, site, YouTube channel, or subreddit.\n\nArgs:\n    query: Topic, site URL, channel/subreddit name — depends on mode.\n    mode: \"smart\" (auto-detect), \"website\", \"youtube\", or \"reddit\".\n    preview_limit: Recent-item previews per result (1-20).",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in discoverFeedsInput) (*mcp.CallToolResult, any, error) {
		mode := in.Mode
		if mode == "" {
			mode = "smart"
		}
		if !contains(discoveryModes, mode) {
			return nil, nil, errf("mode must be one of (%q), got %q",
				strings.Join(discoveryModes, "', '"), mode)
		}
		result, err := c.Get("/discovery", map[string]string{
			"query":         in.Query,
			"mode":          mode,
			"preview_limit": intParam(defaultInt(in.PreviewLimit, 4)),
		})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "add_feed",
		Description: "Add ONE RSS feed (with an immediate initial fetch); for several use bulk_add_feeds. Requires write operations.\n\nArgs:\n    url: The RSS/Atom feed URL.\n    category: Category name; created if it doesn't exist.\n    name: Optional display name (defaults to the feed's title).\n    polling_interval_hours: Polling cadence (default: server default).\n    fetch_full_content: Extract full article text on fetch.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in addFeedInput) (*mcp.CallToolResult, any, error) {
		body := map[string]any{"url": in.URL, "category": in.Category}
		if in.Name != "" {
			body["name"] = in.Name
		}
		if in.PollingIntervalHours != nil {
			body["polling_interval_hours"] = *in.PollingIntervalHours
		}
		if in.FetchFullContent != nil {
			body["fetch_full_content"] = *in.FetchFullContent
		}
		result, err := c.Post("/feeds", body)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "update_feed",
		Description: "Update one feed's name, category (by id or by name), polling interval, or active state. Only provided fields change. For many feeds use categorize_feeds / pause_feeds / resume_feeds.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in updateFeedInput) (*mcp.CallToolResult, any, error) {
		body := map[string]any{}
		if in.Name != "" {
			body["name"] = in.Name
		}
		if in.CategoryID != nil {
			body["category_id"] = *in.CategoryID
		}
		if in.Category != "" {
			body["category"] = in.Category
		}
		if in.PollingIntervalHours != nil {
			// The API takes the interval in minutes.
			body["polling_interval"] = maxInt(1, int(math.Round(*in.PollingIntervalHours*60)))
		}
		if in.FetchFullContent != nil {
			body["fetch_full_content"] = *in.FetchFullContent
		}
		if in.IsActive != nil {
			body["isActive"] = *in.IsActive
		}
		if len(body) == 0 {
			return nil, nil, errf("Provide at least one field to update")
		}
		result, err := c.Put(fmt.Sprintf("/feeds/%d", in.FeedID), body)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "delete_feed",
		Description: "Delete a feed and all its articles. Irreversible.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in feedIDInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Delete(fmt.Sprintf("/feeds/%d", in.FeedID))
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "mark_feed_read",
		Description: "Mark all unread articles in a feed as read.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in feedIDInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Post(fmt.Sprintf("/feeds/%d/mark-all-read", in.FeedID), nil)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "list_filters",
		Description: "List rule/mute/keep/AI-topic filters, optionally scoped.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in listFiltersInput) (*mcp.CallToolResult, any, error) {
		params := map[string]string{}
		if in.CategoryID != nil {
			params["category_id"] = intParam(*in.CategoryID)
		}
		if in.FeedID != nil {
			params["feed_id"] = intParam(*in.FeedID)
		}
		result, err := c.Get("/filters", params)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "create_filter",
		Description: "Create a filter. Requires write operations enabled.\n\nArgs:\n    name: Display name.\n    filter_type: \"keyword\" (rule grammar), \"topic\" (AI prompt), or \"mute\".\n    filter_value: Rule expression (e.g. 'tesla AND (battery OR \"gigafactory\")') for keyword; an AI prompt for topic; plain terms for mute.\n    mode: For mute-type filters: \"mute\" (default) or \"keep\" (keep-only).\n    category_id/feed_id: Optional scope; null means all feeds.\n    auto_star: Auto-star matching articles.\n    auto_notify: Send a notification on match.\n    enabled: Start active (default true).",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in createFilterInput) (*mcp.CallToolResult, any, error) {
		if !contains([]string{"keyword", "topic", "mute"}, in.FilterType) {
			return nil, nil, errf("filter_type must be one of keyword, topic, mute")
		}
		body := map[string]any{
			"name": in.Name, "filter_type": in.FilterType, "filter_value": in.FilterValue,
		}
		setOptionals(body, map[string]any{
			"mode":        optString(in.Mode),
			"category_id": optInt(in.CategoryID),
			"feed_id":     optInt(in.FeedID),
			"auto_star":   optBool(in.AutoStar),
			"auto_notify": optBool(in.AutoNotify),
			"enabled":     optBool(in.Enabled),
		})
		result, err := c.Post("/filters", body)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "update_filter",
		Description: "Update an existing filter. Only provided fields change.\n\nThe API expects the full filter definition on update, so unchanged fields are preserved by reading the current filter first.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in updateFilterInput) (*mcp.CallToolResult, any, error) {
		hasOverride := in.Name != "" || in.FilterValue != "" || in.Mode != "" ||
			in.FeedID != nil || in.AutoStar != nil || in.AutoNotify != nil || in.Enabled != nil
		if !hasOverride {
			return nil, nil, errf("Provide at least one field to update")
		}
		filters, err := c.Get("/filters", nil)
		if err != nil {
			return nil, nil, err
		}
		current, err := findByID(itemsOf(filters), float64(in.FilterID))
		if err != nil {
			return nil, nil, errf("Filter %d not found", in.FilterID)
		}
		body := map[string]any{
			"name":         coalesceString(in.Name, asString(current["name"])),
			"filter_value": coalesceString(in.FilterValue, asString(current["filter_value"])),
			"auto_star":    coalesceBool(in.AutoStar, asBool(current["auto_star"])),
			"auto_notify":  coalesceBool(in.AutoNotify, asBool(current["auto_notify"])),
			"enabled":      coalesceBool(in.Enabled, asBool(current["enabled"])),
		}
		if in.Mode != "" {
			body["mode"] = in.Mode
		}
		if in.FeedID != nil {
			// Key must be present (even as null) to rewrite the feed scope.
			body["feed_id"] = *in.FeedID
		}
		result, err := c.Put(fmt.Sprintf("/filters/%d", in.FilterID), body)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "delete_filter",
		Description: "Delete a filter by id.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in filterIDInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Delete(fmt.Sprintf("/filters/%d", in.FilterID))
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "get_filter_statistics",
		Description: "Match statistics for one filter (by id) or all filters, over N days.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in filterStatisticsInput) (*mcp.CallToolResult, any, error) {
		days := defaultInt(in.Days, 30)
		path := "/filters/statistics/all"
		if in.FilterID != nil {
			path = fmt.Sprintf("/filters/%d/statistics", *in.FilterID)
		}
		result, err := c.Get(path, map[string]string{"days": intParam(days)})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "list_report_files",
		Description: "List generated Markdown report files (category, schedule type, date).",
	}, func(ctx context.Context, req *mcp.CallToolRequest, _ emptyInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Get("/reports/files", nil)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "get_report_content",
		Description: "Read one generated report's Markdown content by filename.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in reportFileInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Get(fmt.Sprintf("/reports/files/%s/content", in.Filename), nil)
		if err != nil {
			return nil, nil, err
		}
		result["content"] = truncate(asString(result["content"]), defaultInt(in.MaxLength, 40000))
		return jsonText(result)
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "list_report_schedules",
		Description: "List report generation schedules (per category, daily/weekly).",
	}, func(ctx context.Context, req *mcp.CallToolRequest, _ emptyInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Get("/reports/schedules", nil)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "create_report_schedule",
		Description: "Schedule recurring Markdown report generation. Requires write operations.\n\nArgs:\n    category: Category name to report on.\n    schedule_type: \"daily\" or \"weekly\".\n    schedule_hour/schedule_minute: Local generation time.\n    enabled: Start active.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in createReportScheduleInput) (*mcp.CallToolResult, any, error) {
		scheduleType := in.ScheduleType
		if scheduleType == "" {
			scheduleType = "daily"
		}
		if scheduleType != "daily" && scheduleType != "weekly" {
			return nil, nil, errf("schedule_type must be \"daily\" or \"weekly\"")
		}
		hour := 8
		if in.ScheduleHour != nil {
			hour = *in.ScheduleHour
		}
		enabled := true
		if in.Enabled != nil {
			enabled = *in.Enabled
		}
		result, err := c.Post("/reports/schedules", map[string]any{
			"category":        in.Category,
			"schedule_type":   scheduleType,
			"schedule_hour":   hour,
			"schedule_minute": in.ScheduleMinute,
			"enabled":         enabled,
		})
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "update_report_schedule",
		Description: "Update a report schedule. Only provided fields change.\n\nThe API expects the full schedule on update, so unchanged fields are preserved by reading the current schedule first.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in updateReportScheduleInput) (*mcp.CallToolResult, any, error) {
		hasOverride := in.Category != "" || in.ScheduleType != "" ||
			in.ScheduleHour != nil || in.ScheduleMinute != nil || in.Enabled != nil
		if !hasOverride {
			return nil, nil, errf("Provide at least one field to update")
		}
		schedules, err := c.Get("/reports/schedules", nil)
		if err != nil {
			return nil, nil, err
		}
		current, err := findByID(itemsOf(schedules), float64(in.ScheduleID))
		if err != nil {
			return nil, nil, errf("Report schedule %d not found", in.ScheduleID)
		}
		scheduleType := coalesceString(in.ScheduleType, asString(current["schedule_type"]))
		if scheduleType != "daily" && scheduleType != "weekly" {
			return nil, nil, errf("schedule_type must be \"daily\" or \"weekly\"")
		}
		hour := int(asFloat(current["schedule_hour"]))
		if in.ScheduleHour != nil {
			hour = *in.ScheduleHour
		}
		minute := int(asFloat(current["schedule_minute"]))
		if in.ScheduleMinute != nil {
			minute = *in.ScheduleMinute
		}
		body := map[string]any{
			"category":        coalesceString(in.Category, asString(current["category"])),
			"schedule_type":   scheduleType,
			"schedule_hour":   hour,
			"schedule_minute": minute,
			"enabled":         coalesceBool(in.Enabled, asBool(current["enabled"])),
		}
		result, err := c.Put(fmt.Sprintf("/reports/schedules/%d", in.ScheduleID), body)
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})

	mcp.AddTool(s, &mcp.Tool{
		Name:        "delete_report_schedule",
		Description: "Delete a report schedule by id.",
	}, func(ctx context.Context, req *mcp.CallToolRequest, in scheduleIDInput) (*mcp.CallToolResult, any, error) {
		result, err := c.Delete(fmt.Sprintf("/reports/schedules/%d", in.ScheduleID))
		if err != nil {
			return nil, nil, err
		}
		return jsonText(compact(result))
	})
}

// --- shared helpers ------------------------------------------------------

func contains(list []string, want string) bool {
	for _, v := range list {
		if v == want {
			return true
		}
	}
	return false
}

func findByID(items []any, id float64) (map[string]any, error) {
	for _, item := range items {
		m, ok := item.(map[string]any)
		if !ok {
			continue
		}
		if asFloat(m["id"]) == id {
			return m, nil
		}
	}
	return nil, errf("not found")
}

func setOptionals(body map[string]any, optionals map[string]any) {
	for key, value := range optionals {
		if value != nil {
			body[key] = value
		}
	}
}

func optString(s string) any {
	if s == "" {
		return nil
	}
	return s
}

func optInt(i *int) any {
	if i == nil {
		return nil
	}
	return *i
}

func optBool(b *bool) any {
	if b == nil {
		return nil
	}
	return *b
}

func coalesceString(override, current string) string {
	if override != "" {
		return override
	}
	return current
}

func coalesceBool(override *bool, current bool) bool {
	if override != nil {
		return *override
	}
	return current
}

func maxInt(a, b int) int {
	if a > b {
		return a
	}
	return b
}
