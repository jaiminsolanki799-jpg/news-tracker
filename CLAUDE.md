# CLAUDE.md

Guidance for Claude Code when working in this repository.

## Who you are working with

- Address the user as **Jaimin**.
- The owner is not a software engineer. Prefer plain explanations, and spell out
  exactly where to click or what to run.
- The dashboards are read on a phone, so check every visual change at 390px wide.

## What this repository is

Two static news dashboards served by GitHub Pages from the `main` branch root, plus a
small Python fetcher that GitHub Actions runs on a schedule. See `README.md`.

The first dashboard is called **Business Desk**. Its folder, its key and its data file
keep the first name, `et-prime` (`et-prime/`, `data/et-prime.json`), so that saved
links, stars and read marks keep working. Do not rename them. The second dashboard is
**Startups & Tech** (`website-news`).

## Rules

- **No client data, ever.** This repository is public. No financial statements,
  ledgers, bank statements, PAN/TAN/GSTIN/DIN numbers, audit evidence, credentials or
  tokens. Nothing personal about anyone. About the owner, the first name above is all
  this repository says: no occupation, employer, device or contact details, here or
  in `README.md`.
- **Keep every workflow a plain job.** `.github/workflows/refresh.yml` runs on a
  cron schedule, does one short fetch, commits, and ends. Never make a workflow start
  or re-run a workflow, never wait or sleep inside a runner to space runs out or to
  keep a job alive, and never add a personal access token or any other secret. Use
  only GitHub's own actions (`actions/...`). GitHub's terms restrict that kind of
  Actions use. CI looks for the obvious forms in every workflow file, but it is a
  tripwire, not proof: read every workflow change line by line. This rule is about
  runs, not about the fetcher: its one-second pause between two requests to the same
  website is intended.
- **Be a polite reader.** One run makes 11 requests (10 feeds and pages plus one
  `robots.txt`) and GitHub runs it up to 48 times a day. Do not add sources or raise
  the cadence without the owner's say-so. Do not run the fetcher against the real
  sites to test a change: `--dry-run` contacts every publisher too. Use the fixtures
  under `tests/fixtures/`, and if a real run is truly needed, do it once, with
  `--data-dir` pointing outside the repository. Keep the `robots.txt` check for web
  pages, the User-Agent that names this repository, and the pause.
- **Keep the README honest about sources.** When a source is added or removed, update
  "Where the headlines come from" in `README.md` (the list and the number of
  requests), the number in the rule above (CI compares both numbers with
  `sources.json`), and the two hand-typed lists of names: the `tagline` paragraph in
  that dashboard's `index.html` and the `edition-desc` paragraph in the front
  `index.html`.
- **Dependency-light.** The fetcher uses only the Python standard library. The site is
  vanilla HTML, CSS and JavaScript with no build step, no package manager and no CDN
  scripts. Keep it that way.
- **Do not brand a page as a publisher.** Publishers are named as sources only. Do not
  use a real publisher's name or logo as a masthead or page title. Every page says
  "Personal reading list · not affiliated with any publisher" and asks search engines
  not to list it (`noindex`); keep both.
- **Never invent news.** `data/*.json` is written only by the fetcher, from the real
  feeds and pages.
- **Treat feed text as untrusted.** Escape everything before it reaches the page and
  only allow `http`/`https` links. Every page carries a Content-Security-Policy, so no
  inline scripts and no inline `style` attributes.
- All URLs inside the site are relative, because Pages serves it under
  `/news-tracker/`.
- **Change the `?v=` number when assets change.** The three pages load their
  stylesheets and scripts as `style.css?v=2`, `app.js?v=2` and so on. Whenever an HTML
  page and a script or stylesheet change together, raise the number on every changed
  asset, on all three pages, in the same change. Otherwise a browser can pair a fresh
  page with an old cached script, or the other way round.

## Testing

```bash
python3 -m pytest -q                              # fetcher tests, offline
for f in assets/*.js; do node --check "$f"; done  # JavaScript syntax
python3 -m http.server 8000                       # then check the pages in a browser
```

These three contact nobody. `python3 scripts/fetch_news.py` contacts every publisher,
with `--dry-run` as well, and unless `--dry-run` or `--data-dir` is given it rewrites
`data/*.json`: see "Be a polite reader" above.

CI runs the tests on every pull request and every push to `main`.

## Working agreements

- Branch for changes and open a pull request rather than committing to `main`.
- `data/*.json` is committed by the refresh workflow. Do not hand-edit it, and do not
  commit it from a feature branch (it causes merge conflicts).
