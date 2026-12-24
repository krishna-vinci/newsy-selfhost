"""
Client for the local AI service (ai-service/). Resolves each user's provider,
credential and models, and records token usage in `ai_usage`.
"""

import asyncio
import hashlib
import json
import logging
import time
import uuid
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
LOGIN_TIMEOUT_SECONDS = 30
# Sign-ins are renewed when they have less than this left.
REFRESH_MARGIN_MS = 5 * 60 * 1000
# The provider behind OPENCODE_API_KEY, which users without their own key share.
SERVER_PROVIDER = "opencode-go"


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
    """Effective AI settings. `*_ready` is whether the chosen provider has a usable credential."""
    conn = await database.get_db_connection()
    try:
        row = await conn.fetchrow("SELECT * FROM user_ai_settings WHERE user_id = $1", user_id)
        connections = {
            r["provider"]: r["needs_login"]
            for r in await conn.fetch(
                "SELECT provider, needs_login FROM ai_connections WHERE user_id = $1", user_id
            )
        }
    finally:
        await database.release_db_connection(conn)

    row = dict(row) if row else {}

    def ready(provider: str) -> bool:
        if provider in connections:
            return not connections[provider]
        return provider == SERVER_PROVIDER and bool(Config.OPENCODE_API_KEY)

    settings = {}
    for role, default_model in (("classifier", Config.AI_CLASSIFIER_MODEL), ("chat", Config.AI_CHAT_MODEL)):
        provider = row.get(f"{role}_provider") or SERVER_PROVIDER
        settings[f"{role}_provider"] = provider
        settings[f"{role}_model"] = row.get(f"{role}_model") or default_model
        settings[f"{role}_ready"] = ready(provider)
        settings[f"{role}_needs_login"] = connections.get(provider, False)
    budget = row.get("daily_token_budget")
    settings["daily_token_budget"] = Config.AI_DAILY_TOKEN_BUDGET if budget is None else budget
    settings["second_opinion"] = row.get("second_opinion", True)
    settings["topics_everywhere"] = row.get("topics_everywhere", False)
    return settings


def _load_credential(row) -> dict:
    try:
        value = secret_box.decrypt(row["credential_encrypted"])
    except secret_box.SecretDecryptError as e:
        # Don't silently bill the server key for a user who chose their own.
        raise AIError("not_configured", "The saved AI credential cannot be read. Connect again.") from e
    return json.loads(value) if row["auth_type"] == "oauth" else {"type": "api_key", "key": value}


def _expires_soon(credential: dict) -> bool:
    return (
        credential["type"] == "oauth"
        and credential.get("expires", 0) < time.time() * 1000 + REFRESH_MARGIN_MS
    )


async def _refresh(user_id: int, provider: str) -> dict:
    """Renew a sign-in. The row lock spans the request: providers replace the refresh
    token each time, so two renewals at once would invalidate the sign-in."""
    conn = await database.get_db_connection()
    try:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT auth_type, credential_encrypted, needs_login FROM ai_connections "
                "WHERE user_id = $1 AND provider = $2 FOR UPDATE",
                user_id, provider,
            )
            if row is None or row["needs_login"]:
                raise AIError("auth", "Sign in again")
            credential = _load_credential(row)
            if not _expires_soon(credential):
                return credential  # renewed while we waited
            try:
                data = await _request(
                    "POST", "/refresh", json={"provider": provider, "credential": credential}, timeout=20
                )
                credential, rejected = data["credential"], None
            except AIError as e:
                if e.kind != "auth":
                    raise
                rejected = e
            await conn.execute(
                "UPDATE ai_connections SET credential_encrypted = $3, needs_login = $4, updated_at = NOW() "
                "WHERE user_id = $1 AND provider = $2",
                user_id, provider, secret_box.encrypt(json.dumps(credential)), rejected is not None,
            )
    finally:
        await database.release_db_connection(conn)
    if rejected:
        raise rejected
    return credential


async def credential_for(user_id: int, provider: str) -> dict:
    conn = await database.get_db_connection()
    try:
        row = await conn.fetchrow(
            "SELECT auth_type, credential_encrypted, needs_login FROM ai_connections "
            "WHERE user_id = $1 AND provider = $2",
            user_id, provider,
        )
    finally:
        await database.release_db_connection(conn)
    if row is None:
        if provider == SERVER_PROVIDER and Config.OPENCODE_API_KEY:
            return {"type": "api_key", "key": Config.OPENCODE_API_KEY}
        raise AIError("not_configured", "No AI provider is connected")
    if row["needs_login"]:
        raise AIError("auth", "Sign in again")
    credential = _load_credential(row)
    if _expires_soon(credential):
        # Shielded: a cancelled request must not lose the new token halfway.
        credential = await asyncio.shield(_refresh(user_id, provider))
    return credential


async def save_connection(user_id: int, provider: str, credential: dict) -> None:
    oauth = credential["type"] == "oauth"
    conn = await database.get_db_connection()
    try:
        await conn.execute(
            "INSERT INTO ai_connections (user_id, provider, auth_type, credential_encrypted) "
            "VALUES ($1, $2, $3, $4) ON CONFLICT (user_id, provider) DO UPDATE SET "
            "auth_type = EXCLUDED.auth_type, credential_encrypted = EXCLUDED.credential_encrypted, "
            "needs_login = FALSE, updated_at = NOW()",
            user_id, provider, credential["type"],
            secret_box.encrypt(json.dumps(credential) if oauth else credential["key"]),
        )
    finally:
        await database.release_db_connection(conn)


async def connections(user_id: int) -> dict[str, dict]:
    """provider -> {auth_type, needs_login, credential or None}"""
    conn = await database.get_db_connection()
    try:
        rows = await conn.fetch(
            "SELECT provider, auth_type, needs_login, credential_encrypted FROM ai_connections WHERE user_id = $1",
            user_id,
        )
    finally:
        await database.release_db_connection(conn)
    found = {}
    for row in rows:
        try:
            credential = _load_credential(row)
        except AIError:
            credential = None
        found[row["provider"]] = {
            "auth_type": row["auth_type"], "needs_login": row["needs_login"], "credential": credential,
        }
    return found


async def list_providers(user_id: int) -> list[dict]:
    """Every provider, with the user's connection and the models it gives them."""
    connected = await connections(user_id)
    credentials = {k: v["credential"] for k, v in connected.items() if v["credential"]}
    data = await _request("POST", "/providers", json={"credentials": credentials}, timeout=10)
    for provider in data["providers"]:
        connection = connected.get(provider["id"])
        shared = provider["id"] == SERVER_PROVIDER and bool(Config.OPENCODE_API_KEY)
        provider["connected"] = connection["auth_type"] if connection else "server" if shared else None
        provider["needs_login"] = bool(connection and (connection["needs_login"] or not connection["credential"]))
    return data["providers"]


def _device_id() -> str:
    """A stable id for this installation, which ChatGPT sign-in requires."""
    digest = hashlib.sha256(b"newsy-device:" + Config.AUTH_SECRET_KEY.encode()).digest()
    return str(uuid.UUID(bytes=digest[:16], version=4))


async def start_login(user_id: int, provider: str) -> dict:
    return await _request(
        "POST", "/login/start", timeout=LOGIN_TIMEOUT_SECONDS,
        json={"provider": provider, "owner": str(user_id), "deviceId": _device_id()},
    )


async def poll_login(user_id: int, login_id: str, value: Optional[str] = None) -> dict:
    """Login state without the credential, which is saved here once it arrives."""
    view = await _request(
        "POST", "/login/poll", timeout=LOGIN_TIMEOUT_SECONDS,
        json={"id": login_id, "owner": str(user_id), "value": value},
    )
    credential = view.pop("credential", None)
    if credential:
        await save_connection(user_id, view["provider"], credential)
    return view


async def cancel_login(user_id: int, login_id: str) -> None:
    await _request("POST", "/login/cancel", json={"id": login_id, "owner": str(user_id)}, timeout=10)


async def _target(user_id: int, role: str) -> dict:
    settings = await user_settings(user_id)
    provider = settings[f"{role}_provider"]
    return {
        "provider": provider,
        "model": settings[f"{role}_model"],
        "credential": await credential_for(user_id, provider),
    }


async def _record_usage(
    user_id: int, kind: str, feature: str, provider: str, model: str, usage: Usage
) -> None:
    try:
        conn = await database.get_db_connection()
        try:
            await conn.execute(
                "INSERT INTO ai_usage (user_id, kind, feature, provider, model, input_tokens, output_tokens, cost_usd) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
                user_id,
                kind,
                feature,
                provider,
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
    target = await _target(user_id, "classifier")
    answers, usage, model = await _call(
        "/classify",
        {**target, "state": state, "questions": questions},
        "answers",
        CLASSIFY_TIMEOUT_SECONDS,
    )
    await _record_usage(user_id, "classify", feature, target["provider"], model, usage)
    return ClassifyResult(answers, usage, model)


async def complete(
    system: str, prompt: str, *, user_id: int, feature: str, max_tokens: int = 600
) -> CompleteResult:
    target = await _target(user_id, "chat")
    text, usage, model = await _call(
        "/complete",
        {**target, "system": system, "prompt": prompt, "maxTokens": max_tokens},
        "text",
        COMPLETE_TIMEOUT_SECONDS,
    )
    await _record_usage(user_id, "complete", feature, target["provider"], model, usage)
    return CompleteResult(text, usage, model)


async def quota(user_id: int) -> Optional[dict]:
    """OpenCode Go plan usage, or None if it isn't connected or doesn't answer."""
    try:
        credential = await credential_for(user_id, SERVER_PROVIDER)
        data = await _request(
            "POST", "/usage", json={"apiKey": credential["key"]}, timeout=CLASSIFY_TIMEOUT_SECONDS
        )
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
