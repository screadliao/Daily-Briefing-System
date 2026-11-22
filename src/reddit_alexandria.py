from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import httpx

from src.fetcher import RawArticle

logger = logging.getLogger(__name__)


def fetch_reddit(client, subreddits, limit=5):
    """Return articles and a safe status; make at most one call per subreddit."""
    key = os.getenv("FIRECRAWL_API_KEY", "").strip()
    if not subreddits:
        return [], {"status": "disabled", "calls": 0}
    if not key:
        logger.warning("Reddit Alexandria calls: 0; API key missing")
        return [], {"status": "failed", "reason": "未設定 Firecrawl API key", "calls": 0}
    articles, errors = [], []
    successes = calls = 0
    for subreddit in subreddits:
        try:
            calls += 1
            response = client.post(
                "https://api.firecrawl.dev/v2/scrape",
                headers={"Authorization": f"Bearer {key}"},
                json={"alexandria": {"provider": "anyapi", "capability": "reddit/subreddit-search", "options": {
                    "subreddit": subreddit, "sort": "top", "timeframe": "day", "max_items": limit,
                    "fields": "title,url,permalink,score,num_comments,created_utc,created",
                }}}, timeout=30.0,
            )
            response.raise_for_status()
            body = response.json()
            result = body["data"]["alexandria"][0]
            if not body.get("success") or result.get("error"):
                error = result.get("error") or {}
                code = error.get("code", "provider_error") if isinstance(error, dict) else "provider_error"
                raise ValueError(str(code))
            output = result["data"]["output"]
            rows = output.get("data")
            if isinstance(rows, dict):
                rows = rows.get("posts")
            if rows is None and output.get("found") is False:
                rows = []
            if not isinstance(rows, list):
                raise ValueError("invalid_response")
            converted = []
            for row in rows[:limit]:
                if not isinstance(row, dict):
                    raise ValueError("invalid_response")
                permalink = row.get("permalink", "")
                url = urljoin("https://www.reddit.com", permalink)
                if not row.get("title") or urlparse(url).hostname not in ("reddit.com", "www.reddit.com") or not urlparse(url).path.startswith("/r/"):
                    raise ValueError("invalid_response")
                created = row.get("created_utc")
                published = (datetime.fromtimestamp(float(created), timezone.utc) if created is not None else datetime.now(timezone.utc)).isoformat()
                summary = "; ".join(f"{label}: {row[key]}" for key, label in (("score", "Score"), ("num_comments", "comments")) if row.get(key) is not None)
                converted.append(RawArticle("social", f"reddit.com/r/{subreddit}", str(row["title"]), url,
                    summary, published))
            articles.extend(converted)
            successes += 1
        except httpx.HTTPStatusError as exc:
            errors.append(f"HTTP {exc.response.status_code}")
        except Exception as exc:
            errors.append(str(exc) if isinstance(exc, ValueError) and str(exc) in ("invalid_response", "provider_error", "insufficient_credits", "quota_exceeded") else "連線或回應異常")
    logger.warning("Reddit Alexandria calls: %d; successful: %d/%d", calls, successes, len(subreddits))
    if not successes:
        return articles, {"status": "failed", "reason": ", ".join(dict.fromkeys(errors)), "calls": calls}
    return articles, {"status": "partial" if errors else "ok", "calls": calls}
