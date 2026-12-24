# Newsy

**Stack:** SvelteKit, FastAPI, PostgreSQL, Redis, Go, Docker

**Default Docker layout:** 3 containers — `newsy-app`, `go-scheduler`, and `newsy_db`

**Core libraries:** pi-ai, RapidFuzz, feedparser, readability-lxml

Newsy is a self-hosted news app for people who follow many sources and want a clean, reliable way to stay updated. It brings feeds, categories, saved reading, reports, and notifications into one place, backed by a lightweight Go scheduler designed to handle large feed sets efficiently.

## New: External API and SSE

Newsy now includes a dedicated external API for other applications, plus live SSE streaming for near-real-time integrations.

- Generate personal API tokens from **Settings → API**
- Query feeds, categories, and articles from `/api/external/*`
- Stream live updates with `/api/external/stream`
- Trigger on-demand full-content extraction for selected articles

See [docs/external-api.md](docs/external-api.md) for usage, response shapes, and integration examples.

## New: MCP Server

Newsy ships an MCP (Model Context Protocol) server — a lightweight Go binary — so AI clients (ZCode, Claude Desktop, …) can read and manage your feeds conversationally.

- **stdio** for local clients, or **streamable-http** for remote ones (~15 MB container / ~20 MB RAM)
- **41 tools in 3 layers**: essential reads → personal intelligence (trending, "For you" with reasons, AI summaries, star/mark-read) → management (discovery, feed/category/filter/report management, bounded bulk add/categorise/pause with dry-run previews)
- Layered opt-in: expose only what you want with `NEWSY_MCP_LAYERS=1` for strictly read-only use
- Same trust model as the external API: personal `nsy_` tokens, per-account scoping, opt-in write toggle

See [docs/mcp.md](docs/mcp.md) for setup, client configuration snippets, and the full tool catalog.

## New: Feed Discovery

Newsy can now discover feeds directly from the app using a bundled discovery service included in this repo.

- Search **websites**, **YouTube**, and **Reddit** from one bar
- Preview recent items before adding a source
- Add discovered feeds into your existing categories in a few clicks

<p align="center">
  <img src="screenshots/feed-discovery.png" alt="Feed discovery" width="72%" />
</p>

<p align="center"><sub>Discover feeds from websites, YouTube channels, and subreddits without leaving Home.</sub></p>

## What it solves

Most feed workflows become hard to manage over time. Sources multiply, important stories get buried, and tools are split across too many apps.

Newsy gives you a practical workflow in one system. You add sources once, organize by category, filter and summarize with AI, save key stories, schedule reports, and deliver alerts where you want them. You keep full control of your data and infrastructure.

## Features

- **Multiple reading layouts**: switch between card, headline, and column views.
- **Dedicated external API**: expose categories, feeds, articles, and a live SSE stream to external systems using personal API tokens.
- **Feed discovery from Home**: search websites, YouTube, and Reddit, preview results, and add feeds quickly.
- **Category-based organization**: manage feeds and alerts by category.
- **Unread, search, and saved queue**: keep track of what to read now and what to revisit later.
- **Built-in reader for articles and videos**: read full content and watch embedded videos inside Newsy.
- **Progressive Web App**: install Newsy for a more app-like reading experience on desktop and mobile.
- **Efficient feed polling at scale**: the Go scheduler is built to handle large feed sets with low resource usage.
- **AI filtering and summaries**: opt in per category to reduce noise.
- **Keyboard shortcuts**: navigate faster across feeds and reading views.
- **Scheduled Markdown reports**: daily and weekly reports over several categories and saved searches, with an optional AI briefing and Telegram or push delivery.
- **Browser push and Telegram alerts**: control notifications at category level.
- **Backup and OPML support**: backup/restore, scheduled off-site backups, and import/export.
- **Feed health**: see which feeds are failing, stale or paused, and retry them.
- **Tags and notes**: organise articles you want to come back to.
- **Offline reading**: saved articles stay readable without a connection.
- **Newsletters**: read email newsletters from an IMAP inbox as feeds.
- **Reader app sync**: a Google Reader compatible API for mobile and desktop readers.

## Screenshots

<p align="center">
  <img src="screenshots/feed-view.png" alt="Feed view" width="48%" />
  <img src="screenshots/feedview-reader.png" alt="Built-in reader" width="48%" />
</p>

<p align="center">
  <img src="screenshots/report-scheduler.png" alt="Report scheduler" width="48%" />
  <img src="screenshots/settings-ai-promptfilter.png" alt="AI filtering settings" width="48%" />
</p>

<p align="center">
  <img src="screenshots/columnview.png" alt="Column reading view" width="48%" />
  <img src="screenshots/settings-categoriespage.png" alt="Category settings" width="48%" />
</p>

<p align="center">
  <img src="screenshots/mobile-pwa.png" alt="Mobile PWA view" width="22%" />
</p>

<p align="center"><sub>Feed view, built-in reader, report scheduler, AI filtering, column view, category management, and mobile PWA.</sub></p>

## Setup

### Prerequisites

- Docker
- Docker Compose

### 1. Create your environment file

```bash
cp .env.example .env
```

### 2. Generate required secrets

Before running in production, set strong values for:

- `AUTH_SECRET_KEY`
- `INTERNAL_API_KEY`

For local testing, placeholder values are acceptable. For production deployments, use secure random values in `.env`.

### 3. Generate Web Push keys

Web Push is optional, but if you want browser notifications you need VAPID keys.

```bash
npx web-push generate-vapid-keys
```

Add the generated values to:

```env
WEB_PUSH_VAPID_PUBLIC_KEY=...
WEB_PUSH_VAPID_PRIVATE_KEY=...
WEB_PUSH_SUBJECT=mailto:you@example.com
```

### 4. Review important environment values

At minimum, check these:

```env
PUBLIC_URL=https://your-domain.example
CORS_ORIGINS=https://your-domain.example,http://localhost:3456,http://127.0.0.1:3456
AUTH_SECRET_KEY=replace-me
INTERNAL_API_KEY=replace-me
FEED_DISCOVERY_API_BASE_URL=http://127.0.0.1:3460
FEED_DISCOVERY_HOST_PORT=3460
WEB_PUSH_VAPID_PUBLIC_KEY=replace-me-if-using-push
WEB_PUSH_VAPID_PRIVATE_KEY=replace-me-if-using-push
WEB_PUSH_SUBJECT=mailto:you@example.com
OPENCODE_API_KEY=replace-me-if-using-ai
TELEGRAM_BOT_TOKEN=replace-me-if-using-telegram
```

Notes:

- `PUBLIC_URL` should match the URL users will actually open.
- `FEED_DISCOVERY_API_BASE_URL` already points to the bundled feed discovery service running inside the main app container.
- `FEED_DISCOVERY_HOST_PORT` controls the optional host port for opening the discovery service directly.
- AI features are optional, but need an AI provider (see [AI setup](#ai-setup)).
- Telegram notifications are optional, but require a bot token.
- On first run, create the initial admin account through the bootstrap flow.

### 5. Start the application

```bash
docker compose up -d --build
```

Open:

```text
http://localhost:3456
```

### Upgrading

Read [docs/upgrading.md](docs/upgrading.md) before upgrading. Database migrations run automatically on startup.

### Upgrading from an older release (Postgres image change)

Newsy now uses the `paradedb/paradedb` Postgres image for advanced
filtering (rule/mute filters), same-story deduplication, and BM25-ranked
search. If your deployment was created with the older `postgres:alpine`
image:

```bash
docker compose pull newsy_db
docker compose up -d --build
```

Your existing data volume is compatible — the database container is
recreated in place and all migrations apply automatically on startup.

If you stay on vanilla Postgres, the app still runs with reduced
behavior: keyword filters fall back to simple substring matching and
search falls back to `ILIKE`. A warning in the app logs tells you when
this is the case.

## AI setup

Each user connects providers in **Settings → AI Filters → AI account**. To share one [OpenCode Go](https://opencode.ai) key with every user, set it in `.env`:

```env
OPENCODE_API_KEY=...
```

| Provider | Sign in with a plan | API key | Can filter articles |
| --- | --- | --- | --- |
| OpenCode Go, OpenCode Zen, Typesafe, Vercel AI Gateway | | Yes | Yes |
| OpenRouter | Yes | Yes | Yes |
| GitHub Copilot | Yes | | If the plan includes a decision model |
| OpenAI | ChatGPT | Yes | With an API key only |
| xAI | Yes | Yes | |
| Anthropic, Google, DeepSeek, Mistral, Groq | | Yes | |

- Filtering and writing each have their own provider and model. By default `jev-1.16` filters and `deepseek-v4.1-flash` writes summaries and briefings, both through OpenCode Go.
- OpenAI and OpenRouter sign-ins end on a `127.0.0.1` or `localhost` address that does not load. Copy that address into Newsy to finish.
- Keys and sign-ins are encrypted with `AUTH_SECRET_KEY`. If you change it, connect the providers again.
- Filtering and topic filters run only in categories where AI is enabled. Users can let topic filters run everywhere in **AI account**. Summaries run when you ask for them, briefings only for report schedules that enable them.
- `AI_DAILY_TOKEN_BUDGET` caps each user's daily filtering tokens.
- `OPENAI_*` variables are no longer used.

## Backups

Admins can create, download and restore backups, and schedule them in the app. Scheduled backups go to local disk, S3-compatible storage (AWS, R2, MinIO, B2) or WebDAV. Off-site credentials come from `.env`:

```env
BACKUP_S3_ENDPOINT=        # leave empty for AWS
BACKUP_S3_REGION=
BACKUP_S3_BUCKET=
BACKUP_S3_PREFIX=
BACKUP_S3_ACCESS_KEY=
BACKUP_S3_SECRET_KEY=

BACKUP_WEBDAV_URL=         # an existing folder
BACKUP_WEBDAV_USERNAME=
BACKUP_WEBDAV_PASSWORD=
```

Off-site copies are kept locally too. The retention count applies to scheduled backups only; manual backups are never deleted automatically. Restoring replaces the whole database, so keep the same `AUTH_SECRET_KEY` or stored AI keys and IMAP passwords cannot be decrypted.

## Newsletters

Add an IMAP inbox in Settings and each sender becomes a feed. The connection uses TLS. Use a dedicated mailbox and, where your provider offers it, an app password. To reach a mail server on a private network, set `NEWSLETTER_ALLOW_PRIVATE_HOSTS=true`.

## Reader app sync

Apps that support the Google Reader API can sync with Newsy:

- Server URL: `https://your-domain/api/greader`
- Username: your Newsy username
- Password: a personal `nsy_` API token from **Settings → API**

## Web Push and HTTPS

Browser push works only on a **secure origin**:

- `https://your-domain.example`
- or `http://localhost` for local testing

It will **not** work over plain HTTP on a LAN IP such as:

```text
http://192.168.1.50:3456
```

If you want Web Push outside localhost, put Newsy behind HTTPS. Good options include:

- **Cloudflare Tunnel** for quick remote HTTPS
- **Caddy** for simple automatic HTTPS
- **Nginx** or **Traefik** if you already use a reverse proxy
- any other TLS-enabled route you prefer



## Development

Start the development stack with hot reload:

```bash
docker compose -f docker-compose.dev.yml up --build
```

This runs a 3-container stack:

- `newsy-app` → frontend, backend, bundled feed discovery, and in-container Redis for cache/queue
- `go-scheduler`
- `newsy_db`

The development setup is configured to work more easily on localhost without requiring HTTPS for auth cookies.

## Tests

```bash
pip install -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://postgres:pg@localhost:5432/newsy_test pytest
(cd scheduler && go test ./...)
(cd mcp_server && go test ./...)
(cd ai-service && npm ci && npm test)
(cd frontend && npm ci && npm run build)
```

The test database is wiped on each run, so its name must contain `test`. Without `TEST_DATABASE_URL`, database tests are skipped. Backup tests also need `pg_dump` and `psql`.

## External API

Newsy includes a dedicated read-oriented external API under `/api/external` plus an SSE stream for incremental updates.

- Enable it from **Settings → API**
- Generate a personal API token in the same UI
- Use the token as `Authorization: Bearer <token>`

See [docs/external-api.md](docs/external-api.md) for usage, examples, and integration patterns.

A ready-to-run Python client example is available at [examples/python_external_api_client.py](examples/python_external_api_client.py).

## Contributing

Newsy is actively developed, and contributions are welcome.

If you want to contribute:

1. open an issue or discussion for larger changes
2. keep pull requests focused and easy to review
3. include clear reproduction steps for bug fixes
4. update docs when behavior changes

## License

See [LICENSE](LICENSE).
