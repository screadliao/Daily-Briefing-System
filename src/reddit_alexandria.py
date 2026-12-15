from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse

import httpx

from src.fetcher import RawArticle

logger = logging.getLogger(__name__)
QUOTA_REASON = "Firecrawl 額度不足"
_QUOTA_CODES = {"insufficient_credits", "quota_exceeded", "payment_required", "credit_limit_exceeded"}
_PERMALINK = re.compile(r"^/r/[A-Za-z0-9_]+/comments/[A-Za-z0-9]+(?:/[^/?#]+)?/?$")


def is_reddit_permalink(url: str) -> bool:
    try:
        parts = urlparse(url)
        return (parts.scheme == "https"
                and parts.netloc.lower() in ("reddit.com", "www.reddit.com")
                and not parts.params and not parts.query and not parts.fragment
                and _PERMALINK.fullmatch(parts.path) is not None)
    except ValueError:
        return False


def _quota_file() -> Path | None:
    path = os.getenv("BRIEFING_FIRECRAWL_QUOTA_FILE", "")
    return Path(path) if path else None


def _mark_quota_file(path: Path | None, articles: list[RawArticle], reason: str) -> None:
    if path is not None:
        try:
            # Only preserve public, already validated entries within this run.
            # If this write is interrupted, the existence still gates new calls.
            path.write_text(json.dumps({"rows": [x.to_dict() for x in articles], "reason": reason}), encoding="utf-8")
        except OSError:
            logger.warning("Unable to mark Firecrawl quota for this run")


def _get_saved_quota(path: Path) -> tuple[list[RawArticle], dict]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        articles = [RawArticle(**row) for row in payload["rows"] if is_reddit_permalink(row.get("url", ""))]
        reason = payload.get("reason") or QUOTA_REASON
    except (OSError, TypeError, AttributeError, KeyError, ValueError):
        articles, reason = [], QUOTA_REASON
    return articles, {"status": "partial" if articles else "failed", "reason": reason, "calls": 0}


def fetch_reddit(client, subreddits, limit=5):
    """Return articles and a safe status; make at most one call per subreddit."""
    key = os.getenv("FIRECRAWL_API_KEY", "").strip()
    if not subreddits:
        return [], {"status": "disabled", "calls": 0}
    quota_file = _quota_file()
    if quota_file is not None and quota_file.is_file():
        return _get_saved_quota(quota_file)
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
                    "fields": "title,url,permalink,score,num_comments,created_utc,createdUtc,created,numComments,selftext",
                }}}, timeout=30.0,
            )
            response.raise_for_status()
            body = response.json()
            if not body.get("success"):
                error = body.get("error")
                code = body.get("code") or (error.get("code") if isinstance(error, dict) else "")
                if code:
                    raise ValueError(str(code))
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
                if not row.get("title") or not is_reddit_permalink(url):
                    raise ValueError("invalid_response")
                created = next((row.get(key) for key in ("created_utc", "createdUtc", "created") if row.get(key) is not None), None)
                try:
                    published = datetime.fromtimestamp(float(created), timezone.utc).isoformat() if created is not None else ""
                except (TypeError, ValueError, OverflowError, OSError):
                    from src.freshness import parse_published
                    parsed = parse_published(created)
                    published = parsed.isoformat() if parsed else ""
                comments = row.get("num_comments") if row.get("num_comments") is not None else row.get("numComments")
                summary = "; ".join(f"{label}: {value}" for label, value in (("Score", row.get("score")), ("comments", comments)) if value is not None)
                if isinstance(row.get("selftext"), str) and row["selftext"].strip():
                    summary = "; ".join(filter(None, (summary, row["selftext"].strip()[:1000])))
                converted.append(RawArticle("social", f"reddit.com/r/{subreddit}", str(row["title"]), url,
                    summary, published))
            articles.extend(converted)
            successes += 1
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 402:
                errors.append(f"{QUOTA_REASON}（HTTP 402）")
                _mark_quota_file(quota_file, articles, errors[-1])
                break
            errors.append(f"HTTP {exc.response.status_code}")
        except Exception as exc:
            if isinstance(exc, ValueError) and str(exc).strip().lower() in _QUOTA_CODES:
                errors.append(QUOTA_REASON)
                _mark_quota_file(quota_file, articles, errors[-1])
                break
            errors.append(str(exc) if isinstance(exc, ValueError) and str(exc) in ("invalid_response", "provider_error") else "連線或回應異常")
    logger.warning("Reddit Alexandria calls: %d; successful: %d/%d", calls, successes, len(subreddits))
    status = {"status": ("partial" if successes else "failed") if errors else "ok", "calls": calls}
    if errors:
        status["reason"] = ", ".join(dict.fromkeys(errors))
    return articles, status
