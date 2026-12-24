"""AI settings, usage, status, preview, feedback and unsure list endpoints."""

import logging
from contextlib import asynccontextmanager

from fastapi import APIRouter, HTTPException, Request

import backend.ai_client as ai_client
from backend import ai_filter, cache, database, keyword_filter
from backend.auth import require_request_user

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["ai_api"])

THRESHOLD_MIN, THRESHOLD_MAX, THRESHOLD_STEP = 0.2, 0.9, 0.02
PROMPT_MAX = 2000


@asynccontextmanager
async def _db():
    conn = await database.get_db_connection()
    try:
        yield conn
    finally:
        await database.release_db_connection(conn)


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "Invalid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "Invalid JSON")
    return body


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _threshold(value) -> float:
    if not _is_number(value) or not THRESHOLD_MIN <= value <= THRESHOLD_MAX:
        raise HTTPException(400, "ai_threshold must be between 0.2 and 0.9")
    return float(value)


def _prompt(value) -> str | None:
    if value is not None and (not isinstance(value, str) or len(value) > PROMPT_MAX):
        raise HTTPException(400, f"ai_prompt must be text of at most {PROMPT_MAX} characters")
    return value


async def _category(conn, user_id: int, category_id: int):
    row = await conn.fetchrow(
        "SELECT name, ai_prompt, ai_enabled, ai_threshold, ai_fail_mode, ai_notify_important_only "
        "FROM categories WHERE id = $1 AND user_id = $2",
        category_id, user_id,
    )
    if row is None:
        raise HTTPException(404, "Category not found")
    return row


def _settings_json(row) -> dict:
    return {
        "ai_prompt": row["ai_prompt"],
        "ai_enabled": row["ai_enabled"],
        "ai_threshold": round(row["ai_threshold"], 4),
        "ai_fail_mode": row["ai_fail_mode"],
        "ai_notify_important_only": row["ai_notify_important_only"],
    }


@router.get("/category/{category_id}/ai-settings")
async def get_category_ai_settings(category_id: int, request: Request):
    user = require_request_user(request)
    async with _db() as conn:
        return _settings_json(await _category(conn, user["id"], category_id))


@router.put("/category/{category_id}/ai-settings")
async def update_category_ai_settings(category_id: int, request: Request):
    user = require_request_user(request)
    body = await _body(request)
    changes = {}
    if "ai_prompt" in body:
        changes["ai_prompt"] = _prompt(body["ai_prompt"])
    for key in ("ai_enabled", "ai_notify_important_only"):
        if key in body:
            if not isinstance(body[key], bool):
                raise HTTPException(400, f"{key} must be true or false")
            changes[key] = body[key]
    if "ai_threshold" in body:
        changes["ai_threshold"] = _threshold(body["ai_threshold"])
    if "ai_fail_mode" in body:
        if body["ai_fail_mode"] not in ("open", "hold"):
            raise HTTPException(400, "ai_fail_mode must be 'open' or 'hold'")
        changes["ai_fail_mode"] = body["ai_fail_mode"]

    async with _db() as conn:
        await _category(conn, user["id"], category_id)
        if changes:
            columns = ", ".join(f"{name} = ${i}" for i, name in enumerate(changes, 3))
            await conn.execute(
                f"UPDATE categories SET {columns} WHERE id = $1 AND user_id = $2",
                category_id, user["id"], *changes.values(),
            )
    cache.invalidate_feeds_cache(user["id"])
    return {
        "success": True,
        "message": "AI filter settings updated. New articles will be filtered automatically.",
    }


def _problem(error: Exception) -> str:
    return {
        "auth": "The AI provider rejected your key or sign-in. Connect it again.",
        "not_configured": "Connect an AI provider for filtering first.",
        "rate_limited": "The AI provider's limit is reached. Try again later.",
    }.get(getattr(error, "kind", ""), "The AI service is unavailable. Try again later.")


@router.post("/category/{category_id}/ai-preview")
async def preview(category_id: int, request: Request):
    """Try a prompt on the newest articles. Fills the answer cache, records no decisions."""
    user = require_request_user(request)
    body = await _body(request)
    prompt = _prompt(body.get("ai_prompt"))
    if not prompt or not prompt.strip():
        raise HTTPException(400, "ai_prompt is required")
    limit = body.get("limit", 20)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 20:
        raise HTTPException(400, "limit must be between 1 and 20")

    async with _db() as conn:
        category = await _category(conn, user["id"], category_id)
        threshold = _threshold(body.get("ai_threshold", round(category["ai_threshold"], 4)))
        rows = await conn.fetch(
            "SELECT id, title, description, source FROM articles "
            "WHERE user_id = $1 AND category_id = $2 "
            "ORDER BY published_datetime DESC NULLS LAST, id DESC LIMIT $3",
            user["id"], category_id, limit,
        )
        question = ai_filter.relevant_question(prompt)
        options = dict(user_id=user["id"], feature="filter_preview", general=True)
        items, tokens = [], 0
        for article in rows:
            if await keyword_filter.is_muted(conn, user["id"], article["id"]):
                continue
            try:
                try:
                    result = await ai_filter.staged_probability(
                        conn, article, question, allow_call=False, **options
                    )
                except ai_filter.NeedCall:
                    if await ai_filter.budget_spent(user["id"]):
                        continue
                    result = await ai_filter.staged_probability(conn, article, question, **options)
            except Exception as e:
                logger.warning("AI preview failed for article %s: %s", article["id"], e)
                if not items:
                    raise HTTPException(503, _problem(e))
                break
            probability = result[0]
            tokens += result[3]
            items.append({
                "article_id": article["id"],
                "title": article["title"],
                "source": article["source"],
                "probability": probability,
                "passes": probability >= threshold - 1e-6,
            })
    return {"items": items, "tokens": tokens}


@router.get("/ai/settings")
async def get_ai_settings(request: Request):
    user = require_request_user(request)
    return await ai_client.user_settings(user["id"])


async def _save_settings(user_id: int, changes: dict):
    """`changes` maps user_ai_settings columns, never raw input keys, to values."""
    names = list(changes)
    async with _db() as conn:
        await conn.execute(
            f"INSERT INTO user_ai_settings (user_id, {', '.join(names)}) "
            f"VALUES ($1, {', '.join(f'${i}' for i in range(2, len(names) + 2))}) "
            f"ON CONFLICT (user_id) DO UPDATE SET "
            f"{', '.join(f'{n} = EXCLUDED.{n}' for n in names)}, updated_at = NOW()",
            user_id, *changes.values(),
        )


async def _providers(user_id: int) -> dict[str, dict]:
    try:
        return {p["id"]: p for p in await ai_client.list_providers(user_id)}
    except ai_client.AIError as e:
        logger.warning("Provider list unavailable: %s", e)
        raise HTTPException(503, "The AI service is unavailable. Try again later.") from None


@router.put("/ai/settings")
async def put_ai_settings(request: Request):
    user = require_request_user(request)
    body = await _body(request)
    changes = {}

    if "daily_token_budget" in body:
        budget = body["daily_token_budget"]
        if budget is not None and (
            not isinstance(budget, int) or isinstance(budget, bool) or not 0 <= budget <= 2_000_000_000
        ):
            raise HTTPException(400, "daily_token_budget must be a positive number")
        changes["daily_token_budget"] = budget

    for key in ("second_opinion", "topics_everywhere"):
        if key in body:
            if not isinstance(body[key], bool):
                raise HTTPException(400, f"{key} must be true or false")
            changes[key] = body[key]

    roles = [role for role in ("classifier", "chat") if f"{role}_model" in body or f"{role}_provider" in body]
    if roles:
        providers = await _providers(user["id"])
        for role in roles:
            provider = providers.get(str(body.get(f"{role}_provider")))
            if provider is None or not provider["connected"]:
                raise HTTPException(400, f"Connect the {role} provider first")
            if body.get(f"{role}_model") not in provider[role]:
                raise HTTPException(400, f"Unknown {role}_model for {provider['name']}")
            changes[f"{role}_provider"] = provider["id"]
            changes[f"{role}_model"] = body[f"{role}_model"]

    if changes:
        await _save_settings(user["id"], changes)
    return await ai_client.user_settings(user["id"])


async def _use_for_idle_roles(user_id: int, provider_id: str):
    """Put a newly connected provider to work where nothing works yet."""
    settings = await ai_client.user_settings(user_id)
    idle = [role for role in ("classifier", "chat") if not settings[f"{role}_ready"]]
    if not idle:
        return
    provider = (await _providers(user_id)).get(provider_id)
    changes = {}
    for role in idle:
        if provider and provider[f"default_{role}"]:
            changes[f"{role}_provider"] = provider_id
            changes[f"{role}_model"] = provider[f"default_{role}"]
    if changes:
        await _save_settings(user_id, changes)


@router.get("/ai/providers")
async def get_providers(request: Request):
    user = require_request_user(request)
    return {"providers": list((await _providers(user["id"])).values())}


@router.put("/ai/providers/{provider_id}")
async def put_provider_key(provider_id: str, request: Request):
    user = require_request_user(request)
    key = (await _body(request)).get("api_key")
    if not isinstance(key, str) or not key.strip() or len(key) > 500 or not key.strip().isprintable():
        raise HTTPException(400, "Enter an API key")
    provider = (await _providers(user["id"])).get(provider_id)
    if provider is None or not provider["api_key"]:
        raise HTTPException(404, "This provider does not take an API key")
    await ai_client.save_connection(user["id"], provider_id, {"type": "api_key", "key": key.strip()})
    await _use_for_idle_roles(user["id"], provider_id)
    return {"success": True}


@router.delete("/ai/providers/{provider_id}")
async def delete_provider(provider_id: str, request: Request):
    """Disconnect, and put roles that used it back on the server default."""
    user = require_request_user(request)
    async with _db() as conn:
        async with conn.transaction():
            await conn.execute(
                "DELETE FROM ai_connections WHERE user_id = $1 AND provider = $2", user["id"], provider_id
            )
            if provider_id != ai_client.SERVER_PROVIDER:
                for role in ("classifier", "chat"):
                    await conn.execute(
                        f"UPDATE user_ai_settings SET {role}_provider = NULL, {role}_model = NULL "
                        f"WHERE user_id = $1 AND {role}_provider = $2",
                        user["id"], provider_id,
                    )
    return {"success": True}


@asynccontextmanager
async def _login_errors():
    try:
        yield
    except ai_client.AIError as e:
        logger.warning("AI sign-in failed: %s", e)
        raise HTTPException(400, str(e) if e.kind == "not_configured" else "The sign-in failed. Try again.") from None


@router.post("/ai/providers/{provider_id}/login")
async def start_login(provider_id: str, request: Request):
    user = require_request_user(request)
    async with _login_errors():
        return await ai_client.start_login(user["id"], provider_id)


@router.post("/ai/logins/{login_id}")
async def poll_login(login_id: str, request: Request):
    """Check a sign-in, passing on the address the user pasted, if any."""
    user = require_request_user(request)
    value = (await _body(request)).get("value")
    if value is not None and (not isinstance(value, str) or len(value) > 5000):
        raise HTTPException(400, "Paste the address from your browser")
    async with _login_errors():
        view = await ai_client.poll_login(user["id"], login_id, value)
    if view["state"] == "done":
        await _use_for_idle_roles(user["id"], view["provider"])
    return view


@router.delete("/ai/logins/{login_id}")
async def cancel_login(login_id: str, request: Request):
    user = require_request_user(request)
    async with _login_errors():
        await ai_client.cancel_login(user["id"], login_id)
    return {"success": True}


@router.get("/ai/usage")
async def get_usage(request: Request):
    user = require_request_user(request)
    settings = await ai_client.user_settings(user["id"])
    used = await ai_client.tokens_used_today(user["id"])
    async with _db() as conn:
        rows = await conn.fetch(
            "SELECT feature, provider, model, SUM(input_tokens)::bigint AS input_tokens, "
            "SUM(output_tokens)::bigint AS output_tokens, SUM(cost_usd) AS cost_usd FROM ai_usage "
            "WHERE user_id = $1 AND created_at >= date_trunc('month', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' "
            "GROUP BY feature, provider, model ORDER BY feature, provider, model",
            user["id"],
        )
    quota = await ai_client.quota(user["id"])
    return {
        "today": {"input_tokens": used, "budget": settings.get("daily_token_budget")},
        "month": [dict(row) for row in rows],
        "quota": quota,
    }


@router.get("/ai/status")
async def get_status(request: Request):
    user = require_request_user(request)
    settings = await ai_client.user_settings(user["id"])
    async with _db() as conn:
        counts = await conn.fetchrow(
            "SELECT COUNT(*) AS pending, COUNT(*) FILTER (WHERE d.decided_by = 'error') AS failed "
            "FROM article_ai_decisions d JOIN categories c ON c.id = d.category_id AND c.ai_enabled "
            "WHERE d.user_id = $1 AND d.status = 'pending'",
            user["id"],
        )
    if settings["classifier_needs_login"] or settings["chat_needs_login"]:
        state, message = "not_configured", "A sign-in has expired. Connect it again in AI account."
    elif not settings["classifier_ready"]:
        state, message = "not_configured", "Connect an AI provider that can filter articles."
    elif await ai_filter.budget_spent(user["id"]):
        state, message = "budget", "Today's AI token budget is used up."
    elif counts["failed"]:
        state, message = "degraded", "The AI service is having trouble. Articles will be retried."
    else:
        state, message = "ok", ""
    return {"state": state, "message": message, "pending": counts["pending"]}


@router.get("/ai/unsure")
async def get_unsure(request: Request, limit: int = 50):
    user = require_request_user(request)
    async with _db() as conn:
        rows = await conn.fetch(
            """
            SELECT d.article_id, d.category_id, c.name AS category, a.title, a.link, a.source, d.probability
            FROM article_ai_decisions d
            JOIN articles a ON a.id = d.article_id AND a.user_id = $1
            JOIN categories c ON c.id = d.category_id AND c.user_id = $1 AND c.ai_enabled
            WHERE d.user_id = $1 AND d.status = 'unsure'
            ORDER BY d.updated_at DESC LIMIT $2
            """,
            user["id"], max(1, min(limit, 200)),
        )
    return {"items": [dict(row) for row in rows]}


@router.post("/ai/feedback")
async def feedback(request: Request):
    user = require_request_user(request)
    body = await _body(request)
    article_id, category_id, verdict = (body.get(k) for k in ("article_id", "category_id", "verdict"))
    if verdict not in ("up", "down") or not all(
        isinstance(v, int) and not isinstance(v, bool) and 0 < v < 2**31
        for v in (article_id, category_id)
    ):
        raise HTTPException(400, "article_id, category_id and verdict ('up' or 'down') are required")
    status = "match" if verdict == "up" else "reject"

    async with _db() as conn:
        async with conn.transaction():
            category = await _category(conn, user["id"], category_id)
            if not await conn.fetchval(
                "SELECT 1 FROM articles WHERE id = $1 AND user_id = $2 AND category_id = $3",
                article_id, user["id"], category_id,
            ):
                raise HTTPException(404, "Article not found")
            # Row lock so two identical clicks can't both nudge
            threshold = await conn.fetchval(
                "SELECT ai_threshold FROM categories WHERE id = $1 FOR UPDATE", category_id
            )
            previous = await conn.fetchval(
                "SELECT verdict FROM ai_feedback WHERE user_id = $1 AND article_id = $2 AND category_id = $3",
                user["id"], article_id, category_id,
            )
            if previous != verdict:
                step = -THRESHOLD_STEP if verdict == "up" else THRESHOLD_STEP
                threshold = round(min(max(threshold + step, THRESHOLD_MIN), THRESHOLD_MAX), 4)
                await conn.execute(
                    "UPDATE categories SET ai_threshold = $1 WHERE id = $2", threshold, category_id
                )
            prompt_hash = ai_filter.generate_prompt_hash(category["ai_prompt"] or "")
            await conn.execute(
                "INSERT INTO ai_feedback (user_id, article_id, category_id, verdict, probability) "
                "VALUES ($1, $2, $3, $4, (SELECT probability FROM article_ai_decisions "
                "WHERE article_id = $2 AND category_id = $3)) "
                "ON CONFLICT (user_id, article_id, category_id) DO UPDATE SET verdict = EXCLUDED.verdict",
                user["id"], article_id, category_id, verdict,
            )
            await conn.execute(
                "INSERT INTO article_ai_decisions (article_id, category_id, user_id, prompt_hash, status, decided_by) "
                "VALUES ($1, $2, $3, $4, $5, 'feedback') ON CONFLICT (article_id, category_id) "
                "DO UPDATE SET status = EXCLUDED.status, decided_by = 'feedback', updated_at = NOW()",
                article_id, category_id, user["id"], prompt_hash, status,
            )
            await ai_filter.set_match(
                conn, article_id, category_id, user["id"], prompt_hash, status == "match"
            )
    cache.invalidate_feeds_cache(user["id"])
    return {"ai_threshold": round(threshold, 4), "status": status}
