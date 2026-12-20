# Dedicated External API

The dedicated external API exposes your Newsy feeds to external applications over **REST** and **SSE (Server-Sent Events)** using personal API tokens. Reads are available once the feature is enabled; a small set of write endpoints (star, mark-read, feed/filter/report-schedule management) is opt-in per account.

It is designed for integrations that need to:

- fetch categories, feeds, and articles
- request on-demand full article extraction when needed
- check trending topics and a personal "For you" ranking
- poll for new-article counts and notification history
- summarize articles with AI
- star articles and mark them as read (opt-in write operations)
- discover new feeds by keyword or website URL (smart / website / youtube / reddit modes)
- add, update, and delete feeds, and manage keyword/topic/mute filters (opt-in write operations)
- read filter statistics and generated report files, and manage report schedules (schedule writes opt-in)
- keep a local mirror of new items
- subscribe to near-real-time article and notification events
- avoid using browser session cookies outside the UI

---

## Purpose

Use the dedicated external API when you want an external system—such as a trading bot, analytics worker, alerting daemon, or dashboard—to read Newsy data safely with a scoped credential.

Key properties:

- separate endpoint family under `/api/external`
- authenticated with **Bearer API tokens**
- supports both:
  - **REST** for snapshots/backfills
  - **SSE** for incremental streaming
- intended for **read-mostly** consumers

---

## Enable it in the UI

In the web UI:

1. Open the sidebar/settings area.
2. Go to the **API** tab.
3. Find **Dedicated external API**.
4. Turn on:
   - **Dedicated external API**
   - optionally **Server-Sent Events**
   - optionally **Allow write operations** (star, mark-read, feed/filter/report-schedule management; off by default)
5. Click **Save API settings**.

Notes:

- External clients cannot use the dedicated API until it is enabled.
- If SSE is disabled, REST still works, but `/api/external/stream` returns `403`.
- If write operations are disabled (the default), the write endpoints return `403` with "External API write operations are disabled for this account".

---

## Generate API tokens

Generate tokens in the same **API** UI section.

Recommended practice:

- create **one token per external application**
- give each token a descriptive name, for example:
  - `trading-bot-prod`
  - `research-pipeline`
  - `market-alerts-staging`
- set an expiry when possible

Important:

- tokens are shown **only once** when created
- copy and store them immediately in your secret manager
- revoke unused tokens from the UI

Token prefix: `nsy_`

---

## Authentication

Use the token as a Bearer token:

```http
Authorization: Bearer nsy_...
```

Example:

```bash
curl -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/articles?limit=25"
```

### Auth rules

- API tokens can access **only** `/api/external/*`
- API tokens cannot manage other API tokens
- normal UI/session auth is still required to:
  - enable/disable the feature
  - create/revoke tokens
  - read token metadata in the settings UI

---

## Base URL

Use your public Newsy base URL plus the external API paths.

Example:

```text
https://newsy.example.com/api/external
```

If you want stable externally visible URLs in the UI, set `PUBLIC_URL` on the server.

---

## REST endpoints

## `GET /api/external/categories`

Returns category metadata and counts.

### Response shape

```json
{
  "items": [
    {
      "id": 1,
      "name": "Markets",
      "priority": 10,
      "is_default": false,
      "feed_count": 8,
      "article_count": 1240,
      "unread_count": 91
    }
  ]
}
```

---

## `GET /api/external/feeds`

Returns feeds with category and count metadata.

### Response shape

```json
{
  "items": [
    {
      "id": 12,
      "name": "Reuters Markets",
      "url": "https://example.com/rss",
      "is_active": true,
      "priority": 20,
      "retention_days": 30,
      "polling_interval": 300,
      "fetch_full_content": false,
      "article_count": 540,
      "unread_count": 21,
      "category": {
        "id": 1,
        "name": "Markets"
      }
    }
  ]
}
```

---

## `GET /api/external/articles`

Returns paginated articles.

### Query parameters

- `category` — filter by category name
- `feed_url` — filter by feed URL
- `q` — case-insensitive text search across title, description, content
- `since` — ISO 8601 timestamp
- `starred` — `true|false`
- `include_content` — `true|false`
- `limit` — `1..200`, default `50`
- `offset` — `>=0`, default `0`

### Response shape

```json
{
  "items": [
    {
      "id": 9876,
      "title": "Fed signals slower balance sheet runoff",
      "link": "https://example.com/article",
      "description": "Summary...",
      "thumbnail": null,
      "published": "Wed, 16 Apr 2026 10:32:00 GMT",
      "published_at": "2026-04-16T10:32:00+00:00",
      "category": "Markets",
      "source": "Reuters",
      "story_group_id": null,
      "starred": false,
      "read": false,
      "has_full_content": true,
      "feed": {
        "id": 12,
        "name": "Reuters Markets",
        "url": "https://example.com/rss"
      }
    }
  ],
  "pagination": {
    "limit": 50,
    "offset": 0,
    "total": 1204,
    "has_more": true
  }
}
```

---

## `GET /api/external/articles/{article_id}`

Returns one article with full content.

### Response shape

```json
{
  "item": {
    "id": 9876,
    "title": "Fed signals slower balance sheet runoff",
    "link": "https://example.com/article",
    "description": "Summary...",
    "thumbnail": null,
    "published": "Wed, 16 Apr 2026 10:32:00 GMT",
    "published_at": "2026-04-16T10:32:00+00:00",
      "category": "Markets",
      "source": "Reuters",
      "story_group_id": null,
      "starred": false,
      "read": false,
      "has_full_content": true,
      "feed": {
        "id": 12,
        "name": "Reuters Markets",
      "url": "https://example.com/rss"
    },
    "content": "<full article content>"
  }
}
```

### `has_full_content`

Use `has_full_content` to know whether Newsy already has extracted full article content stored for that item.

- `true` — full content is already available in `content`
- `false` — the article may only have summary or partial content, and you can call the on-demand extraction endpoint

### `story_group_id`

Syndicated copies of the same story (matched by title/description similarity within 48 hours) share a `story_group_id`. `null` means the article is not grouped. Grouping is informational — payloads and stream events are unchanged in shape, and every copy still appears in listings.

### `read` and mute filters

Newsy supports rule filters (boolean keyword logic), mute filters, keep-only filters, and AI topic filters.

- When a **mute** filter matches a new article, the article is still stored and still emitted on `article.created`, but it arrives with `read: true` and **never produces a `notification.created` event**. Consumers that stream all articles should treat unexpected `read: true` items as muted by their operator.
- **Keep-only** filters are mute filters with `mode: "keep"`. When any keep filter is in scope for an article (by category/feed), articles matching *none* of them are muted exactly as above. Matching articles continue through normal processing. Keep filters never star or notify by themselves.
- Filters can additionally be scoped to a single feed (`feed_id`) or category (`category_id`); `null` means the filter applies everywhere.

### Keyword search (`q` parameter)

When Newsy runs on the ParadeDB image, `q` is interpreted with the same rule grammar as filters and saved searches (`AND`, `OR`, `NOT`, parentheses, `"exact phrases"`, `title:`/`source:` fields) and matched with BM25-ranked full-text search over `title`, `description`, `source`, and `category`, with English stemming ("running" matches "run"). On vanilla Postgres deployments — and for queries containing `re:(...)` regex clauses, which are a UI-only feature — it falls back to plain substring matching over `title`, `description`, and `content`.

**Typo tolerance (ParadeDB only):** when the exact query returns fewer than 3 hits, the loose words in it (4+ characters, never phrases or field-qualified terms) are retried once at edit distance 1 over `title` and `description`. Close matches are appended after exact hits, newest first. When the retry contributed rows the response includes `fuzzy_used: true` (and `fuzzy_only: true` when the exact query had zero hits); both keys are informational.

---

## `POST /api/external/articles/{article_id}/extract`

Runs on-demand readability extraction for an existing article and stores the result back in Newsy.

This is useful when:

- `has_full_content` is `false`
- a trading system wants deeper analysis only for selected articles
- you want a fallback path instead of enabling full extraction for every feed

### Request body

```json
{
  "force_refresh": false
}
```

- `force_refresh=false` — return cached extracted content if already available
- `force_refresh=true` — re-fetch and re-extract even if content already exists

### Response shape

```json
{
  "item": {
    "id": 9876,
    "title": "Fed signals slower balance sheet runoff",
    "link": "https://example.com/article",
    "description": "Summary...",
    "thumbnail": null,
    "published": "Wed, 16 Apr 2026 10:32:00 GMT",
    "published_at": "2026-04-16T10:32:00+00:00",
    "category": "Markets",
    "source": "Reuters",
    "starred": false,
    "read": false,
    "has_full_content": true,
    "feed": {
      "id": 12,
      "name": "Reuters Markets",
      "url": "https://example.com/rss"
    },
    "content": "<full article content>"
  },
  "extraction": {
    "performed": true,
    "cached": false,
    "force_refresh": false
  }
}
```

If extraction fails, the endpoint returns `422`.

---

## `POST /api/external/articles/{article_id}/summarize`

Generates an AI summary (3-5 sentences) of one of your articles, using the same OpenAI-compatible configuration as the Newsy UI.

No request body is required.

### Response shape

```json
{
  "success": true,
  "summary": "The Fed signaled a slower pace of balance sheet runoff...",
  "title": "Fed signals slower balance sheet runoff",
  "article_id": 9876
}
```

### Errors

- `404` — the article does not exist or belongs to another user
- `500` — `{"error": "Failed to generate summary"}` when the AI request fails

---

## `GET /api/external/trending`

Returns this account's stored trending terms (computed hourly from recent article titles/descriptions), newest compute first.

### Query parameters

- `category` — filter by category name
- `limit` — `1..50`, default `12`

### Response shape

```json
{
  "items": [
    {
      "category": "Markets",
      "term": "inflation",
      "article_count": 8,
      "source_count": 4
    }
  ]
}
```

---

## `GET /api/external/for-you`

Returns the personalized "For you" ranking of your unread articles from the last 3 days. It reflects the token owner's reading history (saves, opens, reads, saved-article keywords, trending terms, keyword filters), so it is only meaningful for the account that minted the token.

### Query parameters

- `category` — filter by category name
- `feed_url` — filter by feed URL
- `limit` — `1..50`, default `20` (the ranking itself is capped at 50)

### Response shape

Items carry the standard article fields plus `score` (float, higher first) and `reasons` (human-readable strings such as `"Fresh"`, `"Trending"`, `"From feeds you read"`). Order is the ranking order.

```json
{
  "items": [
    {
      "id": 9876,
      "title": "Fed signals slower balance sheet runoff",
      "link": "https://example.com/article",
      "description": "Summary...",
      "thumbnail": null,
      "published": "Wed, 16 Apr 2026 10:32:00 GMT",
      "published_at": "2026-04-16T10:32:00+00:00",
      "category": "Markets",
      "source": "Reuters",
      "story_group_id": null,
      "starred": false,
      "read": false,
      "has_full_content": true,
      "feed": {
        "id": 12,
        "name": "Reuters Markets",
        "url": "https://example.com/rss"
      },
      "score": 42.5,
      "reasons": ["From feeds you read", "Trending", "Fresh"]
    }
  ]
}
```

---

## `GET /api/external/updates`

Returns how many new articles were published since a timestamp, overall and per category — the same counters as the UI's badge refresh.

### Query parameters

- `since` — **required**, ISO 8601 timestamp

### Response shape

```json
{
  "total": 15,
  "by_category": {
    "Markets": 5,
    "Tech": 10
  },
  "timestamp": "2026-09-08T12:00:00+00:00"
}
```

### Errors

- `400` — `since` is missing or not a valid ISO 8601 timestamp

---

## `GET /api/external/notifications`

Returns the account's notification history, newest first.

### Query parameters

- `limit` — `1..100`, default `40`
- `offset` — `>=0`, default `0`
- `unread_only` — `true|false`, default `false`

### Response shape

```json
{
  "items": [
    {
      "id": 678,
      "kind": "article_match",
      "channel": "telegram",
      "title": "Alert title",
      "body": "Alert body",
      "link": "https://example.com/article",
      "article_id": 12345,
      "is_read": false,
      "sent_at": "2026-09-08T10:41:12+00:00"
    }
  ],
  "pagination": {
    "limit": 40,
    "offset": 0,
    "total": 57,
    "has_more": true
  }
}
```

---

## `GET /api/external/discovery`

Searches for feeds to subscribe to, using the same discovery service and normalized response as the UI's add-feed dialog. Read endpoint (only needs the dedicated API enabled).

### Query parameters

- `query` — **required**, free-text query, website URL, or domain (1-500 chars)
- `mode` — `smart` (default) | `website` | `youtube` | `reddit`
- `preview_limit` — `1..20`, default `4` (preview items per resolved feed)

`website` mode expects a full website URL or bare domain and returns the feeds found on that site; the other modes accept names/handles/keywords. The response shape is identical for every mode.

### Response shape

```json
{
  "mode": "smart",
  "source": "smart",
  "input": "ai news",
  "entity_name": "AI News",
  "entity_url": "https://example.com",
  "feeds": [
    {
      "label": "Example RSS",
      "url": "https://example.com/rss",
      "type": "rss",
      "count": 120,
      "score": 5,
      "description": null,
      "is_podcast": false,
      "site_name": "Example",
      "site_url": "https://example.com"
    }
  ],
  "preview_items": [
    { "title": "Latest story", "url": "https://example.com/s", "published": "", "author": "", "badge": "" }
  ],
  "preview_feed_label": "Example RSS",
  "attribution": null,
  "metadata": { "result_count": 1 }
}
```

### Errors

- `400` — invalid mode, empty query, or (website mode) not a valid URL/domain
- `502` / `504` — the discovery service is unavailable or timed out; other upstream status codes are passed through

---

## Write endpoints (opt-in)

The write endpoints below additionally require the account-level **Allow write operations** setting (off by default). When it is disabled — or the dedicated API itself is disabled — they return `403` with `{"detail": "External API write operations are disabled for this account"}`. This covers starring, mark-read, feed management (add/update/delete, mark-all-read), filter CRUD, and report-schedule management.

## `POST /api/external/articles/{article_id}/star`

Stars or unstars one of your articles.

### Request body

```json
{
  "starred": true
}
```

`starred` defaults to `true` when omitted.

### Response shape

```json
{
  "success": true,
  "article_id": 9876,
  "starred": true
}
```

### Errors

- `404` — the article does not exist or belongs to another user

## `POST /api/external/articles/mark-read`

Marks up to 200 of your articles as read. Ids that do not belong to the account are ignored and not counted.

### Request body

```json
{
  "article_ids": [9876, 9877, 9878]
}
```

### Response shape

```json
{
  "success": true,
  "marked": 3
}
```

`marked` is the number of articles actually belonging to the account.

### Errors

- `422` — `article_ids` is missing, empty, longer than 200 items, or not a list of integers

## `POST /api/external/feeds`

Adds an RSS feed with a synchronous initial import, using the same shared flow as the UI's add-feed. The category is referenced by name and created on demand.

### Request body

```json
{
  "url": "https://example.com/rss",
  "name": "Example Markets",
  "category": "Markets",
  "polling_interval_hours": 1,
  "fetch_full_content": false
}
```

- `url`, `category` — **required**
- `name` — optional; derived from the URL when omitted
- `polling_interval_hours` — optional, default `1`
- `fetch_full_content` — optional, default `false`

### Response shape

```json
{
  "message": "Feed added successfully with 24 articles",
  "feed": {
    "id": 12,
    "name": "Example Markets",
    "url": "https://example.com/rss",
    "category": "Markets",
    "category_id": 1,
    "polling_interval": 60,
    "fetch_full_content": false
  },
  "feed_id": 12,
  "articles_added": 24,
  "fetch_blocked": false
}
```

`fetch_blocked: true` (still `200`) means the source answered the initial import with HTTP 403; the feed was kept and the scheduler retries later.

### Errors

- `422` — request validation (missing `url`/`category`)
- `400` — invalid URL format, or a feed with this URL already exists
- `422` — the feed row was created but the initial fetch failed (message says so; `feed` in the body identifies the created feed)

## `PUT /api/external/feeds/{feed_id}`

Partial update; only provided fields are written.

### Request body

```json
{
  "name": "Example Markets (renamed)",
  "category_id": 3,
  "polling_interval": 120,
  "fetch_full_content": true,
  "isActive": true
}
```

- `polling_interval` is in **minutes**; `isActive` (or `is_active`) toggles the feed.
- Move a feed by `category_id` **or** by `category` name (existing, case-insensitive, or created). Sending both is a `400`. The feed's denormalized category name and its articles' `category`/`category_id` are updated together.

### Response shape

```json
{ "success": true, "feed_id": 12 }
```

### Errors

- `400` — `category_id` does not belong to the account
- `404` — the feed does not exist or belongs to another user

## `DELETE /api/external/feeds/{feed_id}`

Deletes the feed and all of its articles.

### Response shape

```json
{ "success": true, "deleted": 12 }
```

### Errors

- `404` — the feed does not exist or belongs to another user

## `POST /api/external/feeds/{feed_id}/mark-all-read`

Marks all unread articles from the last 7 days of one feed as read (same behavior as the UI's mark-all-read).

### Response shape

```json
{ "success": true, "feed_id": 12, "marked": 17 }
```

### Errors

- `404` — the feed does not exist or belongs to another user

---

## Categories and bulk feed management (agent-friendly)

These endpoints let an agent organise an account with minimal round-trips. All are scoped to the calling account: another account's feeds/categories behave as not found. Category names are matched case-insensitively; the agent can pick from `GET /categories` or supply a new name.

**Gating.** Real changes need **Allow write operations**. Every request body accepting `"dry_run": true` returns the same per-item results without changing anything, and a dry-run only needs the external API enabled (no write toggle). A disabled API returns `403` even for dry-runs.

Bulk responses share one shape:

```json
{
  "dry_run": false,
  "summary": { "total": 3, "added": 1, "duplicate": 1, "invalid": 1 },
  "results": [ { "index": 0, "status": "added", "message": "...", "...": "..." } ]
}
```

One bad item never fails the batch; each gets its own `status`. Limits: **25** feeds for bulk-add, **100** for the others (`422` above that).

### `POST /api/external/categories`
`{"name": "Markets", "dry_run": false}` → `{"created": true|false, "category": {id, name, priority}}`. Idempotent: an existing name (any case) returns it with `created: false`. A dry-run of a new name returns `id: null`.

### `PUT /api/external/categories/{category_id}`
`{"name": "Finance", "dry_run": false}` renames and updates feeds, articles and report schedules together. `404` unknown/foreign category; `400` name empty or taken by another category.

### `DELETE /api/external/categories/{category_id}`
Removes a category **only if empty** (no feeds, articles, report schedules, filters or AI matches, and not the default). Never deletes feeds or articles. `409` with an explanation otherwise (move feeds first); `404` unknown/foreign.

### `POST /api/external/feeds/bulk-add`
```json
{
  "feeds": [
    {"url": "https://a.example/rss", "category": "Tech"},
    {"url": "https://b.example/rss", "name": "B", "polling_interval_hours": 2, "fetch_full_content": false}
  ],
  "default_category": "News",
  "dry_run": true
}
```
Each item uses the same URL/category validation as `POST /feeds`; an item without `category` uses `default_category`. Statuses: `would_add` (dry-run) / `added`, `duplicate` (already subscribed; URL compared ignoring scheme/host case, `#fragment` and trailing `/`; includes `existing_feed_id`), `duplicate_in_request`, `invalid`, `failed`. Items carry `category` and `category_status` (`existing` or `new`). Added feeds run the same initial import as `POST /feeds` (bounded concurrency); results add `articles_added`, `fetch_blocked` or `fetch_error` (the feed is kept and the scheduler retries).

### `POST /api/external/feeds/bulk-categorize`
`{"assignments": [{"feed_id": 12, "category": "Markets"}, ...], "dry_run": false}`. Moves existing feeds and keeps `feeds.category`, `feeds.category_id` and every article's `category`/`category_id` consistent. Statuses: `would_move`/`moved`, `unchanged`, `not_found` (missing or another account's feed), `invalid`, `duplicate_in_request`, `failed`.

### `POST /api/external/feeds/bulk-status`
`{"feed_ids": [12, 13], "is_active": false, "dry_run": false}` pauses (`false`) or resumes (`true`) polling. Statuses: `would_pause`/`would_resume`/`paused`/`resumed`, `unchanged`, `not_found`, `duplicate_in_request`.

## Filters

Keyword (rule), topic (AI), and mute filters, using the same shared CRUD core as the UI. Listing and statistics are read endpoints; create/update/delete require the write toggle. The rule grammar is the same as saved searches (`AND`, `OR`, `NOT`, parentheses, `"exact phrases"`, `title:`/`source:` fields, `re:(...)` regex); invalid rules are rejected with `400` and the parser's message.

### `GET /api/external/filters`

### Query parameters

- `category_id` — filters in that category plus global ones
- `feed_id` — filters scoped to that feed

### Response shape

```json
{
  "items": [
    {
      "id": 3,
      "name": "AI watch",
      "category_id": 1,
      "category_name": "Tech",
      "feed_id": null,
      "feed_name": null,
      "mode": "mute",
      "filter_type": "keyword",
      "filter_value": "ai AND regulation",
      "auto_star": true,
      "auto_notify": true,
      "enabled": true,
      "created_at": "2026-09-08T09:00:00+00:00",
      "match_count": 12
    }
  ]
}
```

`match_count` is the total number of articles ever matched by the filter.

### `POST /api/external/filters`

### Request body

```json
{
  "name": "AI watch",
  "filter_type": "keyword",
  "filter_value": "ai AND regulation",
  "mode": "mute",
  "category_id": null,
  "feed_id": null,
  "auto_star": true,
  "auto_notify": true,
  "enabled": true
}
```

- `filter_type` — `keyword` (default) | `topic` | `mute`
- `mode` — `mute` (default) | `keep`; only meaningful for `mute` filters (keep-only)
- mute filters never star or notify (`auto_star`/`auto_notify` are forced off)

Returns `{"message": "Filter created successfully", "filter_id": 3}`.

### Errors

- `422` — request validation (missing `name`/`filter_value`)
- `400` — unknown type/mode, or invalid rule syntax (parser message)
- `404` — `category_id` or `feed_id` does not belong to the account

### `PUT /api/external/filters/{filter_id}`

Same body; `name` and `filter_value` are required, `filter_type`/`mode` keep their stored values when omitted, and a present (possibly `null`) `feed_id` rewrites the feed scope. Returns `{"message": "Filter updated successfully"}`.

### `DELETE /api/external/filters/{filter_id}`

Returns `{"success": true, "deleted": 3}`. `404` when the filter does not exist or belongs to another user.

### `GET /api/external/filters/statistics/all`

Match/starred counts for every filter over a window (read endpoint).

#### Query parameters

- `days` — `1..365`, default `30`
- `category_id` — optional scope

#### Response shape

```json
{
  "items": [
    { "id": 3, "name": "AI watch", "filter_type": "keyword", "filter_value": "ai AND regulation", "category_name": "Tech", "match_count": 12, "starred_count": 5 }
  ],
  "total_filters": 1,
  "days": 30
}
```

### `GET /api/external/filters/{filter_id}/statistics`

Single-filter entry from the same statistics (read endpoint); `days` query parameter as above. `404` when the filter does not exist or belongs to another user.

---

## Reports

Generated markdown report files and report schedules. File listing/content and schedule listing are read endpoints; schedule create/update/delete require the write toggle.

### `GET /api/external/reports/files`

Same file metadata as `/api/reports/files`, newest first.

```json
{
  "items": [
    {
      "filename": "report_Tech_starred_2026-09-08_10-00-00.md",
      "category": "Tech",
      "report_type": "starred",
      "generated_at": "2026-09-08_10-00-00",
      "file_size": 20480,
      "path": "reports/user_7/report_Tech_starred_2026-09-08_10-00-00.md"
    }
  ]
}
```

### `GET /api/external/reports/files/{filename}/content`

Returns the markdown text of one report file. Filenames must be `report_*.md` with no path segments (same path-safety rules as the download endpoint).

```json
{
  "filename": "report_Tech_starred_2026-09-08_10-00-00.md",
  "content": "# Starred Articles Report - Tech\n\n..."
}
```

### Errors

- `400` — invalid filename format
- `404` — the file does not exist

### `GET /api/external/reports/schedules`

The account's report schedules, ordered by category and type.

```json
{
  "items": [
    {
      "id": 5,
      "category": "Tech",
      "schedule_type": "daily",
      "schedule_hour": 8,
      "schedule_minute": 30,
      "enabled": true,
      "created_at": "2026-09-01T08:30:00+00:00",
      "updated_at": "2026-09-01T08:30:00+00:00"
    }
  ]
}
```

### `POST /api/external/reports/schedules`

### Request body

```json
{
  "category": "Tech",
  "schedule_type": "daily",
  "schedule_hour": 8,
  "schedule_minute": 30,
  "enabled": true
}
```

`schedule_type` is `daily` or `weekly`; `category` must be an existing category name. Returns the created schedule (`id`, echo of the fields).

### Errors

- `400` — unknown category, or a schedule already exists for that category/type

### `PUT /api/external/reports/schedules/{schedule_id}`

Same body; replaces the schedule's category, type, time, and enabled flag. Returns `{"message": "Schedule updated successfully", "id": 5}`. `404` when the schedule does not exist or belongs to another user.

### `DELETE /api/external/reports/schedules/{schedule_id}`

Returns `{"success": true, "deleted": 5}`. `404` when the schedule does not exist or belongs to another user.

---

## Saved searches

Saved searches are named rule queries using the same grammar as rule filters (`AND`, `OR`, `NOT`, parentheses, `"exact phrases"`, `title:`/`source:` fields, `re:(...)` regex clauses). They let an external client store and reuse query bookmarks; running one is just passing its `query_text` as `q` on the articles listing (full rule grammar on ParadeDB deployments; substring matching on vanilla Postgres).

Up to 20 saved searches per user. Duplicate names return `409`. Invalid rule syntax returns `400` with the parser's message.

### `GET /api/external/saved-searches`

```json
{
  "items": [
    { "id": 3, "name": "AI regulation", "query_text": "ai AND (regulation OR \"eu act\")", "unread_count": 12 }
  ]
}
```

`unread_count` is the number of unread articles from the last 7 days matching the query.

### `POST /api/external/saved-searches`

Request: `{ "name": "AI regulation", "query_text": "ai AND (regulation OR \"eu act\")" }` → returns the created item (`unread_count` starts at 0).

### `PUT /api/external/saved-searches/{id}`

Same request shape; the query is re-validated and recompiled. Returns the updated item.

### `DELETE /api/external/saved-searches/{id}`

Returns `{ "deleted": <id> }`. Returns `404` when the search does not exist or belongs to another user.

The personalized "For you" ranking **is** exposed to external API tokens via `GET /api/external/for-you` — it reflects the token owner's reading history (saves, opens, reads, and saved-article keywords), so it is only meaningful for the account that minted the token.

---

## SSE endpoint

## `GET /api/external/stream`

Streams incremental events as `text/event-stream`.

### Query parameters

- `category` — filter by category name
- `feed_url` — filter by feed URL
- `since` — ISO 8601 timestamp
- `include_notifications` — `true|false`, default `true`

### Resume support

The stream accepts the last cursor in either:

- `Last-Event-ID` header
- `last_event_id` query parameter

Cursor format:

```text
a{article_id}-n{notification_id}
```

Example:

```text
a12345-n678
```

---

## Example curl usage

For a ready-to-run Python integration example, see:

```text
examples/python_external_api_client.py
```

## Fetch categories

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/categories"
```

## Fetch feeds

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/feeds"
```

## Fetch latest 25 articles

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/articles?limit=25"
```

## Fetch only one category since a timestamp

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/articles?category=Markets&since=2026-04-16T00:00:00Z"
```

## Fetch starred articles with content

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/articles?starred=true&include_content=true&limit=50"
```

## Fetch one article

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/articles/9876"
```

## Extract full content on demand

```bash
curl -sS \
  -X POST \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"force_refresh":false}' \
  "$NEWSY_BASE_URL/api/external/articles/9876/extract"
```

## Fetch the personal "For you" ranking

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/for-you?limit=20"
```

## Summarize an article with AI

```bash
curl -sS \
  -X POST \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/articles/9876/summarize"
```

## Star an article (requires the write toggle)

```bash
curl -sS \
  -X POST \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"starred":true}' \
  "$NEWSY_BASE_URL/api/external/articles/9876/star"
```

## Discover feeds (smart mode)

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/discovery?query=ai%20news"
```

## Add a feed (requires the write toggle)

```bash
curl -sS \
  -X POST \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"url":"https://example.com/rss","category":"Markets"}' \
  "$NEWSY_BASE_URL/api/external/feeds"
```

## Fetch filter statistics

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/filters/statistics/all?days=14"
```

## Read a generated report

```bash
curl -sS \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/reports/files/report_Tech_starred_2026-09-08_10-00-00.md/content"
```

## Open SSE stream

```bash
curl -N \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  "$NEWSY_BASE_URL/api/external/stream"
```

## Resume SSE stream from a saved cursor

```bash
curl -N \
  -H "Authorization: Bearer $NEWSY_TOKEN" \
  -H "Last-Event-ID: a12345-n678" \
  "$NEWSY_BASE_URL/api/external/stream"
```

---

## Event format

Each SSE event uses the standard fields:

```text
id: a12345-n678
event: article.created
data: {"id":12345,"title":"..."}
```

### Event types

#### `ready`

Sent immediately after connection.

Example:

```text
event: ready
data: {"connected_at":"2026-04-16T10:40:00+00:00","article_cursor":0,"notification_cursor":0}
```

#### `article.created`

Sent for each new matching article.

Payload matches the article list item shape.

#### `notification.created`

Sent for each new matching notification.

Example payload:

```json
{
  "id": 678,
  "channel": "telegram",
  "kind": "article_match",
  "title": "Alert title",
  "body": "Alert body",
  "link": "https://example.com/article",
  "article_id": 12345,
  "sent_at": "2026-04-16T10:41:12+00:00"
}
```

#### `heartbeat`

Sent periodically when no new items are emitted.

Example payload:

```json
{
  "connected": true,
  "server_time": "2026-04-16T10:41:15+00:00"
}
```

#### `stream.closed`

Sent before the server closes the stream.

Reasons include:

- `authentication_expired`
- `stream_disabled`

---

## Security notes

- Treat API tokens like passwords.
- Prefer **HTTPS only** for all external API traffic.
- Use **one token per consumer** so you can revoke access without affecting other systems.
- Set token expiry for non-permanent integrations.
- Rotate tokens on a schedule or after operator changes.
- Store tokens in a secret manager, not in source control.
- Copy tokens immediately after creation; they are not shown again.
- If a token is suspected to be leaked, revoke it and create a replacement.
- Disable the dedicated external API entirely when not needed.
- Disable SSE if your integration only needs periodic REST polling.

---

## Integration patterns for read-mostly trading systems

## 1) Snapshot + stream tail

Best default pattern.

1. Call `GET /api/external/articles` to backfill recent state.
2. Save the highest article/notification cursor you processed.
3. Open `/api/external/stream`.
4. On reconnect, send the saved `Last-Event-ID`.
5. If an important article has `has_full_content=false`, call `POST /api/external/articles/{article_id}/extract`.

Use this for:

- market news ingestion
- signal enrichment
- dashboard mirrors
- event-driven alerting

Why it works well:

- REST gives a reliable starting snapshot
- SSE gives low-latency incremental updates
- reconnect is simple and stateless

---

## 2) Category-partitioned consumers

Run one consumer per trading domain.

Examples:

- `Markets`
- `Macro`
- `Crypto`
- `Earnings`

Use:

- `category=...` on `/articles`
- `category=...` on `/stream`

Why it helps:

- isolates pipelines by strategy
- reduces downstream filtering cost
- simplifies queue ownership and alert routing

---

## 3) Feed-pinned low-noise ingestion

If only a few feeds are strategy-critical, filter by `feed_url`.

Use this for:

- premium wire feeds
- exchange notices
- central-bank or regulator feeds
- house-curated event feeds

Pattern:

- bootstrap with `GET /api/external/articles?feed_url=...`
- tail with `GET /api/external/stream?feed_url=...`

---

## 4) Local mirror cache

Maintain a local database keyed by `article.id`.

Recommended fields to persist:

- `id`
- `published_at`
- `category`
- `feed.url`
- `title`
- `link`
- `source`
- ingestion timestamp
- last seen stream cursor

Why this is useful:

- lets trading logic read from a local store
- avoids repeated full scans of the API
- makes replay and audit easier

---

## 5) Backfill after downtime

When your consumer restarts after an outage:

1. read your saved cursor
2. reconnect with `Last-Event-ID`
3. if needed, also run a REST catch-up using `since=<last_processed_timestamp>`

Use both cursor-based resume and time-based backfill for safer recovery.

---

## 6) Notification-aware execution filters

If your trading workflow already depends on Newsy notifications, keep `include_notifications=true` on the stream and route:

- `article.created` to ingestion/storage
- `notification.created` to execution or operator alert paths

This works well when notifications represent a more selective signal layer than raw articles.

---

## Recommended operational approach

For most read-mostly trading integrations:

- enable dedicated external API
- create a dedicated token per environment
- do an initial REST sync
- keep a long-lived SSE connection open
- persist the latest SSE cursor
- reconnect automatically with `Last-Event-ID`
- periodically reconcile with REST to detect missed data

This gives a simple, robust ingestion model with low latency and straightforward recovery.
