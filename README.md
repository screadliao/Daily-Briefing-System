# Daily Briefing System

Auto-generate a weekday morning briefing for Scread and deliver it to email and/or Notion.

## Flow

```text
fetcher -> synthesizer -> formatter -> delivery
```

## Quick Start

Use uv-managed CPython 3.13.13. Package versions in requirements.txt are minimums, so a rebuild may resolve newer dependencies.

```bash
uv venv --python 3.13.13 .venv
uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env
.venv/bin/python main.py --dry-run --save-html preview.html
```

`--dry-run` prints JSON and skips delivery.

If `ANTHROPIC_API_KEY` is missing during dry run, the system falls back to a deterministic local summary so the pipeline remains testable.
