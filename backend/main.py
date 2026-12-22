import os
import logging
import re
from datetime import datetime, timedelta
from dateutil import parser as date_parser
import pytz
import json
from pathlib import Path

import feedparser
import httpx
import markdown2
import html2text
from readability import Document
from markdown_it import MarkdownIt

from dotenv import load_dotenv

from fastapi import FastAPI, Request, Form, HTTPException, File, UploadFile, Query
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    FileResponse,
    StreamingResponse,
)
from starlette.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles

from fastapi_cache import FastAPICache
from fastapi_cache.backends.redis import RedisBackend
from fastapi_cache.decorator import cache
import redis.asyncio as aioredis
from rapidfuzz import fuzz, process

import asyncpg
from apscheduler.schedulers.asyncio import AsyncIOScheduler
import asyncio
from datetime import datetime, timedelta
from rq import Queue
from redis import Redis

import logging
import asyncio
from datetime import datetime, timedelta

from telegram import Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
import openai
import asyncio
from fastapi import FastAPI
import time
import unicodedata
import csv
import io
import subprocess
import xml.etree.ElementTree as ET
from typing import List
from pydantic import BaseModel

from backend.config import Config  # Import our centralized config
from backend.auth import (
    router as auth_router,
    authenticate_request,
    is_admin_only_api_request,
    is_public_api_path,
    require_request_user,
    validate_internal_api_key,
)
from backend import discovery  # Shared feed-discovery flow (also used by the external API)
from backend import feed_service  # Shared feed management core (also used by the external API)
from backend import filter_service  # Shared filter CRUD core (also used by the external API)
from backend import reports  # Import reports module
from backend import backup_restore  # Import backup/restore/export module
from backend import database  # Import database module
from backend import ai_filter  # Import AI filtering module
from backend import keyword_filter  # Import keyword/topic filtering module
from backend import story_dedup  # Import same-story grouping module
from backend import trending  # Import trending topics module
from backend import ranking  # Import For-you personalized ranking module
from backend.ai_summary import (  # Shared AI summarize flow (also used by the external API)
    SummaryGenerationError,
    summarize_article_for_user,
)
from backend.story_dedup import canonicalize_url
from backend import cache  # Import cache module
from backend import internal_api  # Import internal API for Go scheduler
from backend import notifications
from backend import external_api
from backend import (
    ai_api,
    backup_schedule,
    feed_health,
    library,
    newsletters,
    reader_api,
    report_scheduler,
)
from backend.feed_ingestion import (
    INITIAL_IMPORT_ENTRY_LIMIT,
    POLL_ENTRY_SCAN_LIMIT,
    get_entry_timestamp,
)
from backend.timezone_catalog import (
    DEFAULT_TIMEZONE,
    build_timezone_options,
    normalize_timezone,
)
from backend.feed_service import (
    get_or_create_user_category,
    get_user_category_by_id,
    get_user_feed_by_id,
    upsert_user_article_state,
)
from backend.filter_service import FilterScopeError
from backend.youtube_embed import convert_links_to_embeds

load_dotenv()  # Load environment variables

# --- Legacy sample feed configuration ---
# RSS_FEED_URLS used to contain hard-coded RSS Bridge examples, but it is no longer
# used anywhere in the application. Keep it empty so config cleanup does not break
# backend startup when optional legacy env vars are removed.
RSS_FEED_URLS = {}

# The feeds.json file is no longer the source of truth. The database is.
# The file is now only used to populate the database on the first run.


DEFAULT_THUMBNAIL = "/static/default-thumbnail.jpg"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
# Indian Standard Time
IST = pytz.timezone("Asia/Kolkata")

# --- FastAPI App & Templates ---
app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=Config.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def auth_guard(request: Request, call_next):
    path = request.url.path

    if path.startswith("/internal"):
        if Config.INTERNAL_API_KEY and not validate_internal_api_key(request):
            return JSONResponse({"detail": "Invalid internal API key"}, status_code=401)
        return await call_next(request)

    if not path.startswith("/api"):
        return await call_next(request)

    if is_public_api_path(path, request.method):
        return await call_next(request)

    user = await authenticate_request(request)
    if not user:
        return JSONResponse({"detail": "Authentication required"}, status_code=401)

    request.state.user = user

    if (
        getattr(request.state, "auth_method", None) == "api_token"
        and not path.startswith("/api/external")
    ):
        return JSONResponse(
            {"detail": "API tokens can only access dedicated external API endpoints"},
            status_code=403,
        )

    if is_admin_only_api_request(path, request.method) and user["role"] != "admin":
        return JSONResponse({"detail": "Admin access required"}, status_code=403)

    return await call_next(request)


BASE_DIR = Path(__file__).resolve().parent.parent

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

# Include auth router
app.include_router(auth_router)

# Include reports router
app.include_router(reports.router)

# Include feature routers. backup_schedule goes before backup_restore, whose
# /api/backups/{filename} routes would otherwise shadow it.
for feature in (ai_api, library, feed_health, reader_api, newsletters, backup_schedule):
    app.include_router(feature.router)

# Include backup/restore/export router
app.include_router(backup_restore.router)

# Include internal API router for Go scheduler
app.include_router(internal_api.router)

# Include notifications router
app.include_router(notifications.router)

# Include dedicated external API router
app.include_router(external_api.router)


def truncate_words(text, max_words=100):
    if not text:
        return text
    words = text.split()
    if len(words) > max_words:
        return " ".join(words[:max_words]) + "..."
    return text


# --- Database Setup ---
# Database functions moved to database.py module
get_db_connection = database.get_db_connection
init_db = database.init_db
ensure_aware = database.ensure_aware
get_feed_last_update = database.get_feed_last_update
update_feed_last_update = database.update_feed_last_update

# get_or_create_user_category / get_user_feed_by_id /
# get_user_category_by_id / upsert_user_article_state live in
# backend.feed_service now (shared with the external API).


# --- HTML Cleaning and Formatting Helper ---
def format_article_content(html_content: str) -> str:
    """
    Cleans, standardizes, and formats HTML content for consistent display.
    """
    try:
        # First, convert incoming HTML to Markdown to strip out proprietary classes,
        # styles, and other unnecessary tags.
        converter = html2text.HTML2Text()
        converter.ignore_links = False
        converter.ignore_images = False
        converter.body_width = 0  # No wrapping
        markdown_content = converter.handle(html_content)

        # Aggressively create paragraph breaks. Replace any sequence of one or more
        # newlines with a double newline. This ensures that the Markdown renderer
        # creates proper <p> tags.
        markdown_content_with_breaks = re.sub(r"\n+", "\n\n", markdown_content)

        # Now, convert the clean Markdown back to clean, semantic HTML using markdown2.
        clean_html = markdown2.markdown(markdown_content_with_breaks)

        return clean_html
    except Exception as e:
        logging.exception("Error formatting article content: %s", e)
        return f"<p>Error processing article content: {e}</p>"


def sanitize_text(text):
    # Normalize the text (NFKD) and then encode/decode to strip out non-Latin-1 characters.
    normalized = unicodedata.normalize("NFKD", text)
    return normalized.encode("latin1", "ignore").decode("latin1")


async def extract_article_content_with_readability(url: str) -> str:
    """
    Extract article content using readability-lxml.

    Args:
        url: Article URL to extract content from

    Returns:
        Cleaned HTML content or error message
    """
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36"
                },
                timeout=10.0,
                follow_redirects=True,
            )
            response.raise_for_status()

        # Use readability to extract main content
        # Pass response.text (string) instead of response.content (bytes) to avoid regex errors
        doc = Document(response.text)
        # keep_all_images=True ensures all inline images in the main article body are preserved
        content_html = doc.summary(keep_all_images=True)

        if not content_html or content_html.strip() == "":
            return "<p>No content could be extracted.</p>"

        return content_html.strip()

    except httpx.TimeoutException:
        logging.error(f"Timeout extracting content from {url}")
        return "<p>Request timed out while fetching article.</p>"
    except httpx.HTTPStatusError as e:
        logging.error(
            f"HTTP error {e.response.status_code} extracting content from {url}"
        )
        return f"<p>Failed to fetch article (HTTP {e.response.status_code}).</p>"
    except Exception as e:
        logging.exception(f"Error extracting content with readability for {url}: {e}")
        return f"<p>Error extracting content: {str(e)}</p>"


def format_datetime(dt_string):
    try:
        dt = date_parser.parse(dt_string)
        dt = dt.astimezone(IST)
        now = datetime.now(IST)
        yesterday = now - timedelta(days=1)
        if dt.date() == now.date():
            return dt.strftime("Today at %I:%M %p")
        elif dt.date() == yesterday.date():
            return dt.strftime("Yesterday at %I:%M %p")
        else:
            return dt.strftime("%b %d, %Y - %I:%M %p")
    except Exception:
        return "No Date"


import time
from datetime import datetime, timedelta
import pytz
import logging
import httpx
import feedparser
from dateutil import parser as date_parser

# Indian Standard Time
IST = pytz.timezone("Asia/Kolkata")


def format_datetime(dt_input, source_name=None):
    """
    Intelligently format datetime while preserving source timezone context.

    Accepts either:
      • a timezone-aware datetime, or
      • a date-string parsable by dateutil

    Args:
      dt_input: datetime object or string
      source_name: optional source name to determine if timezone conversion is needed

    Returns:
      - "Today at HH:MM AM/PM (TZ)"
      - "Yesterday at HH:MM AM/PM (TZ)"
      - "Mon DD, YYYY - HH:MM AM/PM (TZ)"
      - or "No Date"
    """
    # datetime path
    if isinstance(dt_input, datetime):
        dt = dt_input if dt_input.tzinfo else IST.localize(dt_input)
    else:
        # string path
        try:
            dt = date_parser.parse(dt_input)
            # Preserve original timezone if present, otherwise assume IST
            dt = dt if dt.tzinfo else IST.localize(dt)
        except Exception:
            return "No Date"

    # Determine if source is Indian
    is_indian_source = False
    if source_name:
        indian_sources = {
            "Medianama",
            "Business Standard",
            "The Hindu",
            "Indian Express",
            "The Print",
            "Scroll.in",
            "Prof K Nageshwar",
            "Prasadtech",
        }
        is_indian_source = any(ind_src in source_name for ind_src in indian_sources)

    # Get current time in source's timezone for comparison
    if is_indian_source:
        # Indian sources: compare in IST
        now = datetime.now(IST)
        dt_display = dt.astimezone(IST) if dt.tzinfo else dt
    else:
        # International sources: compare in source timezone, but show IST offset
        now = datetime.now(IST)
        dt_display = dt.astimezone(IST) if dt.tzinfo else dt

    yesterday = now - timedelta(days=1)

    # Format with timezone indicator
    tz_abbr = dt_display.strftime("%Z")

    if dt_display.date() == now.date():
        return dt_display.strftime("Today at %I:%M %p") + f" ({tz_abbr})"
    elif dt_display.date() == yesterday.date():
        return dt_display.strftime("Yesterday at %I:%M %p") + f" ({tz_abbr})"
    else:
        return dt_display.strftime("%b %d, %Y - %I:%M %p") + f" ({tz_abbr})"


async def parse_and_store_rss_feed(
    feed_id: int,
    rss_url: str,
    category: str,
    source_name: str = "Unknown",
    user_id: int | None = None,
    category_id: int | None = None,
):
    logging.debug("Parsing feed URL: %s for category: %s", rss_url, category)
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10
            )
            resp.raise_for_status()
        feed = feedparser.parse(resp.content)

        last_update = await get_feed_last_update(rss_url)
        # If it's the first fetch, go back 3 days, otherwise use the last update time.
        threshold = (
            last_update if last_update else datetime.now(IST) - timedelta(days=3)
        )
        new_last_update = last_update or threshold

        conn = await get_db_connection()
        articles_added = 0

        for entry in list(feed.entries)[:POLL_ENTRY_SCAN_LIMIT]:
            title = getattr(entry, "title", "Untitled")
            link = getattr(entry, "link", "#")
            description = getattr(entry, "summary", "No description available.")

            thumbnail_url = DEFAULT_THUMBNAIL
            if "media_thumbnail" in entry:
                thumbnail_url = entry.media_thumbnail[0].get("url")
            elif "media_content" in entry:
                thumbnail_url = entry.media_content[0].get("url")

            raw_published, pub_dt = get_entry_timestamp(entry, rss_url)
            published_formatted = format_datetime(pub_dt or raw_published, source_name)

            if pub_dt and pub_dt <= threshold:
                continue

            if pub_dt and pub_dt > new_last_update:
                new_last_update = pub_dt

            if await conn.fetchval(
                "SELECT id FROM articles WHERE user_id = $1 AND link = $2",
                user_id,
                link,
            ):
                continue

            try:
                article_content = await extract_article_content_with_readability(link)
            except Exception:
                logging.exception("Error extracting content for %s", link)
                article_content = None

            # Insert article and get its ID
            try:
                article_id = await conn.fetchval(
                    "INSERT INTO articles "
                    "(user_id, category_id, title, link, description, thumbnail, published, published_datetime, category, content, source, feed_id, feed_url) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) "
                    "RETURNING id",
                    user_id,
                    category_id,
                    title,
                    link,
                    description,
                    thumbnail_url,
                    published_formatted,
                    pub_dt,
                    category,
                    article_content,
                    source_name,
                    feed_id,
                    rss_url,
                )
            except asyncpg.UniqueViolationError:
                logging.info("Article already stored for user %s: %s", user_id, link)
                continue

            articles_added += 1

            # Process with AI filter if enabled for this category (only for NEW articles)
            try:
                await ai_filter.process_new_article(
                    article_id, user_id, category_id, conn
                )
            except Exception as e:
                logging.warning(
                    f"AI filter processing failed for article {article_id}: {e}"
                )

            # Process with keyword/topic filters (auto-star and notify if matched)
            try:
                await keyword_filter.process_article_filters(
                    article_id,
                    user_id,
                    title,
                    link,
                    description,
                    article_content,
                    category,
                    category_id,
                    source_name,
                    conn,
                    feed_id=feed_id,
                )
            except Exception as e:
                logging.warning(
                    f"Keyword filter processing failed for article {article_id}: {e}"
                )

            await notifications.deliver_notification(
                user_id,
                category_id,
                title,
                f"{description[:160]}... (via {source_name})"
                if description
                else f"New article from {source_name}",
                link,
                article_id=article_id,
                kind="article",
                push_tag=f"article-{article_id}",
            )

        await database.release_db_connection(conn)

        if new_last_update > threshold:
            await update_feed_last_update(rss_url, new_last_update)
            logging.info("Updated feed state for %s → %s", rss_url, new_last_update)

        if articles_added > 0:
            if user_id is not None:
                cache.invalidate_feeds_cache(user_id)
            else:
                cache.invalidate_feeds_cache()

    except Exception as e:
        logging.exception(
            "Error parsing/storing feed for URL: %s | Error: %s", rss_url, e
        )


async def parse_and_store_rss_feed_initial(
    feed_id: int,
    rss_url: str,
    category: str,
    source_name: str = "Unknown",
    user_id: int | None = None,
    category_id: int | None = None,
):
    """
    Initial synchronous feed fetch - stores only basic article data (no full-text extraction).
    Imports only the latest visible entries up to a safe cap so feeds can be added
    without overwhelming the database or silently dropping valid older playlist items.
    """
    logging.debug("Initial parsing of feed URL: %s for category: %s", rss_url, category)
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                rss_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=10
            )
            resp.raise_for_status()
        feed = feedparser.parse(resp.content)

        # Track the newest timestamp we see for feed state, but do not reject older
        # entries during initial import. A capped initial import is more robust than
        # a date-only cutoff for feeds like YouTube playlists.
        threshold = datetime.now(IST) - timedelta(days=10)
        new_last_update = threshold

        conn = await get_db_connection()
        articles_added = 0

        try:
            for entry in list(feed.entries)[:INITIAL_IMPORT_ENTRY_LIMIT]:
                title = getattr(entry, "title", "Untitled")
                link = canonicalize_url(getattr(entry, "link", "#"))
                description = getattr(entry, "summary", "No description available.")

                thumbnail_url = DEFAULT_THUMBNAIL
                if "media_thumbnail" in entry:
                    thumbnail_url = entry.media_thumbnail[0].get("url")
                elif "media_content" in entry:
                    thumbnail_url = entry.media_content[0].get("url")

                raw_published, pub_dt = get_entry_timestamp(entry, rss_url)
                published_formatted = format_datetime(
                    pub_dt or raw_published, source_name
                )

                if pub_dt and pub_dt > new_last_update:
                    new_last_update = pub_dt

                if await conn.fetchval(
                    "SELECT id FROM articles WHERE user_id = $1 AND link = $2",
                    user_id,
                    link,
                ):
                    continue

                # NO FULL-TEXT EXTRACTION - just store the summary from the feed
                article_content = None

                # Insert article and get its ID
                try:
                    article_id = await conn.fetchval(
                        "INSERT INTO articles "
                        "(user_id, category_id, title, link, description, thumbnail, published, published_datetime, category, content, source, feed_id, feed_url) "
                        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) "
                        "RETURNING id",
                        user_id,
                        category_id,
                        title,
                        link,
                        description,
                        thumbnail_url,
                        published_formatted,
                        pub_dt,
                        category,
                        article_content,
                        source_name,
                        feed_id,
                        rss_url,
                    )
                except asyncpg.UniqueViolationError:
                    logging.info(
                        "Article already stored for user %s: %s", user_id, link
                    )
                    continue
                articles_added += 1

                # Group syndicated copies of the same story before filters run.
                try:
                    await story_dedup.assign_story_group(
                        conn, user_id, article_id, title, description
                    )
                except Exception as group_err:
                    logging.warning(
                        f"Story grouping skipped for article {article_id}: {group_err}"
                    )

                # Process with AI filter if enabled for this category (only for NEW articles)
                try:
                    await ai_filter.process_new_article(
                        article_id, user_id, category_id, conn
                    )
                except Exception as e:
                    logging.warning(
                        f"AI filter processing failed for article {article_id}: {e}"
                    )

                # Process with keyword/topic filters (auto-star and notify if matched)
                try:
                    await keyword_filter.process_article_filters(
                        article_id,
                        user_id,
                        title,
                        link,
                        description,
                        article_content,
                        category,
                        category_id,
                        source_name,
                        conn,
                    )
                except Exception as e:
                    logging.warning(
                        f"Keyword filter processing failed for article {article_id}: {e}"
                    )

                # Note: Notifications are NOT sent during initial fetch to avoid spam
                # They will be sent by the worker during subsequent updates

        finally:
            await database.release_db_connection(conn)

        if new_last_update > threshold:
            await update_feed_last_update(rss_url, new_last_update)
            logging.info("Updated feed state for %s → %s", rss_url, new_last_update)

            # Invalidate feed caches after new articles are added
            if user_id is not None:
                cache.invalidate_feeds_cache(user_id)
            else:
                cache.invalidate_feeds_cache()

        logging.info(
            f"Initial fetch completed for {source_name}: {articles_added} articles added"
        )
        return articles_added

    except Exception as e:
        logging.exception("Error in initial fetch for URL: %s | Error: %s", rss_url, e)
        raise


async def fetch_single_feed(feed_id: int, name: str, url: str, category: str):
    """Fetch a single feed by its ID"""
    start_time = datetime.now(IST)
    logging.info("Feed update started for '%s' at %s", name, start_time)

    try:
        await parse_and_store_rss_feed(feed_id, url, category, source_name=name)
    except Exception as e:
        logging.error(f"Error fetching feed '{name}': {e}")
    finally:
        end_time = datetime.now(IST)
        logging.info("Feed update completed for '%s' at %s", name, end_time)


async def fetch_all_feeds_db():
    """Fetch all active feeds (used for initial startup)"""
    start_time = datetime.now(IST)
    logging.info("Feed update started at %s", start_time)

    conn = await get_db_connection()

    try:
        active_feeds = await conn.fetch(
            'SELECT id, user_id, category_id, name, url, category FROM feeds WHERE "isActive" = true AND user_id IS NOT NULL'
        )

        tasks = []
        for feed in active_feeds:
            feed_id, user_id, category_id, name, url, category = (
                feed["id"],
                feed["user_id"],
                feed["category_id"],
                feed["name"],
                feed["url"],
                feed["category"],
            )
            logging.info("Processing feed: '%s' for category: '%s'", name, category)
            tasks.append(
                parse_and_store_rss_feed(
                    feed_id,
                    url,
                    category,
                    source_name=name,
                    user_id=user_id,
                    category_id=category_id,
                )
            )

        await asyncio.gather(*tasks)

    finally:
        await database.release_db_connection(conn)
        end_time = datetime.now(IST)
        logging.info("Feed update completed at %s", end_time)


# ===== OLD SCHEDULING FUNCTIONS (DEPRECATED - Kept for reference/rollback) =====
# async def schedule_all_feeds():
#     """Schedule individual jobs for each active feed based on their polling_interval"""
#     conn = await get_db_connection()
#
#     try:
#         active_feeds = await conn.fetch('SELECT id, name, url, category, polling_interval FROM feeds WHERE "isActive" = true')
#
#         for feed in active_feeds:
#             feed_id = feed['id']
#             name = feed['name']
#             url = feed['url']
#             category = feed['category']
#             polling_interval = feed['polling_interval'] or 1  # Default to 1 minute if None
#
#             # Create unique job ID for this feed
#             job_id = f"feed_{feed_id}"
#
#             # Remove existing job if it exists
#             if scheduler.get_job(job_id):
#                 scheduler.remove_job(job_id)
#
#             # Schedule the feed with its custom interval
#             scheduler.add_job(
#                 fetch_single_feed,
#                 'interval',
#                 minutes=polling_interval,
#                 args=[feed_id, name, url, category],
#                 id=job_id,
#                 max_instances=1,
#                 coalesce=True,
#                 misfire_grace_time=300
#             )
#
#             logging.info(f"Scheduled feed '{name}' (ID: {feed_id}) with {polling_interval} minute interval")
#
#     finally:
#         await database.release_db_connection(conn)


async def get_total_articles_count(
    user_id: int,
    category: str = None,
    days: int | None = 2,
    starred_only: bool = False,
    search_query: str = None,
    feed_url: str = None,
    view: str = "standard",
):
    """Get total count of articles for pagination."""
    conn = await get_db_connection()

    try:
        query = [
            "SELECT COUNT(*) as total",
            "FROM articles a",
            'JOIN feeds f ON a.feed_id = f.id AND f."isActive" = true',
        ]
        params = [user_id]

        if view == "ai":
            query.append(
                "JOIN article_ai_matches aam ON aam.article_id = a.id AND aam.user_id = $1"
            )

        query.append(
            "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1"
        )
        query.append("WHERE a.user_id = $1")

        if days is not None:
            params.append(datetime.now(IST) - timedelta(days=days))
            query.append(f"AND a.published_datetime >= ${len(params)}")

        if category:
            params.append(category)
            query.append(f"AND a.category = ${len(params)}")

        if feed_url:
            params.append(feed_url)
            query.append(f"AND f.url = ${len(params)}")

        if search_query:
            params.append(f"%{search_query}%")
            query.append(
                f"AND (a.title ILIKE ${len(params)} OR a.description ILIKE ${len(params)} OR a.content ILIKE ${len(params)})"
            )

        if starred_only:
            query.append("AND COALESCE(uas.is_saved, false) = true")

        result = await conn.fetchrow("\n".join(query), *params)
        return result["total"] if result else 0
    finally:
        await database.release_db_connection(conn)


async def get_user_timezone(user_id: int):
    """Get the authenticated user's preferred timezone."""
    conn = await get_db_connection()
    try:
        timezone_str = await conn.fetchval(
            "SELECT timezone FROM user_preferences WHERE user_id = $1",
            user_id,
        )
        return pytz.timezone(normalize_timezone(timezone_str)) if timezone_str else IST
    except pytz.UnknownTimeZoneError:
        return IST
    finally:
        await database.release_db_connection(conn)


async def convert_article_timezone(article: dict, target_tz):
    """Convert article's published datetime to target timezone and update published string."""
    if article.get("published_datetime"):
        try:
            # Parse the datetime (should be in UTC from database)
            pub_dt = datetime.fromisoformat(
                article["published_datetime"].replace("Z", "+00:00")
            )

            # Convert to target timezone
            pub_dt_converted = pub_dt.astimezone(target_tz)

            # Update the published_datetime ISO string
            article["published_datetime"] = pub_dt_converted.isoformat()

            # Update the human-readable published string
            now = datetime.now(target_tz)
            yesterday = now - timedelta(days=1)
            tz_abbr = pub_dt_converted.strftime("%Z")

            if pub_dt_converted.date() == now.date():
                article["published"] = (
                    pub_dt_converted.strftime("Today at %I:%M %p") + f" ({tz_abbr})"
                )
            elif pub_dt_converted.date() == yesterday.date():
                article["published"] = (
                    pub_dt_converted.strftime("Yesterday at %I:%M %p") + f" ({tz_abbr})"
                )
            else:
                article["published"] = (
                    pub_dt_converted.strftime("%b %d, %Y - %I:%M %p") + f" ({tz_abbr})"
                )
        except Exception as e:
            logging.warning(f"Error converting timezone for article: {e}")

    return article


async def get_articles_for_category_db(
    user_id: int,
    category: str,
    days: int | None = 2,
    starred_only: bool = False,
    limit: int = None,
    offset: int = None,
    target_tz=None,
    view: str = "standard",
):
    conn = await get_db_connection()

    query = [
        "SELECT a.id, a.title, a.link, a.description, a.thumbnail, a.published, a.published_datetime, a.category, a.content, a.source, a.story_group_id, COALESCE(uas.is_saved, false) AS starred",
        "FROM articles a",
        'JOIN feeds f ON a.feed_id = f.id AND f."isActive" = true',
        "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1",
    ]
    params = [user_id, category]

    if view == "ai":
        query.append(
            "JOIN article_ai_matches aam ON aam.article_id = a.id AND aam.user_id = $1"
        )

    query.append("WHERE a.user_id = $1 AND a.category = $2")

    if days is not None:
        params.append(datetime.now(IST) - timedelta(days=days))
        query.append(f"AND a.published_datetime >= ${len(params)}")

    if starred_only:
        query.append("AND COALESCE(uas.is_saved, false) = true")

    query.append("ORDER BY a.published_datetime DESC")

    if limit is not None:
        params.append(limit)
        query.append(f"LIMIT ${len(params)}")
        if offset is not None:
            params.append(offset)
            query.append(f"OFFSET ${len(params)}")

    rows = await conn.fetch("\n".join(query), *params)

    articles = []
    for row in rows:
        article = {
            "title": row["title"],
            "link": row["link"],
            "description": row["description"],
            "thumbnail": row["thumbnail"],
            "published": row["published"],
            "published_datetime": row["published_datetime"].isoformat()
            if row["published_datetime"]
            else None,
            "category": row["category"],
            "content": row["content"],
            "source": row["source"] or "Unknown",
            "story_group_id": str(row["story_group_id"]) if row["story_group_id"] else None,
            "starred": row["starred"],
        }
        if target_tz:
            article = await convert_article_timezone(article, target_tz)
        articles.append(article)

    await database.release_db_connection(conn)
    return articles


async def get_all_articles_paginated(
    user_id: int,
    days: int | None = 2,
    starred_only: bool = False,
    limit: int = 100,
    offset: int = 0,
    category: str = None,
    feed_url: str = None,
    target_tz=None,
    view: str = "standard",
):
    """Get articles across all categories with pagination."""
    conn = await get_db_connection()

    try:
        query = [
            "SELECT a.id, a.title, a.link, a.description, a.thumbnail, a.published, a.published_datetime, a.category, a.content, a.source, a.story_group_id, COALESCE(uas.is_saved, false) AS starred",
            "FROM articles a",
            'JOIN feeds f ON a.feed_id = f.id AND f."isActive" = true',
            "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1",
        ]
        params = [user_id]

        if view == "ai":
            query.append(
                "JOIN article_ai_matches aam ON aam.article_id = a.id AND aam.user_id = $1"
            )

        query.append("WHERE a.user_id = $1")

        if days is not None:
            params.append(datetime.now(IST) - timedelta(days=days))
            query.append(f"AND a.published_datetime >= ${len(params)}")

        if category:
            params.append(category)
            query.append(f"AND a.category = ${len(params)}")

        if feed_url:
            params.append(feed_url)
            query.append(f"AND f.url = ${len(params)}")

        if starred_only:
            query.append("AND COALESCE(uas.is_saved, false) = true")

        query.append("ORDER BY a.published_datetime DESC")
        params.extend([limit, offset])
        query.append(f"LIMIT ${len(params) - 1} OFFSET ${len(params)}")

        rows = await conn.fetch("\n".join(query), *params)
        articles = []
        for row in rows:
            article = {
                "title": row["title"],
                "link": row["link"],
                "description": row["description"],
                "thumbnail": row["thumbnail"],
                "published": row["published"],
                "published_datetime": row["published_datetime"].isoformat()
                if row["published_datetime"]
                else None,
                "category": row["category"],
                "content": row["content"],
                "source": row["source"] or "Unknown",
                "story_group_id": str(row["story_group_id"]) if row["story_group_id"] else None,
                "starred": row["starred"],
            }
            if target_tz:
                article = await convert_article_timezone(article, target_tz)
            articles.append(article)

        return articles
    finally:
        await database.release_db_connection(conn)


async def get_articles_by_ids_ordered(
    user_id: int, article_ids: list[int], target_tz=None
) -> list[dict]:
    """Fetch articles by id, preserving the given order (used by For-you ranking)."""
    if not article_ids:
        return []
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            """
            SELECT a.id, a.title, a.link, a.description, a.thumbnail, a.published, a.published_datetime, a.category, a.content, a.source, a.story_group_id, COALESCE(uas.is_saved, false) AS starred
            FROM articles a
            JOIN feeds f ON a.feed_id = f.id AND f."isActive" = true
            LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1
            WHERE a.user_id = $1 AND a.id = ANY($2)
            """,
            user_id,
            article_ids,
        )
        by_id = {}
        for row in rows:
            article = {
                "id": row["id"],
                "title": row["title"],
                "link": row["link"],
                "description": row["description"],
                "thumbnail": row["thumbnail"],
                "published": row["published"],
                "published_datetime": row["published_datetime"].isoformat()
                if row["published_datetime"]
                else None,
                "category": row["category"],
                "content": row["content"],
                "source": row["source"] or "Unknown",
                "story_group_id": str(row["story_group_id"]) if row["story_group_id"] else None,
                "starred": row["starred"],
            }
            if target_tz:
                article = await convert_article_timezone(article, target_tz)
            by_id[row["id"]] = article
        return [by_id[article_id] for article_id in article_ids if article_id in by_id]
    finally:
        await database.release_db_connection(conn)


async def cleanup_old_articles():
    """
    Clean up old articles based on the retention policy of each feed.
    """
    logging.info("Starting scheduled cleanup of old articles.")
    conn = await get_db_connection()
    try:
        feeds = await conn.fetch("SELECT id, retention_days FROM feeds")

        for feed in feeds:
            retention_days = (
                feed["retention_days"]
                if feed["retention_days"] is not None
                else Config.DEFAULT_ARTICLE_RETENTION_DAYS
            )

            if retention_days > 0:  # A value of 0 or less could mean 'keep forever'
                cutoff_date = datetime.now(IST) - timedelta(days=retention_days)

                result = await conn.execute(
                    "DELETE FROM articles WHERE feed_id = $1 AND published_datetime < $2",
                    feed["id"],
                    cutoff_date,
                )
                deleted_count = int(result.split(" ")[1])
                if deleted_count > 0:
                    logging.info(
                        f"Deleted {deleted_count} old articles for feed ID {feed['id']} (older than {retention_days} days)."
                    )

    except Exception as e:
        logging.exception("Error during scheduled article cleanup: %s", e)
    finally:
        await database.release_db_connection(conn)
        logging.info("Finished scheduled cleanup of old articles.")


async def enqueue_due_feeds():
    """
    Batch scheduler job: Query for feeds due for refresh and enqueue them to Redis queue.
    This replaces the per-feed scheduling approach with a scalable batch model.
    Runs every 1 minute.
    """
    global feed_queue

    if not feed_queue:
        logging.warning("Feed queue not initialized, skipping enqueue")
        return

    try:
        logging.debug("Checking for due feeds...")
        conn = await database.get_db_connection()

        # Query for feeds that are due for refresh
        due_feeds = await conn.fetch("""
            SELECT id, name, url, category, polling_interval, etag_header, last_modified_header, fetch_full_content
            FROM feeds
            WHERE "isActive" = true 
            AND next_check_at <= NOW()
            ORDER BY next_check_at ASC
            LIMIT 100
        """)

        if not due_feeds:
            logging.debug("No feeds due for refresh")
            await database.release_db_connection(conn)
            return

        logging.info(f"Found {len(due_feeds)} feeds due for refresh")

        # Import worker function
        from backend.worker import process_feed_job

        # Enqueue each due feed
        for feed in due_feeds:
            feed_id = feed["id"]
            name = feed["name"]
            url = feed["url"]
            category = feed["category"]
            polling_interval = feed["polling_interval"] or 60
            etag = feed["etag_header"]
            last_modified = feed["last_modified_header"]
            fetch_full_content = feed["fetch_full_content"] or False

            # Enqueue job to Redis
            job = feed_queue.enqueue(
                process_feed_job,
                feed_id=feed_id,
                name=name,
                url=url,
                category=category,
                polling_interval=polling_interval,
                etag=etag,
                last_modified=last_modified,
                fetch_full_content=fetch_full_content,
                job_timeout="10m",  # 10 minute timeout per feed
                job_id=f"feed_{feed_id}_{int(datetime.now().timestamp())}",  # Unique job ID
                failure_ttl=86400,  # Keep failed jobs for 24 hours
            )

            # Immediately update next_check_at to prevent duplicate queueing
            next_check = datetime.now(IST) + timedelta(minutes=polling_interval)
            await conn.execute(
                "UPDATE feeds SET next_check_at = $1 WHERE id = $2", next_check, feed_id
            )

            logging.debug(f"Enqueued feed {name} (ID: {feed_id}), job ID: {job.id}")

        await database.release_db_connection(conn)
        logging.info(f"Successfully enqueued {len(due_feeds)} feeds")

    except Exception as e:
        logging.exception(f"Error in enqueue_due_feeds: {e}")


scheduler = AsyncIOScheduler(timezone=IST)

# Global Redis client for search index
redis_client = None

# RQ Redis connection and queue for feed processing
rq_redis = None
feed_queue = None


@app.on_event("startup")
async def startup_event():
    global redis_client, rq_redis, feed_queue

    # Initialize Redis client for caching
    redis_client = aioredis.from_url(
        f"redis://{Config.REDIS_HOST}:{Config.REDIS_PORT}/{Config.REDIS_DB}",
        encoding="utf-8",
        decode_responses=True,
    )

    # Initialize FastAPI Cache with Redis backend
    FastAPICache.init(RedisBackend(redis_client), prefix="fastapi-cache")

    # Initialize RQ Redis connection for job queue
    rq_redis = Redis(
        host=Config.REDIS_HOST,
        port=Config.REDIS_PORT,
        db=Config.REDIS_DB,
        decode_responses=False,  # RQ handles encoding
    )
    feed_queue = Queue("feed-queue", connection=rq_redis)
    logging.info(f"RQ feed queue initialized: {len(feed_queue)} jobs pending")

    # Initialize database connection pool
    await database.init_db_pool()
    await init_db()

    # Build initial search index
    asyncio.create_task(build_search_index())

    # ===== DISABLED: Go scheduler now handles feed enqueuing =====
    # Single batch scheduler job runs every minute to enqueue due feeds
    # scheduler.add_job(enqueue_due_feeds, 'interval', minutes=1, id='batch_feed_scheduler')
    # logging.info("Batch feed scheduler initialized (runs every 1 minute)")
    # asyncio.create_task(enqueue_due_feeds())  # Trigger initial feed enqueue
    logging.info("Feed scheduling is now handled by Go scheduler service")

    # Other scheduled jobs (kept in Python)
    scheduler.add_job(cleanup_old_articles, "cron", hour=0)  # Run daily at midnight
    scheduler.add_job(
        build_search_index, "interval", minutes=5
    )  # Update search index every 5 minutes

    async def refresh_trending_job():
        conn = await get_db_connection()
        try:
            await trending.refresh_all_trending(conn)
        finally:
            await database.release_db_connection(conn)

    scheduler.add_job(
        refresh_trending_job, "interval", minutes=60
    )  # Trending topics hourly
    for job_id, job in (
        ("reports", report_scheduler.run_due),
        ("backups", backup_schedule.run_due),
        ("newsletters", newsletters.run_due),
    ):
        scheduler.add_job(
            job,
            "interval",
            minutes=1,
            id=f"{job_id}_tick",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=60,
        )
    scheduler.start()

    # First trending pass in the background so the strip has data after startup
    asyncio.create_task(refresh_trending_job())


@app.on_event("shutdown")
async def shutdown_event():
    global redis_client, rq_redis
    if redis_client:
        await redis_client.close()
    if rq_redis:
        rq_redis.close()
    # Close database pool
    await database.close_db_pool()


# --- Queue Monitoring Endpoint ---
@app.get("/api/queue/status")
async def get_queue_status():
    """Monitor RQ job queue status for debugging and health checks."""
    global feed_queue

    if not feed_queue:
        return JSONResponse(status_code=503, content={"error": "Queue not initialized"})

    try:
        from rq import Worker
        from rq.registry import (
            StartedJobRegistry,
            FinishedJobRegistry,
            FailedJobRegistry,
            ScheduledJobRegistry,
        )

        # Get queue stats
        queued_count = len(feed_queue)

        # Get worker count
        workers = Worker.all(connection=rq_redis)
        # Filter for active workers (check state instead of stopped attribute)
        active_workers = [w for w in workers if w.state in ["busy", "idle"]]

        # Get job registries
        started_registry = StartedJobRegistry("feed-queue", connection=rq_redis)
        finished_registry = FinishedJobRegistry("feed-queue", connection=rq_redis)
        failed_registry = FailedJobRegistry("feed-queue", connection=rq_redis)
        scheduled_registry = ScheduledJobRegistry("feed-queue", connection=rq_redis)

        # Get next feeds due for refresh
        conn = await database.get_db_connection()
        next_due_feeds = await conn.fetch("""
            SELECT id, name, next_check_at
            FROM feeds
            WHERE "isActive" = true AND next_check_at <= NOW() + INTERVAL '5 minutes'
            ORDER BY next_check_at ASC
            LIMIT 10
        """)
        await database.release_db_connection(conn)

        return {
            "queue": {
                "queued_jobs": queued_count,
                "started_jobs": len(started_registry),
                "finished_jobs": len(finished_registry),
                "failed_jobs": len(failed_registry),
                "scheduled_jobs": len(scheduled_registry),
            },
            "workers": {
                "total": len(workers),
                "active": len(active_workers),
                "worker_names": [w.name for w in active_workers],
            },
            "next_due_feeds": [
                {
                    "id": f["id"],
                    "name": f["name"],
                    "next_check_at": f["next_check_at"].isoformat()
                    if f["next_check_at"]
                    else None,
                }
                for f in next_due_feeds
            ],
            "status": "healthy" if len(active_workers) > 0 else "warning",
        }

    except Exception as e:
        logging.exception(f"Error getting queue status: {e}")
        return JSONResponse(status_code=500, content={"error": str(e)})


# --- Search Index Functions ---
async def build_search_index():
    """Legacy no-op: global Redis search index is disabled for user isolation."""
    logging.debug(
        "Skipping global search index rebuild; search now queries per-user data directly"
    )

# Fuzzy-search policy constants live in filter_rules so the external API can
# import them without pulling in the full app import chain.
from backend.filter_rules import FUZZY_DISTANCE, FUZZY_TRIGGER_RESULTS  # noqa: E402


async def search_articles_with_fuzzy(
    user_id: int,
    query: str,
    category: str = None,
    feed_url: str = None,
    days: int | None = 30,
    score_threshold: float = None,
) -> tuple[list, bool, int]:
    """
    Search user-owned articles, returning (results, fuzzy_used, exact_count).

    Uses the pg_search bm25 index (stemmed, relevance-ranked) when available;
    falls back to ILIKE substring matching otherwise. When the exact pg_search
    query yields fewer than FUZZY_TRIGGER_RESULTS rows and the query has loose
    bare tokens, the loose tokens are retried once at edit-distance 1 via
    paradedb.fuzzy_term and non-duplicate close matches are appended after the
    exact hits. fuzzy_used is True only when that retry contributed rows;
    exact_count is the number of hits before the retry.
    """
    conn = await get_db_connection()

    try:
        pg_search = await database.pg_search_available()
        pg_dsl = None
        compile_rule = parse_rule_lenient = RuleSyntaxError = None
        if pg_search:
            from backend.filter_rules import (
                RuleSyntaxError,
                _split_search_query,
                compile_rule,
                parse_rule_lenient,
            )

            try:
                pg_dsl = compile_rule(query).dsl
            except (RuleSyntaxError, ValueError):
                pg_dsl = parse_rule_lenient(query)

        sql = [
            "SELECT a.id, a.title, a.link, a.description, a.thumbnail, a.published, a.published_datetime, a.category, a.source, a.story_group_id, COALESCE(uas.is_saved, false) AS starred",
            "FROM articles a",
            'JOIN feeds f ON a.feed_id = f.id AND f."isActive" = true',
            "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1",
            "WHERE a.user_id = $1",
        ]
        if pg_dsl:
            sql[0] += ", paradedb.score(a.id) AS relevance"

        params = [user_id]
        if days is not None:
            params.append(datetime.now(IST) - timedelta(days=days))
            sql.append(f"AND a.published_datetime >= ${len(params)}")

        if pg_dsl:
            params.append(pg_dsl)
            sql.append(f"AND a @@@ ${len(params)}::varchar")
        else:
            params.append(f"%{query}%")
            search_param = len(params)
            sql.append(
                f"AND (a.title ILIKE ${search_param} OR a.description ILIKE ${search_param} OR a.content ILIKE ${search_param} OR a.source ILIKE ${search_param})"
            )

        if category:
            params.append(category)
            sql.append(f"AND a.category = ${len(params)}")

        if feed_url:
            params.append(feed_url)
            sql.append(f"AND f.url = ${len(params)}")

        if pg_dsl:
            sql.append("ORDER BY paradedb.score(a.id) DESC LIMIT 200")
        else:
            sql.append("ORDER BY a.published_datetime DESC LIMIT 200")
        rows = await conn.fetch("\n".join(sql), *params)

        fuzzy_used = False
        exact_count = len(rows)
        if pg_dsl and len(rows) < FUZZY_TRIGGER_RESULTS:
            loose_tokens, residual_text = _split_search_query(query)
            residual_dsl = None
            if residual_text.strip():
                try:
                    residual_dsl = compile_rule(residual_text).dsl
                except (RuleSyntaxError, ValueError):
                    residual_dsl = "!"  # unparseable residual: skip fuzzy entirely
            if loose_tokens and residual_dsl != "!":
                fuzzy_sql = [
                    "SELECT a.id, a.title, a.link, a.description, a.thumbnail, a.published, a.published_datetime, a.category, a.source, a.story_group_id, COALESCE(uas.is_saved, false) AS starred, paradedb.score(a.id) AS relevance",
                    "FROM articles a",
                    'JOIN feeds f ON a.feed_id = f.id AND f."isActive" = true',
                    "LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $1",
                    "WHERE a.user_id = $1",
                ]
                fuzzy_params = [user_id]
                if days is not None:
                    fuzzy_params.append(datetime.now(IST) - timedelta(days=days))
                    fuzzy_sql.append(f"AND a.published_datetime >= ${len(fuzzy_params)}")
                if residual_dsl:
                    fuzzy_params.append(residual_dsl)
                    fuzzy_sql.append(f"AND a @@@ ${len(fuzzy_params)}::varchar")
                for token in loose_tokens:
                    fuzzy_params.append(token)
                    p = len(fuzzy_params)
                    fuzzy_sql.append(
                        f"AND (a.id @@@ paradedb.fuzzy_term('title', ${p}, distance => {FUZZY_DISTANCE})"
                        f" OR a.id @@@ paradedb.fuzzy_term('description', ${p}, distance => {FUZZY_DISTANCE}))"
                    )
                if category:
                    fuzzy_params.append(category)
                    fuzzy_sql.append(f"AND a.category = ${len(fuzzy_params)}")
                if feed_url:
                    fuzzy_params.append(feed_url)
                    fuzzy_sql.append(f"AND f.url = ${len(fuzzy_params)}")
                fuzzy_sql.append("ORDER BY paradedb.score(a.id) DESC LIMIT 200")
                try:
                    fuzzy_rows = await conn.fetch("\n".join(fuzzy_sql), *fuzzy_params)
                except Exception:
                    logging.exception("Fuzzy search retry failed")
                    fuzzy_rows = []
                exact_ids = {row["id"] for row in rows}
                merged = [row for row in fuzzy_rows if row["id"] not in exact_ids]
                if merged:
                    fuzzy_used = True
                    rows = list(rows) + merged

        results = [
            {
                "title": row["title"],
                "link": row["link"],
                "description": row["description"],
                "thumbnail": row["thumbnail"],
                "published": row["published"],
                "published_datetime": row["published_datetime"].isoformat()
                if row["published_datetime"]
                else None,
                "category": row["category"],
                "source": row["source"],
                "starred": row["starred"],
                "story_group_id": str(row["story_group_id"])
                if row["story_group_id"]
                else None,
                "search_score": row.get("relevance"),
            }
            for row in rows
        ]
        return results, fuzzy_used, exact_count
    finally:
        await database.release_db_connection(conn)


async def search_articles(
    user_id: int,
    query: str,
    category: str = None,
    feed_url: str = None,
    days: int | None = 30,
    score_threshold: float = None,
) -> list:
    """Search user-owned articles; see search_articles_with_fuzzy."""
    results, _fuzzy_used, _exact_count = await search_articles_with_fuzzy(
        user_id,
        query,
        category=category,
        feed_url=feed_url,
        days=days,
        score_threshold=score_threshold,
    )
    return results


async def parse_rss_feed(rss_url: str, source_name: str = "Unknown"):
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    async with httpx.AsyncClient() as client:
        response = await client.get(rss_url, headers=headers, timeout=10)
        response.raise_for_status()
    feed = feedparser.parse(response.content)
    items = []
    for entry in feed.entries:
        title = getattr(entry, "title", "Untitled")
        link = getattr(entry, "link", "#")
        description = getattr(entry, "summary", "No description available.")
        thumbnail_url = None
        if "media_thumbnail" in entry:
            thumbnail_url = entry.media_thumbnail[0].get("url")
        elif "media_content" in entry:
            thumbnail_url = entry.media_content[0].get("url")
        if not thumbnail_url and "<img" in description:
            start = description.find("<img")
            src_start = description.find('src="', start) + 5
            src_end = description.find('"', src_start)
            if src_start > 4 and src_end > src_start:
                thumbnail_url = description[src_start:src_end]
        if not thumbnail_url:
            thumbnail_url = DEFAULT_THUMBNAIL
        raw_published = getattr(entry, "published", "No date")
        published = format_datetime(raw_published, source_name)
        items.append(
            {
                "title": title,
                "link": link,
                "description": description,
                "thumbnail": thumbnail_url,
                "published": published,
            }
        )
    return items


@app.get("/api/feeds/config")
async def get_feeds_config(request: Request):
    """Get the current feed configuration from the database with unread counts, ordered by priority."""
    user = require_request_user(request)

    # Check cache first
    cache_key = cache.generate_cache_key("feeds_config", user_id=user["id"])
    cached_result = cache.get_from_cache(cache_key)
    if cached_result is not None:
        return cached_result

    conn = await get_db_connection()

    # Get threshold for last 7 days
    threshold = datetime.now(IST) - timedelta(days=7)

    ordered_categories_rows = await conn.fetch(
        "SELECT name FROM categories WHERE user_id = $1 ORDER BY priority",
        user["id"],
    )
    ordered_categories = [row["name"] for row in ordered_categories_rows]

    all_feeds_rows = await conn.fetch(
        'SELECT id, name, url, category, "isActive", priority, retention_days, polling_interval, fetch_full_content FROM feeds WHERE user_id = $1',
        user["id"],
    )

    feeds_by_category = {}
    for row in all_feeds_rows:
        category = row["category"]
        feed_id = row["id"]

        # Get unread count for this feed using feed_id (works for all articles)
        unread_count = await conn.fetchval(
            """
            SELECT COUNT(*) 
            FROM articles a
            LEFT JOIN user_article_state uas
                ON a.id = uas.article_id AND uas.user_id = $3
            WHERE a.feed_id = $1
            AND a.user_id = $3
            AND a.published_datetime > $2
            AND (uas.is_read IS NULL OR uas.is_read = false)
            """,
            feed_id,
            threshold,
            user["id"],
        )

        if category not in feeds_by_category:
            feeds_by_category[category] = []
        feeds_by_category[category].append(
            {
                "id": row["id"],
                "name": row["name"],
                "url": row["url"],
                "isActive": row["isActive"],
                "priority": row["priority"],
                "retention_days": row["retention_days"],
                "polling_interval": row["polling_interval"],
                "fetch_full_content": row["fetch_full_content"],
                "unread_count": unread_count,
            }
        )

        logging.info(f"[Feeds] {row['name']}: unread={unread_count}")

    for category in feeds_by_category:
        feeds_by_category[category].sort(key=lambda x: x["priority"])

    feeds_config = {}
    for category_name in ordered_categories:
        # Include all categories, even if they have no feeds
        feeds_config[category_name] = feeds_by_category.get(category_name, [])

    await database.release_db_connection(conn)

    result = JSONResponse(content=feeds_config)
    cache.set_in_cache(cache_key, result)
    return result


@app.post("/api/feeds/config")
async def update_feeds_config(request: Request):
    """Update the isActive status of feeds in the database."""
    try:
        user = require_request_user(request)
        body = await request.json()

        if not isinstance(body, dict):
            return JSONResponse(
                {"error": "Invalid configuration format"}, status_code=400
            )

        conn = await get_db_connection()

        try:
            updates = []
            for category, feeds_list in body.items():
                for feed in feeds_list:
                    updates.append((feed.get("isActive", True), feed.get("id")))

            await conn.executemany(
                'UPDATE feeds SET "isActive" = $1 WHERE id = $2 AND user_id = $3',
                [(is_active, feed_id, user["id"]) for is_active, feed_id in updates],
            )

            # Invalidate feed caches after config update
            cache.invalidate_feeds_cache(user["id"])

            return JSONResponse({"message": "Feed configuration updated successfully"})

        except Exception as e:
            logging.exception("Error updating feed configuration in DB: %s", str(e))
            return JSONResponse(
                {"error": "Failed to update configuration in database"}, status_code=500
            )
        finally:
            await database.release_db_connection(conn)

    except Exception as e:
        logging.exception(
            "Error processing request for feed configuration update: %s", str(e)
        )
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/feeds")
async def feeds(
    request: Request,
    days: int | None = Query(
        None, description="Number of days back to fetch articles for.", ge=1, le=3650
    ),
    q: str = Query(None, description="Search query for articles"),
    category: str = Query(None, description="Category filter for search"),
    feed_url: str = Query(None, description="Feed URL to filter by specific feed"),
    starred_only: bool = Query(
        False, description="Filter to show only starred articles"
    ),
    limit: int = Query(
        None, description="Number of articles to return (for pagination)", ge=1, le=500
    ),
    offset: int = Query(
        None, description="Number of articles to skip (for pagination)", ge=0
    ),
    view: str = Query(
        "standard", description="View type: 'standard' or 'ai' for AI-filtered articles"
    ),
    sort: str = Query(
        "latest",
        description="Article ordering: 'latest' (newest first, default) or 'for_you' (personalized ranking with reasons)",
    ),
):
    """
    Get feeds with optional search, starred filter, AI filtering, and pagination functionality.

    - If `q` is provided, performs a search (global or category-specific)
    - If `q` and `category` are provided, searches within that category only
    - If `starred_only` is true, filters to show only starred articles
    - If `view` is 'ai', shows only AI-filtered articles (requires category with AI enabled)
    - If `limit` and `offset` are provided, returns paginated results with metadata
    - If neither is provided, returns standard feed view grouped by category
    """
    user = require_request_user(request)
    effective_days = days if days is not None else (None if feed_url else 10)
    sort_mode = sort if sort in ("latest", "for_you") else "latest"

    # Check cache first
    cache_key = cache.generate_cache_key(
        "feeds",
        user_id=user["id"],
        days=effective_days,
        q=q,
        category=category,
        feed_url=feed_url,
        starred_only=starred_only,
        limit=limit,
        offset=offset,
        view=view,
        sort=sort_mode,
    )
    cached_result = cache.get_from_cache(cache_key)
    if cached_result is not None:
        return cached_result

    # Get user's timezone preference
    user_tz = await get_user_timezone(user["id"])

    # Paginated mode - returns flat list with metadata
    if limit is not None:
        offset = offset or 0
        for_you_active = (
            sort_mode == "for_you" and not q and not starred_only and view == "standard"
        )

        # Get paginated articles (skipped for For you — it fetches its own ranked page)
        articles = None
        if not for_you_active:
            articles = await get_all_articles_paginated(
                user["id"],
                days=effective_days,
                starred_only=starred_only,
                limit=limit,
                offset=offset,
                category=category,
                feed_url=feed_url,
                target_tz=user_tz,
                view=view,
            )

        # Personalized ranking (For you): rank first, then fetch the page's
        # rows preserving score order. Search/starred/AI views keep default behavior.
        if q:
            search_results, fuzzy_used, exact_count = await search_articles_with_fuzzy(
                user["id"], q, category=category, feed_url=feed_url, days=effective_days
            )
            if starred_only:
                search_results = [
                    article
                    for article in search_results
                    if article.get("starred", False)
                ]

            # Paginate search results
            articles = search_results[offset : offset + limit]
            total_count = len(search_results)
        elif for_you_active:
            conn = await get_db_connection()
            try:
                ranked = await ranking.compute_for_you(
                    conn, user["id"], category=category, feed_url=feed_url
                )
            finally:
                await database.release_db_connection(conn)
            total_count = len(ranked)
            reasons_by_id = {article_id: reasons for article_id, _score, reasons in ranked}
            page_ids = [article_id for article_id, _score, _reasons in ranked[offset : offset + limit]]
            articles = await get_articles_by_ids_ordered(user["id"], page_ids, user_tz)
            for article in articles:
                article["reasons"] = reasons_by_id.get(article["id"], [])
        else:
            # Get total count
            total_count = await get_total_articles_count(
                user["id"],
                category=category,
                days=effective_days,
                starred_only=starred_only,
                search_query=q,
                feed_url=feed_url,
                view=view,
            )

        result = JSONResponse(
            content={
                "articles": articles,
                "total": total_count,
                "limit": limit,
                "offset": offset,
                "has_more": (offset + len(articles)) < total_count,
                **(
                    {
                        "fuzzy_used": fuzzy_used,
                        "fuzzy_only": fuzzy_used and exact_count == 0,
                    }
                    if q
                    else {}
                ),
            }
        )
        cache.set_in_cache(cache_key, result)
        return result

    # Handle search queries (non-paginated)
    if q:
        search_results, _fuzzy_used, _exact_count = await search_articles_with_fuzzy(
            user["id"], q, category=category, feed_url=feed_url, days=effective_days
        )

        # Apply starred filter if requested
        if starred_only:
            search_results = [
                article for article in search_results if article.get("starred", False)
            ]

        if category:
            # Return results for specific category
            result = JSONResponse(
                content=[{"category": category, "feed_items": search_results}]
            )
            cache.set_in_cache(cache_key, result)
            return result
        else:
            # Group results by category for global search
            categories_dict = {}
            for article in search_results:
                cat = article["category"]
                if cat not in categories_dict:
                    categories_dict[cat] = []
                categories_dict[cat].append(article)

            categories_list = [
                {"category": cat, "feed_items": articles}
                for cat, articles in categories_dict.items()
            ]

            result = JSONResponse(content=categories_list)
            cache.set_in_cache(cache_key, result)
            return result

    # Standard feed view (no search, no pagination) - grouped by category
    conn = await get_db_connection()

    try:
        ordered_categories_rows = await conn.fetch(
            "SELECT name FROM categories WHERE user_id = $1 ORDER BY priority",
            user["id"],
        )
        ordered_categories = [row["name"] for row in ordered_categories_rows]

        categories_list = []
        for cat in ordered_categories:
            articles = await get_articles_for_category_db(
                user["id"],
                cat,
                days=effective_days,
                starred_only=starred_only,
                target_tz=user_tz,
                view=view,
            )
            if articles:
                categories_list.append({"category": cat, "feed_items": articles})

        result = JSONResponse(content=categories_list)
        cache.set_in_cache(cache_key, result)
        return result

    finally:
        await database.release_db_connection(conn)


@app.get("/api/discovery/search")
async def discover_feeds(
    request: Request,
    query: str = Query(..., min_length=1, max_length=500),
    mode: str = Query("smart"),
    include_preview: bool = Query(True),
    preview_limit: int = Query(4, ge=1, le=20),
    reddit_limit: int = Query(10, ge=1, le=100),
    feedsearch_info: bool = Query(True),
    feedsearch_favicon: bool = Query(True),
    feedsearch_skip_crawl: bool = Query(False),
):
    user = require_request_user(request)
    try:
        normalized_response = await discovery.run_discovery_search(
            query,
            mode,
            include_preview=include_preview,
            preview_limit=preview_limit,
            reddit_limit=reddit_limit,
            feedsearch_info=feedsearch_info,
            feedsearch_favicon=feedsearch_favicon,
            feedsearch_skip_crawl=feedsearch_skip_crawl,
        )
    except discovery.DiscoveryQueryError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except discovery.DiscoveryServiceError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)

    logging.info(
        "[FeedDiscovery] user_id=%s mode=%s query=%s feeds=%s",
        user["id"],
        normalized_response.get("mode"),
        query.strip()[:120],
        len(normalized_response.get("feeds") or []),
    )

    return JSONResponse(normalized_response)


@app.get("/api/timezones")
async def list_timezones():
    return JSONResponse(
        {
            "default": DEFAULT_TIMEZONE,
            "timezones": build_timezone_options(),
        }
    )


@app.post("/api/article/star")
async def star_article(request: Request):
    """Star or unstar an article."""
    try:
        user = require_request_user(request)
        body = await request.json()
        link = body.get("link", "").strip()
        starred = body.get("starred", False)

        if not link:
            return JSONResponse({"error": "Article link is required"}, status_code=400)

        conn = await get_db_connection()

        try:
            article = await conn.fetchrow(
                "SELECT id, link FROM articles WHERE user_id = $1 AND link = $2",
                user["id"],
                link,
            )
            if not article:
                return JSONResponse({"error": "Article not found"}, status_code=404)

            await upsert_user_article_state(
                conn,
                user_id=user["id"],
                article_id=article["id"],
                article_link=article["link"],
                is_saved=starred,
            )

            # Invalidate feed caches after starring/unstarring
            cache.invalidate_feeds_cache(user["id"])

            return JSONResponse(
                {
                    "message": "Article starred status updated successfully",
                    "link": link,
                    "starred": starred,
                }
            )

        except asyncpg.PostgresError as e:
            logging.exception("Database error updating starred status: %s", str(e))
            return JSONResponse({"error": "Database error"}, status_code=500)
        finally:
            await database.release_db_connection(conn)

    except Exception as e:
        logging.exception("Error updating starred status: %s", str(e))
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/articles/updates")
async def get_articles_updates(
    request: Request,
    since: str = Query(
        ..., description="ISO 8601 timestamp to check for new articles since"
    ),
):
    """
    Get count of new articles published since the provided timestamp.
    This endpoint is NOT cached to provide real-time updates.

    Returns:
        {
            "total": 15,
            "by_category": {
                "Tech": 5,
                "News": 10
            },
            "timestamp": "2025-01-01T12:00:00Z"
        }
    """
    try:
        user = require_request_user(request)
        # Parse the timestamp
        since_dt = datetime.fromisoformat(since.replace("Z", "+00:00"))
        logging.info(f"[Updates] Checking for articles since: {since_dt}")

        conn = await get_db_connection()

        try:
            # Get total count of new articles
            total_count = await conn.fetchval(
                "SELECT COUNT(*) FROM articles WHERE user_id = $1 AND published_datetime > $2",
                user["id"],
                since_dt,
            )

            logging.info(f"[Updates] Found {total_count} new articles")

            # Get count by category
            category_rows = await conn.fetch(
                """
                SELECT category, COUNT(*) as count 
                FROM articles 
                WHERE user_id = $1 AND published_datetime > $2
                GROUP BY category
                ORDER BY category
                """,
                user["id"],
                since_dt,
            )

            by_category = {row["category"]: row["count"] for row in category_rows}

            response_data = {
                "total": total_count,
                "by_category": by_category,
                "timestamp": datetime.now(pytz.utc).isoformat(),
            }

            logging.debug(f"[Updates] Response: {response_data}")

            return JSONResponse(content=response_data)

        finally:
            await database.release_db_connection(conn)

    except ValueError as e:
        logging.error(f"Invalid timestamp format: {e}")
        return JSONResponse(
            {"error": "Invalid timestamp format. Use ISO 8601 format."}, status_code=400
        )
    except Exception as e:
        logging.exception(f"Error fetching article updates: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/articles/statuses")
async def get_articles_statuses(request: Request):
    """Fetch read status for a list of article links."""
    try:
        user = require_request_user(request)
        body = await request.json()
        links = body.get("links", [])

        if not links:
            return JSONResponse({})

        conn = await get_db_connection()

        try:
            # Fetch read statuses for the provided links
            rows = await conn.fetch(
                "SELECT article_link, is_read FROM user_article_state WHERE user_id = $1 AND article_link = ANY($2)",
                user["id"],
                links,
            )

            # Build a dictionary of link -> is_read
            statuses = {row["article_link"]: row["is_read"] for row in rows}

            return JSONResponse(statuses)

        except asyncpg.PostgresError as e:
            logging.exception("Database error fetching article statuses: %s", str(e))
            return JSONResponse({"error": "Database error"}, status_code=500)
        finally:
            await database.release_db_connection(conn)

    except Exception as e:
        logging.exception("Error fetching article statuses: %s", str(e))
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/articles/mark-as-read")
async def mark_articles_as_read(request: Request):
    """Mark one or more articles as read."""
    try:
        user = require_request_user(request)
        body = await request.json()
        links = body.get("links", [])
        opened = bool(body.get("opened", False))

        if not links:
            return JSONResponse({"message": "No links provided"}, status_code=400)

        conn = await get_db_connection()

        try:
            # Insert or update read status for each link
            article_rows = await conn.fetch(
                "SELECT id, link FROM articles WHERE user_id = $1 AND link = ANY($2)",
                user["id"],
                links,
            )
            for article in article_rows:
                await upsert_user_article_state(
                    conn,
                    user_id=user["id"],
                    article_id=article["id"],
                    article_link=article["link"],
                    is_read=True,
                    opened=opened,
                )

            cache.invalidate_feeds_cache(user["id"])

            return JSONResponse(
                {
                    "message": f"Marked {len(links)} article(s) as read",
                    "count": len(links),
                }
            )

        except asyncpg.PostgresError as e:
            logging.exception("Database error marking articles as read: %s", str(e))
            return JSONResponse({"error": "Database error"}, status_code=500)
        finally:
            await database.release_db_connection(conn)

    except Exception as e:
        logging.exception("Error marking articles as read: %s", str(e))
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/feed/mark-all-read")
async def mark_feed_articles_as_read(request: Request):
    """Mark all unread articles from a specific feed as read."""
    try:
        user = require_request_user(request)
        body = await request.json()
        feed_url = body.get("feed_url", "").strip()

        if not feed_url:
            return JSONResponse({"message": "Feed URL is required"}, status_code=400)

        conn = await get_db_connection()

        try:
            # Get feed_id from URL
            feed_id = await conn.fetchval(
                "SELECT id FROM feeds WHERE url = $1 AND user_id = $2",
                feed_url,
                user["id"],
            )
            if not feed_id:
                return JSONResponse({"message": "Feed not found"}, status_code=404)

            count = await feed_service.mark_feed_articles_read_for_user(
                conn, user["id"], feed_id
            )

            # Invalidate cache
            cache.invalidate_feeds_cache(user["id"])

            logging.info(
                f"[MarkAllRead] Marked {count} articles as read for feed: {feed_url}"
            )

            return JSONResponse(
                {"message": f"Marked {count} article(s) as read", "count": count}
            )

        except asyncpg.PostgresError as e:
            logging.exception(
                "Database error marking feed articles as read: %s", str(e)
            )
            return JSONResponse({"error": "Database error"}, status_code=500)
        finally:
            await database.release_db_connection(conn)

    except Exception as e:
        logging.exception("Error marking feed articles as read: %s", str(e))
        return JSONResponse({"error": str(e)}, status_code=500)


@app.post("/api/add-feed")
async def add_feed(request: Request):
    """Add a custom RSS feed to the database with synchronous initial fetch"""
    try:
        user = require_request_user(request)
        body = await request.json()
        url = body.get("url", "").strip()
        category_name = body.get("category", "").strip()
        name = body.get("name", "").strip()
        retention_days = body.get("retention_days")  # Can be None
        polling_interval = body.get(
            "polling_interval", 60
        )  # Default to 60 minutes (1 hour)
        fetch_full_content = body.get(
            "fetch_full_content", False
        )  # Default to False for fast initial fetch

        conn = await get_db_connection()

        try:
            feed_info = await feed_service.add_feed_for_user(
                conn,
                user["id"],
                url=url,
                category_name=category_name,
                name=name,
                retention_days=retention_days,
                polling_interval=polling_interval,
                fetch_full_content=fetch_full_content,
            )
        except feed_service.FeedValidationError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        except asyncpg.PostgresError as e:
            logging.exception("Database error adding feed: %s", str(e))
            return JSONResponse({"error": "Database error"}, status_code=500)
        finally:
            await database.release_db_connection(conn)

        feed_id = feed_info["feed_id"]

        # Perform synchronous initial fetch (fast - no full-text extraction)
        try:
            fetch_result = await feed_service.run_initial_feed_fetch(
                feed_info, user["id"], fetch_fn=parse_and_store_rss_feed_initial
            )

            # Invalidate feed caches after adding a new feed
            cache.invalidate_feeds_cache(user["id"])

            if fetch_result["fetch_blocked"]:
                # The source blocked only the initial import; the scheduler
                # can retry later, so report a non-fatal status.
                return JSONResponse(
                    {
                        "message": "Feed added but initial fetch was blocked",
                        "category": category_name,
                        "url": url,
                        "feed_id": feed_id,
                        "articles_added": 0,
                        "fetch_blocked": True,
                    }
                )

            articles_added = fetch_result["articles_added"]
            return JSONResponse(
                {
                    "message": f"Feed added successfully with {articles_added} articles",
                    "category": category_name,
                    "url": url,
                    "feed_id": feed_id,
                    "articles_added": articles_added,
                }
            )
        except Exception as e:
            logging.exception("Error during initial feed fetch: %s", str(e))
            return JSONResponse(
                {
                    "error": f"Feed added but initial fetch failed: {str(e)}",
                    "category": category_name,
                    "url": url,
                    "feed_id": feed_id,
                },
                status_code=500,
            )

    except Exception as e:
        logging.exception("Error adding feed: %s", str(e))
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/article-full-text")
async def article_full_text(request: Request, url: str):
    try:
        user = require_request_user(request)
        # Check cache first
        cache_key = cache.generate_cache_key(
            "article_full_text", user_id=user["id"], url=url
        )
        cached_result = cache.get_from_cache(cache_key)
        if cached_result is not None:
            return cached_result

        youtube_only_html = convert_links_to_embeds(url)
        if "youtube-embed-placeholder" in youtube_only_html:
            result = JSONResponse({"content": youtube_only_html})
            cache.set_in_cache(cache_key, result)
            return result

        conn = await get_db_connection()
        content_html = await conn.fetchval(
            "SELECT content FROM articles WHERE user_id = $1 AND link = $2",
            user["id"],
            url,
        )
        await database.release_db_connection(conn)

        if not content_html:
            # Fallback to fetching live if not in DB using readability
            content_html = await extract_article_content_with_readability(url)

        if content_html:
            content_html = convert_links_to_embeds(content_html)
            if "youtube-embed-placeholder" in content_html:
                result = JSONResponse({"content": content_html})
            else:
                # Format the article content for consistent, readable display
                formatted_content = format_article_content(content_html)
                result = JSONResponse({"content": formatted_content})
        else:
            result = JSONResponse({"content": "<p>No content could be extracted.</p>"})

        # Cache the result
        cache.set_in_cache(cache_key, result)
        return result

    except Exception as e:
        logging.exception(f"Error fetching full text for {url}: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.get("/api/article-full-html")
async def article_full_html(url: str):
    """
    Fetch and return raw HTML content of an article using readability.
    This endpoint returns unformatted HTML for direct use.
    """
    try:
        content_html = await extract_article_content_with_readability(url)
        return JSONResponse({"html": content_html})
    except Exception as e:
        logging.exception(f"Error fetching full HTML for {url}: {e}")
        return JSONResponse({"error": str(e)}, status_code=500)


@app.put("/api/feed/{feed_id}")
async def update_feed(feed_id: int, request: Request):
    """Update a feed's details."""
    try:
        user = require_request_user(request)
        body = await request.json()
        name = body.get("name")
        url = body.get("url")
        category = body.get("category")
        priority = body.get("priority")
        retention_days = body.get("retention_days")  # Can be None
        polling_interval = body.get(
            "polling_interval", 60
        )  # Default to 60 minutes (1 hour)
        fetch_full_content = body.get("fetch_full_content", False)

        if not all([name, url, category]):
            raise HTTPException(
                status_code=400, detail="Name, URL, and category are required."
            )

        conn = await get_db_connection()
        try:
            result = await feed_service.update_feed_for_user(
                conn,
                user["id"],
                feed_id,
                name=name,
                url=url,
                category_name=category,
                priority=priority,
                retention_days=retention_days,
                polling_interval=polling_interval,
                fetch_full_content=fetch_full_content,
            )
        finally:
            await database.release_db_connection(conn)

        if result == "UPDATE 0":
            raise HTTPException(status_code=404, detail="Feed not found")

        # The batch scheduler will pick up the feed automatically based on next_check_at
        # No need for APScheduler jobs anymore
        logging.info(
            f"Updated feed '{name}' (ID: {feed_id}) with {polling_interval} minute interval, will be picked up by batch scheduler"
        )

        cache.invalidate_feeds_cache(user["id"])

        return JSONResponse({"message": "Feed updated successfully."})
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error updating feed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/feed/{feed_id}")
async def delete_feed(feed_id: int, request: Request):
    """Delete a feed and its associated articles."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()
        try:
            deleted = await feed_service.delete_feed_for_user(
                conn, user["id"], feed_id
            )
        finally:
            await database.release_db_connection(conn)

        if not deleted:
            raise HTTPException(status_code=404, detail="Feed not found")

        # No need to remove APScheduler jobs anymore - using RQ worker system
        logging.info(f"Deleted feed ID: {feed_id} and its articles")

        # Invalidate feed caches after deleting a feed
        cache.invalidate_feeds_cache(user["id"])

        return JSONResponse(
            {"message": "Feed and associated articles deleted successfully."}
        )
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error deleting feed: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/settings")
async def get_settings(request: Request):
    """Get authenticated user settings."""
    user = require_request_user(request)
    conn = await get_db_connection()
    try:
        row = await conn.fetchrow(
            "SELECT timezone, default_view FROM user_preferences WHERE user_id = $1",
            user["id"],
        )
        settings = {
            "timezone": normalize_timezone(
                row["timezone"] if row else DEFAULT_TIMEZONE
            ),
            "default_view": row["default_view"] if row else "card",
        }
        return JSONResponse(content=settings)
    finally:
        await database.release_db_connection(conn)


@app.put("/api/settings")
async def update_settings(request: Request):
    """Update user settings."""
    try:
        user = require_request_user(request)
        body = await request.json()

        conn = await get_db_connection()
        try:
            existing = await conn.fetchrow(
                "SELECT timezone, default_view FROM user_preferences WHERE user_id = $1",
                user["id"],
            )
            timezone = body.get(
                "timezone",
                normalize_timezone(
                    existing["timezone"] if existing else DEFAULT_TIMEZONE
                ),
            )
            default_view = body.get(
                "default_view", existing["default_view"] if existing else "card"
            )

            try:
                pytz.timezone(timezone)
            except pytz.UnknownTimeZoneError as exc:
                raise HTTPException(
                    status_code=400, detail="Invalid timezone value"
                ) from exc

            if default_view not in {"card", "headline", "column"}:
                raise HTTPException(
                    status_code=400, detail="Invalid default_view value"
                )

            await conn.execute(
                """
                INSERT INTO user_preferences (user_id, timezone, default_view, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (user_id)
                DO UPDATE SET timezone = $2, default_view = $3, updated_at = NOW()
                """,
                user["id"],
                timezone,
                default_view,
            )
            return JSONResponse({"message": "Settings updated successfully"})
        finally:
            await database.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error updating settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/categories")
async def get_categories(request: Request):
    """Get all categories with article counts, ordered by priority."""
    user = require_request_user(request)

    # Check cache first
    cache_key = cache.generate_cache_key("categories", user_id=user["id"])
    cached_result = cache.get_from_cache(cache_key)
    if cached_result is not None:
        return cached_result

    conn = await get_db_connection()
    rows = await conn.fetch(
        "SELECT id, name, priority, is_default, web_push_enabled, telegram_enabled, ai_prompt, ai_enabled FROM categories WHERE user_id = $1 ORDER BY priority",
        user["id"],
    )

    # Get article counts for each category (last 7 days)
    threshold = datetime.now(IST) - timedelta(days=7)

    categories = []
    for row in rows:
        category_name = row["name"]

        # Get total articles count
        total_count = await conn.fetchval(
            "SELECT COUNT(*) FROM articles WHERE user_id = $1 AND category = $2 AND published_datetime > $3",
            user["id"],
            category_name,
            threshold,
        )

        # Get unread articles count (articles not in user_article_status or is_read = false)
        unread_count = await conn.fetchval(
            """
            SELECT COUNT(*) 
            FROM articles a
            LEFT JOIN user_article_state uas
                ON a.id = uas.article_id AND uas.user_id = $3
            WHERE a.user_id = $3
            AND a.category = $1 
            AND a.published_datetime > $2
            AND (uas.is_read IS NULL OR uas.is_read = false)
            """,
            category_name,
            threshold,
            user["id"],
        )

        category_payload = {
            "id": row["id"],
            "name": row["name"],
            "priority": row["priority"],
            "is_default": row["is_default"],
            "web_push_enabled": row["web_push_enabled"],
            "telegram_enabled": row["telegram_enabled"],
            "ai_prompt": row["ai_prompt"],
            "ai_enabled": row["ai_enabled"],
            "unread_count": unread_count,
            "total_count": total_count,
        }

        categories.append(category_payload)

        logging.info(
            f"[Categories] {category_name}: unread={unread_count}, total={total_count}"
        )

    await database.release_db_connection(conn)

    result = JSONResponse(content=categories)
    cache.set_in_cache(cache_key, result)
    return result


@app.put("/api/categories/order")
async def update_category_order(request: Request):
    """Update the priority order of categories."""
    try:
        user = require_request_user(request)
        categories_order = (
            await request.json()
        )  # Expects a list of category IDs in the new order
        conn = await get_db_connection()
        for index, category_id in enumerate(categories_order):
            await conn.execute(
                "UPDATE categories SET priority = $1 WHERE id = $2 AND user_id = $3",
                index,
                category_id,
                user["id"],
            )
        await database.release_db_connection(conn)
        cache.invalidate_feeds_cache(user["id"])
        return JSONResponse({"message": "Category order updated."})
    except Exception as e:
        logging.error(f"Error updating category order: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/category/{category_id}/default")
async def set_default_category(category_id: int, request: Request):
    """Set a category as the default."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()
        await conn.execute(
            "UPDATE categories SET is_default = false WHERE user_id = $1 AND is_default = true",
            user["id"],
        )
        await conn.execute(
            "UPDATE categories SET is_default = true WHERE id = $1 AND user_id = $2",
            category_id,
            user["id"],
        )
        await database.release_db_connection(conn)
        cache.invalidate_feeds_cache(user["id"])
        return JSONResponse({"message": "Default category updated."})
    except Exception as e:
        logging.error(f"Error setting default category: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/category/{category_id}/telegram")
async def update_category_telegram(category_id: int, request: Request):
    """Update telegram notification toggle for a category."""
    try:
        user = require_request_user(request)
        body = await request.json()
        telegram_enabled = body.get("telegram_enabled", False)

        conn = await get_db_connection()
        await conn.execute(
            "UPDATE categories SET telegram_enabled = $1 WHERE id = $2 AND user_id = $3",
            telegram_enabled,
            category_id,
            user["id"],
        )
        await database.release_db_connection(conn)

        return JSONResponse(
            {
                "message": f"Telegram notifications {'enabled' if telegram_enabled else 'disabled'} for category."
            }
        )
    except Exception as e:
        logging.error(f"Error updating category telegram settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/category/{category_id}/web-push")
async def update_category_web_push(category_id: int, request: Request):
    """Update browser push notification toggle for a category."""
    try:
        user = require_request_user(request)
        body = await request.json()
        web_push_enabled = body.get("web_push_enabled", True)

        conn = await get_db_connection()
        await conn.execute(
            "UPDATE categories SET web_push_enabled = $1 WHERE id = $2 AND user_id = $3",
            web_push_enabled,
            category_id,
            user["id"],
        )
        await database.release_db_connection(conn)

        return JSONResponse(
            {
                "message": f"Browser push notifications {'enabled' if web_push_enabled else 'disabled'} for category."
            }
        )
    except Exception as e:
        logging.error(f"Error updating category browser push settings: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/category/{category_id}/name")
async def update_category_name(category_id: int, request: Request):
    """Update a category's name."""
    try:
        user = require_request_user(request)
        body = await request.json()
        new_name = body.get("name", "").strip()

        if not new_name:
            return JSONResponse({"error": "Category name is required"}, status_code=400)

        conn = await get_db_connection()

        # Get old category name
        old_name_row = await conn.fetchrow(
            "SELECT name FROM categories WHERE id = $1 AND user_id = $2",
            category_id,
            user["id"],
        )
        if not old_name_row:
            await database.release_db_connection(conn)
            raise HTTPException(status_code=404, detail="Category not found")

        old_name = old_name_row["name"]

        # Check if new name already exists (for a different category)
        existing = await conn.fetchval(
            "SELECT id FROM categories WHERE user_id = $1 AND LOWER(name) = LOWER($2) AND id != $3",
            user["id"],
            new_name,
            category_id,
        )
        if existing:
            await database.release_db_connection(conn)
            return JSONResponse(
                {"error": "A category with this name already exists"}, status_code=400
            )

        # Update category name
        await conn.execute(
            "UPDATE categories SET name = $1 WHERE id = $2 AND user_id = $3",
            new_name,
            category_id,
            user["id"],
        )

        # Update all feeds and articles with this category
        await conn.execute(
            "UPDATE feeds SET category = $1 WHERE user_id = $2 AND category_id = $3",
            new_name,
            user["id"],
            category_id,
        )
        await conn.execute(
            "UPDATE articles SET category = $1 WHERE user_id = $2 AND category_id = $3",
            new_name,
            user["id"],
            category_id,
        )
        await conn.execute(
            "UPDATE report_schedules SET category = $1 WHERE user_id = $2 AND category_id = $3",
            new_name,
            user["id"],
            category_id,
        )

        await database.release_db_connection(conn)
        cache.invalidate_feeds_cache(user["id"])

        return JSONResponse(
            {"message": f"Category renamed from '{old_name}' to '{new_name}'"}
        )
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error updating category name: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/category/{category_id}")
async def delete_category(category_id: int, request: Request):
    """Delete a category and all its feeds."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()
        category_name_row = await conn.fetchrow(
            "SELECT name FROM categories WHERE id = $1 AND user_id = $2",
            category_id,
            user["id"],
        )
        if not category_name_row:
            raise HTTPException(status_code=404, detail="Category not found.")
        category_name = category_name_row["name"]

        await conn.execute(
            "DELETE FROM feeds WHERE category_id = $1 AND user_id = $2",
            category_id,
            user["id"],
        )
        await conn.execute(
            "DELETE FROM categories WHERE id = $1 AND user_id = $2",
            category_id,
            user["id"],
        )

        await database.release_db_connection(conn)
        cache.invalidate_feeds_cache(user["id"])
        return JSONResponse(
            {"message": f"Category '{category_name}' and its feeds have been deleted."}
        )
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error deleting category: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/category/{category_id}/ai-settings")
async def get_category_ai_settings(category_id: int, request: Request):
    """Get AI filter settings for a category."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()
        category = await conn.fetchrow(
            "SELECT ai_prompt, ai_enabled FROM categories WHERE id = $1 AND user_id = $2",
            category_id,
            user["id"],
        )
        await database.release_db_connection(conn)

        if not category:
            raise HTTPException(status_code=404, detail="Category not found")

        return JSONResponse(
            content={
                "ai_prompt": category["ai_prompt"],
                "ai_enabled": category["ai_enabled"],
            }
        )
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error getting AI settings for category {category_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/category/{category_id}/ai-settings")
async def update_category_ai_settings(category_id: int, request: Request):
    """Update AI filter settings for a category."""
    try:
        user = require_request_user(request)
        body = await request.json()
        ai_prompt = body.get("ai_prompt")
        ai_enabled = body.get("ai_enabled", False)

        conn = await get_db_connection()

        # Get old prompt to check if it changed
        old_category = await conn.fetchrow(
            "SELECT ai_prompt, ai_enabled FROM categories WHERE id = $1 AND user_id = $2",
            category_id,
            user["id"],
        )

        if not old_category:
            await database.release_db_connection(conn)
            raise HTTPException(status_code=404, detail="Category not found")

        # Update settings
        await conn.execute(
            "UPDATE categories SET ai_prompt = $1, ai_enabled = $2 WHERE id = $3 AND user_id = $4",
            ai_prompt,
            ai_enabled,
            category_id,
            user["id"],
        )

        await database.release_db_connection(conn)

        # Note: We don't automatically reprocess old articles to save costs
        # Users must manually click "Reprocess Articles" if they want to filter existing articles
        return JSONResponse(
            content={
                "success": True,
                "message": "AI filter settings updated. New articles will be filtered automatically.",
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error updating AI settings for category {category_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/category/{category_id}/reprocess-ai-filter")
async def reprocess_category_ai_filter(category_id: int, request: Request):
    """Manually trigger reprocessing of all articles for a category's AI filter."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()

        # Check if category exists
        category = await conn.fetchrow(
            "SELECT id, ai_enabled FROM categories WHERE id = $1 AND user_id = $2",
            category_id,
            user["id"],
        )

        if not category:
            await database.release_db_connection(conn)
            raise HTTPException(status_code=404, detail="Category not found")

        if not category["ai_enabled"]:
            await database.release_db_connection(conn)
            raise HTTPException(
                status_code=400, detail="AI filtering not enabled for this category"
            )

        # Reprocess articles
        stats = await ai_filter.reprocess_category_articles(
            user["id"], category_id, conn
        )

        await database.release_db_connection(conn)

        return JSONResponse(content={"success": True, "stats": stats})

    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error reprocessing category {category_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/feeds/column", response_class=HTMLResponse)
async def feeds_column(request: Request):
    user = await authenticate_request(request)
    if not user:
        return RedirectResponse(url="/login", status_code=303)
    conn = await get_db_connection()
    categories_rows = await conn.fetch(
        "SELECT name FROM categories WHERE user_id = $1 ORDER BY priority",
        user["id"],
    )
    categories = [row["name"] for row in categories_rows]
    await database.release_db_connection(conn)

    categories_list = []
    for category in categories:
        articles = await get_articles_for_category_db(user["id"], category, days=10)
        categories_list.append({"category": category, "feed_items": articles})
    return JSONResponse({"categories": categories_list})


@app.get("/")
async def home(request: Request):
    return JSONResponse(
        {
            "name": "Newsy API",
            "status": "ok",
            "docs": "/docs",
            "frontend": Config.PUBLIC_URL or "http://127.0.0.1:3456",
        }
    )


# ===================== Keyword/Topic Filter Endpoints =====================


@app.get("/api/filters")
async def get_filters(request: Request, category_id: int = None):
    """Get all filters, optionally filtered by category."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()

        if category_id:
            filters = await conn.fetch(
                """
                SELECT f.id, f.name, f.category_id, c.name as category_name,
                       f.feed_id, fd.name as feed_name, f.mode,
                       f.filter_type, f.filter_value, f.auto_star, f.auto_notify,
                       f.enabled, f.created_at
                FROM article_filters f
                LEFT JOIN categories c ON f.category_id = c.id
                LEFT JOIN feeds fd ON f.feed_id = fd.id
                WHERE f.user_id = $1 AND (f.category_id = $2 OR f.category_id IS NULL)
                ORDER BY f.created_at DESC
            """,
                user["id"],
                category_id,
            )
        else:
            filters = await conn.fetch(
                """
                SELECT f.id, f.name, f.category_id, c.name as category_name,
                       f.feed_id, fd.name as feed_name, f.mode,
                       f.filter_type, f.filter_value, f.auto_star, f.auto_notify,
                       f.enabled, f.created_at
                FROM article_filters f
                LEFT JOIN categories c ON f.category_id = c.id
                LEFT JOIN feeds fd ON f.feed_id = fd.id
                WHERE f.user_id = $1
                ORDER BY f.created_at DESC
            """,
                user["id"],
            )

        await database.release_db_connection(conn)

        # Convert datetime objects to ISO strings for JSON serialization
        filters_list = []
        for f in filters:
            filter_dict = dict(f)
            if filter_dict.get("created_at"):
                filter_dict["created_at"] = filter_dict["created_at"].isoformat()
            if filter_dict.get("updated_at"):
                filter_dict["updated_at"] = filter_dict["updated_at"].isoformat()
            filters_list.append(filter_dict)

        return JSONResponse(content=filters_list)
    except Exception as e:
        logging.error(f"Error getting filters: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/filters")
async def create_filter(request: Request):
    """Create a keyword (rule), topic (AI), or mute filter."""
    try:
        user = require_request_user(request)
        body = await request.json()
        name = body.get("name", "").strip()
        category_id = body.get("category_id")  # Can be null for global filters
        filter_type = body.get("filter_type", "keyword")
        filter_value = body.get("filter_value", "").strip()
        auto_star = body.get("auto_star", True)
        auto_notify = body.get("auto_notify", True)
        enabled = body.get("enabled", True)
        mode = body.get("mode", "mute")
        feed_id = body.get("feed_id")

        conn = await get_db_connection()
        try:
            filter_id = await filter_service.create_filter_for_user(
                conn,
                user["id"],
                name=name,
                filter_type=filter_type,
                filter_value=filter_value,
                mode=mode,
                category_id=category_id,
                feed_id=feed_id,
                auto_star=auto_star,
                auto_notify=auto_notify,
                enabled=enabled,
            )
        except FilterScopeError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        finally:
            await database.release_db_connection(conn)

        return JSONResponse(
            content={"message": "Filter created successfully", "filter_id": filter_id}
        )
    except Exception as e:
        logging.error(f"Error creating filter: {e}")
        raise HTTPException(status_code=500, detail=str(e))


SAVED_SEARCH_LIMIT = 20
SAVED_SEARCH_BADGE_DAYS = 7


def _saved_search_badge_terms(query_text: str) -> list[str]:
    """Loose terms from a saved search query for the non-pg_search ILIKE fallback."""
    quoted = re.findall(r'"([^"]+)"', query_text)
    bare = [t for t in re.findall(r"[A-Za-z0-9_]{3,}", query_text) if t.lower() not in ("and", "or", "not")]
    return quoted + bare


async def _saved_search_unread_count(
    conn,
    user_id: int,
    query_dsl: str | None,
    query_text: str,
    pg_available: bool,
) -> int:
    """Unread articles matching a saved search within the badge window."""
    unread_join = """
        FROM articles a
        LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = a.user_id
        WHERE a.user_id = $1 AND a.is_active
          AND (uas.is_read IS NULL OR uas.is_read = false)
          AND a.published_datetime > NOW() - INTERVAL '%s days'
    """ % SAVED_SEARCH_BADGE_DAYS
    try:
        if pg_available and query_dsl:
            return await conn.fetchval(
                "SELECT count(*) " + unread_join + " AND a.id @@@ $2::varchar",
                user_id,
                query_dsl,
            ) or 0
        if pg_available or query_dsl:
            # Vanilla-Postgres fallback: substring match on the loose terms.
            terms = _saved_search_badge_terms(query_text)
            if not terms:
                return 0
            clauses = " OR ".join(
                f"(a.title ILIKE ${2 + i} OR a.description ILIKE ${2 + i})"
                for i in range(len(terms))
            )
            return await conn.fetchval(
                unread_join + f" AND ({clauses})", user_id, *[f"%{t}%" for t in terms]
            ) or 0
        # Regex-only saved search: bounded Python-side scan.
        from backend.filter_rules import compile_rule

        compiled = compile_rule(query_text)
        if not compiled.regex_fn:
            return 0
        rows = await conn.fetch(
            "SELECT title, description " + unread_join + " LIMIT 500", user_id
        )
        return sum(
            1
            for r in rows
            if compiled.regex_fn(f"{r['title'] or ''} {r['description'] or ''}")
        )
    except Exception:
        logging.exception("Saved search badge count failed")
        return 0


@app.get("/api/saved-searches")
async def list_saved_searches(request: Request):
    """List saved searches with an unread-match badge (last N days)."""
    user = require_request_user(request)
    conn = await get_db_connection()
    try:
        rows = await conn.fetch(
            "SELECT id, name, query_text, query_dsl FROM saved_searches WHERE user_id = $1 ORDER BY created_at",
            user["id"],
        )
        pg_available = await database.pg_search_available()
        searches = []
        for row in rows:
            unread = await _saved_search_unread_count(
                conn, user["id"], row["query_dsl"], row["query_text"], pg_available
            )
            searches.append(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "query_text": row["query_text"],
                    "unread_count": unread,
                }
            )
        return JSONResponse({"saved_searches": searches})
    finally:
        await database.release_db_connection(conn)


@app.post("/api/saved-searches")
async def create_saved_search(request: Request):
    """Save a named rule query. Same grammar as rule filters; compiled at save time."""
    try:
        user = require_request_user(request)
        body = await request.json()
        name = body.get("name", "").strip()
        query_text = body.get("query_text", "").strip()

        if not name or not query_text:
            return JSONResponse(
                {"error": "Name and query are required"}, status_code=400
            )
        if len(name) > 100:
            return JSONResponse({"error": "Name must be 100 characters or fewer"}, status_code=400)

        from backend.filter_rules import RuleSyntaxError, compile_rule

        try:
            query_dsl = compile_rule(query_text).dsl
        except RuleSyntaxError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        conn = await get_db_connection()
        try:
            count = await conn.fetchval(
                "SELECT count(*) FROM saved_searches WHERE user_id = $1", user["id"]
            )
            if count >= SAVED_SEARCH_LIMIT:
                return JSONResponse(
                    {"error": f"Saved search limit of {SAVED_SEARCH_LIMIT} reached"},
                    status_code=400,
                )
            try:
                row = await conn.fetchrow(
                    """
                    INSERT INTO saved_searches (user_id, name, query_text, query_dsl)
                    VALUES ($1, $2, $3, $4)
                    RETURNING id, created_at
                    """,
                    user["id"],
                    name,
                    query_text,
                    query_dsl,
                )
            except asyncpg.UniqueViolationError:
                return JSONResponse(
                    {"error": "A saved search with this name already exists"},
                    status_code=409,
                )
            return JSONResponse(
                {
                    "message": "Saved search created",
                    "saved_search": {
                        "id": row["id"],
                        "name": name,
                        "query_text": query_text,
                        "unread_count": 0,
                    },
                }
            )
        finally:
            await database.release_db_connection(conn)
    except Exception as e:
        logging.error(f"Error creating saved search: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/saved-searches/{search_id}")
async def update_saved_search(search_id: int, request: Request):
    """Rename a saved search and/or update its query (recompiled)."""
    try:
        user = require_request_user(request)
        body = await request.json()
        name = body.get("name", "").strip()
        query_text = body.get("query_text", "").strip()

        if not name or not query_text:
            return JSONResponse(
                {"error": "Name and query are required"}, status_code=400
            )
        if len(name) > 100:
            return JSONResponse({"error": "Name must be 100 characters or fewer"}, status_code=400)

        from backend.filter_rules import RuleSyntaxError, compile_rule

        try:
            query_dsl = compile_rule(query_text).dsl
        except RuleSyntaxError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        conn = await get_db_connection()
        try:
            try:
                result = await conn.fetchval(
                    """
                    UPDATE saved_searches
                    SET name = $1, query_text = $2, query_dsl = $3
                    WHERE id = $4 AND user_id = $5
                    RETURNING id
                    """,
                    name,
                    query_text,
                    query_dsl,
                    search_id,
                    user["id"],
                )
            except asyncpg.UniqueViolationError:
                return JSONResponse(
                    {"error": "A saved search with this name already exists"},
                    status_code=409,
                )
            if not result:
                return JSONResponse({"error": "Saved search not found"}, status_code=404)
            return JSONResponse({"message": "Saved search updated"})
        finally:
            await database.release_db_connection(conn)
    except Exception as e:
        logging.error(f"Error updating saved search: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/saved-searches/{search_id}")
async def delete_saved_search(search_id: int, request: Request):
    """Delete a saved search."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()
        try:
            result = await conn.fetchval(
                "DELETE FROM saved_searches WHERE id = $1 AND user_id = $2 RETURNING id",
                search_id,
                user["id"],
            )
            if not result:
                return JSONResponse({"error": "Saved search not found"}, status_code=404)
            return JSONResponse({"message": "Saved search deleted"})
        finally:
            await database.release_db_connection(conn)
    except Exception as e:
        logging.error(f"Error deleting saved search: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/filters/{filter_id}")
async def update_filter(filter_id: int, request: Request):
    """Update an existing filter (value, flags, type, mode, and feed scope)."""
    try:
        user = require_request_user(request)
        body = await request.json()
        name = body.get("name", "").strip()
        filter_value = body.get("filter_value", "").strip()
        auto_star = body.get("auto_star", True)
        auto_notify = body.get("auto_notify", True)
        enabled = body.get("enabled", True)
        filter_type = body.get("filter_type")  # optional; keep existing when absent
        mode = body.get("mode")  # optional; keep existing when absent
        feed_id_present = "feed_id" in body
        feed_id = body.get("feed_id")  # null clears the feed scope

        conn = await get_db_connection()
        try:
            updated = await filter_service.update_filter_for_user(
                conn,
                user["id"],
                filter_id,
                name=name,
                filter_value=filter_value,
                auto_star=auto_star,
                auto_notify=auto_notify,
                enabled=enabled,
                filter_type=filter_type,
                mode=mode,
                feed_id=feed_id,
                feed_id_present=feed_id_present,
            )
        except FilterScopeError as e:
            return JSONResponse({"error": str(e)}, status_code=404)
        except ValueError as e:
            return JSONResponse({"error": str(e)}, status_code=400)
        finally:
            await database.release_db_connection(conn)

        if not updated:
            return JSONResponse({"error": "Filter not found"}, status_code=404)

        return JSONResponse(content={"message": "Filter updated successfully"})
    except Exception as e:
        logging.error(f"Error updating filter: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/trending")
async def get_trending_topics(request: Request, category: str = None, limit: int = 12):
    """Trending terms in the user's recent articles, for the feeds-page strip."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()
        try:
            items = await trending.get_trending(
                conn, user["id"], (category or "").strip() or None,
                max(1, min(limit, 30)),
            )
        finally:
            await database.release_db_connection(conn)
        return JSONResponse({"items": items})
    except Exception as e:
        logging.error(f"Error fetching trending topics: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/filters/{filter_id}")
async def delete_filter(filter_id: int, request: Request):
    """Delete a filter."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()
        try:
            deleted = await filter_service.delete_filter_for_user(
                conn, user["id"], filter_id
            )
        finally:
            await database.release_db_connection(conn)

        if not deleted:
            return JSONResponse({"error": "Filter not found"}, status_code=404)

        return JSONResponse(content={"message": "Filter deleted successfully"})
    except Exception as e:
        logging.error(f"Error deleting filter: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/filters/{filter_id}/statistics")
async def get_filter_statistics_endpoint(
    request: Request, filter_id: int, days: int = 30
):
    """Get statistics for a specific filter."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()

        from datetime import datetime, timedelta

        threshold = datetime.now(IST) - timedelta(days=days)

        stats = await conn.fetchrow(
            """
            SELECT 
                f.id,
                f.name,
                f.filter_type,
                f.filter_value,
                COUNT(DISTINCT afm.article_id) as total_matches,
                COUNT(DISTINCT CASE WHEN COALESCE(uas.is_saved, false) = true THEN afm.article_id END) as starred_matches
            FROM article_filters f
            LEFT JOIN article_filter_matches afm ON f.id = afm.filter_id AND afm.matched_at >= $1
            LEFT JOIN articles a ON afm.article_id = a.id
            LEFT JOIN user_article_state uas ON uas.article_id = a.id AND uas.user_id = $3
            WHERE f.id = $2 AND f.user_id = $3
            GROUP BY f.id, f.name, f.filter_type, f.filter_value
        """,
            threshold,
            filter_id,
            user["id"],
        )

        await database.release_db_connection(conn)

        if not stats:
            return JSONResponse({"error": "Filter not found"}, status_code=404)

        return JSONResponse(content=dict(stats))
    except Exception as e:
        logging.error(f"Error getting filter statistics: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/filters/statistics/all")
async def get_all_filters_statistics(
    request: Request, category_id: int = None, days: int = 30
):
    """Get statistics for all filters."""
    try:
        user = require_request_user(request)
        conn = await get_db_connection()
        stats = await keyword_filter.get_filter_statistics(
            conn, user["id"], category_id, days
        )
        await database.release_db_connection(conn)

        return JSONResponse(content=stats)
    except Exception as e:
        logging.error(f"Error getting all filter statistics: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ===================== Article Summarization Endpoint =====================


@app.post("/api/article/summarize")
async def summarize_article(request: Request):
    """Generate an AI summary of an article."""
    try:
        user = require_request_user(request)
        body = await request.json()
        article_link = body.get("link", "").strip()

        if not article_link:
            return JSONResponse({"error": "Article link is required"}, status_code=400)

        result = await summarize_article_for_user(user["id"], link=article_link)
        if result is None:
            return JSONResponse({"error": "Article not found"}, status_code=404)

        return JSONResponse(content=result)

    except SummaryGenerationError:
        return JSONResponse(
            {"error": "Failed to generate summary"}, status_code=500
        )
    except Exception as e:
        logging.error(f"Error in summarize_article: {e}")
        raise HTTPException(status_code=500, detail=str(e))
