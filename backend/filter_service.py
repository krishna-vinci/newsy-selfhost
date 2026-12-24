"""
Keyword/topic/mute filter CRUD, shared by the session app and the external API.

The create/update/delete cores used to live inline in main.py's
`/api/filters` handlers. Functions take an asyncpg connection and a user_id
and keep every query user-scoped; HTTP concerns stay with the callers.
Field/rule problems raise `FilterValidationError` (HTTP 400) and references
to missing categories/feeds raise `FilterScopeError` (HTTP 404); both are
ValueError subclasses so callers can catch either granularity.
"""


class FilterValidationError(ValueError):
    """Invalid filter fields or rule syntax. Callers map this to HTTP 400."""


class FilterScopeError(ValueError):
    """Referenced category/feed does not exist. Callers map this to HTTP 404."""


VALID_FILTER_TYPES = ("keyword", "topic", "mute")
VALID_FILTER_MODES = ("mute", "keep")


def compile_filter_query(
    filter_type: str, filter_value: str, mode: str = "mute"
) -> str | None:
    """
    Compile a keyword/mute rule into its pg_search query string.
    Topic (AI) filters use the raw text. Raises ValueError with a
    user-facing message when the rule syntax is invalid.
    Keep-mode mute filters may be pure negations ("everything except X").
    """
    if filter_type == "topic":
        return None
    from backend.filter_rules import compile_rule

    return compile_rule(filter_value, allow_pure_negation=(mode == "keep")).dsl


async def create_filter_for_user(
    conn,
    user_id: int,
    *,
    name: str,
    filter_type: str,
    filter_value: str,
    mode: str = "mute",
    category_id: int | None = None,
    feed_id: int | None = None,
    auto_star: bool = True,
    auto_notify: bool = True,
    enabled: bool = True,
) -> int:
    """Validate and insert a filter; returns the new filter id.

    Raises FilterValidationError for bad fields or rule syntax and
    FilterScopeError when the referenced category/feed does not exist.
    """
    if not name or not filter_value:
        raise FilterValidationError("Name and filter value are required")

    if filter_type not in VALID_FILTER_TYPES:
        raise FilterValidationError(
            "Filter type must be 'keyword', 'topic', or 'mute'"
        )

    if mode not in VALID_FILTER_MODES:
        raise FilterValidationError("Mode must be 'mute' or 'keep'")

    # Keep-only is a mute-type behavior; other types always mute-mode.
    if filter_type != "mute":
        mode = "mute"

    # Mute filters only hide — no starring or notifications.
    if filter_type == "mute":
        auto_star = False
        auto_notify = False

    # Rules compile to a pg_search query at save time so syntax errors
    # surface immediately instead of silently matching nothing.
    try:
        query_dsl = compile_filter_query(filter_type, filter_value, mode)
    except ValueError as exc:
        raise FilterValidationError(str(exc)) from exc

    # If category_id is provided, verify it exists
    if category_id:
        category_exists = await conn.fetchval(
            "SELECT id FROM categories WHERE id = $1 AND user_id = $2",
            category_id,
            user_id,
        )
        if not category_exists:
            raise FilterScopeError("Category not found")

    # If feed_id is provided, verify it belongs to the user
    if feed_id is not None:
        feed_exists = await conn.fetchval(
            'SELECT id FROM feeds WHERE id = $1 AND user_id = $2',
            feed_id,
            user_id,
        )
        if not feed_exists:
            raise FilterScopeError("Feed not found")

    filter_id = await conn.fetchval(
        """
        INSERT INTO article_filters
        (user_id, name, category_id, feed_id, filter_type, filter_value, mode, auto_star, auto_notify, enabled, query_dsl)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
        RETURNING id
    """,
        user_id,
        name,
        category_id,
        feed_id,
        filter_type,
        filter_value,
        mode,
        auto_star,
        auto_notify,
        enabled,
        query_dsl,
    )
    return filter_id


async def update_filter_for_user(
    conn,
    user_id: int,
    filter_id: int,
    *,
    name: str,
    filter_value: str,
    auto_star: bool = True,
    auto_notify: bool = True,
    enabled: bool = True,
    filter_type: str | None = None,
    mode: str | None = None,
    feed_id: int | None = None,
    feed_id_present: bool = False,
) -> bool:
    """Update an existing filter (value, flags, type, mode, feed scope).

    filter_type/mode are optional; the stored values are kept when absent.
    A present (possibly null) feed_id rewrites the feed scope. Returns False
    when the filter does not exist or belongs to another user; raises
    FilterValidationError / FilterScopeError like create.
    """
    if not name or not filter_value:
        raise FilterValidationError("Name and filter value are required")

    existing = await conn.fetchrow(
        "SELECT filter_type, mode FROM article_filters WHERE id = $1 AND user_id = $2",
        filter_id,
        user_id,
    )
    if not existing:
        return False

    effective_type = filter_type if filter_type else existing["filter_type"]
    if effective_type not in VALID_FILTER_TYPES:
        raise FilterValidationError(
            "Filter type must be 'keyword', 'topic', or 'mute'"
        )
    effective_mode = mode if mode else existing["mode"]
    if effective_mode not in VALID_FILTER_MODES:
        raise FilterValidationError("Mode must be 'mute' or 'keep'")
    # Keep-only is a mute-type behavior; other types always mute-mode.
    if effective_type != "mute":
        effective_mode = "mute"
    if effective_type == "mute":
        auto_star = False
        auto_notify = False

    # If feed_id provided, verify it belongs to the user
    if feed_id_present and feed_id is not None:
        feed_exists = await conn.fetchval(
            'SELECT id FROM feeds WHERE id = $1 AND user_id = $2',
            feed_id,
            user_id,
        )
        if not feed_exists:
            raise FilterScopeError("Feed not found")

    try:
        query_dsl = compile_filter_query(effective_type, filter_value, effective_mode)
    except ValueError as exc:
        raise FilterValidationError(str(exc)) from exc

    if feed_id_present:
        result = await conn.execute(
            """
            UPDATE article_filters
            SET name = $1, filter_value = $2, auto_star = $3, auto_notify = $4,
                enabled = $5, filter_type = $6, query_dsl = $7, mode = $8, feed_id = $9,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = $10 AND user_id = $11
        """,
            name,
            filter_value,
            auto_star,
            auto_notify,
            enabled,
            effective_type,
            query_dsl,
            effective_mode,
            feed_id,
            filter_id,
            user_id,
        )
    else:
        result = await conn.execute(
            """
            UPDATE article_filters
            SET name = $1, filter_value = $2, auto_star = $3, auto_notify = $4,
                enabled = $5, filter_type = $6, query_dsl = $7, mode = $8,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = $9 AND user_id = $10
        """,
            name,
            filter_value,
            auto_star,
            auto_notify,
            enabled,
            effective_type,
            query_dsl,
            effective_mode,
            filter_id,
            user_id,
        )

    return result != "UPDATE 0"


async def delete_filter_for_user(conn, user_id: int, filter_id: int) -> bool:
    """Delete a filter; returns False when it does not exist or belongs to
    another user."""
    result = await conn.execute(
        "DELETE FROM article_filters WHERE id = $1 AND user_id = $2",
        filter_id,
        user_id,
    )
    return result != "DELETE 0"
