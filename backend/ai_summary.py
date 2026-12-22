"""
AI article summaries, shared by the session app and the external API.

`summarize_article_for_user` contains the whole summarize flow that used to
live inline in main.py's `/api/article/summarize` handler: fetch one of the
user's articles by id or link, build a cleaned text payload, and ask the
configured OpenAI-compatible endpoint for a 3-5 sentence summary.
"""

import logging
import re
from typing import Optional

from backend import database
from backend.config import Config

logger = logging.getLogger(__name__)

SUMMARY_MAX_TEXT_CHARS = 3000  # truncate the article text to avoid token limits

SUMMARY_SYSTEM_MESSAGE = """You are a helpful assistant that creates concise, informative summaries of news articles.
Your summaries should:
- Capture the key points and main ideas
- Be 3-5 sentences long
- Be clear and easy to understand
- Focus on facts and important details"""



class SummaryGenerationError(Exception):
    """The article was found, but the AI summary request failed."""


def _build_openai_client():
    from openai import AsyncOpenAI

    return AsyncOpenAI(api_key=Config.OPENAI_API_KEY, base_url=Config.OPENAI_BASE_URL)


async def summarize_article_for_user(
    user_id: int, *, article_id: Optional[int] = None, link: Optional[str] = None
) -> Optional[dict]:
    """
    Generate an AI summary for one of the user's articles, looked up by id
    or link (exactly one is expected).

    Returns {"success": True, "summary": ..., "title": ...}, or None when no
    lookup key was given or the article does not belong to the user. Raises
    SummaryGenerationError when the article was found but the AI request
    failed — callers map that to their own 500 response.
    """
    if article_id is None and not link:
        return None

    conn = await database.get_db_connection()
    try:
        if article_id is not None:
            article = await conn.fetchrow(
                "SELECT title, description, content FROM articles WHERE user_id = $1 AND id = $2",
                user_id,
                article_id,
            )
        else:
            article = await conn.fetchrow(
                "SELECT title, description, content FROM articles WHERE user_id = $1 AND link = $2",
                user_id,
                link,
            )
    finally:
        await database.release_db_connection(conn)

    if not article:
        return None

    title = article["title"] or ""
    description = article["description"] or ""
    content = article["content"] or ""

    # Use AI to generate summary
    try:
        client = _build_openai_client()

        # Prepare content for summarization
        # Use content if available, otherwise use description
        text_to_summarize = content if content else description

        # Strip HTML tags for cleaner summarization
        clean_text = re.sub("<[^<]+?>", "", text_to_summarize)
        clean_text = clean_text[:SUMMARY_MAX_TEXT_CHARS]

        user_message = f"""Please summarize this article:

Title: {title}

Content: {clean_text}"""

        response = await client.chat.completions.create(
            model=Config.OPENAI_MODEL,
            messages=[
                {"role": "system", "content": SUMMARY_SYSTEM_MESSAGE},
                {"role": "user", "content": user_message},
            ],
            max_tokens=Config.OPENAI_MAX_TOKENS,
            temperature=Config.OPENAI_TEMPERATURE,
        )

        summary = response.choices[0].message.content.strip()

        return {"success": True, "summary": summary, "title": title}

    except Exception as e:
        logger.error(f"Error generating summary: {e}")
        raise SummaryGenerationError() from e
