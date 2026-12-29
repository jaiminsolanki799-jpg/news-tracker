# News tracker

Two personal news dashboards, built as a plain static website and kept fresh by
GitHub Actions. They are made to be read on a phone.

| Dashboard | What it tracks | Link (once GitHub Pages is on) |
| --- | --- | --- |
| Business Desk | ET Prime and Mint business headlines | https://jaiminsolanki799-jpg.github.io/news-tracker/et-prime/ |
| Startups & Tech | The CapTable, YourStory, StartupTalky, Entrackr, TechCrunch | https://jaiminsolanki799-jpg.github.io/news-tracker/website-news/ |
| Front page | Both editions | https://jaiminsolanki799-jpg.github.io/news-tracker/ |

This is a personal reading list. It is not affiliated with, endorsed by or connected
to any publisher named here. It shows headlines and, where a publisher puts a short
description in its own public feed, that description. No article text is copied.
Every headline links to the publisher's article; a link found through Google News
opens the article by way of Google. The three pages ask search engines not to list
them.

## What the dashboards do

- **Sections** across the top: one for each publisher, plus a **Valuation desk**
  (stories a valuation analyst should see: deals, funding, IPOs, results, ratings,
  rule changes) and **Saved** (stories you starred, kept even after they leave the
  archive).
- **Filters** drawer: Today / 3 days / 7 days / All, unread only, section and topic
  (Insolvency / IBC, GST, Income tax, MCA / ROC, SEBI, RBI, Audit, Valuation / M&A,
  Budget / policy). The button at the bottom of the drawer, for example **Show 42
  stories**, closes it. To see one publisher only, tap its name in the bar across
  the top, or type the name in the search box.
- Tap a headline to open the story. Every opened story has a **Read the original
  article** button.
- **Ask AI** on every story: opens Claude, ChatGPT or Perplexity with a ready-made
  question (summary, valuation angle, or deeper research), or copies it for Gemini.
  The app you choose under **My app** is the highlighted button, and it is the one
  **Summarise** opens. If you have your own Gemini key, the last part of the sheet
  can also show an answer on the page; this is optional.
- Search, read/unread tracking, day and night editions, and a **Feed status** panel
  at the foot of each dashboard that shows which sources worked on the last refresh.

Two things to know about what you see:

- **How far back it goes.** Stories are kept for up to 10 days. Each publisher keeps
  only its newest stories (420 on Business Desk, 200 on Startups & Tech, and about
  600 for a whole dashboard), so that a busy one cannot push the others out. Mint
  publishes well over a hundred stories a day, so Mint goes back about two to four
  days, also when you choose "7 days" or "All".
- **Stories with no date.** The ET Prime page does not say when a story was
  published. Such a story shows "seen 5m ago" (when this site first saw it) and says
  "date estimated" when you open it.

Starred stories, read marks, settings and, if you add one, your Gemini key are stored
only in the browser you use.

## Where the headlines come from

- **Mint, YourStory, StartupTalky, TechCrunch:** each publisher's own public RSS
  feed. The dashboard shows the headline and the short description from the feed,
  cut at 400 characters.
- **ET Prime:** the public ET Prime home page, plus a Google News search. Headlines
  only.
- **The CapTable and Entrackr:** a Google News search for each site, because no
  working feed was found for them. Headlines only.

How the program that collects them (the "fetcher") behaves:

- **It reads little.** Only the feeds and the one page listed above. It never opens
  an article, never signs in anywhere, and copies no article text.
- **It says who it is.** Every request gives the name `news-tracker` and the address
  of this repository (in its "User-Agent"), so a publisher can see who is asking.
- **It obeys robots.txt for web pages.** `robots.txt` is the file in which a website
  says what programs may read. Before the fetcher reads the ET Prime page it reads
  that website's `robots.txt`. If the page is not allowed, it is not read and Feed
  status says "not allowed by robots.txt". If `robots.txt` cannot be read, the page
  is skipped until the next refresh. RSS feeds are published for programs to read
  and are not checked this way.
- **It does not hurry.** It waits one second before asking the same website again.
- **It asks rarely.** One refresh makes **11 requests** when every website answers
  the first time: one for each of the 10 feeds and pages, and one for `robots.txt`.
  By website: Google News 3, Mint 3, the ET site 2 (`robots.txt` and the home page),
  YourStory 1, StartupTalky 1, TechCrunch 1. A website that fails with a connection
  or server error is asked one more time. The schedule allows at most 48 refreshes
  a day.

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
`scripts/fetch_news.py`, which reads the feeds and pages listed in `sources.json` and
rewrites `data/et-prime.json` and `data/website-news.json`; the workflow commits those
files and GitHub Pages publishes them a minute or two later.

GitHub does not promise the schedule. It often starts a run some minutes late, and
when GitHub is busy it can skip a run altogether. Nothing is lost: the next run
brings the same stories.

The Refresh button on a dashboard only reloads the latest published data. It does not
fetch new stories from the publishers. A dashboard left open looks for newer data by
itself every 15 minutes. To make GitHub fetch now, see "Start a refresh by hand" in
the next section.

## If the news stops updating

**What the page tells you.** Each dashboard has a line under its title:

- *"Updated 12 min ago · refreshes about every 30 minutes"*: all is well.
- *"Updated 12 min ago · 3 of 5 sources failed, see Feed status"*: the refresh ran,
  but at least half of the websites, or all of one publisher's, did not answer.
  Scroll down to **Feed status** to see which ones and why. This usually heals itself
  at the next refresh. One failed source out of several from the same publisher is
  shown in Feed status only.
- *"Last updated 5 hours ago. This page could not check for newer stories."*: your
  phone could not reach the site. Check your connection, then tap the round-arrow
  Refresh button at the top.
- *"Last updated 5 hours ago. The automatic refresh may have stopped."*: the page
  checked, and the newest published data is more than three hours old. Follow the
  steps below.

**Where to look.**

1. Open https://github.com/jaiminsolanki799-jpg/news-tracker in a browser and sign in.
2. Tap **Actions**. It is in the row of tabs under the repository name; on a phone,
   slide that row sideways.
3. Tap **Refresh news** in the list of workflows. You now see the runs, newest first,
   each with the time it started.

**What you may find, and what to do.**

- **A notice that the workflow is disabled.** Tap **Enable workflow**. GitHub
  switches a schedule off when a repository has had no activity for 60 days.
- **The newest run is hours old.** GitHub skipped the scheduled runs. Start one by
  hand (see below).
- **A red cross on the newest runs.** Tap the run, then **Fetch feeds and commit
  data**, then the step **Fetch feeds**. A line starting `FAIL` names a website and
  the reason. A line starting `ERROR` that mentions `sources.json` means the last
  edit of that file has a mistake: fix it or undo the edit. "Nothing could be
  fetched" means no website answered that time: wait for the next run.
- **Green ticks, but the page is still old.** Tap the Refresh button on the
  dashboard. If that does not help, open **Settings**, then **Pages**, and check that
  the site is still switched on.

A green tick means at least one website answered, not that all did. The Feed status
panel on each dashboard shows them one by one: "fetched" is how many entries the
website sent, "kept" is how many of those are in the dashboard now, and a failed one
gives the reason:

- *"timed out"*, *"connection failed"* or *"HTTP"* with a number from 500: the
  website was slow or down. It usually works again at the next refresh.
- *"HTTP 403"* or *"HTTP 429"*: the website turned the request away. If that lasts
  for days, the website may no longer accept programs.
- *"not allowed by robots.txt"*: the website asks programs not to read that page, and
  the fetcher respects that. That source then brings no stories. It is not a fault
  to repair.
- *"robots.txt could not be read"*: the page was skipped this time and is tried again
  at the next refresh.
- *"skipped: time budget used up"* or *"stopped: took longer than 90 seconds"*: the
  refresh ran out of time because websites were slow. It tries again at the next one.

**Start a refresh by hand.** On the **Refresh news** page tap **Run workflow**, leave
the branch on `main`, and tap the green **Run workflow** button. Wait about two
minutes, then tap the Refresh button on the dashboard.

Please do not close a gap by making the workflow start itself again or wait inside a
run. GitHub's rules for Actions restrict that, and the checks in this repository
object to it.

## Adding or changing a website

Edit `sources.json`. Each dashboard has a `sources` list. A normal RSS or Atom feed
looks like this (a made-up example: put in the real name and address):

```json
{ "name": "Example Site", "type": "rss", "url": "https://example.com/feed/", "group": "Example Site" }
```

For a site with no working feed, use a Google News search feed:

```json
{ "name": "Example Site", "type": "rss", "group": "Example Site",
  "url": "https://news.google.com/rss/search?q=site:example.com+when:2d&hl=en-IN&gl=IN&ceid=IN:en" }
```

Three slips stop every refresh until they are put right:

- two sources in one dashboard with the same `name`;
- a missing comma between two entries, or a comma after the last entry;
- an address that does not start with `https://`.

Optional settings for one source:

- `"category": "Markets"` gives all its stories that section label.
- `"exclude_title_pattern": "share price today|stock price live"` drops headlines
  that match, upper and lower case alike. It is used to keep out share-price pages
  and evergreen "Top 10" lists.
- `"min_title_words": 3` drops headlines with fewer words. The Google News searches
  use it, because they also return pages that are only a company name.
- `"type": "html"` with a `"link_pattern"` reads a web page instead of a feed and
  keeps only the links whose address matches. A page is read only when the site's
  `robots.txt` allows it.

Optional setting for a dashboard: `"max_items_per_group": 420` is the most stories
one publisher may hold in that dashboard.

After adding or removing a website, change three more places, because they are typed
by hand:

1. the line of names under the title, in that dashboard's `index.html` (the paragraph
   marked `tagline`);
2. the description on the front page, in the top `index.html` (the paragraph marked
   `edition-desc`);
3. the list and the number of requests in "Where the headlines come from" above, and
   the same number in `CLAUDE.md`. The automatic checks compare the number with
   `sources.json` and fail until it is right.

The topic keywords and the valuation-desk keywords are in the same file. A keyword
written with a space also finds the hyphenated spelling ("market cap" finds
"market-cap"). Saving a change to `sources.json` on `main` starts a refresh, and a new
headline rule also clears matching stories out of the archive.

Every added website means more requests to somebody else's server, up to 48 times a
day. Add only what you read.

## Running it on a computer

Only Python 3 is needed. There is nothing to install for the site itself.

```bash
python3 -m http.server 8000                          # then open http://localhost:8000/
python3 scripts/fetch_news.py --data-dir /tmp/news   # full run; the files go to /tmp/news, not into data/
python3 scripts/fetch_news.py --dry-run              # the same downloads; prints a summary, writes nothing
```

The first command only shows the site with the data files already in your copy. The
other two contact every publisher (11 requests each time), so run them rarely.
Without `--data-dir` the fetcher rewrites `data/*.json` in your copy. GitHub commits
those files itself, so undo that before you pull or push: `git checkout -- data`.

## Tests

```bash
python3 -m venv .venv
.venv/bin/python -m pip install pytest
.venv/bin/python -m pytest -q
```

The tests are offline: they never contact a news site. CI runs them on every pull
request and every push to `main`.

## Layout

```
index.html              front page with the two editions
et-prime/index.html     Business Desk dashboard (the folder keeps its first name)
website-news/index.html Startups & Tech dashboard
assets/                 app.js, home.js, theme.js, style.css, prime.css,
                        icon.svg, apple-touch-icon.png (home-screen icon)
data/                   et-prime.json, website-news.json (written by the fetcher)
sources.json            feeds and pages, headline rules, topic and valuation-desk keywords
scripts/fetch_news.py   the fetcher (Python standard library only)
tests/                  offline pytest suite
.github/workflows/      ci.yml (checks) and refresh.yml (scheduled refresh)
```
