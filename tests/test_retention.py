from datetime import datetime, timedelta, timezone

import pytest


@pytest.mark.asyncio
async def test_cleanup_keeps_starred_tagged_and_noted_articles(db, seeded, real_modules):
    from backend import main

    user_id, old = seeded["user_id"], datetime.now(timezone.utc) - timedelta(days=400)
    ids = [
        await db.fetchval(
            "INSERT INTO articles (user_id, feed_id, title, link, published_datetime) VALUES ($1,$2,$3,$3,$4) RETURNING id",
            user_id, seeded["feed_id"], name, old,
        )
        for name in ("plain", "starred", "tagged", "noted")
    ]
    await db.execute("UPDATE feeds SET retention_days = 30 WHERE id = $1", seeded["feed_id"])
    await db.execute(
        "INSERT INTO user_article_state (user_id, article_id, article_link, is_saved) VALUES ($1,$2,'starred',true)", user_id, ids[1]
    )
    tag = await db.fetchval("INSERT INTO tags (user_id, name) VALUES ($1,'t') RETURNING id", user_id)
    await db.execute("INSERT INTO article_tags (article_id, tag_id) VALUES ($1,$2)", ids[2], tag)
    await db.execute("INSERT INTO article_notes (user_id, article_id, body) VALUES ($1,$2,'n')", user_id, ids[3])

    await main.cleanup_old_articles()

    left = {r["id"] for r in await db.fetch("SELECT id FROM articles WHERE id = ANY($1::int[])", ids)}
    assert left == set(ids[1:])
