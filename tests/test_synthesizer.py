from datetime import datetime

from src.sources import SOURCES
from src.synthesizer import BRIEFING_TOOL, build_fallback_briefing, extract_json, extract_schema, format_tw_date


def test_extract_json_from_wrapped_text() -> None:
    payload = 'Here you go {"headline":"A","sections":{"geo":[]},"keywords":[]}'
    assert extract_json(payload)["headline"] == "A"


def test_format_tw_date_uses_traditional_weekday() -> None:
    assert format_tw_date(datetime(2026, 6, 5)) == "2026年06月05日 星期五"


def test_new_retail_and_pos_boards_are_required_and_fallback_compatible() -> None:
    schema = extract_schema(BRIEFING_TOOL)
    assert {"retail_hospitality_ai", "pos_kiosk_dynamics", "retail_market_data"} <= set(schema["required"])
    assert "pos_kiosk_dynamics" in SOURCES
    retired_keys = {"industry" + "_trends", "pos" + "_competitors", "pos" + "_retail"}
    assert not retired_keys & set(schema["properties"])

    fallback = build_fallback_briefing({}, "2026年06月05日 星期五")
    assert fallback["retail_hospitality_ai"] == []
    assert fallback["pos_kiosk_dynamics"] == []
    assert fallback["retail_market_data"] == []


def test_local_cli_model_arguments(monkeypatch):
    from types import SimpleNamespace
    from src import synthesizer

    calls = []
    monkeypatch.setattr(synthesizer, "_resolve_bin", lambda path, name: name)
    monkeypatch.setenv("BRIEFING_CLAUDE_MODEL", "claude-test")
    monkeypatch.setenv("BRIEFING_CODEX_MODEL", "codex-test")

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[0] == "claude":
            return SimpleNamespace(returncode=1, stdout="", stderr="failed")
        from pathlib import Path
        Path(command[command.index("-o") + 1]).write_text("ok")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(synthesizer.subprocess, "run", fake_run)
    assert synthesizer.call_local_cli("system", "prompt") == ("ok", "codex")
    assert calls[0][calls[0].index("--model") + 1] == "claude-test"
    assert calls[1][calls[1].index("-m") + 1] == "codex-test"


def test_empty_model_sections_use_prompt_articles(monkeypatch, capsys):
    import json
    from src import synthesizer

    articles = {
        category: [
            {"title": f"{category} {i}", "url": f"https://reddit.com/r/test/{category}{i}",
             "source": "original", "published": "1 hour ago", "summary": f"Score: {i}; " + "x" * 400}
            for i in range(10)
        ]
        for category in ("ai_tools", "social")
    }
    monkeypatch.setattr(synthesizer, "call_local_cli", lambda *_: (json.dumps({"sections": {"ai_tools": [], "social": []}}), "mock"))
    result = synthesizer.synthesize(articles)
    for category in articles:
        entries = result["sections"][category]
        assert len(entries) == 8
        assert entries[0]["why_it_matters"] == ""
        assert entries[0]["published"] == "1 hour ago"
        assert len(entries[0]["summary"]) == 300
    assert result["sections"]["social"][0]["title"] == "social 9"
    assert "fallback filled" in capsys.readouterr().out


def test_empty_without_articles_and_existing_grounded_entries(monkeypatch, capsys):
    import json
    from src import synthesizer

    article = {"title": "Original", "url": "https://example.com/a", "summary": "Original summary"}
    response = {"sections": {"ai_tools": [{"title": "Model", "url": article["url"]}], "social": []}}
    monkeypatch.setattr(synthesizer, "call_local_cli", lambda *_: (json.dumps(response), "mock"))
    result = synthesizer.synthesize({"ai_tools": [article], "social": []})
    assert result["sections"]["ai_tools"][0]["title"] == "Model"
    assert result["sections"]["social"] == []
    output = capsys.readouterr().out
    assert "ai_tools: prompt=1 grounded=1" in output
    assert "social: prompt=0 grounded=0" in output
    assert "fallback filled" not in output


def test_score_sort_keeps_unscored_positions(monkeypatch):
    import json
    from src import synthesizer

    articles = [
        {"title": title, "url": f"https://reddit.com/r/test/{title}", "summary": summary}
        for title, summary in [("low", "Score: 1"), ("unknown", "no score"), ("high", "Score: 50")]
    ]
    monkeypatch.setattr(synthesizer, "call_local_cli", lambda *_: (json.dumps({"sections": {"social": []}}), "mock"))
    result = synthesizer.synthesize({"social": articles})
    assert [entry["title"] for entry in result["sections"]["social"]] == ["high", "low", "unknown"]


def test_failed_llm_preserves_overall_fallback(monkeypatch, capsys):
    from src import synthesizer

    def fail(*_):
        raise RuntimeError("mock failure")

    monkeypatch.setattr(synthesizer, "call_local_cli", fail)
    monkeypatch.setattr(synthesizer.time, "sleep", lambda _: None)
    result = synthesizer.synthesize({"social": [{"title": "Post", "url": "https://reddit.com/r/a/post"}]})
    assert synthesizer._is_fallback(result)
    assert isinstance(result["sections"]["social"][0], str)
    assert "fallback filled" not in capsys.readouterr().out


def test_grounding_drop_triggers_fallback_from_fetched_article(monkeypatch, capsys):
    import json
    from src import synthesizer

    article = {"title": "Fetched", "url": "https://example.com/real", "summary": "Source text"}
    response = {"sections": {"ai_tools": [{"title": "Invented", "url": "https://example.com/fake"}]}}
    monkeypatch.setattr(synthesizer, "call_local_cli", lambda *_: (json.dumps(response), "mock"))
    result = synthesizer.synthesize({"ai_tools": [article]})
    assert result["sections"]["ai_tools"][0]["url"] == article["url"]
    output = capsys.readouterr().out
    assert "dropped 1 entries" in output
    assert "ai_tools: prompt=1 grounded=0" in output


def test_social_grounding_rejects_other_category_url(monkeypatch):
    import json
    from src import synthesizer
    other = {"title": "Other", "url": "https://example.com/article"}
    response = {"sections": {"social": [{"title": "Other", "url": other["url"]}]}}
    monkeypatch.setattr(synthesizer, "call_local_cli", lambda *_: (json.dumps(response), "mock"))
    result = synthesizer.synthesize({"geo": [other], "social": []})
    assert result["sections"]["social"] == []
