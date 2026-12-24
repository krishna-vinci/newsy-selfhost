# Newsy implementation plan

Out of scope by decision: SSO, admin user management, extra notification channels
(only web push + Telegram), self-hosted LLMs. Deferred: sharing one
fetched feed copy across users.

## Rules for every workstream
- Work only in files you own (below). Need a change elsewhere? Report it, don't make it.
- Schema lives in `backend/migrations/0001_*.sql` (already written). Never edit it; if
  you truly need more, add `backend/migrations/00NN_<stream>.sql` with your stream's number.
- Every query is scoped by `user_id`. Handlers use `auth.require_request_user(request)`.
- Always release DB connections in `finally`. No network calls while holding a transaction.
- Errors to clients are generic; details go to the log. Never log or return secrets.
- Routers already exist as stubs and are wired in `main.py`; fill in the stub.
- Tests: pytest in `tests/test_<stream>*.py`. Use real Postgres where SQL matters
  (`tests/conftest.py` gives a `db` fixture; it skips when `TEST_DATABASE_URL` is unset).

## AI rules
- Default provider: `opencode-go`. Users can connect others (see `ai-service/providers.js`).
- Jev (`jev-1.16`) decides; DeepSeek (`deepseek-v4.1-flash`) writes.
- **Jev runs only for categories with `ai_enabled` and a prompt** (plus user-created
  `topic` filters, which are explicit AI opt-ins). Summaries run on click only.
  Briefings run only for schedules with `ai_briefing = true`.

## Streams, owned files

### A. AI service (`ai-service/`, `backend/ai_client.py`, `backend/ai_summary.py`)
Also owns: `Dockerfile.app`, `dockerfile`, `scripts/start_app_*.sh`, `docker-compose*.yml`,
`requirements.txt`, `.env.example`, `backend/config.py`.
Node >= 22.19 service on `127.0.0.1:3470` using `@earendil-works/pi-ai`, provider
every provider in `providers.js`. `GET /health`, `POST /providers`, `/classify`, `/complete`, `/usage`, `/refresh`, `/login/start|poll|cancel`.
Requires header `x-internal-api-key` when `INTERNAL_API_KEY` is set.

Python contract (`backend/ai_client.py`), used by B and C:
```python
class AIError(Exception): kind: str   # "auth" | "rate_limited" | "unavailable" | "bad_response" | "not_configured"
@dataclass Usage: input_tokens: int; output_tokens: int; cost_usd: float
@dataclass ClassifyResult: answers: dict[str, dict]; usage: Usage; model: str
@dataclass CompleteResult: text: str; usage: Usage; model: str
async def classify(state: dict, questions: dict, *, user_id: int, feature: str) -> ClassifyResult
async def complete(system: str, prompt: str, *, user_id: int, feature: str, max_tokens: int = 600) -> CompleteResult
async def list_models() -> dict           # {"classifier": [...], "chat": [...]}
async def quota() -> dict | None
async def user_settings(user_id) -> dict  # classifier_model, chat_model, daily_token_budget, api_key (decrypted), has_own_key
async def tokens_used_today(user_id) -> int   # Jev input tokens, UTC day
```
`classify`/`complete` resolve the user's key and models, and record a row in `ai_usage`.
Questions use Pi's shape: `{"type":"bool","instructions":..,"criteria":{"true":..,"false":..}}`,
`choice` (criteria map), `score` (criteria list). Answers: bool -> `{"type":"bool","probability":p}`,
choice -> `{choice, probabilities, confidence}`, score -> whatever Pi returns, passed through.

### B. Jev filtering (`backend/ai_filter.py`, `backend/keyword_filter.py`, `backend/ai_api.py`)
Also owns: `backend/worker.py`, `backend/main.py` (nobody else edits main.py).
Pipeline per new article in an AI category, cheapest first:
1. mute/keyword rules; a muted article never reaches Jev
2. story reuse: another article in the same `story_group_id` + category already decided with the same prompt hash
3. `ai_answer_cache` on (content hash, question hash)
4. articles published > 48h ago are skipped at ingestion (status `skipped`, treated as not matched)
5. daily token budget check
6. stage 1: title + source; settled if p <= 0.15 or >= 0.85
7. stage 2: adds <= 300 chars of plain-text description
8. |p - threshold| <= 0.10 after stage 2 -> one DeepSeek yes/no second look; if that fails -> `unsure`
Questions in one call: `relevant` (bool, the prompt), `important` (bool), `clickbait` (score).
General questions are cached without the user prompt, so they are shared across users.
Outcome goes to `article_ai_decisions`; `article_ai_matches` keeps a row only for `match`
(the feed's AI view joins on it). AI down or budget spent: `ai_fail_mode` `open` -> show
(status `pending`, row in matches) or `hold` -> hidden (status `pending`); a job retries pending ones.
Reprocess: last 7 days only. Feedback up/down nudges `ai_threshold` by 0.02, clamped 0.2-0.9, and
fixes that article's status.

HTTP (session auth):
- `GET|PUT /api/category/{id}/ai-settings` -> `{ai_prompt, ai_enabled, ai_threshold, ai_fail_mode, ai_notify_important_only}`
- `POST /api/category/{id}/ai-preview` `{ai_prompt, ai_threshold, limit<=20}` -> `{items:[{article_id,title,source,probability,passes}], tokens}`
- `GET /api/ai/settings`, `PUT /api/ai/settings` -> `{classifier_model, chat_model, daily_token_budget, has_own_key}`; PUT also accepts `api_key` (string sets, "" clears)
- `GET /api/ai/models` -> `{classifier:[id], chat:[id]}`
- `GET /api/ai/usage` -> `{today:{input_tokens,budget}, month:[{feature,model,input_tokens,output_tokens,cost_usd}], quota}`
- `GET /api/ai/status` -> `{state:"ok"|"degraded"|"budget"|"not_configured", message, pending}`
- `GET /api/ai/unsure?limit=` -> `{items:[{article_id,category_id,category,title,link,source,probability}]}`
- `POST /api/ai/feedback` `{article_id, category_id, verdict:"up"|"down"}` -> `{ai_threshold, status}`
- Articles in AI-enabled categories gain `ai: {status, probability, important, clickbait} | null` in `/api/feeds` items, and every item has `id`.

### C. Reports (`backend/reports.py`, `backend/report_scheduler.py`, `frontend/src/routes/reports/`)
DB-driven tick each minute, no per-schedule APScheduler jobs. `next_run_at` in the user's
timezone (DST safe), weekday for weekly, `report_runs` unique on (schedule_id, scheduled_for)
so a run can't happen twice; catch-up after downtime (one run, covering the gap); 3 attempts
with 1/5/15 min backoff; push + Telegram notice on final failure; period = last success -> now;
several categories and saved searches; optional AI briefing; optional Telegram/push delivery.
- `GET|POST /api/reports/schedules`, `PUT|DELETE /api/reports/schedules/{id}`,
  `POST /api/reports/schedules/{id}/run`, `POST /api/reports/preview`, `GET /api/reports/runs`

### D. Ops (`backend/backup_schedule.py`, `backend/backup_restore.py`, `backend/feed_health.py`, `.github/workflows/`, `README.md`)
- `GET|PUT /api/backups/schedule` `{enabled,hour,minute,timezone,retention_count,destination:"local"|"s3"|"webdav"}`,
  `POST /api/backups/schedule/run`, `GET /api/backups/runs` (admin only). S3/WebDAV credentials by env.
- `GET /api/feed-health` -> `{feeds:[{id,name,url,category,status:"ok"|"failing"|"stale"|"paused",error_count,error,last_checked_at,last_article_at,articles_7d}]}`,
  `POST /api/feed-health/{id}/retry`

### E. Reader sync + newsletters (`backend/reader_api.py`, `backend/newsletters.py`, `frontend/src/hooks.server.ts`, `scheduler/`)
- Google Reader API under `/api/greader` (own auth: username + `nsy_` API token through ClientLogin).
- IMAP inboxes: `GET|POST /api/newsletters`, `PUT|DELETE /api/newsletters/{id}`, `POST /api/newsletters/{id}/check`.
  Each sender becomes a feed with url `newsletter://<inbox_id>/<sender>`; the Go scheduler must skip non-http feeds.

### F. Settings UI (`frontend/src/lib/components/FeedSidebar.svelte`, `frontend/src/lib/components/settings/`)
AI category settings (threshold, fail mode, preview), AI account settings + usage, newsletters,
reader sync help, backup schedule.

### G. Feed UI (`frontend/src/routes/feeds/`, `frontend/src/routes/feed-health/`, `frontend/src/lib/components/article/`, `frontend/static/service-worker.js`, `frontend/src/routes/+layout.svelte`, `backend/library.py`)
AI badge, feedback, unsure list, degraded banner, tags and notes, offline saved articles, feed health page.
- `GET /api/library/tags`, `DELETE /api/library/tags/{id}`, `GET /api/library/articles/{article_id}` -> `{tags:[{id,name}],note}`,
  `PUT /api/library/articles/{article_id}` `{tags:[name],note}`, `GET /api/library/articles?tag=`

## Integration (lead)
Merge streams, run all suites, boot the stack against real Postgres/Redis with a fake AI
service, drive the UI in a browser, review the diff.
