import pytest

from backend.migrations import discover_migrations, run_migrations


def test_versions_are_unique_and_ordered():
    versions = [v for v, _ in discover_migrations()]
    assert versions == sorted(set(versions)) and versions[0] == 1


def test_duplicate_version_is_rejected(tmp_path):
    (tmp_path / "0001_a.sql").write_text("SELECT 1")
    (tmp_path / "0001_b.sql").write_text("SELECT 1")
    with pytest.raises(RuntimeError, match="Duplicate"):
        discover_migrations(tmp_path)


@pytest.mark.asyncio
async def test_init_db_is_repeatable(db):
    from backend import database

    await database.init_db()
    assert await run_migrations(db) == []


@pytest.mark.asyncio
async def test_failed_migration_rolls_back_and_raises(db, tmp_path):
    (tmp_path / "9001_bad.sql").write_text("CREATE TABLE half (id int); SELECT nope;")
    with pytest.raises(Exception):
        await run_migrations(db, tmp_path)
    assert await db.fetchval("SELECT to_regclass('half')") is None
    assert not await db.fetchval("SELECT 1 FROM schema_migrations WHERE version = 9001")
