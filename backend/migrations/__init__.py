"""
Versioned schema migrations.

`database.init_db()` creates the frozen baseline schema, then calls
`run_migrations`. Each `NNNN_name.sql` file here is applied once, in order,
inside a transaction, and recorded in `schema_migrations`. A failing migration
is rolled back and stops startup: running on a half-upgraded schema is worse
than not running.

Never edit a migration that has shipped; add a new file instead.
"""

import hashlib
import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent
_FILENAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
_LOCK_ID = 7_238_001


def discover_migrations(directory: Path = MIGRATIONS_DIR) -> list[tuple[int, Path]]:
    found: dict[int, Path] = {}
    for path in sorted(directory.glob("*.sql")):
        match = _FILENAME.match(path.name)
        if not match:
            raise RuntimeError(f"Bad migration filename: {path.name}")
        version = int(match.group(1))
        if version in found:
            raise RuntimeError(
                f"Duplicate migration version {version}: {found[version].name}, {path.name}"
            )
        found[version] = path
    return sorted(found.items())


async def run_migrations(conn, directory: Path = MIGRATIONS_DIR) -> list[int]:
    """Apply pending migrations and return the versions applied."""
    await conn.execute("SELECT pg_advisory_lock($1)", _LOCK_ID)
    try:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                checksum TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        applied = {
            row["version"]: row["checksum"]
            for row in await conn.fetch("SELECT version, checksum FROM schema_migrations")
        }
        newly_applied = []
        for version, path in discover_migrations(directory):
            sql = path.read_text(encoding="utf-8")
            checksum = hashlib.sha256(sql.encode()).hexdigest()
            if version in applied:
                if applied[version] != checksum:
                    logger.warning("Migration %s changed after it was applied", path.name)
                continue
            async with conn.transaction():
                await conn.execute(sql, timeout=600)
                await conn.execute(
                    "INSERT INTO schema_migrations (version, name, checksum) VALUES ($1, $2, $3)",
                    version,
                    path.stem,
                    checksum,
                )
            logger.info("Applied migration %s", path.name)
            newly_applied.append(version)
        return newly_applied
    finally:
        await conn.execute("SELECT pg_advisory_unlock($1)", _LOCK_ID)
