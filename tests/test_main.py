import json
from datetime import datetime, timezone
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).parents[1]))

import main
from src.formatter import build_sections_for_plain_text


def test_main_filters_seen_urls_and_writes_state(monkeypatch, tmp_path, capsys) -> None:
    raw_articles = {
        "geo": [
            {"title": "Seen raw", "url": "https://seen.example/raw", "published": "1 hour ago"},
            {"title": "Fresh raw", "url": "https://fresh.example/raw", "published": "1 hour ago"},
            {"title": "No url raw", "published": "1 hour ago"},
        ],
        "finance": [],
    }
    brave_articles = [
        {"title": "Seen brave", "url": "https://seen.example/brave", "published": "1 hour ago"},
        {"title": "Fresh brave", "url": "https://fresh.example/brave", "published": "1 hour ago"},
    ]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.argv", ["main.py", "--dry-run", "--save-html", "preview.html"])
    def fetch_with_status(source_status):
        source_status["social"] = {"reddit": {"status": "failed", "reason": "HTTP 429", "calls": 6}}
        return raw_articles

    monkeypatch.setattr("main.fetch_all", fetch_with_status)
    monkeypatch.setattr("main.utc_now", lambda: datetime(2026, 9, 15, 12, tzinfo=timezone.utc))
    monkeypatch.setattr("main.filter_articles", lambda articles, blocklist: articles)
    search_calls: list[list[str]] = []

    def search_watchlist(watchlist: list[str]) -> list[dict]:
        search_calls.append(watchlist)
        return brave_articles

    monkeypatch.setattr("main.search_watchlist", search_watchlist)
    monkeypatch.setattr("main.rotate_half", lambda topics: ["rotated topic"])
    monkeypatch.setattr("main.search_watchlist_multi", lambda watchlist: [])
    monkeypatch.setattr(
        "main.load_seen_urls",
        lambda: {"https://seen.example/raw", "https://seen.example/brave"},
    )
    briefing = {
        "date": "2026年06月30日 星期二",
        "headline": "Test",
        "sections": {"geo": [], "finance": [], "tech": [], "ai_tech": [], "ai_tools": [], "social": []},
        "keywords": ["test"],
        "raw": raw_articles,
        "brave": brave_articles,
    }
    monkeypatch.setattr(
        "main.synthesize",
        lambda raw, brave, retail_hospitality_articles=None, pos_competitor_articles=None, market_intel_articles=None: briefing,
    )
    monkeypatch.setattr("main.to_html_email", lambda briefing: "<html>ok</html>")
    save_calls: list[tuple[set[str], list[dict], Path]] = []
    monkeypatch.setattr(
        "main.save_seen_urls",
        lambda seen, new_articles, site_dir: save_calls.append((set(seen), list(new_articles), site_dir)),
    )

    result = main.main()

    assert result == 0
    assert search_calls == [
        ["rotated topic"],
        main.RETAIL_HOSPITALITY_WATCHLIST,
        main.POS_COMPETITOR_WATCHLIST,
        main.MARKET_INTEL_WATCHLIST,
    ]
    assert Path("preview.html").read_text(encoding="utf-8") == "<html>ok</html>"
    assert Path("latest.txt").read_text(encoding="utf-8") == (
        "2026年06月30日 星期二 | Test\n\n"
        "地緣政治\n\n"
        "金融市場\n\n"
        "AI 技術趨勢\n\n"
        "AI 應用實踐\n\n"
        "Reddit 熱議（科技 / 政治 / 世界）\n未取得可驗證的 Reddit 貼文：HTTP 429。\n\n"
        "關鍵字：test"
    )
    latest_json = json.loads(Path("latest.json").read_text(encoding="utf-8"))
    assert {key: latest_json[key] for key in ("date", "headline", "keywords", "sections")} == {
        "date": briefing["date"],
        "headline": briefing["headline"],
        "keywords": briefing["keywords"],
        "sections": build_sections_for_plain_text(briefing),
    }
    assert latest_json["source_status"]["social"]["reddit"]["reason"] == "HTTP 429"
    audit = latest_json["freshness_audit"]
    assert audit["generated_at"].endswith("Z")
    assert audit["categories"]["geo"] == {
        "policy": {"max_age_hours": 48},
        "input_count": 3,
        "accepted_count": 3,
        "dropped_count": 0,
        "accepted_articles": [
            {
                "category": "geo",
                "title": "Seen raw",
                "url": "https://seen.example/raw",
                "published": "1 hour ago",
                "age_hours": 1,
            },
            {
                "category": "geo",
                "title": "Fresh raw",
                "url": "https://fresh.example/raw",
                "published": "1 hour ago",
                "age_hours": 1,
            },
            {
                "category": "geo",
                "title": "No url raw",
                "url": None,
                "published": "1 hour ago",
                "age_hours": 1,
            },
        ],
    }
    assert audit["categories"]["retail_hospitality"]["policy"] == {"max_age_hours": 336}
    assert audit["categories"]["pos_competitor"]["policy"] == {"max_age_hours": 720}
    assert audit["categories"]["market_intel"]["policy"] == {"max_age_hours": 2160}
    assert all(set(section) == {"key", "label", "entries"} for section in latest_json["sections"] if section["key"] != "social")
    assert next(section for section in latest_json["sections"] if section["key"] == "social")["notice"].endswith("HTTP 429。")
    assert any(section["entries"] == [] for section in latest_json["sections"])

    captured = capsys.readouterr()
    assert "[dedup] filtered 8/11 articles already seen" in captured.out
    assert save_calls == [
        (
            {
                "https://seen.example/raw",
                "https://seen.example/brave",
                "https://fresh.example/raw",
                "https://fresh.example/brave",
            },
            [
                {"title": "Fresh raw", "url": "https://fresh.example/raw", "published": "1 hour ago"},
                {"title": "No url raw", "published": "1 hour ago"},
                {"title": "Fresh brave", "url": "https://fresh.example/brave", "published": "1 hour ago"},
            ],
            Path("_site"),
        )
    ]


def test_filter_article_list_keeps_missing_url() -> None:
    kept, removed, total = main._filter_article_list(
        [{"title": "A"}, {"title": "B", "url": "https://seen.example"}],
        {"https://seen.example"},
    )

    assert kept == [{"title": "A"}]
    assert removed == 1
    assert total == 2


def test_search_watchlist_with_fallback_uses_multi_only_when_brave_is_short(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("main.search_watchlist", lambda topics: calls.append("brave") or [{"title": "A"}])
    monkeypatch.setattr("main.search_watchlist_multi", lambda topics: calls.append("multi") or [{"title": "B"}])

    assert main.search_watchlist_with_fallback(["topic"], threshold=2) == [{"title": "A"}, {"title": "B"}]
    assert calls == ["brave", "multi"]

    calls.clear()
    assert main.search_watchlist_with_fallback(["topic"], threshold=1) == [{"title": "A"}]
    assert calls == ["brave"]


def test_limit_articles_prefers_keyword_matches_then_newer_articles() -> None:
    articles = [
        {"title": "AI old", "summary": "", "published": "Wed, 01 Jan 2025 00:00:00 +0000"},
        {"title": "AI AI new", "summary": "", "published": "2026-01-01"},
        {"title": "other newest", "summary": "", "published": "2026-08-01"},
    ]

    assert [item["title"] for item in main.limit_articles(articles, ["AI"], limit=2)] == [
        "AI AI new",
        "AI old",
    ]


def test_social_limit_preserves_subreddit_diversity() -> None:
    articles = [
        {"title": f"{sub}-{i}", "source": f"reddit.com/r/{sub}", "published": "1 hour ago"}
        for sub in range(6) for i in range(5)
    ]
    selected = main.limit_social_articles(articles)
    assert len(selected) == 18
    assert all(sum(item["source"] == f"reddit.com/r/{sub}" for item in selected) == 3 for sub in range(6))
    assert len(main.limit_articles(articles, [])) == main.PROMPT_ARTICLE_LIMIT == 10


def test_social_rejects_x_category_pages_and_model_links() -> None:
    valid = "https://www.reddit.com/r/tech/comments/abc/verified/"
    payload = {"sections": {"social": [{"title": "Invented URL", "url": "https://www.reddit.com/r/tech/comments/fake/"}]}}
    main.set_verified_reddit_section(payload, [
        {"title": "Verified", "url": valid, "source": "reddit.com/r/tech"},
        {"title": "Overly broad", "url": "https://reddit.com/r/tech/", "source": "reddit.com/r/tech"},
        {"title": "X", "url": "https://x.com/a/status/1", "source": "reddit.com/r/tech"},
        {"title": "Duplicate", "url": valid, "source": "reddit.com/r/tech"},
    ], {"social": {"reddit": {"status": "partial", "reason": "Firecrawl 額度不足"}}})
    assert [entry["url"] for entry in payload["sections"]["social"]] == [valid]
    assert "僅列已驗證貼文" in payload["reddit_notice"]


def test_verified_reddit_preserves_model_content():
    url = 'https://www.reddit.com/r/tech/comments/abc/post/'
    briefing = {'sections': {'social': [{'title': '中文標題', 'url': url.rstrip('/'), 'summary': '中文摘要', 'why_it_matters': '影響'}]}}
    main.set_verified_reddit_section(briefing, [{'title': 'Original', 'url': url, 'source': 'reddit.com/r/tech', 'published': '2026-01-01', 'summary': 'Score: 4'}], {})
    entry = briefing['sections']['social'][0]
    assert (entry['title'], entry['summary'], entry['why_it_matters']) == ('中文標題', '中文摘要', '影響')
    assert entry['url'] == url


def test_reddit_only_verified_model_entries_and_score_order():
    rows = [{"title": str(i), "url": f"https://www.reddit.com/r/tech/comments/{i}/post/", "source": "reddit.com/r/tech", "summary": f"Score: {i}"} for i in range(1, 11)]
    entries = [{"title": f"中文{i}", "summary": "摘要", "why_it_matters": "影響", "url": row["url"]} for i, row in enumerate(rows)]
    entries += [{"url": "https://x.com/a/status/1"}, {"url": "https://www.reddit.com/r/tech/"}, {"url": "https://www.reddit.com/r/tech/comments/fake/post/"}, {"url": "https://example.com/post"}]
    briefing = {"sections": {"social": entries}}
    main.set_verified_reddit_section(briefing, rows, {})
    assert [e["url"] for e in briefing["sections"]["social"]] == [r["url"] for r in reversed(rows[2:])]
    assert all(e["summary"] == "摘要" for e in briefing["sections"]["social"])
