# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Who you are working with

- Address the user as **Jaimin**.
- Jaimin works in accounting and audit, not software engineering. Prefer plain
  explanations, and spell out exactly where to click or what to run.
- He reads the dashboards on an iPhone, so check every visual change at 390px wide.

## What this repository is

Two static news dashboards served by GitHub Pages from the `main` branch root, plus a
small Python fetcher that GitHub Actions runs on a schedule. See `README.md`.

## Rules

- **No client data, ever.** This repository is public. No financial statements,
  ledgers, bank statements, PAN/TAN/GSTIN/DIN numbers, audit evidence, credentials or
  tokens. Nothing personal about anyone.
- **Keep the refresh a plain scheduled job.** `.github/workflows/refresh.yml` runs on a
  cron schedule, does one short fetch, commits, and ends. Never make a workflow start
  another run of itself, never wait or sleep inside a runner to space runs out, and
  never add a personal access token for scheduling. GitHub's terms restrict that kind
  of Actions use, and CI rejects it.
- **Dependency-light.** The fetcher uses only the Python standard library. The site is
  vanilla HTML, CSS and JavaScript with no build step, no package manager and no CDN
  scripts. Keep it that way.
- **Do not brand a page as a publisher.** Publishers are named as sources only. Do not
  use a real publisher's name or logo as a masthead or page title.
- **Never invent news.** `data/*.json` is written only by the fetcher from real feeds.
- **Treat feed text as untrusted.** Escape everything before it reaches the page and
  only allow `http`/`https` links. Every page carries a Content-Security-Policy, so no
  inline scripts and no inline `style` attributes.
- All URLs inside the site are relative, because Pages serves it under
  `/news-tracker/`.

## Testing

```bash
python3 -m pytest -q                              # fetcher tests, offline
for f in assets/*.js; do node --check "$f"; done  # JavaScript syntax
python3 -m http.server 8000                       # then check the pages in a browser
```

CI runs the tests on every pull request and every push to `main`.

## Working agreements

- Branch for changes and open a pull request rather than committing to `main`.
- `data/*.json` is committed by the refresh workflow. Do not hand-edit it, and do not
  commit it from a feature branch (it causes merge conflicts).
