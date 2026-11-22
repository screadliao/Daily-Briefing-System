from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from src.deduplicator import normalize_url
from src.entries import ENTRY_SCHEMA, entry_text, normalize_entries, source_from_url
from src.sources import SOURCES
from src.watchlist import WATCHLIST

import shutil
import subprocess
import tempfile

CLAUDE_BIN = os.environ.get("BRIEFING_CLAUDE_BIN", str(Path.home() / ".local" / "bin" / "claude"))
CODEX_BIN = os.environ.get("BRIEFING_CODEX_BIN", str(Path.home() / ".local" / "bin" / "codex"))
CLI_TIMEOUT = int(os.environ.get("BRIEFING_CLI_TIMEOUT", "900"))


_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_CONTEXT_FILE = _PROJECT_ROOT / "context.md"

_FALLBACK_PROMPT = """你是一個專業早報撰稿人，為台灣科技公司 PM Head 提供每日簡報。請只輸出符合指定 schema 的 JSON。"""


def load_context_md() -> str:
    if _CONTEXT_FILE.exists():
        return _CONTEXT_FILE.read_text(encoding="utf-8").strip()
    return _FALLBACK_PROMPT


SYSTEM_PROMPT = load_context_md()

BRIEFING_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "produce_briefing",
        "description": "產出今日早報結構化資料",
        "parameters": {
        "type": "object",
        "properties": {
            "date": {
                "type": "string",
                "description": "日期，格式 YYYY年MM月DD日 星期X",
            },
            "headline": {
                "type": "string",
                "description": "今日最重要一件事，15字內",
            },
            "watchlist": {
                "type": "array",
                "items": ENTRY_SCHEMA,
                "description": "追蹤議題更新，依重要性排序，來源足夠時 3–6 則；title 為議題",
            },
            "retail_hospitality_ai": {
                "type": "array",
                "items": ENTRY_SCHEMA,
                "description": "重點版面：AI 在零售 / 餐飲 / Hotel 應用趨勢分析（self-checkout、AI kiosk、電腦視覺防損、AI 點餐、飯店自助入住、個人化行銷、無人商店、供應鏈 AI 等），聚焦趨勢解讀，依重要性排序，來源足夠時 5–8 則，無資料則輸出空陣列",
            },
            "pos_kiosk_dynamics": {
                "type": "array",
                "items": ENTRY_SCHEMA,
                "description": "POS / Kiosk / Self-checkout 競品動態（Partner Tech、Elo、Zebra、商米、Flytech、Posiflex、NCR、Toshiba Tec 在 AI 應用上的更新），獨立版面，依重要性排序，來源足夠時 5–8 則，title 以公司名開頭，無資料則輸出空陣列",
            },
            "retail_market_data": {
                "type": "array",
                "items": ENTRY_SCHEMA,
                "description": "零售市場研調數據（POS/Self-checkout/Kiosk/Retail Media 等市場規模、成長率、CAGR、滲透率，來自 IHL、RBR、ABI Research、Gartner、MarketsandMarkets、Grand View Research 等研調機構），獨立版面，依重要性排序，來源足夠時 5–8 則，summary 必須帶具體數字/研判，無資料則輸出空陣列",
            },
            "sections": {
                "type": "object",
                "properties": {
                    "geo":         {"type": "array", "items": ENTRY_SCHEMA, "description": "依重要性排序，來源足夠時 5–8 則，不足照實際數量"},
                    "finance":     {"type": "array", "items": ENTRY_SCHEMA, "description": "依重要性排序，來源足夠時 5–8 則，不足照實際數量"},
                    "ai_tech":     {"type": "array", "items": ENTRY_SCHEMA, "description": "依重要性排序，來源足夠時 5–8 則，不足照實際數量"},
                    "ai_tools":    {"type": "array", "items": ENTRY_SCHEMA, "description": "依重要性排序，來源足夠時 5–8 則，不足照實際數量"},
                    "social":      {"type": "array", "items": ENTRY_SCHEMA, "description": "依重要性排序，來源足夠時 5–8 則，不足照實際數量"},
                },
                "required": ["geo", "finance", "ai_tech", "ai_tools", "social"],
            },
            "keywords": {
                "type": "array",
                "items": {"type": "string"},
                "description": "4個關鍵字",
            },
        },
        "required": ["date", "headline", "watchlist", "retail_hospitality_ai", "pos_kiosk_dynamics", "retail_market_data", "sections", "keywords"],
        },
    },
}

WEEKDAYS = "一二三四五六日"


def extract_schema(tool: dict[str, Any]) -> dict[str, Any]:
    """Extract the plain JSON schema from an OpenAI function tool def."""
    return tool.get("function", tool).get("parameters", tool)


def _cli_env() -> dict[str, str]:
    """CLI 走本機訂閱登入，不吃 API key：移除會讓 CLI 改走 API 計費的變數。"""
    env = {k: v for k, v in os.environ.items()
           if k not in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "PYTHONPATH")}
    import getpass
    env.setdefault("USER", getpass.getuser())  # claude CLI 讀 Keychain 憑證需要 USER/LOGNAME
    env.setdefault("LOGNAME", env["USER"])
    env.setdefault("HOME", str(Path.home()))
    home_bin = str(Path.home() / ".local" / "bin")
    env["PATH"] = ":".join([home_bin, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", env.get("PATH", "")])
    return env


def _resolve_bin(path: str, name: str) -> str | None:
    if path and Path(path).exists():
        return path
    return shutil.which(name, path=_cli_env()["PATH"])


def call_local_cli(system_msg: str, prompt: str) -> tuple[str, str]:
    """用本機 CLI 做彙整：先 claude -p，失敗改 codex exec。回傳 (文字, 使用的 CLI)。不呼叫任何 API。"""
    full_prompt = system_msg + "\n\n" + prompt
    errors: list[str] = []
    claude = _resolve_bin(CLAUDE_BIN, "claude")
    if claude:
        try:
            r = subprocess.run(
                [claude, "-p", "--model", os.environ.get("BRIEFING_CLAUDE_MODEL", "claude-sonnet-5-5"), "--output-format", "text", "--no-session-persistence", "--disallowedTools", "*"],
                input=full_prompt, capture_output=True, text=True, timeout=CLI_TIMEOUT, env=_cli_env(),
                cwd=tempfile.gettempdir(),
            )
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.strip(), "claude"
            errors.append(f"claude exit {r.returncode}: {(r.stderr or r.stdout)[:200]}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"claude {type(exc).__name__}: {exc}")
    else:
        errors.append("claude CLI not found")
    codex = _resolve_bin(CODEX_BIN, "codex")
    if codex:
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "last.txt"
            try:
                r = subprocess.run(
                    [codex, "exec", "-m", os.environ.get("BRIEFING_CODEX_MODEL", "gpt-6.1-terra"), "--skip-git-repo-check", "--ephemeral", "-s", "read-only", "-o", str(out), "-"],
                    input=full_prompt, capture_output=True, text=True, timeout=CLI_TIMEOUT, env=_cli_env(), cwd=td,
                )
                text = out.read_text(encoding="utf-8").strip() if out.exists() else ""
                if r.returncode == 0 and text:
                    return text, "codex"
                errors.append(f"codex exit {r.returncode}: {(r.stderr or '')[-200:]}")
            except Exception as exc:  # noqa: BLE001
                errors.append(f"codex {type(exc).__name__}: {exc}")
    else:
        errors.append("codex CLI not found")
    raise RuntimeError("; ".join(errors))


def synthesize(
    raw_articles: dict[str, list[dict[str, str]]],
    brave_articles: list[dict[str, str]] | None = None,
    today: datetime | None = None,
    retail_hospitality_articles: list[dict[str, str]] | None = None,
    pos_competitor_articles: list[dict[str, str]] | None = None,
    market_intel_articles: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    today = today or datetime.now()
    today_str = format_tw_date(today)
    article_dump = format_articles_for_prompt(raw_articles)

    watchlist_line = f"追蹤議題：{' / '.join(WATCHLIST)}\n\n" if WATCHLIST else ""
    brave_section = _format_brave_for_prompt(brave_articles) if brave_articles else ""
    retail_hospitality_section = (
        _format_topic_search_for_prompt(
            retail_hospitality_articles,
            "【AI 零售 / 餐飲 / Hotel 應用趨勢 - 獨立版面】",
        )
        if retail_hospitality_articles
        else ""
    )
    pos_competitor_section = (
        _format_topic_search_for_prompt(
            pos_competitor_articles,
            "【POS / Kiosk / Self-checkout 競品動態 - 獨立版面】",
        )
        if pos_competitor_articles
        else ""
    )
    market_intel_section = (
        _format_topic_search_for_prompt(
            market_intel_articles,
            "【零售市場研調數據 - 獨立版面】",
        )
        if market_intel_articles
        else ""
    )
    prompt = (
        f"今天是 {today_str}。{watchlist_line}{brave_section}"
        f"{retail_hospitality_section}{pos_competitor_section}{market_intel_section}"
        f"以下是今日抓取的文章，請產出早報 JSON：\n\n{article_dump}"
    )

    last_error: Exception | None = None
    system_msg = SYSTEM_PROMPT + (
        "\n\n請只輸出一個符合下列 schema 的 JSON 物件（不要有 markdown、不要說明文字）：\n"
        + json.dumps(extract_schema(BRIEFING_TOOL), ensure_ascii=False, indent=2)
    )
    for attempt in range(2):
        raw_text = ""
        try:
            raw_text, used = call_local_cli(system_msg, prompt)
            print(f"[synthesizer] synthesized via local CLI: {used}")
            briefing = extract_json(raw_text)
            known = collect_prompt_articles(
                raw_articles, brave_articles, retail_hospitality_articles,
                pos_competitor_articles, market_intel_articles,
            )
            briefing = ground_briefing(briefing, known)
            sections = briefing.get("sections") or {}
            for category in SOURCES:
                print(f"[synthesizer] {category}: prompt={len(raw_articles.get(category, [])[:20])} grounded={len(sections.get(category, []))}")
            for category, articles in (("watchlist", brave_articles), ("retail_hospitality_ai", retail_hospitality_articles),
                                       ("pos_kiosk_dynamics", pos_competitor_articles), ("retail_market_data", market_intel_articles)):
                print(f"[synthesizer] {category}: prompt={len(articles or [])} grounded={len(briefing.get(category, []))}")
            if not _is_fallback(briefing):
                for category in ("ai_tools", "social"):
                    articles = raw_articles.get(category, [])[:20]
                    if not sections.get(category) and articles:
                        selected = list(articles)
                        if category == "social":
                            positions = []
                            scored = []
                            for i, article in enumerate(selected):
                                match = re.search(r"\bScore:\s*(-?\d+)", str(article.get("summary") or ""), re.IGNORECASE)
                                if match and "reddit.com/" in str(article.get("url") or "").lower():
                                    positions.append(i)
                                    scored.append((int(match.group(1)), article))
                            for i, (_, article) in zip(positions, sorted(scored, key=lambda item: item[0], reverse=True)):
                                selected[i] = article
                        sections[category] = [{
                            "title": article.get("title") or "",
                            "url": article.get("url") or "",
                            "source": article.get("source") or source_from_url(article.get("url") or ""),
                            "published": article.get("published") or "",
                            "summary": str(article.get("summary") or "")[:SUMMARY_PROMPT_CHARS],
                            "why_it_matters": "",
                        } for article in selected[:8]]
                        print(f"[synthesizer] {category}: fallback filled {len(sections[category])} entries")
                briefing["sections"] = sections
            return briefing
        except Exception as exc:  # pragma: no cover
            last_error = exc
            if raw_text:
                # CLI 有回應但解析/落地失敗：留下原始輸出前後各 500 字，事後才能判斷是截斷還是拒答
                print(
                    f"[synthesizer] attempt {attempt + 1} failed ({type(exc).__name__}: {exc}); "
                    f"raw_len={len(raw_text)} head={raw_text[:500]!r} tail={raw_text[-500:]!r}"
                )
            if attempt < 1:
                time.sleep(5)

    print(f"[synthesizer] local CLI failed after retries, falling back: {last_error}")
    return build_fallback_briefing(raw_articles, today_str)


def _is_fallback(briefing: dict[str, Any]) -> bool:
    """Detect a degraded fallback briefing (LLM failed → truncated titles, empty sections)."""
    if not isinstance(briefing, dict):
        return True
    # Fallback 產物特徵：watchlist/新版面全空且 sections 用截斷標題
    empty_llm_boards = not (briefing.get("watchlist") or briefing.get("retail_hospitality_ai")
                            or briefing.get("pos_kiosk_dynamics") or briefing.get("retail_market_data"))
    if not empty_llm_boards:
        return False
    for cat_items in (briefing.get("sections") or {}).values():
        for item in cat_items or []:
            if "建議追蹤原文與後續市場反應" in entry_text(item):
                return True
    return False


SUMMARY_PROMPT_CHARS = 300


def _article_line(item: dict[str, str]) -> str:
    """title | url | [published] | summary — published/summary only when present."""
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "").strip()
    parts = [title, url]
    published = str(item.get("published") or "").strip()
    if published:
        parts.append(f"發布:{published}")
    summary = str(item.get("summary") or "").strip()
    if summary:
        parts.append(summary[:SUMMARY_PROMPT_CHARS])
    return " | ".join(parts)


def collect_prompt_articles(*groups: Any) -> dict[str, dict[str, str]]:
    """normalized URL -> article, for every article the model was shown."""
    known: dict[str, dict[str, str]] = {}

    def add(items: Any) -> None:
        for item in items or []:
            url = str(item.get("url") or "").strip() if isinstance(item, dict) else ""
            if url:
                known.setdefault(normalize_url(url), item)

    for group in groups:
        if isinstance(group, dict):
            for items in group.values():
                add(items)
        else:
            add(group)
    return known


def ground_briefing(briefing: dict[str, Any], known: dict[str, dict[str, str]]) -> dict[str, Any]:
    """Normalise entries to objects and drop any whose URL was not in the fetched articles.

    published is taken from the fetched article, never from the model, so an
    entry cannot carry an invented date or link.
    """
    dropped = 0

    def ground(value: Any) -> list[dict[str, str]]:
        nonlocal dropped
        kept = []
        for entry in normalize_entries(value):
            article = known.get(normalize_url(entry["url"])) if entry["url"] else None
            if article is None:
                dropped += 1
                continue
            entry["published"] = str(article.get("published") or "").strip()
            if not entry["source"]:
                entry["source"] = source_from_url(entry["url"])
            kept.append(entry)
        return kept

    for key in ("watchlist", "retail_hospitality_ai", "pos_kiosk_dynamics", "retail_market_data"):
        briefing[key] = ground(briefing.get(key))
    sections = briefing.get("sections")
    if isinstance(sections, dict):
        briefing["sections"] = {key: ground(value) for key, value in sections.items()}
    if dropped:
        print(f"[synthesizer] dropped {dropped} entries without a fetched-source URL")
    return briefing


def _format_topic_search_for_prompt(articles: list[dict[str, str]], header: str) -> str:
    lines = [header]
    for item in articles:
        topic = re.sub(r"^(brave|tavily|exa):", "", item.get("source", ""))
        line = f"- [{topic}] {_article_line(item)}"
        lines.append(line)
    lines.append("")
    return "\n".join(lines) + "\n"


def _format_brave_for_prompt(brave_articles: list[dict[str, str]]) -> str:
    lines = ["【即時搜尋補充 - Watchlist 議題】"]
    for item in brave_articles:
        topic = re.sub(r"^(brave|tavily|exa):", "", item.get("source", ""))
        line = f"- [{topic}] {_article_line(item)}"
        lines.append(line)
    lines.append("")
    return "\n".join(lines) + "\n"


def format_articles_for_prompt(raw_articles: dict[str, list[dict[str, str]]]) -> str:
    lines: list[str] = []
    for category, config in SOURCES.items():
        label = config["label"]
        items = raw_articles.get(category, [])
        lines.append(f"[{category}] {label}")
        if not items:
            lines.append("- 無新資訊")
            continue
        for item in items[:20]:
            lines.append(f"- {_article_line(item)}")
        lines.append("")
    return "\n".join(lines).strip()


_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)


def extract_json(raw_text: str) -> dict[str, Any]:
    candidate = raw_text.strip()
    parsed = _try_json_loads(candidate)
    if parsed is not None:
        return parsed

    fence_match = _CODE_FENCE_RE.search(candidate)
    if fence_match:
        parsed = _try_json_loads(fence_match.group(1).strip())
        if parsed is not None:
            return parsed

    balanced = _extract_balanced_object(candidate)
    if balanced is not None:
        parsed = _try_json_loads(balanced)
        if parsed is not None:
            return parsed

    repaired = _try_repair_truncated_json(candidate)
    if repaired is not None:
        return repaired
    raise ValueError("Model response does not contain valid JSON object.")


def _try_json_loads(text: str) -> dict[str, Any] | None:
    try:
        result = json.loads(text)
    except json.JSONDecodeError:
        return None
    return result if isinstance(result, dict) else None


def _extract_balanced_object(text: str) -> str | None:
    start = text.find("{")
    if start == -1:
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def _try_repair_truncated_json(text: str) -> dict[str, Any] | None:
    start = text.find("{")
    if start == -1:
        return None
    truncated = text[start:]
    if truncated.count('"') % 2:
        truncated += '"'
    open_braces = truncated.count("{") - truncated.count("}")
    open_brackets = truncated.count("[") - truncated.count("]")
    truncated = truncated.rstrip().rstrip(",")
    return _try_json_loads(truncated + "]" * max(open_brackets, 0) + "}" * max(open_braces, 0))


def format_tw_date(today: datetime) -> str:
    weekday = WEEKDAYS[today.weekday()]
    return f"{today:%Y年%m月%d日} 星期{weekday}"


def build_fallback_briefing(
    raw_articles: dict[str, list[dict[str, str]]],
    today_str: str,
) -> dict[str, Any]:
    sections: dict[str, list[str]] = {}
    keyword_seed: list[str] = []

    for category in SOURCES:
        if category == "pos_kiosk_dynamics":
            continue
        items = raw_articles.get(category, [])
        bullets: list[str] = []
        for item in items[:3]:
            title = item.get("title", "未命名文章")
            source = item.get("source", "")
            source_name = source.split("/")[2] if "://" in source else source
            bullets.append(f"• **{title[:28]}**；來源 {source_name}，建議追蹤原文與後續市場反應。")
            keyword_seed.extend(extract_keywords(title))
        if not bullets:
            bullets = ["• 今日此分類暫無明顯新訊，可延續觀察既有議題與主要供應鏈動態。"]
        sections[category] = bullets

    keywords = unique_preserve_order(keyword_seed)[:4] or ["台灣科技", "半導體", "AI", "供應鏈"]
    headline = pick_headline(raw_articles)
    return {
        "date": today_str,
        "headline": headline,
        "watchlist": [],
        "retail_hospitality_ai": [],
        "pos_kiosk_dynamics": [],
        "retail_market_data": [],
        "sections": sections,
        "keywords": keywords,
    }


def extract_keywords(title: str) -> list[str]:
    cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff ]+", " ", title)
    tokens = [token for token in cleaned.split() if len(token) >= 2]
    return tokens[:3]


def unique_preserve_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item in seen:
            continue
        seen.add(item)
        ordered.append(item)
    return ordered


def pick_headline(raw_articles: dict[str, list[dict[str, str]]]) -> str:
    for category in ("tech", "ai_tech", "finance", "geo", "ai_tools", "social"):
        items = raw_articles.get(category, [])
        if items:
            return items[0].get("title", "今日重點整理")[:15]
    return "今日重點整理"
