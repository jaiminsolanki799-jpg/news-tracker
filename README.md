# News tracker

Two personal news dashboards, built as a plain static website and kept fresh by
GitHub Actions. They are made to be read on a phone.

| Dashboard | What it tracks | Link (once GitHub Pages is on) |
| --- | --- | --- |
| Prime & Mint | ET Prime and Mint business headlines | https://jaiminsolanki799-jpg.github.io/news-tracker/et-prime/ |
| Startups & Tech | The CapTable, YourStory, StartupTalky, Entrackr, TechCrunch | https://jaiminsolanki799-jpg.github.io/news-tracker/website-news/ |
| Front page | Both editions | https://jaiminsolanki799-jpg.github.io/news-tracker/ |

This is a personal reading list. It is not affiliated with any publisher. It shows
headlines and the short descriptions that publishers put in their public feeds, and
every headline links to the original article.

## What the dashboards do

- **Sections** across the top, including a **Valuation desk** (stories a valuation
  analyst should see: deals, funding, IPOs, results, ratings, rule changes) and
  **Saved** (stories you starred, kept even after they leave the 10-day archive).
- **Filters** drawer: Today / 3 days / 7 days / All, unread only, section, topic
  (Insolvency / IBC, GST, Income tax, MCA / ROC, SEBI, RBI, Audit, Valuation / M&A,
  Budget / policy) and source.
- **Ask AI** on every story: opens Claude, ChatGPT or Perplexity with a ready-made
  prompt (summary, valuation angle, or deeper research), or copies it for Gemini.
- Search, read/unread tracking, day and night editions, and a feed-status panel that
  shows which sources worked on the last refresh.

Starred stories, read marks and settings are stored only in the browser you use.

## One-time setup on GitHub

1. **Make the repository public.** Settings, then General, scroll to the bottom
   "Danger Zone", then "Change visibility" and choose Public. Free GitHub Pages only
   works for public repositories.
2. **Turn on GitHub Pages.** Settings, then Pages. Under "Build and deployment" choose
   Source "Deploy from a branch", Branch `main`, folder `/ (root)`, then Save.
3. Wait about two minutes, then open the links in the table above.

## How the news gets refreshed

The workflow `.github/workflows/refresh.yml` runs on GitHub's schedule at minutes 7
and 37 of every hour. Each run takes about a minute: it runs
`scripts/fetch_news.py`, which reads the feeds listed in `sources.json` and rewrites
`data/et-prime.json` and `data/website-news.json`; the workflow commits those files and
GitHub Pages publishes them. GitHub may start scheduled runs a few minutes late.

To refresh by hand: open the repository's **Actions** tab, choose **Refresh news**,
press **Run workflow**, then the green **Run workflow** button.

The Refresh button on a dashboard only reloads the latest published data. It does not
fetch new stories from the publishers.

Each dashboard shows when its data was last updated and warns when it is more than
three hours old.

## Adding or changing a website

Edit `sources.json`. Each dashboard has a `sources` list. A normal RSS or Atom feed
looks like this:

```json
{ "name": "TechCrunch", "type": "rss", "url": "https://techcrunch.com/feed/", "group": "TechCrunch" }
```

For a site with no working feed, use a Google News search feed:

```json
{ "name": "Entrackr", "type": "rss", "group": "Entrackr",
  "url": "https://news.google.com/rss/search?q=site:entrackr.com+when:2d&hl=en-IN&gl=IN&ceid=IN:en" }
```

The topic keywords and the valuation-desk keywords are in the same file. Saving a
change to `sources.json` on `main` starts a refresh.

## Running it on a computer

Only Python 3 is needed. There is nothing to install for the site itself.

```bash
python3 scripts/fetch_news.py            # fetch every feed and rewrite data/*.json
python3 scripts/fetch_news.py --dry-run  # show what would be fetched, write nothing
python3 -m http.server 8000              # then open http://localhost:8000/
```

## Tests

```bash
python3 -m pip install pytest
python3 -m pytest -q
```

The tests are offline: they never contact a news site. CI runs them on every pull
request and every push to `main`.

## Layout

```
index.html              front page with the two editions
et-prime/index.html     Prime & Mint dashboard
website-news/index.html Startups & Tech dashboard
assets/                 app.js, home.js, theme.js, style.css, prime.css
data/                   et-prime.json, website-news.json (written by the fetcher)
sources.json            feeds, topic keywords, valuation-desk keywords
scripts/fetch_news.py   the fetcher (Python standard library only)
tests/                  offline pytest suite
.github/workflows/      ci.yml (tests) and refresh.yml (scheduled refresh)
```
