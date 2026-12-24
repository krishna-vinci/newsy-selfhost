"""
Shared fixtures. `db` gives a connection to a freshly initialised schema in
TEST_DATABASE_URL and is skipped when that is unset. The database is wiped, so
its name must contain "test".
"""

import os
from urllib.parse import urlparse

import pytest
import pytest_asyncio

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")


@pytest_asyncio.fixture
async def db():
    if not TEST_DATABASE_URL:
        pytest.skip("TEST_DATABASE_URL is not set")
    from backend import database
    from backend.config import Config

    url = urlparse(TEST_DATABASE_URL)
    name = url.path.lstrip("/")
    assert "test" in name, "refusing to wipe a database whose name lacks 'test'"
    Config.DB_HOST, Config.DB_PORT = url.hostname, url.port or 5432
    Config.DB_USER, Config.DB_PASSWORD = url.username, url.password
    Config.DB_NAME = name

    await database.close_db_pool()
    conn = await database.get_db_connection()
    await conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await database.init_db()
    try:
        yield conn
    finally:
        await database.release_db_connection(conn)
        await database.close_db_pool()


@pytest_asyncio.fixture
async def seeded(db):
    """One user with one category and one active feed."""
    user_id = await db.fetchval(
        "INSERT INTO users (username, email, password_hash, role) "
        "VALUES ('ann', 'ann@example.com', 'x', 'admin') RETURNING id"
    )
    await db.execute(
        "INSERT INTO user_preferences (user_id, timezone) VALUES ($1, 'Europe/Berlin')", user_id
    )
    category_id = await db.fetchval(
        "INSERT INTO categories (name, user_id) VALUES ('Tech', $1) RETURNING id", user_id
    )
    feed_id = await db.fetchval(
        "INSERT INTO feeds (name, url, category, user_id, category_id) "
        "VALUES ('Feed', 'https://example.com/rss', 'Tech', $1, $2) RETURNING id",
        user_id,
        category_id,
    )
    return {"user_id": user_id, "category_id": category_id, "feed_id": feed_id}


@pytest.fixture
def real_modules():
    """Other test files put stubs in sys.modules: use the real code for one test,
    then put everything back."""
    import sys

    import backend

    def loaded():
        return {k: v for k, v in sys.modules.items() if k.startswith("backend.")}

    modules, attributes = loaded(), dict(vars(backend))
    for name, module in modules.items():
        if not getattr(module, "__file__", None):
            del sys.modules[name]
            vars(backend).pop(name.split(".")[1], None)
    yield
    for name in loaded():
        del sys.modules[name]
    sys.modules.update(modules)
    vars(backend).clear()
    vars(backend).update(attributes)
