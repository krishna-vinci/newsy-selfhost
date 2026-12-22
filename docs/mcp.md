# Newsy MCP Server

An [MCP](https://modelcontextprotocol.io) server — written in Go — that lets
AI clients (ZCode, Claude Desktop, Claude Code, etc.) read and manage your
Newsy instance. It is a thin, safe adapter over the
[dedicated external API](external-api.md): every call uses a personal API
token (`nsy_…`) and inherits the same per-account scoping and toggles.

```
MCP client ──stdio or streamable-http──> newsy-mcp (Go) ──REST──> /api/external/*
```

The Go binary idles at roughly 10–25 MB of RAM (vs ~100 MB for a typical
Python MCP process), starts instantly, and ships as a ~13 MB static binary.

## Quick start (stdio — recommended for local clients)

1. In Newsy: **Settings → External API** → enable the dedicated external API
   and create an API token (`nsy_…`, shown once). Enable **Allow write
   operations** if you want star/mark-read (Layer 2) or management tools
   (Layer 3) to work.
2. Build the binary once (requires Go ≥ 1.25; on this machine use
   `/usr/local/go/bin/go` — the `go` on PATH may be too old):

```bash
go build -o bin/newsy-mcp ./mcp_server/cmd/newsy-mcp
```

3. Add the server to your MCP client (ZCode / Claude Desktop-style config):

```json
{
  "mcpServers": {
    "newsy": {
      "command": "/path/to/newsy-selfhost/bin/newsy-mcp",
      "env": {
        "NEWSY_BASE_URL": "http://localhost:8765",
        "NEWSY_API_TOKEN": "nsy_your_token_here"
      }
    }
  }
}
```

(You can also skip building and point the command at
`go run ./mcp_server/cmd/newsy-mcp` via a wrapper script, at the cost of a
recompile on each client start.)

4. Ask your client something like *"check newsy status"*, *"give me a news
   briefing"* (it will combine `for_you_feed` + `get_trending`), or *"search
   my feeds for `tesla AND (battery OR gigafactory)`"*.

## HTTP mode (for remote clients)

Run the server as a streamable-http service:

```bash
newsy-mcp --transport http --host 127.0.0.1 --port 8766 \
  --base-url http://localhost:8765 --api-token nsy_... --http-token <random>
```

- MCP endpoint: `http://host:8766/mcp`; clients authenticate with
  `Authorization: Bearer <NEWSY_MCP_HTTP_TOKEN>`.
- `GET /healthz` returns `{"status":"ok"}` for load checks (no auth).
- **Docker (recommended)**: compose ships a dedicated lightweight `newsy-mcp`
  container built from `mcp_server/Dockerfile` (~15 MB image). Set
  `NEWSY_API_TOKEN` and a strong `NEWSY_MCP_HTTP_TOKEN` in `.env`, then
  `docker compose up -d --build newsy-mcp`. **Put it behind TLS / a reverse
  proxy** — the MCP token grants read (and optionally write) access to your
  account.

## Configuration

| Env var / flag | Default | Purpose |
|---|---|---|
| `NEWSY_BASE_URL` / `--base-url` | `http://localhost:8765` | Newsy backend URL |
| `NEWSY_API_TOKEN` / `--api-token` | required | Personal token from Settings → External API |
| `NEWSY_MCP_LAYERS` / `--layers` | `1,2,3` | Which tool layers to expose (see below) |
| `NEWSY_MCP_HTTP_TOKEN` / `--http-token` | none | Bearer token for HTTP transport clients |
| `NEWSY_MCP_HOST` / `--host` | `127.0.0.1` | HTTP listen host |
| `NEWSY_MCP_PORT` / `--port` | `8766` | HTTP listen port |
| `NEWSY_MCP_TIMEOUT` / `--timeout` | `90` | Seconds before calls to Newsy time out |

Flags override env vars. Invalid configuration prints `error: …` and exits
with code 2. In stdio mode all logging goes to stderr (the client owns
stdout).

## Tool layers

Errors are self-explanatory: if the external API (or write operations) is
disabled, the tool response says exactly which Newsy setting to flip.

### Layer 1 — Essential reads (always safe)

| Tool | What it does |
|---|---|
| `newsy_status` | Verify token + connectivity; category/unread counts |
| `list_categories` | Categories with feed/article/unread counts |
| `list_feeds` | Feeds with interval, activity, counts (filter by category) |
| `search_articles` | Search/browse with the rule grammar (`AND`/`OR`/`NOT`, `"phrases"`, `title:`/`source:` fields), BM25 + typo tolerance on ParadeDB; filters by category/feed/date/starred; paginated |
| `get_article` | One article with full content |
| `extract_article` | On-demand readability extraction (full text) |
| `list_saved_searches` | Named rule queries with unread counts |
| `create/update/delete_saved_search` | Manage saved searches |
| `run_saved_search` | Run one by name/id and get matching articles |

### Layer 2 — Personal intelligence + read-state writes

| Tool | What it does |
|---|---|
| `get_trending` | Terms spiking in the last hours vs a 7-day baseline |
| `for_you_feed` | Personalized ranking with per-article score + reasons |
| `check_updates` | New-article counts since an ISO 8601 timestamp |
| `list_notifications` | In-app notifications (filter matches, batch alerts) |
| `summarize_article` | Server-side AI summary (needs `OPENCODE_API_KEY` configured) |
| `star_article` ⚠️ | Star/unstar (needs *Allow write operations*) |
| `mark_articles_read` ⚠️ | Mark up to 200 articles read (needs *Allow write operations*) |

#### Agent workflow: add and organise feeds

1. `list_categories` → reuse an existing category when one fits; otherwise invent a short new name.
2. `discover_feeds` → pick feed URLs.
3. `bulk_add_feeds` with `dry_run: true` → inspect per-item `status` (`would_add`, `duplicate`, `invalid`…), then repeat without `dry_run`.
4. Tidy up with `categorize_feeds`, `pause_feeds`/`resume_feeds`, `rename_category`, `remove_empty_category` (each previewable with `dry_run`).

`dry_run` previews only need the external API enabled; real changes need *Allow write operations*.

### Layer 3 — Management ⚠️ (needs *Allow write operations*; read tools noted)

| Tool | What it does |
|---|---|
| `discover_feeds` | Find feeds by topic/site/YouTube/Reddit (read) |
| `add_feed` | Add one feed with immediate initial fetch |
| `update_feed` / `delete_feed` | Modify one feed (category by id **or name**) or remove it (delete is irreversible) |
| `create_category` / `rename_category` | Create (idempotent) or rename a category; feeds/articles/schedules stay consistent. `dry_run` previews |
| `remove_empty_category` | Remove a category only if it holds no feeds/articles/schedules/filters (never deletes data; 409 otherwise) |
| `bulk_add_feeds` | Add ≤25 feeds, each with an existing or new category; duplicates/invalid URLs reported per item. `dry_run` previews |
| `categorize_feeds` | Move ≤100 feeds to categories by name (existing or new) with per-item results. `dry_run` previews |
| `pause_feeds` / `resume_feeds` | Pause/resume polling for ≤100 feeds. `dry_run` previews |
| `mark_feed_read` | Mark all unread in a feed read |
| `list_filters` | Rule/mute/keep/AI-topic filters with match counts (read) |
| `create/update/delete_filter` | Manage filters (rule grammar validated server-side) |
| `get_filter_statistics` | Match counts for one or all filters (read) |
| `list_report_files` / `get_report_content` | Browse + read generated Markdown reports (read) |
| `list/create/update/delete_report_schedule` | Manage recurring report schedules |

## Security notes

- The MCP server never touches the database directly; everything goes
  through the external API with your token, so per-user scoping, filters,
  and rate semantics are enforced server-side.
- API tokens can only ever reach `/api/external/*` — the MCP server cannot
  read other accounts or admin endpoints.
- Writes are opt-in twice: the account-level *Allow write operations*
  toggle, and (for destructive Layer 3 tools) your own `NEWSY_MCP_LAYERS`
  limit. Run `--layers 1` for a strictly read-only assistant.
- Treat `NEWSY_API_TOKEN` like a password; `NEWSY_MCP_HTTP_TOKEN` protects
  the HTTP transport but the service should still sit behind TLS.

## Development

- Source: `mcp_server/` — Go module `github.com/krishna/newsy-mcp`
  (`cmd/newsy-mcp` + `internal/{config,newsy,tools,server}`), built on the
  official Go SDK `github.com/modelcontextprotocol/go-sdk` (v1.7+).
- Tests (no Newsy server needed — HTTP is faked with `httptest`, MCP sessions
  run over in-memory transports, and the E2E tests build & spawn the real
  binary):

```bash
cd mcp_server
/usr/local/go/bin/go test ./...
```
