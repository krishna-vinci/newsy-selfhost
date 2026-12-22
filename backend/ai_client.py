"""
Client for the local AI service (ai-service/). Resolves each user's key and
models, and records token usage in `ai_usage`.
"""

import asyncio
import logging
import weakref
from dataclasses import dataclass
from typing import Optional

import httpx

from backend import database, secret_box
from backend.config import Config

logger = logging.getLogger(__name__)

ERROR_KINDS = {"auth", "rate_limited", "unavailable", "bad_response", "not_configured"}
MAX_CONCURRENT_REQUESTS = 4
# A little above the service's own timeouts, so its error reaches us first.
CLASSIFY_TIMEOUT_SECONDS = 25
COMPLETE_TIMEOUT_SECONDS = 100


class AIError(Exception):
    def __init__(self, kind: str, message: str = ""):
        super().__init__(message or kind)
        self.kind = kind


@dataclass
class Usage:
    input_tokens: int
    output_tokens: int
    cost_usd: float


@dataclass
class ClassifyResult:
    answers: dict[str, dict]
    usage: Usage
    model: str


@dataclass
class CompleteResult:
    text: str
    usage: Usage
    model: str


# asyncio primitives belong to one event loop, and the RQ worker creates new ones.
_semaphores: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()


def _semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    if loop not in _semaphores:
        _semaphores[loop] = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
    return _semaphores[loop]


def _http_client() -> httpx.AsyncClient:
    # trust_env=False: the service is on localhost, never behind HTTP_PROXY.
    return httpx.AsyncClient(base_url=Config.AI_SERVICE_URL, trust_env=False)


async def _request(method: str, path: str, *, timeout: float, json: Optional[dict] = None) -> dict:
    headers = {}
    if Config.INTERNAL_API_KEY:
        headers["x-internal-api-key"] = Config.INTERNAL_API_KEY
    try:
        async with _semaphore(), _http_client() as client:
            response = await client.request(method, path, json=json, headers=headers, timeout=timeout)
    except httpx.HTTPError as e:
        raise AIError("unavailable", f"AI service unreachable ({type(e).__name__})") from e

    try:
        data = response.json()
        if response.is_success:
            return data
        error = data["error"]
        kind, message = error["kind"], error.get("message", "")
    except (ValueError, KeyError, TypeError) as e:
        raise AIError("bad_response", f"AI service returned HTTP {response.status_code}") from e
    raise AIError(kind if kind in ERROR_KINDS else "bad_response", message)


async def user_settings(user_id: int) -> dict:
    """Effective AI settings. `api_key` is the user's own key, else the server's."""
    conn = await database.get_db_connection()
    try:
        row = await conn.fetchrow(
            "SELECT api_key_encrypted, classifier_model, chat_model, daily_token_budget "
            "FROM user_ai_settings WHERE user_id = $1",
            user_id,
        )
    finally:
        await database.release_db_connection(conn)

    row = dict(row) if row else {}
    encrypted = row.get("api_key_encrypted")
    api_key = Config.OPENCODE_API_KEY
    if encrypted:
        try:
            api_key = secret_box.decrypt(encrypted)
        except secret_box.SecretDecryptError:
            # Don't silently bill the server key for a user who chose their own.
            logger.warning("Stored AI key for user %s cannot be decrypted", user_id)
            api_key = None
    budget = row.get("daily_token_budget")
    return {
        "classifier_model": row.get("classifier_model") or Config.AI_CLASSIFIER_MODEL,
        "chat_model": row.get("chat_model") or Config.AI_CHAT_MODEL,
        "daily_token_budget": Config.AI_DAILY_TOKEN_BUDGET if budget is None else budget,
        "api_key": api_key,
        "has_own_key": bool(encrypted),
    }


async def _key_and_model(user_id: int, model_setting: str) -> tuple[str, str]:
    settings = await user_settings(user_id)
    if not settings["api_key"]:
        raise AIError("not_configured", "No OpenCode API key configured")
    return settings["api_key"], settings[model_setting]


async def _record_usage(user_id: int, kind: str, feature: str, model: str, usage: Usage) -> None:
    try:
        conn = await database.get_db_connection()
        try:
            await conn.execute(
                "INSERT INTO ai_usage (user_id, kind, feature, model, input_tokens, output_tokens, cost_usd) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                user_id,
                kind,
                feature,
                model,
                usage.input_tokens,
                usage.output_tokens,
                usage.cost_usd,
            )
        finally:
            await database.release_db_connection(conn)
    except Exception:
        logger.exception("Failed to record AI usage")


async def _call(path: str, payload: dict, result_field: str, timeout: float) -> tuple:
    data = await _request("POST", path, json=payload, timeout=timeout)
    try:
        usage = Usage(
            int(data["usage"]["input_tokens"]),
            int(data["usage"]["output_tokens"]),
            float(data["usage"]["cost_usd"]),
        )
        return data[result_field], usage, data["model"]
    except (KeyError, TypeError, ValueError) as e:
        raise AIError("bad_response", "AI service returned an incomplete result") from e


async def classify(state: dict, questions: dict, *, user_id: int, feature: str) -> ClassifyResult:
    api_key, model = await _key_and_model(user_id, "classifier_model")
    answers, usage, model = await _call(
        "/classify",
        {"model": model, "state": state, "questions": questions, "apiKey": api_key},
        "answers",
        CLASSIFY_TIMEOUT_SECONDS,
    )
    await _record_usage(user_id, "classify", feature, model, usage)
    return ClassifyResult(answers, usage, model)


async def complete(
    system: str, prompt: str, *, user_id: int, feature: str, max_tokens: int = 600
) -> CompleteResult:
    api_key, model = await _key_and_model(user_id, "chat_model")
    text, usage, model = await _call(
        "/complete",
        {"model": model, "system": system, "prompt": prompt, "maxTokens": max_tokens, "apiKey": api_key},
        "text",
        COMPLETE_TIMEOUT_SECONDS,
    )
    await _record_usage(user_id, "complete", feature, model, usage)
    return CompleteResult(text, usage, model)


async def list_models() -> dict:
    return await _request("GET", "/models", timeout=10)


async def quota(api_key: Optional[str] = None) -> Optional[dict]:
    """Provider usage for `api_key` (default: the server key), or None if unavailable."""
    api_key = api_key or Config.OPENCODE_API_KEY
    if not api_key:
        return None
    try:
        data = await _request("POST", "/usage", json={"apiKey": api_key}, timeout=CLASSIFY_TIMEOUT_SECONDS)
    except AIError:
        return None
    return data.get("usage")


async def tokens_used_today(user_id: int) -> int:
    """Classifier input tokens since 00:00 UTC."""
    conn = await database.get_db_connection()
    try:
        return await conn.fetchval(
            "SELECT COALESCE(SUM(input_tokens), 0)::bigint FROM ai_usage "
            "WHERE user_id = $1 AND kind = 'classify' "
            "AND created_at >= date_trunc('day', NOW() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'",
            user_id,
        )
    finally:
        await database.release_db_connection(conn)
