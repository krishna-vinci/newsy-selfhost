# Upgrading

1. Create a backup first (**Settings**, or `POST /api/backups`) and copy it off the server.
2. Pull the new code and rebuild: `docker compose up -d --build`.
3. Database migrations in `backend/migrations/` apply automatically on startup, each only once. If one fails the app stops and logs the error.

## AI provider change

AI now runs through the providers each user connects in **Settings → AI Filters → AI account**. OpenCode Go is the default.

- Set `OPENCODE_API_KEY` to share one OpenCode Go key with every user. It is optional if users connect their own provider. Keys users saved earlier are kept.
- `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL`, `OPENAI_MAX_TOKENS` and `OPENAI_TEMPERATURE` are ignored and can be removed.
- AI filtering runs only in categories with AI enabled and a prompt. Check your category settings after upgrading.
- Topic filters now also run only in categories with AI enabled. To keep them running everywhere, turn on **Run topic filters in every category** in **AI account**.

## New optional settings

See `.env.example` for the `AI_*` and `BACKUP_*` variables.

## Rolling back

Migrations are not reversed by running older code. Restore the backup you made before upgrading.
