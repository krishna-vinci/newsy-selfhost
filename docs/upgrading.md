# Upgrading

1. Create a backup first (**Settings**, or `POST /api/backups`) and copy it off the server.
2. Pull the new code and rebuild: `docker compose up -d --build`.
3. Database migrations in `backend/migrations/` apply automatically on startup, each only once. If one fails the app stops and logs the error.

## AI provider change

AI now uses OpenCode Go only.

- Set `OPENCODE_API_KEY` (users can also add their own key in the app).
- `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL`, `OPENAI_MAX_TOKENS` and `OPENAI_TEMPERATURE` are ignored and can be removed.
- AI filtering runs only in categories with AI enabled and a prompt. Check your category settings after upgrading.

## New optional settings

See `.env.example` for the `AI_*` and `BACKUP_*` variables.

## Rolling back

Migrations are not reversed by running older code. Restore the backup you made before upgrading.
