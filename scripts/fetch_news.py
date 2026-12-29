#!/usr/bin/env python3
"""Fetch the news feeds listed in sources.json and write the dashboard data files.

What this script does, in plain words
-------------------------------------
1. Reads ``sources.json``: the list of websites, the topic keywords and the
   valuation-desk keywords.
2. Downloads every feed or page, one after the other.
3. Turns each story into one tidy record: headline, link, summary, date and tags.
4. Mixes the new stories with the ones saved earlier, drops anything older than the
   retention period, and writes ``data/<dashboard>.json`` for the website to read.

How to run it
-------------
    python3 scripts/fetch_news.py              fetch everything and rewrite data/*.json
    python3 scripts/fetch_news.py --dry-run    fetch and report, but write nothing
    python3 scripts/fetch_news.py et-prime     only that dashboard
    python3 scripts/fetch_news.py --init-empty write empty data files (no stories)

Only the Python standard library is used, so there is nothing to install.
One website failing never stops the others; the reason is printed and also saved in
the data file, where the dashboard's status panel shows it.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import html
import http.client
import json
import os
import re
import sys
import tempfile
import time
import traceback
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.entities import name2codepoint
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

# ----------------------------------------------------------------------------
# Settings that rarely change
# ----------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "sources.json"
DEFAULT_DATA_DIR = ROOT / "data"

NAIVE_TZ = timezone(timedelta(hours=5, minutes=30))  # a date with no time zone is India time
MAX_BYTES = 5 * 1024 * 1024       # never keep more than 5 MB of one response
REQUEST_TIMEOUT = 15              # seconds allowed for one request
RETRY_PAUSE = 0.5                 # seconds to wait before the single retry
TIME_BUDGET_SECONDS = 240         # the whole run must finish its downloads within this
BUDGET_ERROR = "skipped: time budget used up"

MAX_TEXT_CHARS = 200_000          # longer feed texts are cut before cleaning, to stay fast
SUMMARY_LIMIT = 400               # characters
TITLE_LIMIT = 300                 # characters; real headlines are far shorter
MIN_LINK_TITLE = 15               # shorter link texts on a web page are menus, not headlines
DEFAULT_MAX_PER_FETCH = 60
DEFAULT_RETENTION_DAYS = 10
DEFAULT_MAX_ITEMS = 600
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; news-tracker)"

TRACKING_PARAMS = {"fbclid", "gclid", "ref", "mc_cid", "mc_eid"}  # plus anything starting utm_
INDEX_WORDS = {"tag", "tags", "topic", "topics", "author", "authors", "category", "categories",
               "section", "sections", "search", "archive", "archives"}
FEED_ENDINGS = {"feed", "rss", "atom", "index", "home"}
SECTION_ACRONYMS = {"bfsi", "it", "ai", "esg", "ev", "fmcg", "msme", "ipo", "gst"}

ITEM_KEYS = ("id", "title", "link", "summary", "source", "group", "category", "publisher",
             "published", "date_known", "first_seen", "topics", "val_score", "val_signals")
SOURCE_KEYS = ("name", "group", "url", "ok", "fetched", "kept", "sample_date", "error")

Item = dict[str, Any]

# Two small seams so the tests can control time without really waiting.
monotonic = time.monotonic
_sleep = time.sleep


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------

def utc_now() -> datetime:
    """The current time in UTC. Only ``main`` asks the clock; every other function is handed ``now``."""
    return datetime.now(timezone.utc).replace(microsecond=0)


def iso(moment: datetime) -> str:
    """Write a date-time the way the data files store it: UTC, e.g. 2026-12-29T09:10:00Z."""
    return _as_utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


def _as_utc(moment: datetime) -> datetime:
    """Return the same moment in UTC, to the second. A moment with no zone is read as UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).replace(microsecond=0)


def _one_line(value: Any, limit: int = 160) -> str:
    """Squeeze any value into one short line of text (used for error messages)."""
    return " ".join(str(value).split())[:limit]


def _is_http_url(url: Any) -> bool:
    """True for a normal http:// or https:// address with a host and no embedded password."""
    if not isinstance(url, str):
        return False
    try:
        parts = urlsplit(url.strip())
        host = parts.hostname
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(host) and "@" not in parts.netloc


def _positive_int(value: Any, default: int) -> int:
    """Return ``value`` when it is a whole number above zero, otherwise ``default``."""
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return default


def _title_key(title: Any) -> str:
    """A headline reduced to lower-case letters and digits, used to spot the same story twice."""
    return "".join(ch for ch in str(title or "").lower() if ch.isalnum())


# ----------------------------------------------------------------------------
# Downloading (the only place that touches the network)
# ----------------------------------------------------------------------------

class FetchError(Exception):
    """A download failed. ``transient`` says whether one more try is worthwhile."""

    def __init__(self, message: str, transient: bool = False) -> None:
        """Remember the short reason and whether trying again could help."""
        super().__init__(message)
        self.transient = transient


class _SafeRedirects(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but only to http:// or https:// addresses."""

    max_redirections = 5

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str,
                         headers: Any, newurl: str) -> urllib.request.Request | None:
        """Called by the library for every redirect: refuse any that leaves http/https."""
        if not _is_http_url(newurl):
            raise FetchError("redirect to a non-http address refused")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _build_opener() -> urllib.request.OpenerDirector:
    """Build a downloader that understands http and https only (no file://, ftp://, data:)."""
    opener = urllib.request.OpenerDirector()
    for handler in (
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        _SafeRedirects(),
        urllib.request.HTTPErrorProcessor(),
    ):
        opener.add_handler(handler)
    return opener


def _open(request: urllib.request.Request, timeout: float) -> Any:
    """Send one request and return the open response. Kept tiny so tests can replace it."""
    return _build_opener().open(request, timeout=timeout)


def _read_capped(response: Any, started: float, timeout: float) -> bytes:
    """Read a response in pieces, stopping at 5 MB or when it takes longer than ``timeout``."""
    chunks: list[bytes] = []
    size = 0
    while size < MAX_BYTES:
        chunk = response.read(min(65536, MAX_BYTES - size))
        if not chunk:
            break
        chunks.append(chunk)
        size += len(chunk)
        if monotonic() - started > timeout:
            raise FetchError("timed out while downloading")
    return b"".join(chunks)


def _gunzip_if_needed(raw: bytes) -> bytes:
    """Unpack a gzip-compressed body (recognised by its first two bytes), again capped at 5 MB."""
    if raw[:2] != b"\x1f\x8b":
        return raw
    try:
        return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, MAX_BYTES)
    except zlib.error:
        raise FetchError("could not unpack the compressed response") from None


def _http_get_once(url: str, user_agent: str, timeout: float) -> bytes:
    """One download attempt. Every kind of failure becomes a short ``FetchError``."""
    request = urllib.request.Request(url, headers={
        "User-Agent": user_agent or DEFAULT_USER_AGENT,
        "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, "
                  "text/html;q=0.8, */*;q=0.5",
        "Accept-Language": "en-IN,en;q=0.9",
        "Accept-Encoding": "gzip",
        "Cache-Control": "no-cache",
    })
    started = monotonic()
    try:
        with _open(request, timeout) as response:
            if not _is_http_url(response.geturl() or url):
                raise FetchError("redirect to a non-http address refused")
            raw = _read_capped(response, started, timeout)
    except FetchError:
        raise
    except urllib.error.HTTPError as exc:
        code = exc.code
        try:
            exc.close()
        except Exception:  # noqa: BLE001 - closing is only housekeeping
            pass
        if 300 <= code <= 399:                                # a redirect urllib would not follow
            raise FetchError(f"redirect not followed (HTTP {code})") from None
        raise FetchError(f"HTTP {code}", transient=500 <= code <= 599) from None
    except TimeoutError:
        raise FetchError("timed out") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            raise FetchError("timed out") from None
        raise FetchError(f"connection failed: {_one_line(exc.reason, 100)}", transient=True) from None
    except (OSError, http.client.HTTPException) as exc:
        reason = _one_line(exc, 100) or type(exc).__name__
        raise FetchError(f"connection failed: {reason}", transient=True) from None
    return _gunzip_if_needed(raw)


def http_get(url: str, user_agent: str, timeout: float = REQUEST_TIMEOUT) -> bytes:
    """Download one address and return the raw bytes. This is the ONLY network call.

    * Only http:// and https:// addresses are accepted, also after a redirect.
    * Sends ordinary browser-style headers and unpacks gzip by itself.
    * Keeps at most 5 MB.
    * Tries a second time only after a connection error or a server error (HTTP 5xx).
      A timeout, a "not found" or an "access denied" is not retried.

    Raises ``ValueError`` for an address that is not http(s) and ``FetchError`` (with a
    short reason such as "HTTP 403" or "timed out") when the download fails.
    """
    if not _is_http_url(url):
        raise ValueError("only http:// and https:// addresses can be fetched")
    try:
        return _http_get_once(url, user_agent, timeout)
    except FetchError as exc:
        if not exc.transient:
            raise
    _sleep(RETRY_PAUSE)
    return _http_get_once(url, user_agent, timeout)


# ----------------------------------------------------------------------------
# Cleaning text and links
# ----------------------------------------------------------------------------

_CDATA = re.compile(r"<!\[CDATA\[(.*?)\]\]>", re.S)
_HIDDEN_BLOCK = re.compile(r"<(script|style)\b[^>]*>.*?(?:</\1\s*>|\Z)", re.S | re.I)
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.S)
_INLINE_NAMES = ("a", "abbr", "b", "cite", "code", "del", "em", "font", "i", "ins", "mark", "q", "s",
                 "small", "span", "strike", "strong", "sub", "sup", "u")   # tags that sit inside a sentence
_INLINE_TAG = re.compile(r"</?(?:" + "|".join(_INLINE_NAMES) + r")(?:\s[^<>]*)?/?>", re.I)
_ANY_TAG = re.compile(r"</?[A-Za-z][^<>]*>|<![A-Za-z][^<>]*>|<\?[^<>]*\?>")
_CUT_OFF_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9]*(?:\s[^<>]*)?\Z")
_WP_FOOTER = re.compile(r"\s*The post\b.{0,300}?\bappeared first on\b.{0,150}\Z", re.S)
_READ_MORE = re.compile(r"\s*\[\s*(?:…|\.{3})\s*\]\s*\Z")
_JUNK_CHARS = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u200b\u200e\u200f\u202a-\u202e\u2060-\u2064"
    r"\u2066-\u2069\ufeff\ud800-\udfff]")


def _decode_text(data: bytes, declared: str | None = None) -> str:
    """Turn bytes into text even when the stated encoding is wrong.

    Tries the encoding the document names, then UTF-8. If neither fits: a document that
    is mostly good UTF-8 keeps its text and gets a marker in place of each bad byte; one
    with no valid UTF-8 at all is read as an old Windows (cp1252) document.
    """
    for encoding in ([declared] if declared else []) + ["utf-8-sig"]:
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeError):
            continue
    if not data.decode("utf-8", errors="ignore").isascii():
        return data.decode("utf-8", errors="replace")
    return data.decode("cp1252", errors="replace")


def _squash(text: str) -> str:
    """Remove invisible control characters and turn every run of blank space into one space."""
    return " ".join(_JUNK_CHARS.sub("", text).split())


def _truncate(text: str, limit: int | None) -> str:
    """Shorten ``text`` to ``limit`` characters, ending on a whole word plus an ellipsis."""
    if limit is None or limit <= 0 or len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if not text[limit - 1].isspace():          # stopped inside a word: step back to its start
        space = cut.rfind(" ")
        if space > limit // 2:
            cut = cut[:space]
    return cut.rstrip(" ,;:-–—([") + "…"


def clean_text(s: Any, limit: int | None = None) -> str:
    """Turn a piece of feed text into plain text.

    Removes HTML tags, CDATA wrappers, scripts and styles; decodes entities such as
    ``&amp;``; collapses blank space; drops the WordPress footer
    "The post ... appeared first on ..."; and, when ``limit`` is given, shortens the
    result at a word boundary and adds an ellipsis.

    Tags are removed first and entities decoded afterwards, once. So text that a feed
    escaped twice (``&amp;lt;b&amp;gt;``) comes out as the literal characters ``<b>``.
    That is still only text: the website escapes everything again before showing it.
    """
    if s is None:
        return ""
    text = _CDATA.sub(lambda match: match.group(1), str(s)[:MAX_TEXT_CHARS])
    text = _HIDDEN_BLOCK.sub(" ", text)
    text = _COMMENT.sub(" ", text)
    text = _INLINE_TAG.sub("", text)
    text = _ANY_TAG.sub(" ", text)
    text = _CUT_OFF_TAG.sub(" ", text)
    text = _squash(html.unescape(text))
    text = _WP_FOOTER.sub("", text)
    text = _READ_MORE.sub("…", text).strip()
    return _truncate(text, limit)


def canonical_link(url: str) -> str:
    """Return a link in one standard form so the same story always gets the same id.

    Drops the ``#fragment`` and tracking parameters (``utm_*``, ``fbclid``, ``gclid``,
    ``ref``, ``mc_cid``, ``mc_eid``), lower-cases the scheme and the host name, and
    leaves everything else exactly as it was.
    """
    url = str(url or "").strip()
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    if not parts.scheme or not parts.netloc:
        return url
    userinfo, at, host = parts.netloc.rpartition("@")
    kept = []
    for pair in parts.query.split("&"):
        name = pair.split("=", 1)[0].lower()
        if pair and not (name.startswith("utm_") or name in TRACKING_PARAMS):
            kept.append(pair)
    path = parts.path.replace(" ", "%20")
    return urlunsplit((parts.scheme.lower(), userinfo + at + host.lower(), path, "&".join(kept), ""))


def item_id(link: str, title: str = "") -> str:
    """A short, stable id for a story: 12 hex characters made from its link (or its title)."""
    basis = canonical_link(link) if link else str(title or "").strip()
    return hashlib.sha1(basis.encode("utf-8", "replace")).hexdigest()[:12]


# ----------------------------------------------------------------------------
# Dates
# ----------------------------------------------------------------------------

_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
_CLOCK = (r"(?P<hour>\d{1,2})[:.](?P<minute>\d{2})(?::(?P<second>\d{2})(?:[.,]\d+)?)?"
          r"\s*(?P<ampm>[AaPp]\.?[Mm]\.?)?")
_ZONE = r"(?P<zone>Z|UTC|UT|GMT|IST|[+-]\d{2}(?::?\d{2})?)"
_WEEKDAY = r"(?:[A-Za-z]{3,9}\.?,?\s+)?"
_ISO_DATE = re.compile(
    r"^(?P<year>\d{4})-(?P<month>\d{1,2})-(?P<day>\d{1,2})(?:[T\s]\s*" + _CLOCK + r")?\s*"
    + _ZONE + r"?$", re.I)
_DAY_FIRST = re.compile(
    r"^" + _WEEKDAY + r"(?P<day>\d{1,2})(?:st|nd|rd|th)?[\s-]+(?P<mon>[A-Za-z]{3,9})\.?,?[\s-]+"
    r"(?P<year>\d{4})(?:,?\s+(?:at\s+)?" + _CLOCK + r")?,?\s*" + _ZONE + r"?$", re.I)
_MONTH_FIRST = re.compile(
    r"^" + _WEEKDAY + r"(?P<mon>[A-Za-z]{3,9})\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?,?\s+"
    r"(?P<year>\d{4})(?:,?\s+(?:at\s+)?" + _CLOCK + r")?,?\s*" + _ZONE + r"?$", re.I)


def _zone(text: str | None) -> timezone:
    """Turn "Z", "GMT", "IST" or "+0530" into a time zone. Nothing given means India time."""
    if not text:
        return NAIVE_TZ
    name = text.upper()
    if name in ("Z", "UTC", "UT", "GMT"):
        return timezone.utc
    if name == "IST":
        return NAIVE_TZ
    digits = name[1:].replace(":", "")
    offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:] or 0))
    return timezone(-offset if name[0] == "-" else offset)


def _date_from_match(match: re.Match[str]) -> datetime:
    """Build a date-time from the named pieces one of the date patterns found."""
    part = match.groupdict()
    month = int(part["month"]) if part.get("month") else _MONTHS[part["mon"][:3].lower()]
    hour = int(part["hour"] or 0)
    ampm = (part["ampm"] or "").lower().replace(".", "")
    if ampm:
        if not 1 <= hour <= 12:
            raise ValueError("not a 12-hour clock time")
        hour = hour % 12 + (12 if ampm == "pm" else 0)
    moment = datetime(int(part["year"]), month, int(part["day"]), hour,
                      int(part["minute"] or 0), min(int(part["second"] or 0), 59))
    return moment.replace(tzinfo=_zone(part["zone"]))


def parse_date(s: Any) -> datetime | None:
    """Read a date written in any of the usual feed styles and return it in UTC.

    Understands "Tue, 29 Dec 2026 09:10:00 +0530" (also with GMT), "2026-12-29T09:10:00Z"
    (also with an offset, with fractions of a second, or the date alone) and
    "04 Sep, 2026 +0530". A date with no time zone is taken as India time.
    Anything unreadable returns ``None``.
    """
    if not isinstance(s, str):
        return None
    text = " ".join(s.split())
    if not text or len(text) > 80:
        return None
    moment: datetime | None = None
    for pattern in (_ISO_DATE, _DAY_FIRST, _MONTH_FIRST):
        match = pattern.match(text)
        if match:
            try:
                moment = _date_from_match(match)
            except (KeyError, ValueError, OverflowError):
                return None
            break
    if moment is None:
        try:
            moment = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError, OverflowError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc if text.endswith("-0000") else NAIVE_TZ)
    if not 1990 <= moment.year <= 2100:
        return None
    try:
        return _as_utc(moment)
    except (ValueError, OverflowError):
        return None


# ----------------------------------------------------------------------------
# Understanding links
# ----------------------------------------------------------------------------

def is_google_news(url: Any) -> bool:
    """True when the address is on news.google.com (a Google News search feed or link)."""
    try:
        return (urlsplit(str(url or "")).hostname or "").lower() == "news.google.com"
    except ValueError:
        return False


def split_publisher(title: str) -> tuple[str, str | None]:
    """Split a Google News title "Headline - Publisher" at the LAST " - ".

    Returns ``(headline, publisher)``; the publisher is ``None`` when there is nothing to split.
    """
    text = str(title or "").strip()
    head, separator, tail = text.rpartition(" - ")
    if not separator or not head.strip() or not tail.strip():
        return text, None
    return head.strip(), tail.strip()


def looks_like_index_page(url: str) -> bool:
    """True for pages that list stories (home, section, tag, author, search) rather than one story."""
    try:
        path = urlsplit(str(url or "")).path
    except ValueError:
        return True
    segments = [segment.lower() for segment in path.split("/") if segment]
    if not segments:
        return True                                           # the home page
    last = segments[-1].rsplit(".", 1)[0]
    if last in FEED_ENDINGS:
        return True                                           # /feed, /rss, /index.html
    if any(segment in INDEX_WORDS for segment in segments):
        return True                                           # /tag/x, /author/y, /category/z
    if any(a == "page" and b.isdigit() for a, b in zip(segments, segments[1:])):
        return True                                           # /page/2
    if all(segment.isdigit() for segment in segments):
        return True                                           # /2026/12 date archives
    if len(segments) == 1 and segments[0].isalpha() and len(segments[0]) <= 20:
        return True                                           # /prime, /companies, /startups
    return False


_ET_PRIME_ARTICLE = re.compile(
    r"^/prime/(?P<section>[a-z0-9-]+)/[^/]+/(?:prime)?articleshow/\d+\.cms/?$", re.I)


def category_from_path(url: str) -> str | None:
    """Read the section out of an ET Prime article address.

    ``/prime/money-and-markets/<slug>/primearticleshow/<id>.cms`` gives "Money & markets".
    Returns ``None`` unless the path really has the section + slug + article shape, so a
    link without a section is never given a made-up label.
    """
    try:
        match = _ET_PRIME_ARTICLE.match(urlsplit(str(url or "")).path)
    except ValueError:
        return None
    if not match:
        return None
    words = []
    for word in match.group("section").lower().split("-"):
        if word == "and":
            words.append("&")
        elif word in SECTION_ACRONYMS:
            words.append(word.upper())
        elif word:
            words.append(word)
    label = " ".join(words)
    return (label[:1].upper() + label[1:]) or None


def drop_stale_by_id(items: list[Item], pattern: str, window: int) -> list[Item]:
    """Drop old "evergreen" links that section pages keep showing.

    ``pattern`` pulls the article number out of each link. Article numbers only go up,
    so a link whose number is more than ``window`` below the highest one seen is old.
    Links the pattern does not match are kept, and so is everything when the pattern
    or the window is unusable.
    """
    try:
        finder = re.compile(pattern)
        window = int(window)
    except (re.error, TypeError, ValueError):
        return list(items)
    numbers: list[int | None] = []
    for item in items:
        match = finder.search(str(item.get("link", "")))
        try:
            numbers.append(int(match.group(1)) if match else None)
        except (IndexError, TypeError, ValueError):
            numbers.append(None)
    known = [number for number in numbers if number is not None]
    if not known:
        return list(items)
    floor = max(known) - window
    return [item for item, number in zip(items, numbers) if number is None or number >= floor]


# ----------------------------------------------------------------------------
# Keywords: topic tags and the valuation desk
# ----------------------------------------------------------------------------

def _is_letter_or_digit(char: str) -> bool:
    """True for a letter or a digit (in any script), False for spaces and punctuation."""
    return char.isalnum()


@functools.lru_cache(maxsize=None)
def _kw_pattern(keyword: str) -> re.Pattern[str]:
    """Build the search pattern for one keyword.

    * Upper and lower case are treated the same.
    * The keyword must stand on its own: "ipo" does not match inside "hippo".
    * Punctuation inside a keyword is taken literally, so "M&A", "Q3", "Sec. 7" and
      "PE/VC" all work, and a space matches any amount of blank space.
    * A straight apostrophe also matches a curly one ("Moody's" finds "Moody’s").
    """
    words = str(keyword).split()
    if not words:
        return re.compile(r"(?!)")                            # an empty keyword matches nothing
    body = r"\s+".join(re.escape(word) for word in words).replace("'", "['’]")
    text = " ".join(words)
    left = r"(?<![^\W_])" if _is_letter_or_digit(text[0]) else ""
    right = r"(?![^\W_])" if _is_letter_or_digit(text[-1]) else ""
    return re.compile(left + body + right, re.IGNORECASE)


@functools.lru_cache(maxsize=None)
def _any_keyword(keywords: tuple[str, ...]) -> re.Pattern[str]:
    """One pattern that matches when any keyword of the list matches."""
    parts = [f"(?:{_kw_pattern(keyword).pattern})" for keyword in keywords if str(keyword).strip()]
    return re.compile("|".join(parts) if parts else r"(?!)", re.IGNORECASE)


def _mentions(text: str, keywords: Any) -> bool:
    """True when ``text`` contains at least one of the keywords."""
    if not text or not isinstance(keywords, (list, tuple)):
        return False
    return _any_keyword(tuple(str(keyword) for keyword in keywords)).search(text) is not None


def tag_topics(title: str, summary: str, topics: dict[str, list[str]]) -> list[str]:
    """Return the topics whose keywords appear in the headline or summary, in sources.json order."""
    text = f"{title or ''} \n {summary or ''}"
    return [name for name, keywords in (topics or {}).items() if _mentions(text, keywords)]


def score_valuation(title: str, summary: str, signals: dict[str, dict[str, Any]]) -> tuple[int, list[str]]:
    """Score how interesting a story is for valuation work.

    A signal found in the HEADLINE scores its full weight. A signal found only in the
    summary adds 1, and only when some signal was found in the headline. With no signal
    in the headline the story scores 0. Returns ``(score, signal names)`` with the names
    in sources.json order.
    """
    in_headline: list[tuple[str, int]] = []
    only_in_summary: list[str] = []
    for name, rule in (signals or {}).items():
        keywords = rule.get("keywords", []) if isinstance(rule, dict) else []
        if _mentions(title or "", keywords):
            in_headline.append((name, _positive_int(rule.get("weight"), 1)))
        elif _mentions(summary or "", keywords):
            only_in_summary.append(name)
    if not in_headline:
        return 0, []
    counted = {name for name, _ in in_headline} | set(only_in_summary)
    score = sum(weight for _, weight in in_headline) + len(only_in_summary)
    return score, [name for name in signals if name in counted]


# ----------------------------------------------------------------------------
# Reading feeds (RSS 2.0, RSS 1.0 / RDF, Atom)
# ----------------------------------------------------------------------------

_BARE_AMPERSAND = re.compile(r"&(?!#\d+;|#[xX][0-9A-Fa-f]+;|[A-Za-z][A-Za-z0-9]*;)")
_NAMED_ENTITY = re.compile(r"&([A-Za-z][A-Za-z0-9]*);")
_XML_DECLARATION = re.compile(r"^\s*<\?xml[^>]*\?>")
_XML_FORBIDDEN = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")
_XML_BUILT_IN = {"amp", "lt", "gt", "quot", "apos"}


def _local(tag: Any) -> str:
    """The plain lower-case element name without its namespace: "{...}pubDate" -> "pubdate"."""
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _declares_entities(data: bytes) -> bool:
    """True when the document tries to define its own XML entities (a known attack route)."""
    if re.search(rb"<!\s*ENTITY", data, re.I):
        return True
    if b"\x00" in data[:400]:                                 # UTF-16 or UTF-32 hides plain bytes
        for encoding in ("utf-16", "utf-32"):
            try:
                if re.search(r"<!\s*ENTITY", data.decode(encoding), re.I):
                    return True
            except (UnicodeError, ValueError):
                continue
    return False


def _repair_xml(data: bytes) -> bytes:
    """Mend the usual defects of real-world feeds so they can be read.

    Handles bytes that are not valid in the stated encoding, stray control characters,
    a bare "&", and HTML entities such as ``&nbsp;`` that XML does not know.
    """
    declared = re.search(rb"encoding\s*=\s*[\"']([A-Za-z0-9._-]+)[\"']", data[:300])
    text = _decode_text(data, declared.group(1).decode("ascii") if declared else None)
    text = _XML_DECLARATION.sub("", text.lstrip("\ufeff"), count=1)
    text = _XML_FORBIDDEN.sub("", text)
    text = _BARE_AMPERSAND.sub("&amp;", text)

    def numeric(match: re.Match[str]) -> str:
        """Turn a numeric code such as &#8377; into the character it stands for."""
        name = match.group(1)
        if name in _XML_BUILT_IN or name not in name2codepoint:
            return match.group(0)
        return f"&#{name2codepoint[name]};"

    return _NAMED_ENTITY.sub(numeric, text).encode("utf-8")


def _xml_root(data: bytes) -> ET.Element:
    """Parse the document, trying once more after repairs. Raises ``ValueError`` if hopeless."""
    data = data.lstrip(b" \t\r\n")
    try:
        return ET.fromstring(data)
    except (ET.ParseError, ValueError, LookupError) as first_error:
        try:
            return ET.fromstring(_repair_xml(data))
        except (ET.ParseError, ValueError, LookupError):
            reason = _one_line(first_error, 60)
            raise ValueError(f"not a readable feed, the XML is broken ({reason})") from None


def _all_text(element: ET.Element | None) -> str:
    """All the text inside an element, including nested tags, with paragraphs kept apart."""
    if element is None:
        return ""
    parts: list[str] = []

    def walk(node: ET.Element) -> None:
        """Collect the text of this element and everything inside it."""
        parts.append(node.text or "")
        for child in node:
            gap = "" if _local(child.tag) in _INLINE_NAMES else " "
            parts.append(gap)
            walk(child)
            parts.append(gap + (child.tail or ""))

    walk(element)
    return "".join(parts).strip()


def _entry_link(element: ET.Element, children: list[tuple[str, ET.Element]]) -> str:
    """Find the story link of one feed entry, whatever style of feed it is."""
    typed: list[str] = []
    by_rel: list[tuple[str, str]] = []
    for name, child in children:
        if name == "origlink" and (child.text or "").strip():
            return child.text.strip()                         # FeedBurner's real address
        if name == "link":
            href = (child.get("href") or "").strip()
            if href:
                by_rel.append(((child.get("rel") or "alternate").lower(), href))
            elif (child.text or "").strip():
                typed.append(child.text.strip())
    if typed:
        return typed[0]
    for wanted in ("alternate", None):
        for rel, href in by_rel:
            if rel == wanted or (wanted is None and rel not in ("self", "enclosure", "replies",
                                                                "edit", "hub", "license")):
                return href
    for name, child in children:
        text = (child.text or "").strip()
        if name in ("guid", "id") and text.lower().startswith(("http://", "https://")):
            return text
    for attribute, value in element.attrib.items():
        if _local(attribute) == "about" and value.strip():
            return value.strip()                              # RSS 1.0 keeps the link here
    return ""


def _feed_entry(element: ET.Element) -> dict[str, Any]:
    """Pull the fields we use out of one <item> (RSS) or <entry> (Atom)."""
    children = [(_local(child.tag), child) for child in element
                if isinstance(child.tag, str) and "search.yahoo.com/mrss" not in child.tag]

    def first(*names: str) -> str:
        """Text of the first child with one of these tag names that is not blank."""
        for wanted in names:
            for name, child in children:
                if name == wanted:
                    text = _all_text(child)
                    if text:
                        return text
        return ""

    publisher = None
    for name, child in children:
        if name == "source":
            inner = [grandchild for grandchild in child if _local(grandchild.tag) == "title"]
            publisher = (_all_text(inner[0]) if inner else (child.text or "").strip()) or None
            break
    return {
        "title": first("title"),
        "link": _entry_link(element, children),
        "summary": first("description", "summary", "encoded", "content"),
        "published": first("pubdate", "published", "date", "issued", "created", "updated",
                           "modified") or None,
        "publisher": publisher,
    }


def parse_feed(xml_bytes: bytes) -> list[dict[str, Any]]:
    """Read an RSS 2.0, RSS 1.0 (RDF) or Atom feed and return its entries.

    Each entry is a dictionary with ``title``, ``link``, ``summary`` (all still raw
    text), ``published`` (the date as written, or ``None``) and ``publisher`` (from the
    ``<source>`` tag when there is one, otherwise ``None``).

    Raises ``ValueError`` with a short message when the document is empty, is not a
    feed, cannot be read as XML, or declares its own entities (``<!ENTITY``).
    """
    data = bytes(xml_bytes or b"")
    if not data.strip():
        raise ValueError("the response was empty")
    if _declares_entities(data):
        raise ValueError("feed refused: it declares XML entities (<!ENTITY)")
    root = _xml_root(data)
    kind = _local(root.tag)
    if kind not in ("rss", "rdf", "feed"):
        raise ValueError(f"not an RSS or Atom feed (it starts with <{kind[:20]}>)")
    return [_feed_entry(element) for element in root.iter() if _local(element.tag) in ("item", "entry")]


# ----------------------------------------------------------------------------
# Reading web pages (for sites without a feed)
# ----------------------------------------------------------------------------

_HEADING_TAGS = ("h1", "h2", "h3", "h4", "h5", "h6")


class _LinkCollector(HTMLParser):
    """Walks through a web page and notes every link with its text."""

    def __init__(self) -> None:
        """Start with no links found and no link currently open."""
        super().__init__(convert_charrefs=True)
        self.links: list[tuple[str, list[str]]] = []          # (href, candidate headlines, best first)
        self.base_href: str | None = None
        self._href: str | None = None
        self._text: list[str] = []
        self._heading: list[str] = []
        self._labels: list[str] = []
        self._hidden = False
        self._in_heading = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Called for every opening tag: notice links, headings and images."""
        attributes = {name: (value or "") for name, value in attrs}
        if tag == "a":
            self._finish_link()
            if attributes.get("href", "").strip():
                self._href = attributes["href"].strip()
                self._text, self._heading, self._in_heading = [], [], False
                self._labels = [attributes.get("title", ""), attributes.get("aria-label", ""), ""]
        elif tag == "base" and self.base_href is None and attributes.get("href"):
            self.base_href = attributes["href"].strip()
        elif tag in ("script", "style"):
            self._hidden = True
        elif self._href is not None:
            if tag == "img" and not self._labels[2]:
                self._labels[2] = attributes.get("alt", "")
            if tag in _HEADING_TAGS:
                self._in_heading = True
            self._text.append(" ")
            self._heading.append(" ")

    def handle_endtag(self, tag: str) -> None:
        """Called for every closing tag: a closing </a> completes the current link."""
        if tag == "a":
            self._finish_link()
        elif tag in ("script", "style"):
            self._hidden = False
        elif self._href is not None:
            if tag in _HEADING_TAGS:
                self._in_heading = False
            self._text.append(" ")
            self._heading.append(" ")

    def handle_data(self, data: str) -> None:
        """Called for every piece of visible text: add it to the link being read."""
        if self._href is not None and not self._hidden:
            self._text.append(data)
            if self._in_heading:
                self._heading.append(data)

    def _finish_link(self) -> None:
        """Store the link that was being read and get ready for the next one."""
        if self._href is not None:
            # A heading inside the link is the headline; the rest is often "5 mins read".
            self.links.append((self._href, ["".join(self._heading), "".join(self._text)] + self._labels))
            self._href = None

    def close(self) -> None:
        """End of the page: keep a last link even if its closing tag was missing."""
        super().close()
        self._finish_link()


def _decode_html(data: bytes) -> str:
    """Turn page bytes into text, trusting the page's own charset note, else UTF-8."""
    noted = re.search(rb"charset\s*=\s*[\"']?\s*([A-Za-z0-9._:-]+)", data[:4096], re.I)
    return _decode_text(data, noted.group(1).decode("ascii", "replace") if noted else None)


def parse_html_links(html_bytes: bytes, base_url: str, link_pattern: str | None) -> list[dict[str, Any]]:
    """Collect the article links from a web page.

    Keeps every ``<a href>`` whose full address matches ``link_pattern``. The headline
    is the link text (just the heading, when the link wraps one); when that is missing
    or too short, the link's ``title`` or ``aria-label`` is used instead. Links with fewer than 15 characters of text are
    skipped (they are menus and buttons). The same address found twice is kept once,
    with its longest text. The result has the same shape as ``parse_feed`` returns.
    """
    try:
        wanted = re.compile(link_pattern) if link_pattern else None
    except re.error:
        raise ValueError("link_pattern in sources.json is not a valid pattern") from None
    collector = _LinkCollector()
    try:
        collector.feed(_decode_html(bytes(html_bytes or b"")))
        collector.close()
    except Exception:  # noqa: BLE001 - a broken page still gives the links found so far
        collector._finish_link()
    base = urljoin(base_url, collector.base_href) if collector.base_href else base_url
    found: dict[str, dict[str, Any]] = {}
    for href, labels in collector.links:
        if href.startswith("#"):
            continue
        try:
            absolute = urljoin(base, href)
        except ValueError:
            continue
        if not _is_http_url(absolute) or (wanted and not wanted.search(absolute)):
            continue
        title = ""
        for label in labels:
            label = _truncate(_squash(label), TITLE_LIMIT)
            if len(label) >= MIN_LINK_TITLE:
                title = label
                break
        if not title:
            continue
        key = canonical_link(absolute)
        if key not in found or len(title) > len(found[key]["title"]):
            entry = found.setdefault(key, {"link": absolute, "summary": "", "published": None,
                                           "publisher": None})
            entry["title"] = title
    return [{"title": entry["title"], "link": entry["link"], "summary": "", "published": None,
             "publisher": None} for entry in found.values()]


# ----------------------------------------------------------------------------
# From raw entries to the records stored in the data file
# ----------------------------------------------------------------------------

def _split_google_title(title: str, publisher: str | None) -> tuple[str, str | None]:
    """Take the " - Publisher" ending off a Google News headline."""
    if publisher and title.lower().endswith(" - " + publisher.lower()):
        return title[: -(len(publisher) + 3)].rstrip(), publisher
    head, found = split_publisher(title)
    return head, publisher or found


def _apply_tags(item: Item, cfg: dict[str, Any]) -> None:
    """Work out the topic tags and the valuation score of one story from the keyword lists."""
    item["topics"] = tag_topics(item["title"], item["summary"], cfg.get("topics") or {})
    score, names = score_valuation(item["title"], item["summary"], cfg.get("valuation_signals") or {})
    item["val_score"] = score
    item["val_signals"] = names


def normalise_items(raw: list[dict[str, Any]], source: dict[str, Any], cfg: dict[str, Any],
                    now: datetime) -> list[Item]:
    """Turn the raw entries of one source into finished story records.

    For every entry: tidy the headline and summary (summary at most 400 characters);
    make the link standard and keep it only if it is http(s); skip listing pages and
    entries with no headline; apply the source's ``link_pattern``; split
    "Headline - Publisher" for Google News; set the section (fixed, or read from the
    ET Prime address); read the date. An unknown date becomes ``now`` and is flagged
    with ``date_known = False``; a date in the future is pulled back to ``now``.
    Finally add the topic tags and the valuation score. ``now`` is passed in, never
    read from the clock here.
    """
    now = _as_utc(now)
    source_url = str(source.get("url") or "")
    from_google = is_google_news(source_url)
    name = str(source.get("name") or "")
    group = str(source.get("group") or name)
    fixed_category = source.get("category") if isinstance(source.get("category"), str) else None
    try:
        wanted = re.compile(source["link_pattern"]) if source.get("link_pattern") else None
    except (re.error, TypeError):
        raise ValueError("link_pattern in sources.json is not a valid pattern") from None

    items: list[Item] = []
    seen: set[str] = set()
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        link = str(entry.get("link") or "").strip()
        try:
            link = urljoin(source_url, link) if link else ""
        except ValueError:
            continue
        if not _is_http_url(link):
            continue                                          # no link, or not a web address
        link = canonical_link(link)
        if (wanted and not wanted.search(link)) or looks_like_index_page(link):
            continue
        title = clean_text(entry.get("title"), TITLE_LIMIT)
        publisher = clean_text(entry.get("publisher"), 80) or None
        if from_google or is_google_news(link):
            title, publisher = _split_google_title(title, publisher)
        if not title:
            continue
        summary = clean_text(entry.get("summary"), SUMMARY_LIMIT)
        title_key, summary_key = _title_key(title), _title_key(summary)
        if summary_key == title_key or (from_google and title_key and summary_key.startswith(title_key)):
            summary = ""                                      # it only repeats the headline
        published = parse_date(entry.get("published"))
        date_known = published is not None
        if published is None or published > now:
            published = now
        category = fixed_category or None
        if source.get("category_from_path"):
            category = category_from_path(link) or category
        item: Item = {
            "id": item_id(link, title),
            "title": title,
            "link": link,
            "summary": summary,
            "source": name,
            "group": group,
            "category": category,
            "publisher": publisher,
            "published": iso(published),
            "date_known": date_known,
            "first_seen": iso(now),
            "topics": [],
            "val_score": 0,
            "val_signals": [],
        }
        if item["id"] in seen:
            continue
        seen.add(item["id"])
        _apply_tags(item, cfg)
        items.append(item)
    items.sort(key=lambda item: item["published"], reverse=True)   # newest first; page order kept on ties
    return items[: _positive_int(source.get("max_items_per_fetch"), DEFAULT_MAX_PER_FETCH)]


def _newest_known_date(items: list[Item]) -> str | None:
    """The latest real (not guessed) publication date among the items, or ``None``."""
    dates = [item["published"] for item in items if item.get("date_known")]
    return max(dates) if dates else None


def _short_error(exc: BaseException) -> str:
    """Describe a failure in a few plain words for the log and the status panel."""
    if isinstance(exc, FetchError):
        text = str(exc)
    elif isinstance(exc, urllib.error.HTTPError):
        text = f"HTTP {exc.code}"
    elif isinstance(exc, TimeoutError):
        text = "timed out"
    elif isinstance(exc, ValueError) and str(exc).strip():
        text = str(exc)
    else:
        text = f"{type(exc).__name__}: {exc}"
    return _one_line(text) or type(exc).__name__


def fetch_source(source: dict[str, Any], cfg: dict[str, Any], now: datetime,
                 deadline: float | None = None) -> tuple[list[Item], dict[str, Any]]:
    """Download and read one source. Never raises.

    Returns ``(items, status)``. ``status`` is the record shown in the dashboard's
    status panel: name, group, url, ok, how many entries were fetched and kept, the
    newest known date, and a short error text when something went wrong.
    ``deadline`` is the moment (on the ``monotonic`` clock) after which no new download
    may start; a source reached after it is recorded as skipped.
    """
    name = str(source.get("name") or "")
    status: dict[str, Any] = {
        "name": name,
        "group": str(source.get("group") or name),
        "url": str(source.get("url") or ""),
        "ok": False,
        "fetched": 0,
        "kept": 0,
        "sample_date": None,
        "error": None,
    }
    try:
        timeout = float(REQUEST_TIMEOUT)
        if deadline is not None:
            remaining = deadline - monotonic()
            if remaining <= 0:
                status["error"] = BUDGET_ERROR
                return [], status
            timeout = max(1.0, min(timeout, remaining / 2))   # leaves room for the one retry
        body = http_get(status["url"], str(cfg.get("user_agent") or DEFAULT_USER_AGENT), timeout=timeout)
        kind = source.get("type", "rss")
        if kind == "html":
            raw = parse_html_links(body, status["url"], source.get("link_pattern"))
            if not raw:
                raise ValueError("no matching article links found on the page")
        elif kind == "rss":
            raw = parse_feed(body)
        else:
            raise ValueError(f"unknown source type {kind!r} (use \"rss\" or \"html\")")
        items = normalise_items(raw, source, cfg, now)
    except Exception as exc:  # noqa: BLE001 - one bad source must never stop the others
        status["error"] = _short_error(exc)
        return [], status
    status.update(ok=True, fetched=len(raw), kept=len(items), sample_date=_newest_known_date(items))
    return items, status


# ----------------------------------------------------------------------------
# Mixing new stories with the saved ones
# ----------------------------------------------------------------------------

def _text_or_none(value: Any) -> str | None:
    """The value when it is non-blank text, otherwise ``None``."""
    return value if isinstance(value, str) and value.strip() else None


def _text_list(value: Any) -> list[str]:
    """The text entries of a list (anything else gives an empty list)."""
    return [entry for entry in value if isinstance(entry, str)] if isinstance(value, list) else []


def _stored_item(entry: Any, now: datetime) -> Item | None:
    """Return a clean copy of a story record with every field present, or ``None`` if unusable.

    This protects the run against a data file that was damaged or edited by hand.
    """
    if not isinstance(entry, dict):
        return None
    title, link = entry.get("title"), entry.get("link")
    if not isinstance(title, str) or not title.strip() or not _is_http_url(link):
        return None
    published = parse_date(entry.get("published"))
    first_seen = parse_date(entry.get("first_seen"))
    known_id = entry.get("id")
    if not (isinstance(known_id, str) and re.fullmatch(r"[0-9a-f]{12}", known_id)):
        known_id = item_id(link, title)
    score = entry.get("val_score")
    return {
        "id": known_id,
        "title": title.strip(),
        "link": link.strip(),
        "summary": entry.get("summary") if isinstance(entry.get("summary"), str) else "",
        "source": _text_or_none(entry.get("source")) or "",
        "group": _text_or_none(entry.get("group")) or _text_or_none(entry.get("source")) or "",
        "category": _text_or_none(entry.get("category")),
        "publisher": _text_or_none(entry.get("publisher")),
        "published": iso(published or now),
        "date_known": bool(entry.get("date_known")) and published is not None,
        "first_seen": iso(first_seen or now),
        "topics": _text_list(entry.get("topics")),
        "val_score": score if isinstance(score, int) and not isinstance(score, bool) and score >= 0 else 0,
        "val_signals": _text_list(entry.get("val_signals")),
    }


def _refresh(old: Item, fresh: Item, now_iso: str) -> Item:
    """Update a saved story with what the feed says today, keeping what must not change."""
    merged = dict(old)                                        # keeps first_seen, link, source
    merged["title"] = fresh["title"]
    if fresh["summary"]:
        merged["summary"] = fresh["summary"]
    if fresh["category"] is not None:
        merged["category"] = fresh["category"]
    # The date: an undated copy never overwrites what is saved. Nor does a date of
    # "this very second or later": that is a publisher clock running ahead, which is
    # pulled back to "now" on every run, so the story would hop to the top of the list
    # again and again.
    if fresh["date_known"] and fresh["published"] < now_iso:
        merged["published"], merged["date_known"] = fresh["published"], True
    return merged


def _collapse_same_titles(items: list[Item]) -> list[Item]:
    """Keep one copy of stories that carry the same headline.

    The copy with a direct link wins over a Google News link. If the winner has no real
    date (or no summary) and another copy has one, the winner takes it over.
    """
    groups: dict[str, list[Item]] = {}
    for item in items:
        groups.setdefault(_title_key(item["title"]) or "id:" + item["id"], []).append(item)
    result: list[Item] = []
    for copies in groups.values():
        if len(copies) > 1:
            copies.sort(key=lambda item: item["id"])
            copies.sort(key=lambda item: item["published"], reverse=True)
            copies.sort(key=lambda item: (is_google_news(item["link"]), not item["date_known"]))
        winner = dict(copies[0])
        for other in copies[1:]:
            if not winner["date_known"] and other["date_known"]:
                winner["published"], winner["date_known"] = other["published"], True
            if not winner["summary"] and other["summary"]:
                winner["summary"] = other["summary"]
        result.append(winner)
    return result


def merge_items(old: list[Item], fresh: list[Item], now: datetime, retention_days: int,
                max_items: int) -> list[Item]:
    """Combine the saved stories with the newly fetched ones.

    * The same story (same id) is kept once. It keeps the moment it was first seen.
      If the new copy has no real date (or a date in the future, which only means the
      publisher's clock runs ahead), the saved date stays, so such stories do not jump
      to the top on every run. Headline, summary and section are refreshed.
    * Stories with the same headline are collapsed into one (direct link preferred).
    * Stories older than ``retention_days`` are dropped, only the newest ``max_items``
      are kept, and the list is sorted newest first (ties by id) so the file does not
      change when nothing new arrived.
    """
    now = _as_utc(now)
    now_iso = iso(now)
    by_id: dict[str, Item] = {}
    for entry in old or []:
        item = _stored_item(entry, now)
        if item is not None and item["id"] not in by_id:
            by_id[item["id"]] = item
    for entry in fresh or []:
        item = _stored_item(entry, now)
        if item is None:
            continue
        saved = by_id.get(item["id"])
        by_id[item["id"]] = _refresh(saved, item, now_iso) if saved else item
    items = _collapse_same_titles(list(by_id.values()))
    oldest_allowed = iso(now - timedelta(days=_positive_int(retention_days, DEFAULT_RETENTION_DAYS)))
    items = [item for item in items if item["published"] >= oldest_allowed]
    items.sort(key=lambda item: item["id"])
    items.sort(key=lambda item: item["published"], reverse=True)
    return items[: _positive_int(max_items, DEFAULT_MAX_ITEMS)]


# ----------------------------------------------------------------------------
# One dashboard, start to finish
# ----------------------------------------------------------------------------

def _dashboard_shell(key: str, dash_cfg: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """The data file with everything that comes straight from sources.json and no stories."""
    groups: list[str] = []
    for source in dash_cfg.get("sources") or []:
        group = str(source.get("group") or source.get("name") or "")
        if group and group not in groups:
            groups.append(group)
    return {
        "key": key,
        "title": str(dash_cfg.get("title") or key),
        "generated_at": None,
        "retention_days": _positive_int(cfg.get("retention_days"), DEFAULT_RETENTION_DAYS),
        "groups": groups,
        "topics": list(cfg.get("topics") or {}),
        "signals": list(cfg.get("valuation_signals") or {}),
        "sources": [],
        "items": [],
    }


def empty_dashboard(key: str, dash_cfg: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """The EMPTY data file shipped before the first refresh: settings filled in, no stories."""
    return _dashboard_shell(key, dash_cfg, cfg)


def build_dashboard(key: str, dash_cfg: dict[str, Any], cfg: dict[str, Any],
                    old_data: dict[str, Any] | None, now: datetime,
                    deadline: float | None = None) -> dict[str, Any]:
    """Produce the complete data file for one dashboard.

    Fetches every source in turn, drops stale evergreen links when ``stale_id`` is set,
    merges with the stories saved in ``old_data``, then works out the topic tags and
    valuation scores again for EVERY story, so a keyword edited in sources.json also
    applies to the stories already in the archive.
    """
    now = _as_utc(now)
    data = _dashboard_shell(key, dash_cfg, cfg)
    fresh: list[Item] = []
    statuses: list[dict[str, Any]] = []
    for source in dash_cfg.get("sources") or []:
        items, status = fetch_source(source, cfg, now, deadline=deadline)
        fresh.extend(items)
        statuses.append(status)

    stale = dash_cfg.get("stale_id")
    if isinstance(stale, dict) and stale.get("pattern"):
        fresh = drop_stale_by_id(fresh, stale["pattern"], stale.get("window", 0))
        for status in statuses:                               # report what really survived
            if status["ok"]:
                own = [item for item in fresh if item["source"] == status["name"]]
                status["kept"] = len(own)
                status["sample_date"] = _newest_known_date(own)

    old_items = old_data.get("items") if isinstance(old_data, dict) else None
    items = merge_items(old_items if isinstance(old_items, list) else [], fresh, now,
                        data["retention_days"], _positive_int(cfg.get("max_items"), DEFAULT_MAX_ITEMS))
    for item in items:
        _apply_tags(item, cfg)
    data["generated_at"] = iso(now)
    data["sources"] = statuses
    data["items"] = items
    return data


# ----------------------------------------------------------------------------
# Files and configuration
# ----------------------------------------------------------------------------

def load_config(path: Any) -> dict[str, Any]:
    """Read sources.json. Raises ``ValueError`` or ``OSError`` when it cannot be used."""
    with open(path, encoding="utf-8") as handle:
        cfg = json.load(handle)
    if not isinstance(cfg, dict):
        raise ValueError("the file must contain one JSON object")
    return cfg


def validate_config(cfg: dict[str, Any]) -> list[str]:
    """Check sources.json and return a list of plain-English problems (empty when all is well)."""
    problems: list[str] = []

    def keyword_list(where: str, value: Any) -> None:
        """Check that one keyword list is a non-empty list of non-empty texts."""
        if not isinstance(value, list) or not value or not all(isinstance(k, str) and k.strip() for k in value):
            problems.append(f"{where}: needs a list of keywords (text in quotes), and at least one")

    for setting in ("retention_days", "max_items"):
        if setting in cfg and _positive_int(cfg[setting], 0) == 0:
            problems.append(f"{setting}: must be a whole number above zero")
    if "user_agent" in cfg and not (isinstance(cfg["user_agent"], str) and cfg["user_agent"].strip()):
        problems.append("user_agent: must be text")
    topics = cfg.get("topics")
    if not isinstance(topics, dict):
        problems.append("topics: must be a list of topic names, each with its keywords")
    else:
        for name, keywords in topics.items():
            keyword_list(f"topic {name!r}", keywords)
    signals = cfg.get("valuation_signals")
    if not isinstance(signals, dict):
        problems.append("valuation_signals: must be a list of signal names, each with weight and keywords")
    else:
        for name, rule in signals.items():
            if not isinstance(rule, dict):
                problems.append(f"valuation signal {name!r}: needs \"weight\" and \"keywords\"")
                continue
            if _positive_int(rule.get("weight"), 0) == 0:
                problems.append(f"valuation signal {name!r}: weight must be a whole number above zero")
            keyword_list(f"valuation signal {name!r}", rule.get("keywords"))
    dashboards = cfg.get("dashboards")
    if not isinstance(dashboards, dict) or not dashboards:
        return problems + ["dashboards: at least one dashboard is needed"]
    for key, dash in dashboards.items():
        where = f"dashboard {key!r}"
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", str(key)):
            problems.append(f"{where}: the key becomes a file name, use lower-case letters, digits and hyphens")
        if not isinstance(dash, dict) or not isinstance(dash.get("sources"), list) or not dash["sources"]:
            problems.append(f"{where}: needs a non-empty \"sources\" list")
            continue
        if not isinstance(dash.get("title"), str) or not dash["title"].strip():
            problems.append(f"{where}: needs a \"title\"")
        stale = dash.get("stale_id")
        if stale is not None:
            try:
                if re.compile(stale["pattern"]).groups < 1 or _positive_int(stale.get("window"), 0) == 0:
                    raise ValueError
            except (re.error, KeyError, TypeError, ValueError):
                problems.append(f"{where}: stale_id needs a valid \"pattern\" with one (group) and a \"window\" number")
        seen: set[str] = set()
        for position, source in enumerate(dash["sources"], 1):
            if not isinstance(source, dict):
                problems.append(f"{where}, source {position}: must be an object in curly brackets")
                continue
            name = source.get("name")
            label = f"{where}, source {name!r}" if name else f"{where}, source {position}"
            if not isinstance(name, str) or not name.strip():
                problems.append(f"{label}: needs a \"name\"")
            elif name in seen:
                problems.append(f"{label}: the name is used twice")
            else:
                seen.add(name)
            if source.get("type") not in ("rss", "html"):
                problems.append(f"{label}: \"type\" must be \"rss\" or \"html\"")
            url = source.get("url")
            if not (isinstance(url, str) and url.startswith("https://") and _is_http_url(url)):
                problems.append(f"{label}: \"url\" must start with https://")
            if not isinstance(source.get("group"), str) or not source["group"].strip():
                problems.append(f"{label}: needs a \"group\"")
            if "link_pattern" in source:
                try:
                    re.compile(source["link_pattern"])
                except (re.error, TypeError):
                    problems.append(f"{label}: \"link_pattern\" is not a valid pattern")
            if "category" in source and not (isinstance(source["category"], str) and source["category"].strip()):
                problems.append(f"{label}: \"category\" must be text")
            if "category_from_path" in source and not isinstance(source["category_from_path"], bool):
                problems.append(f"{label}: \"category_from_path\" must be true or false")
            if "max_items_per_fetch" in source and _positive_int(source["max_items_per_fetch"], 0) == 0:
                problems.append(f"{label}: \"max_items_per_fetch\" must be a whole number above zero")
    return problems


def write_json_atomic(path: Any, data: dict[str, Any]) -> None:
    """Save ``data`` as JSON so that a crash can never leave a half-written file.

    The text is written to a temporary file next to the target and then swapped in
    with one rename. The website therefore always sees either the old or the new file.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    handle_number, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(handle_number, "w", encoding="utf-8", errors="replace", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def _load_saved(path: Path) -> dict[str, Any] | None:
    """Read the data file saved by the previous run; ``None`` when there is none or it is damaged."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        _say(f"WARNING could not read {path} ({_one_line(exc, 80)}); starting from an empty archive")
        return None
    return data if isinstance(data, dict) else None


# ----------------------------------------------------------------------------
# Command line
# ----------------------------------------------------------------------------

def _say(line: str = "") -> None:
    """Print one line straight away (the GitHub Actions log is where failures are read)."""
    try:
        print(line, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "replace").decode("ascii"), flush=True)


def _status_line(status: dict[str, Any]) -> str:
    """One log line per source: "ok  34 fetched, 12 kept  Name" or "FAIL HTTP 403  Name"."""
    if status.get("ok"):
        return f"  ok   {status['fetched']:>3} fetched, {status['kept']:>3} kept  {status['name']}"
    return f"  FAIL {status.get('error') or 'unknown error'}  {status['name']}"


def _init_empty(keys: list[str], cfg: dict[str, Any], data_dir: Path, dry_run: bool) -> int:
    """Write the EMPTY data file for each dashboard, never over a file that already has stories."""
    for key in keys:
        path = data_dir / f"{key}.json"
        saved = _load_saved(path)
        if saved and saved.get("items"):
            _say(f"{key}: {path} already holds {len(saved['items'])} stories, left untouched")
            continue
        if dry_run:
            _say(f"{key}: would write an empty {path} (dry run, nothing written)")
            continue
        write_json_atomic(path, empty_dashboard(key, cfg["dashboards"][key], cfg))
        _say(f"{key}: wrote an empty {path}")
    return 0


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Read the command-line options (see the top of this file for what each one does)."""
    parser = argparse.ArgumentParser(
        description="Fetch the news feeds in sources.json and write data/<dashboard>.json.")
    parser.add_argument("dashboards", nargs="*", metavar="dashboard",
                        help="dashboard keys to refresh, e.g. et-prime (default: all of them)")
    parser.add_argument("--dry-run", action="store_true",
                        help="fetch and print a summary, but write nothing")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), metavar="PATH",
                        help="the configuration file (default: sources.json next to this project)")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR), metavar="PATH",
                        help="the folder for the data files (default: data/)")
    parser.add_argument("--init-empty", action="store_true",
                        help="write empty data files (no stories) without fetching anything")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Run the fetcher from the command line.

    Returns 0 when at least one dashboard got fresh data (or would have, with
    ``--dry-run``), 1 when nothing at all could be fetched, and 2 when sources.json or
    the command itself is wrong. A dashboard whose sources ALL failed keeps its old
    file untouched.
    """
    args = _parse_args(argv)
    try:
        cfg = load_config(args.config)
    except (OSError, ValueError) as exc:
        _say(f"ERROR cannot read the configuration {args.config}: {_one_line(exc)}")
        return 2
    problems = validate_config(cfg)
    if problems:
        _say(f"ERROR {args.config} has {len(problems)} problem(s):")
        for problem in problems:
            _say(f"  - {problem}")
        return 2
    keys = list(dict.fromkeys(args.dashboards)) or list(cfg["dashboards"])
    unknown = [key for key in keys if key not in cfg["dashboards"]]
    if unknown:
        _say(f"ERROR unknown dashboard: {', '.join(unknown)}. Known: {', '.join(cfg['dashboards'])}")
        return 2
    data_dir = Path(args.data_dir)
    if args.init_empty:
        return _init_empty(keys, cfg, data_dir, args.dry_run)

    now = utc_now()                                           # the one place the clock is read
    deadline = monotonic() + TIME_BUDGET_SECONDS
    any_ok = False
    write_failed = False
    for key in keys:
        dash_cfg = cfg["dashboards"][key]
        path = data_dir / f"{key}.json"
        _say(f"{key}: fetching {len(dash_cfg['sources'])} sources")
        try:
            data = build_dashboard(key, dash_cfg, cfg, _load_saved(path), now, deadline=deadline)
        except Exception as exc:  # noqa: BLE001 - an unexpected fault must not stop the other dashboard
            _say(f"ERROR {key}: unexpected problem, {path} left untouched ({_one_line(exc)})")
            traceback.print_exc(file=sys.stderr)
            continue
        for status in data["sources"]:
            _say(_status_line(status))
        ok_count = sum(1 for status in data["sources"] if status["ok"])
        if ok_count == 0:
            _say(f"WARNING {key}: every source failed, {path} left untouched")
            continue
        any_ok = True
        items = data["items"]
        new_count = sum(1 for item in items if item["first_seen"] == data["generated_at"])
        desk_count = sum(1 for item in items if item["val_score"] >= 2)
        summary = (f"{key}: {len(items)} stories ({new_count} new, {desk_count} for the valuation desk), "
                   f"{ok_count} of {len(data['sources'])} sources ok")
        if args.dry_run:
            _say(f"{summary}; dry run, nothing written")
            for item in items[:5]:
                _say(f"    {item['published']}  {item['title'][:90]}")
            continue
        try:
            write_json_atomic(path, data)
        except OSError as exc:
            write_failed = True
            _say(f"ERROR {key}: could not write {path} ({_one_line(exc)})")
            continue
        _say(f"{summary}; wrote {path}")
    if not any_ok:
        _say("Nothing could be fetched. No data file was changed.")
        return 1
    return 1 if write_failed else 0


if __name__ == "__main__":
    sys.exit(main())
