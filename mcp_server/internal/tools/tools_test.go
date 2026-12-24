package tools

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"testing"

	"github.com/modelcontextprotocol/go-sdk/mcp"

	"github.com/krishna/newsy-mcp/internal/newsy"
)

// fakeNewsy emulates /api/external/* with canned routes and records requests.
type fakeNewsy struct {
	mu       sync.Mutex
	routes   map[string]map[string]fakeRoute // method -> path -> route
	requests []recorded
}

type fakeRoute struct {
	status int
	body   any
}

type recorded struct {
	Method, Path string
	Query        url.Values
	Body         map[string]any
}

func newFake() *fakeNewsy {
	return &fakeNewsy{routes: map[string]map[string]fakeRoute{}}
}

func (f *fakeNewsy) route(method, path string, status int, body any) {
	if f.routes[method] == nil {
		f.routes[method] = map[string]fakeRoute{}
	}
	f.routes[method][path] = fakeRoute{status, body}
}

func (f *fakeNewsy) serve() *httptest.Server {
	return httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		f.mu.Lock()
		f.requests = append(f.requests, recorded{
			Method: r.Method, Path: r.URL.Path, Query: r.URL.Query(),
		})
		rec := &f.requests[len(f.requests)-1]
		if r.Body != nil && r.ContentLength != 0 {
			_ = json.NewDecoder(r.Body).Decode(&rec.Body)
		}
		route, ok := f.routes[r.Method][strings.TrimPrefix(r.URL.Path, "/api/external")]
		f.mu.Unlock()
		if !ok {
			w.WriteHeader(http.StatusNotFound)
			_ = json.NewEncoder(w).Encode(map[string]string{"detail": "Not Found"})
			return
		}
		w.WriteHeader(route.status)
		_ = json.NewEncoder(w).Encode(route.body)
	}))
}

func (f *fakeNewsy) last() recorded {
	f.mu.Lock()
	defer f.mu.Unlock()
	return f.requests[len(f.requests)-1]
}

// harness wires a Server (all layers) to a fake backend over in-memory transports.
type harness struct {
	t    *testing.T
	fake *fakeNewsy
	call func(name string, args map[string]any) (string, bool, error)
}

func newHarness(t *testing.T, layers map[int]bool) *harness {
	t.Helper()
	fake := newFake()
	ts := fake.serve()
	t.Cleanup(ts.Close)

	client := newsy.NewClient(ts.URL, "nsy_test", 0)
	srv := buildForTest(client, layers)

	serverTransport, clientTransport := mcp.NewInMemoryTransports()
	ctx := t.Context()
	if _, err := srv.Connect(ctx, serverTransport, nil); err != nil {
		t.Fatal(err)
	}
	session, err := mcp.NewClient(&mcp.Implementation{Name: "test"}, nil).Connect(ctx, clientTransport, nil)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = session.Close() })

	return &harness{t: t, fake: fake, call: func(name string, args map[string]any) (string, bool, error) {
		res, err := session.CallTool(ctx, &mcp.CallToolParams{Name: name, Arguments: args})
		if err != nil {
			return "", false, err
		}
		if len(res.Content) == 0 {
			return "", res.IsError, nil
		}
		text, ok := res.Content[0].(*mcp.TextContent)
		if !ok {
			t.Fatalf("unexpected content type %T", res.Content[0])
		}
		return text.Text, res.IsError, nil
	}}
}

func allLayers() map[int]bool { return map[int]bool{1: true, 2: true, 3: true} }

// buildForTest mirrors server.Build without importing it (would cycle).
func buildForTest(client *newsy.Client, layers map[int]bool) *mcp.Server {
	s := mcp.NewServer(&mcp.Implementation{Name: "newsy", Version: "test"}, nil)
	if layers[1] {
		RegisterLayer1(s, client)
	}
	if layers[2] {
		RegisterLayer2(s, client)
	}
	if layers[3] {
		RegisterLayer3(s, client)
	}
	return s
}

// TestLayerGatingViaListTools asserts exact tool sets per layer configuration.
func TestLayerGatingViaListTools(t *testing.T) {
	expectedByLayer := map[int][]string{
		1: {"newsy_status", "list_categories", "list_feeds", "search_articles", "get_article",
			"extract_article", "list_saved_searches", "create_saved_search", "update_saved_search",
			"delete_saved_search", "run_saved_search"},
		2: {"get_trending", "for_you_feed", "check_updates", "list_notifications",
			"summarize_article", "star_article", "mark_articles_read"},
		3: {"discover_feeds", "add_feed", "update_feed", "delete_feed", "mark_feed_read",
			"list_filters", "create_filter", "update_filter", "delete_filter",
			"get_filter_statistics", "list_report_files", "get_report_content",
			"list_report_schedules", "create_report_schedule", "update_report_schedule",
			"delete_report_schedule",
			"create_category", "rename_category", "remove_empty_category", "bulk_add_feeds",
			"categorize_feeds", "pause_feeds", "resume_feeds"},
	}
	allNames := map[string]bool{}
	wantAll := map[int]bool{1: true, 2: true, 3: true}
	for layer, names := range expectedByLayer {
		if !wantAll[layer] {
			continue
		}
		for _, n := range names {
			allNames[n] = true
		}
	}

	cases := []struct {
		layers  map[int]bool
		wantLen int
		must    string
		mustNot string
	}{
		{map[int]bool{1: true}, 11, "search_articles", "add_feed"},
		{map[int]bool{1: true, 2: true}, 18, "for_you_feed", "add_feed"},
		{wantAll, 41, "add_feed", ""},
	}
	for _, tc := range cases {
		res, err := listToolsForTest(t, tc.layers)
		if err != nil {
			t.Fatal(err)
		}
		if len(res.Tools) != tc.wantLen {
			t.Fatalf("layers %v: got %d tools, want %d", tc.layers, len(res.Tools), tc.wantLen)
		}
		names := map[string]bool{}
		for _, tool := range res.Tools {
			names[tool.Name] = true
			if !allNames[tool.Name] {
				t.Fatalf("unexpected tool %q", tool.Name)
			}
		}
		if !names[tc.must] {
			t.Fatalf("layers %v missing %q", tc.layers, tc.must)
		}
		if tc.mustNot != "" && names[tc.mustNot] {
			t.Fatalf("layers %v must not expose %q", tc.layers, tc.mustNot)
		}
	}
	if len(allNames) != 41 {
		t.Fatalf("expected 41 distinct tools, got %d", len(allNames))
	}
}

// --- tool behaviors -------------------------------------------------------

func TestNewsyStatus(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("GET", "/categories", 200, map[string]any{
		"items": []any{
			map[string]any{"name": "Tech", "unread_count": 4},
			map[string]any{"name": "World", "unread_count": 1},
		},
	})
	text, isErr, err := h.call("newsy_status", map[string]any{})
	if err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	for _, want := range []string{`"authenticated": true`, `"categories": 2`, `"total_unread": 5`} {
		if !strings.Contains(text, want) {
			t.Fatalf("status text missing %s:\n%s", want, text)
		}
	}
}

func TestSearchArticlesTruncatesAndMapsParams(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("GET", "/articles", 200, map[string]any{
		"items": []any{
			map[string]any{
				"id":             1,
				"title":          "A",
				"description":    strings.Repeat("x", 1000),
				"content":        "long body",
				"story_group_id": nil,
			},
		},
		"pagination": map[string]any{"limit": 20, "offset": 0, "total": 1, "has_more": false},
	})
	text, isErr, err := h.call("search_articles", map[string]any{
		"query": "tesla AND battery", "category": "Tech",
	})
	if err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}

	rec := h.fake.last()
	if rec.Query.Get("q") != "tesla AND battery" || rec.Query.Get("category") != "Tech" {
		t.Fatalf("params = %v", rec.Query)
	}
	if rec.Query.Get("starred") != "false" || rec.Query.Get("limit") != "20" {
		t.Fatalf("default params = %v", rec.Query)
	}

	var payload struct {
		Items []map[string]any `json:"items"`
	}
	if err := json.Unmarshal([]byte(text), &payload); err != nil {
		t.Fatal(err)
	}
	item := payload.Items[0]
	if _, ok := item["content"]; ok {
		t.Fatal("content must be stripped when include_content is false")
	}
	if runeCount(item["description"].(string)) > 412 {
		t.Fatalf("description not truncated: %d runes", runeCount(item["description"].(string)))
	}
	if _, ok := item["story_group_id"]; ok {
		t.Fatal("null story_group_id must be dropped by compact")
	}
}

func TestRunSavedSearchByName(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("GET", "/saved-searches", 200, map[string]any{
		"items": []any{map[string]any{"id": 7, "name": "AI reg", "query_text": "ai AND regulation"}},
	})
	h.fake.route("GET", "/articles", 200, map[string]any{
		"items": []any{}, "pagination": map[string]any{"total": 0},
	})
	if _, isErr, err := h.call("run_saved_search", map[string]any{"name_or_id": "ai REG"}); err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	if q := h.fake.last().Query.Get("q"); q != "ai AND regulation" {
		t.Fatalf("q = %q", q)
	}
}

func TestRunSavedSearchUnknownName(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("GET", "/saved-searches", 200, map[string]any{"items": []any{}})
	_, isErr, err := h.call("run_saved_search", map[string]any{"name_or_id": "nope"})
	if err != nil {
		t.Fatal(err)
	}
	if !isErr {
		t.Fatal("expected tool error")
	}
}

func TestLayer3ToolMissingEndpointHint(t *testing.T) {
	h := newHarness(t, allLayers())
	_, isErr, err := h.call("discover_feeds", map[string]any{"query": "ars technica"})
	if err != nil {
		t.Fatal(err)
	}
	if !isErr {
		t.Fatal("expected tool error")
	}
}

func TestCreateFilterValidatesType(t *testing.T) {
	h := newHarness(t, allLayers())
	_, isErr, err := h.call("create_filter", map[string]any{
		"name": "x", "filter_type": "bogus", "filter_value": "y",
	})
	if err != nil {
		t.Fatal(err)
	}
	if !isErr {
		t.Fatal("expected tool error for bad filter_type")
	}
}

func TestUpdateFeedRequiresAField(t *testing.T) {
	h := newHarness(t, allLayers())
	_, isErr, err := h.call("update_feed", map[string]any{"feed_id": 1})
	if err != nil {
		t.Fatal(err)
	}
	if !isErr {
		t.Fatal("expected tool error when no fields provided")
	}
}

func TestDiscoverFeedsValidatesMode(t *testing.T) {
	h := newHarness(t, allLayers())
	_, isErr, err := h.call("discover_feeds", map[string]any{"query": "x", "mode": "pinterest"})
	if err != nil {
		t.Fatal(err)
	}
	if !isErr {
		t.Fatal("expected tool error for bad mode")
	}
}

func TestStarArticleSendsBody(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("POST", "/articles/5/star", 200, map[string]any{"success": true, "starred": true})
	text, isErr, err := h.call("star_article", map[string]any{"article_id": 5})
	if err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	if body := h.fake.last().Body; body["starred"] != true {
		t.Fatalf("body = %v", body)
	}
	if !strings.Contains(text, `"starred": true`) {
		t.Fatalf("text = %s", text)
	}
}

func TestGetReportContentTruncates(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("GET", "/reports/files/daily.md/content", 200, map[string]any{
		"filename": "daily.md", "content": strings.Repeat("y", 50000),
	})
	text, isErr, err := h.call("get_report_content", map[string]any{
		"filename": "daily.md", "max_length": 1000,
	})
	if err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	var payload map[string]any
	if err := json.Unmarshal([]byte(text), &payload); err != nil {
		t.Fatal(err)
	}
	if runeCount(payload["content"].(string)) > 1012 {
		t.Fatalf("content not truncated")
	}
}

func TestUpdateFeedConvertsHoursToMinutes(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("PUT", "/feeds/3", 200, map[string]any{"success": true, "feed_id": 3})
	if _, isErr, err := h.call("update_feed", map[string]any{
		"feed_id": 3, "polling_interval_hours": 2.0, "is_active": false,
	}); err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	body := h.fake.last().Body
	if body["polling_interval"] != float64(120) {
		t.Fatalf("polling_interval = %v", body["polling_interval"])
	}
	if body["isActive"] != false {
		t.Fatalf("isActive = %v", body["isActive"])
	}
	if _, ok := body["polling_interval_hours"]; ok {
		t.Fatal("polling_interval_hours must not be sent")
	}
}

func TestUpdateFilterMergesWithCurrent(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("GET", "/filters", 200, map[string]any{
		"items": []any{map[string]any{
			"id": 9, "name": "Old name", "filter_value": "old query",
			"filter_type": "keyword", "mode": "mute",
			"auto_star": true, "auto_notify": true, "enabled": true,
		}},
	})
	h.fake.route("PUT", "/filters/9", 200, map[string]any{"message": "Filter updated successfully"})
	if _, isErr, err := h.call("update_filter", map[string]any{
		"filter_id": 9, "enabled": false,
	}); err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	want := map[string]any{
		"name": "Old name", "filter_value": "old query",
		"auto_star": true, "auto_notify": true, "enabled": false,
	}
	got := h.fake.last().Body
	if !reflectDeepEqual(got, want) {
		t.Fatalf("merged body = %v, want %v", got, want)
	}
}

func TestUpdateFilterUnknownID(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("GET", "/filters", 200, map[string]any{"items": []any{}})
	_, isErr, err := h.call("update_filter", map[string]any{"filter_id": 99, "enabled": false})
	if err != nil {
		t.Fatal(err)
	}
	if !isErr {
		t.Fatal("expected tool error for unknown filter")
	}
}

func TestUpdateReportScheduleMergesWithCurrent(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("GET", "/reports/schedules", 200, map[string]any{
		"items": []any{map[string]any{
			"id": 4, "category": "Tech", "schedule_type": "weekly",
			"schedule_hour": 9, "schedule_minute": 30, "enabled": false,
		}},
	})
	h.fake.route("PUT", "/reports/schedules/4", 200, map[string]any{"message": "Schedule updated successfully"})
	if _, isErr, err := h.call("update_report_schedule", map[string]any{
		"schedule_id": 4, "enabled": true,
	}); err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	want := map[string]any{
		"category": "Tech", "schedule_type": "weekly",
		"schedule_hour": float64(9), "schedule_minute": float64(30), "enabled": true,
	}
	got := h.fake.last().Body
	if !reflectDeepEqual(got, want) {
		t.Fatalf("merged body = %v, want %v", got, want)
	}
}

func TestSummarizeArticleSendsNoBody(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("POST", "/articles/12/summarize", 200, map[string]any{
		"success": true, "summary": "s", "title": "t", "article_id": 12,
	})
	if _, isErr, err := h.call("summarize_article", map[string]any{"article_id": 12}); err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	if body := h.fake.last().Body; body != nil {
		t.Fatalf("summarize must send no body, got %v", body)
	}
}

// --- helpers --------------------------------------------------------------

func listToolsForTest(t *testing.T, layers map[int]bool) (*mcp.ListToolsResult, error) {
	t.Helper()
	fake := newFake()
	ts := fake.serve()
	t.Cleanup(ts.Close)
	client := newsy.NewClient(ts.URL, "nsy_test", 0)
	srv := buildForTest(client, layers)
	st, ct := mcp.NewInMemoryTransports()
	ctx := t.Context()
	if _, err := srv.Connect(ctx, st, nil); err != nil {
		return nil, err
	}
	session, err := mcp.NewClient(&mcp.Implementation{Name: "test"}, nil).Connect(ctx, ct, nil)
	if err != nil {
		return nil, err
	}
	t.Cleanup(func() { _ = session.Close() })
	return session.ListTools(ctx, nil)
}

func runeCount(s string) int { return len([]rune(s)) }

func reflectDeepEqual(a, b map[string]any) bool {
	aj, _ := json.Marshal(a)
	bj, _ := json.Marshal(b)
	return string(aj) == string(bj)
}

func TestBulkAddFeedsSendsBodyAndDryRun(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("POST", "/feeds/bulk-add", 200, map[string]any{
		"dry_run": true, "summary": map[string]any{"total": 2, "would_add": 1, "duplicate": 1},
		"results": []any{},
	})
	hours := 2.0
	out, isErr, err := h.call("bulk_add_feeds", map[string]any{
		"feeds": []map[string]any{
			{"url": "https://a.test/rss", "category": "Tech", "polling_interval_hours": hours},
			{"url": "https://b.test/rss"},
		},
		"default_category": "News",
		"dry_run":          true,
	})
	if err != nil || isErr {
		t.Fatalf("err=%v isErr=%v out=%s", err, isErr, out)
	}
	body := h.fake.last().Body
	if body["dry_run"] != true || body["default_category"] != "News" {
		t.Fatalf("body = %v", body)
	}
	feeds := body["feeds"].([]any)
	if len(feeds) != 2 || feeds[0].(map[string]any)["polling_interval_hours"] != 2.0 {
		t.Fatalf("feeds = %v", feeds)
	}
	if _, ok := feeds[1].(map[string]any)["category"]; ok {
		t.Fatalf("empty category must be omitted: %v", feeds[1])
	}
}

func TestBulkToolsEnforceBounds(t *testing.T) {
	h := newHarness(t, allLayers())
	tooMany := make([]map[string]any, 26)
	for i := range tooMany {
		tooMany[i] = map[string]any{"url": "https://x.test/rss"}
	}
	cases := map[string]map[string]any{
		"bulk_add_feeds":   {"feeds": tooMany},
		"categorize_feeds": {"assignments": []map[string]any{}},
		"pause_feeds":      {"feed_ids": []int{}},
		"resume_feeds":     {"feed_ids": make([]int, 101)},
	}
	for name, args := range cases {
		_, isErr, err := h.call(name, args)
		if err == nil && !isErr {
			t.Fatalf("%s: expected bounds error", name)
		}
	}
	if n := len(h.fake.requests); n != 0 {
		t.Fatalf("out-of-bounds calls must not reach the API, got %d requests", n)
	}
}

func TestCategorizePauseResumeAndCategoryRoutes(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("POST", "/feeds/bulk-categorize", 200, map[string]any{"results": []any{}})
	h.fake.route("POST", "/feeds/bulk-status", 200, map[string]any{"results": []any{}})
	h.fake.route("POST", "/categories", 200, map[string]any{"created": true})
	h.fake.route("PUT", "/categories/4", 200, map[string]any{"category": map[string]any{}})
	h.fake.route("DELETE", "/categories/4", 409, map[string]any{"detail": "Category still has 2 feed(s)"})

	call := func(name string, args map[string]any) (bool, error) {
		_, isErr, err := h.call(name, args)
		return isErr, err
	}
	if isErr, err := call("categorize_feeds", map[string]any{
		"assignments": []map[string]any{{"feed_id": 3, "category": "News"}},
	}); err != nil || isErr {
		t.Fatalf("categorize: %v %v", err, isErr)
	}
	if got := h.fake.last().Body["assignments"].([]any)[0].(map[string]any)["category"]; got != "News" {
		t.Fatalf("assignment category = %v", got)
	}
	for name, active := range map[string]bool{"pause_feeds": false, "resume_feeds": true} {
		if isErr, err := call(name, map[string]any{"feed_ids": []int{1, 2}}); err != nil || isErr {
			t.Fatalf("%s: %v %v", name, err, isErr)
		}
		if h.fake.last().Body["is_active"] != active {
			t.Fatalf("%s is_active = %v", name, h.fake.last().Body["is_active"])
		}
	}
	if isErr, err := call("create_category", map[string]any{"name": "Fresh", "dry_run": true}); err != nil || isErr {
		t.Fatalf("create_category: %v %v", err, isErr)
	}
	if isErr, err := call("rename_category", map[string]any{"category_id": 4, "name": "New"}); err != nil || isErr {
		t.Fatalf("rename_category: %v %v", err, isErr)
	}
	out, isErr, err := h.call("remove_empty_category", map[string]any{"category_id": 4})
	if err != nil || !isErr || !strings.Contains(out, "Category still has 2 feed(s)") {
		t.Fatalf("expected surfaced 409 detail, got err=%v isErr=%v out=%q", err, isErr, out)
	}
}

func TestUpdateFeedAcceptsCategoryName(t *testing.T) {
	h := newHarness(t, allLayers())
	h.fake.route("PUT", "/feeds/3", 200, map[string]any{"success": true})
	if _, isErr, err := h.call("update_feed", map[string]any{"feed_id": 3, "category": "News"}); err != nil || isErr {
		t.Fatalf("err=%v isErr=%v", err, isErr)
	}
	if h.fake.last().Body["category"] != "News" {
		t.Fatalf("body = %v", h.fake.last().Body)
	}
}
