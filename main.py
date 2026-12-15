from __future__ import annotations

import argparse
import json
import os
import sys
import re
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

from src.blocklist import BLOCKLIST, filter_articles
from src.brave_search import search_watchlist
from src.deduplicator import load_seen_urls, normalize_url, save_seen_urls
from src.delivery import deliver
from src.fetcher import fetch_all
from src.reddit_alexandria import is_reddit_permalink
from src.freshness import filter_fresh_articles_with_audit, parse_published, utc_now
from src.formatter import build_sections_for_plain_text, render_plain_text, to_html_email
from src.synthesizer import _is_fallback, synthesize
from src.watchlist import (
    MARKET_INTEL_WATCHLIST,
    POS_COMPETITOR_WATCHLIST,
    RETAIL_HOSPITALITY_WATCHLIST,
    WATCHLIST,
    rotate_half,
)
from src.multi_search import search_watchlist_multi

MULTI_SEARCH_FALLBACK_THRESHOLD = int(os.getenv("MULTI_SEARCH_FALLBACK_THRESHOLD", "4"))
PROMPT_ARTICLE_LIMIT = int(os.getenv("PROMPT_ARTICLE_LIMIT", "10"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate and deliver a daily briefing.")
    parser.add_argument("--dry-run", action="store_true", help="Print briefing JSON without delivery.")
    parser.add_argument(
        "--save-html",
        type=Path,
        default=Path("preview.html"),
        help="Optional output path for rendered HTML email preview.",
    )
    return parser


def main() -> int:
    load_dotenv()
    args = build_parser().parse_args()

    if args.dry_run:
        os.environ["DRY_RUN"] = "true"

    source_status = {}
    raw_articles = fetch_all(source_status=source_status)
    raw_articles = filter_articles(raw_articles, BLOCKLIST)
    if "social" in raw_articles:
        raw_articles["social"] = [
            article for article in raw_articles["social"]
            if is_reddit_permalink(str(article.get("url") or ""))
            and str(article.get("source") or "").startswith("reddit.com/r/")
        ]
    brave_articles = search_watchlist(rotate_half(WATCHLIST))
    retail_hospitality_articles = search_watchlist_with_fallback(RETAIL_HOSPITALITY_WATCHLIST)
    pos_competitor_articles = search_watchlist_with_fallback(POS_COMPETITOR_WATCHLIST)
    market_intel_articles = search_watchlist_with_fallback(MARKET_INTEL_WATCHLIST)
    freshness_now = utc_now()
    raw_articles, freshness_categories = _filter_fresh_article_groups(
        raw_articles, timedelta(hours=48), freshness_now
    )
    brave_articles, freshness_categories["brave"] = filter_fresh_articles_with_audit(
        brave_articles, timedelta(hours=48), "brave", freshness_now
    )
    retail_hospitality_articles, freshness_categories["retail_hospitality"] = filter_fresh_articles_with_audit(
        retail_hospitality_articles, timedelta(days=14), "retail_hospitality", freshness_now
    )
    pos_competitor_articles, freshness_categories["pos_competitor"] = filter_fresh_articles_with_audit(
        pos_competitor_articles, timedelta(days=30), "pos_competitor", freshness_now
    )
    market_intel_articles, freshness_categories["market_intel"] = filter_fresh_articles_with_audit(
        market_intel_articles, timedelta(days=90), "market_intel", freshness_now
    )
    seen_urls = load_seen_urls()
    raw_articles, raw_filtered, raw_total = _filter_article_groups(raw_articles, seen_urls)
    brave_articles, brave_filtered, brave_total = _filter_article_list(brave_articles, seen_urls)
    retail_hospitality_articles, retail_filtered, retail_total = _filter_article_list(
        retail_hospitality_articles, seen_urls
    )
    pos_competitor_articles, pos_filtered, pos_total = _filter_article_list(
        pos_competitor_articles, seen_urls
    )
    market_intel_articles, market_filtered, market_total = _filter_article_list(
        market_intel_articles, seen_urls
    )
    raw_articles = {
        category: limit_social_articles(articles) if category == "social" else limit_articles(articles, [category.replace("_", " ")])
        for category, articles in raw_articles.items()
    }
    brave_articles = limit_articles(brave_articles, WATCHLIST)
    retail_hospitality_articles = limit_articles(retail_hospitality_articles, RETAIL_HOSPITALITY_WATCHLIST)
    pos_competitor_articles = limit_articles(pos_competitor_articles, POS_COMPETITOR_WATCHLIST)
    market_intel_articles = limit_articles(market_intel_articles, MARKET_INTEL_WATCHLIST)
    filtered_total = raw_filtered + brave_filtered + retail_filtered + pos_filtered + market_filtered
    article_total = raw_total + brave_total + retail_total + pos_total + market_total
    print(f"[dedup] filtered {filtered_total}/{article_total} articles already seen")
    briefing = synthesize(
        raw_articles,
        brave_articles,
        retail_hospitality_articles=retail_hospitality_articles,
        pos_competitor_articles=pos_competitor_articles,
        market_intel_articles=market_intel_articles,
    )
    if _is_fallback(briefing):
        print("[main] 偵測到 synthesize 降級 fallback（LLM 分析失敗），早報內容不完整。請檢查 API 與 PYTHONPATH 環境。", file=sys.stderr)
        return 1

    # Use original provider rows for Reddit, not synthesized links or headlines.
    # Do not fill a missing Reddit section with other social media.
    set_verified_reddit_section(briefing, raw_articles.get("social", []), source_status)
    args.save_html.write_text(to_html_email(briefing), encoding="utf-8")
    args.save_html.parent.joinpath("latest.txt").write_text(
        render_plain_text(briefing), encoding="utf-8"
    )
    latest_json = {
        "date": briefing["date"],
        "headline": briefing["headline"],
        "keywords": briefing["keywords"],
        "sections": build_sections_for_plain_text(briefing),
        "source_status": source_status,
        "freshness_audit": {
            "generated_at": freshness_now.isoformat().replace("+00:00", "Z"),
            "categories": freshness_categories,
        },
    }
    args.save_html.parent.joinpath("latest.json").write_text(
        json.dumps(latest_json, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    site_dir = Path("_site")
    site_dir.mkdir(exist_ok=True)
    save_seen_urls(
        seen_urls,
        _collect_articles(
            raw_articles,
            brave_articles,
            retail_hospitality_articles,
            pos_competitor_articles,
            market_intel_articles,
        ),
        site_dir,
    )

    if args.dry_run:
        print(json.dumps(briefing, ensure_ascii=False, indent=2))
        return 0

    results = deliver(briefing)
    print(f"Delivered via: {', '.join(results)}")
    return 0


def set_verified_reddit_section(briefing: dict, articles: list[dict], source_status: dict) -> None:
    status = source_status.get("social", {}).get("reddit", {})
    raw = {}
    for article in articles:
        url = str(article.get("url") or "")
        if is_reddit_permalink(url) and str(article.get("source") or "").startswith("reddit.com/r/"):
            raw.setdefault(normalize_url(url), article)
    seen = set()
    verified = []
    for entry in briefing.setdefault("sections", {}).get("social", []):
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url") or "")
        key = normalize_url(url)
        article = raw.get(key)
        if not is_reddit_permalink(url) or not article or key in seen:
            continue
        seen.add(key)
        verified.append({**entry, **{field: article.get(field, "") for field in ("url", "source", "published")}})
    def score(article):
        match = re.search(r"\bScore:\s*(-?\d+)", str(article.get("summary") or ""), re.IGNORECASE)
        return int(match.group(1)) if match else float("-inf")
    if verified:
        verified.sort(key=lambda entry: score(raw[normalize_url(entry["url"])]), reverse=True)
    else:
        verified = [{field: article.get(field, "") for field in ("title", "url", "source", "published", "summary")}
                    for article in sorted(raw.values(), key=score, reverse=True)[:8]]
    briefing["sections"]["social"] = verified[:8]
    if status.get("status") in ("failed", "partial"):
        label = "僅列已驗證貼文，其他來源未取得" if verified else "未取得可驗證的 Reddit 貼文"
        reason = status.get("reason") or "來源未完整回應"
        briefing["reddit_notice"] = f"{label}：{reason}。"
    elif status and not verified:
        briefing["reddit_notice"] = "本期沒有新的可驗證 Reddit 貼文。"


def _filter_article_groups(
    article_groups: dict[str, list[dict]],
    seen_urls: set[str],
) -> tuple[dict[str, list[dict]], int, int]:
    filtered_groups: dict[str, list[dict]] = {}
    filtered_count = 0
    total_count = 0
    for category, articles in article_groups.items():
        filtered_articles, removed, total = _filter_article_list(articles, seen_urls)
        filtered_groups[category] = filtered_articles
        filtered_count += removed
        total_count += total
    return filtered_groups, filtered_count, total_count


def _filter_fresh_article_groups(
    article_groups: dict[str, list[dict]], max_age: timedelta, now: datetime
) -> tuple[dict[str, list[dict]], dict[str, dict]]:
    filtered_groups: dict[str, list[dict]] = {}
    audits: dict[str, dict] = {}
    for category, articles in article_groups.items():
        filtered_groups[category], audits[category] = filter_fresh_articles_with_audit(
            articles, max_age, category, now
        )
    return filtered_groups, audits


def _filter_article_list(
    articles: list[dict],
    seen_urls: set[str],
) -> tuple[list[dict], int, int]:
    seen_urls.update(normalize_url(url) for url in tuple(seen_urls) if url)
    filtered_articles: list[dict] = []
    filtered_count = 0
    total_count = len(articles)
    for article in articles:
        url = article.get("url")
        normalized = normalize_url(url) if isinstance(url, str) and url else None
        if normalized and normalized in seen_urls:
            filtered_count += 1
            continue
        if normalized:
            seen_urls.add(normalized)
        filtered_articles.append(article)
    return filtered_articles, filtered_count, total_count


def _collect_articles(
    raw_articles: dict[str, list[dict]],
    brave_articles: list[dict],
    retail_hospitality_articles: list[dict] | None = None,
    pos_competitor_articles: list[dict] | None = None,
    market_intel_articles: list[dict] | None = None,
) -> list[dict]:
    combined: list[dict] = []
    for articles in raw_articles.values():
        combined.extend(articles)
    combined.extend(brave_articles)
    combined.extend(retail_hospitality_articles or [])
    combined.extend(pos_competitor_articles or [])
    combined.extend(market_intel_articles or [])
    return combined


def search_watchlist_with_fallback(
    topics: list[str], threshold: int = MULTI_SEARCH_FALLBACK_THRESHOLD
) -> list[dict]:
    results = search_watchlist(topics)
    return results if len(results) >= threshold else results + search_watchlist_multi(topics)


def limit_articles(articles: list[dict], keywords: list[str], limit: int = PROMPT_ARTICLE_LIMIT) -> list[dict]:
    """Keep the most relevant, newest articles before they enter the LLM prompt."""
    normalized_keywords = [keyword.lower() for keyword in keywords if keyword.strip()]
    now = utc_now()

    def score(article: dict) -> tuple[int, float]:
        text = " ".join(str(article.get(field, "")) for field in ("title", "summary")).lower()
        hits = sum(text.count(keyword) for keyword in normalized_keywords)
        published = parse_published(article.get("published"), now)
        freshness = published.timestamp() if published else 0.0
        return hits, freshness

    return sorted(articles, key=score, reverse=True)[:limit]


def limit_social_articles(articles: list[dict]) -> list[dict]:
    """Select across sources in rounds so one subreddit cannot crowd out the rest."""
    groups: dict[str, list[dict]] = {}
    for article in limit_articles(articles, [], limit=len(articles)):
        source = str(article.get("source") or "").lower()
        groups.setdefault(source, []).append(article)
    selected = []
    while groups and len(selected) < 18:
        for source in list(groups):
            selected.append(groups[source].pop(0))
            if not groups[source]:
                del groups[source]
            if len(selected) == 18:
                break
    return selected


if __name__ == "__main__":
    raise SystemExit(main())
