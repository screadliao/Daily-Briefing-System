# Daily Briefing System

Auto-generate a daily morning briefing and render structured JSON, plain text, and HTML outputs for local delivery.

## Flow

```text
fetcher -> deduplicator / freshness -> synthesizer (local claude/codex CLI) -> formatter -> delivery
```

## Synthesis Engine

- `src/synthesizer.py` runs synthesis through local CLI tools: `claude -p` first (default model `claude-sonnet-5-5`, override via `BRIEFING_CLAUDE_MODEL`), falling back to `codex exec` (default model `gpt-6.1-terra`, override via `BRIEFING_CODEX_MODEL`).
- CLI binaries can be overridden with `BRIEFING_CLAUDE_BIN` and `BRIEFING_CODEX_BIN`.
- **Historical / retired (歷史／已退役)**: Direct API-key synthesis (`ANTHROPIC_API_KEY` / `OPENAI_API_KEY`) is retired; `src/synthesizer.py` strips those environment variables so local CLIs use their own local authentication.

## Quick Start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env
.venv/bin/python main.py --dry-run --save-html preview.html
```

- `--dry-run` prints JSON, writes `preview.html` / `latest.json` / `latest.txt`, and skips delivery.
- If local CLI synthesis fails and produces a fallback payload, `main.py` exits non-zero so the caller can alert or retry.

## Scheduling & GitHub Actions

- Scheduled runs are executed locally (not via GitHub Actions).
- `.github/workflows/briefing.yml` is **disabled (歷史／已停用)** because synthesis requires local `claude` / `codex` CLI runtimes rather than cloud API-key runners.
- The `gh-pages` branch is no longer updated, so the `seen_urls` seed is frozen.
