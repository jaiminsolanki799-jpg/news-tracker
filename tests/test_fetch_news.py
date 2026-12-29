"""Offline tests for scripts/fetch_news.py.

Nothing here contacts a news site. Downloads are replaced by small fakes, and the few
tests that use real sockets talk only to a throw-away server on this computer
(127.0.0.1). The headlines in the fixtures are made up ("Example Corp ..."). A few
tests quote real published headlines, word for word, to pin down faults that showed
up in the first real refresh (a headline Google News cut short, pages that are not
articles, keywords that tagged the wrong story).

Run from the repository root with:  python3 -m pytest -q
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_news as fn  # noqa: E402  (the path line above has to run first)

UTC = timezone.utc
NOW = datetime(2026, 12, 29, 6, 0, 0, tzinfo=UTC)          # 11:30 in India
NOW_ISO = "2026-12-29T06:00:00Z"
REAL_OPEN = fn._open

TOP_KEYS = ["key", "title", "generated_at", "retention_days", "groups", "topics", "signals",
            "sources", "items"]
ITEM_KEYS = ["id", "title", "link", "summary", "source", "group", "category", "publisher",
             "published", "date_known", "first_seen", "topics", "val_score", "val_signals"]
SOURCE_KEYS = ["name", "group", "url", "ok", "fetched", "kept", "sample_date", "error"]

TOPICS = {
    "Insolvency / IBC": ["insolvency", "NCLT", "resolution plan"],
    "GST": ["GST", "input tax credit"],
    "Valuation / M&A": ["valuation", "acquire", "M&A", "stake sale"],
}
SIGNALS = {
    "M&A": {"weight": 3, "keywords": ["acquire", "merger", "M&A", "stake sale"]},
    "Valuation": {"weight": 3, "keywords": ["valuation", "valued at", "unicorn"]},
    "Funding": {"weight": 2, "keywords": ["raises $", "Series D", "funding"]},
    "IPO": {"weight": 2, "keywords": ["IPO", "DRHP"]},
    "Results": {"weight": 2, "keywords": ["Q3", "net profit", "EBITDA"]},
    "Rates & macro": {"weight": 1, "keywords": ["repo rate", "inflation"]},
}
CFG = {"retention_days": 10, "max_items": 600, "user_agent": "test-agent/1.0",
       "topics": TOPICS, "valuation_signals": SIGNALS}

RSS_SOURCE = {"name": "Test feed", "type": "rss", "url": "https://news.example.com/rss",
              "group": "Test group", "category": "Companies"}
GOOGLE_SOURCE = {"name": "Via Google", "type": "rss", "group": "Via Google",
                 "url": "https://news.google.com/rss/search?q=site:example-publisher.test"}
ET_URL = "https://economictimes.indiatimes.com/prime/money-and-markets"
GOOGLE_LINK_1 = "https://news.google.com/rss/articles/CBMiSyntheticToken0001?oc=5"
ET_ROBOTS = "https://economictimes.indiatimes.com/robots.txt"
ET_SOURCE = {"name": "Pages", "type": "html", "url": ET_URL, "group": "Pages",
             "link_pattern": "/prime/.*articleshow", "category_from_path": True}


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def utc(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)


def story(**changes) -> dict:
    """A complete story record; pass keyword arguments to change single fields."""
    link = changes.pop("link", "https://news.example.com/stories/example-corp-story-1")
    record = {
        "id": fn.item_id(link),
        "title": "Example Corp opens a sample office",
        "link": link,
        "summary": "A made-up summary.",
        "source": "Test feed",
        "group": "Test group",
        "category": "Companies",
        "publisher": None,
        "published": "2026-12-28T06:00:00Z",
        "date_known": True,
        "first_seen": "2026-12-28T06:30:00Z",
        "topics": [],
        "val_score": 0,
        "val_signals": [],
    }
    record.update(changes)
    return record


class FakeResponse:
    """Stands in for the object urllib returns for an open connection."""

    def __init__(self, body: bytes = b"", url: str = "https://example.com/feed") -> None:
        self._body = io.BytesIO(body)
        self._url = url
        self.headers: dict[str, str] = {}

    def read(self, amount: int = -1) -> bytes:
        return self._body.read(amount)

    def geturl(self) -> str:
        return self._url

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False


def fake_open(monkeypatch, *outcomes):
    """Make fn._open hand out the given outcomes in turn (bytes = success, exception = failure)."""
    calls: list[tuple[urllib.request.Request, float]] = []
    queue = list(outcomes)

    def opener(request, timeout):
        calls.append((request, timeout))
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome if isinstance(outcome, FakeResponse) else FakeResponse(outcome)

    monkeypatch.setattr(fn, "_open", opener)
    return calls


def serve(monkeypatch, pages: dict):
    """Replace fn.http_get with a fake that serves ``pages`` (url -> bytes or exception)."""
    calls: list[dict] = []

    def fake_http_get(url, user_agent, timeout=20):
        calls.append({"url": url, "user_agent": user_agent, "timeout": timeout})
        outcome = pages.get(url, fn.FetchError("HTTP 404"))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(fn, "http_get", fake_http_get)
    return calls


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.com/feed", code, "error", {}, None)


@pytest.fixture(autouse=True)
def no_network_and_no_waiting(monkeypatch):
    """Safety net: a test that forgets to fake the download fails instead of going online."""
    def blocked(request, timeout):
        raise AssertionError(f"a test tried to open {request.full_url}")

    monkeypatch.setattr(fn, "_open", blocked)
    monkeypatch.setattr(fn, "_sleep", lambda seconds: None)
    monkeypatch.setattr(fn, "_resolve_host", lambda host: [])      # no name is ever looked up


# ============================================================================
# http_get
# ============================================================================

@pytest.mark.parametrize("url", [
    "file:///etc/passwd", "ftp://example.com/feed.xml", "data:text/plain,hello",
    "javascript:alert(1)", "//example.com/feed", "example.com/feed", "",
    "https://user:secret@example.com/feed",
])
def test_http_get_rejects_everything_but_plain_http_and_https(monkeypatch, url):
    calls = fake_open(monkeypatch, b"never served")
    with pytest.raises(ValueError):
        fn.http_get(url, "test-agent")
    assert calls == []


def test_http_get_sends_browser_like_headers_and_returns_the_body(monkeypatch):
    calls = fake_open(monkeypatch, b"<rss/>")
    assert fn.http_get("https://example.com/feed", "test-agent/1.0", timeout=7) == b"<rss/>"
    request, timeout = calls[0]
    assert timeout == 7
    assert request.full_url == "https://example.com/feed"
    assert request.get_header("User-agent") == "test-agent/1.0"
    assert "xml" in request.get_header("Accept") and "text/html" in request.get_header("Accept")
    assert request.get_header("Accept-language").startswith("en")
    assert request.get_header("Accept-encoding") == "gzip"
    # No "Cache-Control: no-cache": that would ask the publisher's cache to do extra work.
    assert not request.has_header("Cache-control") and not request.has_header("Pragma")


def test_http_get_unpacks_gzip_transparently(monkeypatch):
    fake_open(monkeypatch, gzip.compress(b"<rss>plain again</rss>"))
    assert fn.http_get("https://example.com/feed", "test-agent") == b"<rss>plain again</rss>"


def test_http_get_reports_a_damaged_gzip_body(monkeypatch):
    fake_open(monkeypatch, b"\x1f\x8b this is not really gzip data")
    with pytest.raises(fn.FetchError):
        fn.http_get("https://example.com/feed", "test-agent")


def test_http_get_caps_the_response_size(monkeypatch):
    assert fn.MAX_BYTES == 5 * 1024 * 1024
    monkeypatch.setattr(fn, "MAX_BYTES", 1000)
    fake_open(monkeypatch, b"x" * 5000)
    assert len(fn.http_get("https://example.com/feed", "test-agent")) == 1000


def test_http_get_caps_what_a_gzip_body_unpacks_to(monkeypatch):
    monkeypatch.setattr(fn, "MAX_BYTES", 1000)
    bomb = gzip.compress(b"0" * 200_000)
    assert len(bomb) < 1000
    fake_open(monkeypatch, bomb)
    assert len(fn.http_get("https://example.com/feed", "test-agent")) == 1000


def test_http_get_retries_once_after_a_server_error(monkeypatch):
    calls = fake_open(monkeypatch, http_error(503), b"second time lucky")
    assert fn.http_get("https://example.com/feed", "test-agent") == b"second time lucky"
    assert len(calls) == 2


def test_http_get_gives_up_after_the_second_failure(monkeypatch):
    calls = fake_open(monkeypatch, http_error(502), http_error(502), b"never reached")
    with pytest.raises(fn.FetchError, match="HTTP 502"):
        fn.http_get("https://example.com/feed", "test-agent")
    assert len(calls) == 2


@pytest.mark.parametrize("code", [400, 403, 404, 429])
def test_http_get_does_not_retry_client_errors(monkeypatch, code):
    calls = fake_open(monkeypatch, http_error(code))
    with pytest.raises(fn.FetchError, match=f"HTTP {code}"):
        fn.http_get("https://example.com/feed", "test-agent")
    assert len(calls) == 1


def test_http_get_retries_once_after_a_connection_error(monkeypatch):
    refused = urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))
    calls = fake_open(monkeypatch, refused, b"ok now")
    assert fn.http_get("https://example.com/feed", "test-agent") == b"ok now"
    assert len(calls) == 2


@pytest.mark.parametrize("failure", [TimeoutError("timed out"), urllib.error.URLError(TimeoutError())])
def test_http_get_does_not_retry_a_timeout(monkeypatch, failure):
    calls = fake_open(monkeypatch, failure)
    with pytest.raises(fn.FetchError, match="timed out"):
        fn.http_get("https://example.com/feed", "test-agent")
    assert len(calls) == 1


def test_http_get_stops_a_download_that_takes_too_long(monkeypatch):
    ticks = iter(range(0, 10_000, 10))                      # the fake clock jumps 10 s per look
    monkeypatch.setattr(fn, "monotonic", lambda: next(ticks))
    fake_open(monkeypatch, b"x" * 200_000)
    with pytest.raises(fn.FetchError, match="timed out"):
        fn.http_get("https://example.com/feed", "test-agent", timeout=15)


@pytest.mark.parametrize("target", ["file:///etc/passwd", "ftp://example.com/feed.xml",
                                    "data:text/html,hi", "gopher://example.com/"])
def test_redirect_to_a_non_http_address_is_refused(target):
    request = urllib.request.Request("https://example.com/feed")
    with pytest.raises(fn.FetchError, match="redirect"):
        fn._SafeRedirects().redirect_request(request, None, 302, "Found", {}, target)


def test_redirect_to_another_https_address_is_followed():
    request = urllib.request.Request("https://example.com/feed")
    follow = fn._SafeRedirects().redirect_request(request, None, 301, "Moved", {},
                                                  "https://www.example.com/feed")
    assert follow.full_url == "https://www.example.com/feed"


def test_http_get_response_that_ended_on_a_non_http_address_is_refused(monkeypatch):
    fake_open(monkeypatch, FakeResponse(b"secret", url="file:///etc/passwd"))
    with pytest.raises(fn.FetchError, match="redirect"):
        fn.http_get("https://example.com/feed", "test-agent")


class _LoopbackHandler(BaseHTTPRequestHandler):
    """A tiny web server for the one real-socket test. It only ever listens on 127.0.0.1."""

    hits: dict[str, int] = {}

    def do_GET(self):  # noqa: N802 - name required by the library
        type(self).hits[self.path] = type(self).hits.get(self.path, 0) + 1
        if self.path == "/feed":
            body = gzip.compress(b"<rss>served by the loopback test server</rss>")
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/moved":
            self.send_response(302)
            self.send_header("Location", "/feed")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/to-file":
            self.send_response(302)
            self.send_header("Location", "file:///etc/hostname")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/drip":                              # the body arrives one byte at a time
            self.send_response(200)
            self.send_header("Content-Length", "400")
            self.end_headers()
            try:
                for _ in range(400):
                    self.wfile.write(b"x")
                    self.wfile.flush()
                    time.sleep(0.01)
            except OSError:
                pass                                            # the reader hung up, as it should
        else:
            self.send_response(500 if self.path == "/broken" else 404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):  # keep the test output quiet
        pass


@pytest.fixture
def loopback(monkeypatch):
    """A throw-away web server on 127.0.0.1 and real sockets to reach it. Yields its address."""
    monkeypatch.setattr(fn, "_open", REAL_OPEN)
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    _LoopbackHandler.hits = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LoopbackHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_http_get_against_a_local_server(monkeypatch, loopback):
    """End to end over real sockets, but only to a server started here on 127.0.0.1."""
    base = loopback
    assert fn.ALLOW_PRIVATE_REDIRECTS is False              # the switch is off unless a test turns it on
    monkeypatch.setattr(fn, "ALLOW_PRIVATE_REDIRECTS", True)   # the test server itself is on 127.0.0.1
    expected = b"<rss>served by the loopback test server</rss>"
    assert fn.http_get(base + "/feed", "test-agent", timeout=5) == expected
    assert fn.http_get(base + "/moved", "test-agent", timeout=5) == expected
    with pytest.raises(fn.FetchError, match="redirect"):
        fn.http_get(base + "/to-file", "test-agent", timeout=5)
    with pytest.raises(fn.FetchError, match="HTTP 404"):
        fn.http_get(base + "/missing", "test-agent", timeout=5)
    with pytest.raises(fn.FetchError, match="HTTP 500"):
        fn.http_get(base + "/broken", "test-agent", timeout=5)
    assert _LoopbackHandler.hits["/missing"] == 1           # a 404 is not retried
    assert _LoopbackHandler.hits["/broken"] == 2            # a 5xx is retried exactly once


def test_http_get_refuses_a_redirect_to_this_computer(loopback):
    """With the test-only switch off (as in real use) a redirect to 127.0.0.1 is not followed."""
    with pytest.raises(fn.FetchError, match="redirect to a private or local address refused"):
        fn.http_get(loopback + "/moved", "test-agent", timeout=5)
    assert _LoopbackHandler.hits == {"/moved": 1}           # the target was never asked


def test_http_get_cuts_off_a_response_that_trickles_in(loopback):
    """A real slow server: one byte every 10 ms for 4 seconds. The 0.5 s limit must hold."""
    started = time.monotonic()
    with pytest.raises(fn.FetchError, match="timed out while downloading"):
        fn.http_get(loopback + "/drip", "test-agent", timeout=0.5)
    assert time.monotonic() - started < 2.5                 # not the 4 s the server wanted


def test_read_capped_takes_what_has_arrived_instead_of_waiting_for_a_full_block():
    class Dripping(FakeResponse):
        """A response whose blocking read() must never be used when read1() exists."""

        def read(self, amount: int = -1) -> bytes:
            raise AssertionError("read() would wait for a full block; read1() must be used")

        def read1(self, amount: int = -1) -> bytes:
            return self._body.read(min(amount, 3))              # three bytes per look

    assert fn._read_capped(Dripping(b"drop by drop"), fn.monotonic(), 5) == b"drop by drop"


@pytest.mark.parametrize("target", [
    "http://example.com/feed",                                  # https stepping down to plain http
    "https://127.0.0.1/feed", "https://127.0.0.1:8443/feed", "https://localhost/feed",
    "https://feeds.localhost/feed", "https://[::1]/feed", "https://[::ffff:127.0.0.1]/feed",
    "https://10.0.0.5/feed", "https://172.16.4.4/feed", "https://192.168.1.1/feed",
    "https://169.254.169.254/latest/meta-data/",                # link-local, where cloud machines keep secrets
    "https://[fe80::1]/feed", "https://0.0.0.0/feed", "https://100.64.0.1/feed",
])
def test_redirect_to_plain_http_or_a_private_address_is_refused(target):
    request = urllib.request.Request("https://example.com/feed")
    with pytest.raises(fn.FetchError, match="redirect"):
        fn._SafeRedirects().redirect_request(request, None, 302, "Found", {}, target)


def test_redirect_to_a_name_that_stands_for_a_private_address_is_refused(monkeypatch):
    looked_up: list[str] = []

    def resolve(host):
        looked_up.append(host)
        return ["169.254.169.254"] if host == "inside.example.net" else ["93.184.216.34"]

    monkeypatch.setattr(fn, "_resolve_host", resolve)
    request = urllib.request.Request("https://example.com/feed")
    with pytest.raises(fn.FetchError, match="private or local"):
        fn._SafeRedirects().redirect_request(request, None, 302, "Found", {}, "https://inside.example.net/feed")
    follow = fn._SafeRedirects().redirect_request(request, None, 302, "Found", {}, "https://public.example.net/feed")
    assert follow.full_url == "https://public.example.net/feed"
    assert looked_up == ["inside.example.net", "public.example.net"]


def test_redirect_between_plain_http_addresses_and_to_public_numbers_is_followed():
    plain = urllib.request.Request("http://example.com/feed")
    assert fn._SafeRedirects().redirect_request(plain, None, 301, "Moved", {}, "https://example.com/feed") is not None
    assert fn._SafeRedirects().redirect_request(plain, None, 301, "Moved", {}, "http://www.example.com/feed") is not None
    secure = urllib.request.Request("https://example.com/feed")
    assert fn._SafeRedirects().redirect_request(secure, None, 301, "Moved", {}, "https://93.184.216.34/feed") is not None


# ============================================================================
# clean_text
# ============================================================================

@pytest.mark.parametrize("raw, expected", [
    (None, ""),
    ("", ""),
    ("  plain   text\n with\tspaces  ", "plain text with spaces"),
    ("AT&amp;T &amp; Sample Co &#8211; a&nbsp;test &quot;quote&quot;", "AT&T & Sample Co – a test \"quote\""),
    ("<p>First <b>bold</b> line.</p><p>Second<br/>line.</p>", "First bold line. Second line."),
    ("<![CDATA[<p>Inside <em>CDATA</em></p>]]>", "Inside CDATA"),
    ("Before<script>alert('x')</script><style>p{color:red}</style>After", "Before After"),
    ("Keep <!-- drop this --> going", "Keep going"),
    ("profit when a < b and c > d", "profit when a < b and c > d"),
    ("Ends with a cut-off tag <a href=\"https://example.com", "Ends with a cut-off tag"),
    ("Zero\u200bwidth and \x00control\x07 characters", "Zerowidth and control characters"),
    ("A teaser that stops [&#8230;]", "A teaser that stops…"),
    (12345, "12345"),
])
def test_clean_text_turns_markup_into_plain_text(raw, expected):
    assert fn.clean_text(raw) == expected


def test_clean_text_removes_the_wordpress_footer():
    raw = ("<p>Example Corp raised funds.</p><p>The post <a href='https://x.example.com/a'>Example "
           "Corp raises funds</a> appeared first on <a href='https://x.example.com'>Sample Site</a>.</p>")
    assert fn.clean_text(raw) == "Example Corp raised funds."
    assert fn.clean_text("The post office was closed today.") == "The post office was closed today."


@pytest.mark.parametrize("raw, expected", [
    # Only the footer goes, not everything from the first "The post" in the text.
    ("The post office was closed. The post Example appeared first on Example Site.", "The post office was closed."),
    ("Example Corp apologised. The post went viral within hours, the company said. The post Example Corp "
     "apologises appeared first on Sample Site.",
     "Example Corp apologised. The post went viral within hours, the company said."),
    ("The post Example Corp raises funds appeared first on Sample Site.", ""),
])
def test_clean_text_wordpress_footer_rule_does_not_eat_the_summary(raw, expected):
    assert fn.clean_text(raw) == expected


@pytest.mark.parametrize("raw, expected", [
    # Some feeds escape their text twice. What reaches clean_text is "&amp;nbsp;" or "&amp;amp;".
    ("its supply network and growth potential.&amp;nbsp;", "its supply network and growth potential."),
    ("22 futures and options (F&amp;amp;O) stocks, effective from January 1.&amp;nbsp;",
     "22 futures and options (F&O) stocks, effective from January 1."),
    ("Sample Gold &amp;amp; Diamonds quoted the highest rate", "Sample Gold & Diamonds quoted the highest rate"),
    ("Example Oil &amp;#38; Gas &amp;#x26; Power", "Example Oil & Gas & Power"),
    ("A&amp;nbsp;B&amp;nbsp;&amp;nbsp;C", "A B C"),
    # Text that only looks a little like an entity is left alone.
    ("AT&amp;T; R&amp;D; M&amp;A; Q&amp;A; and S&amp;P; too", "AT&T; R&D; M&A; Q&A; and S&P; too"),
    ("Sample &amp;notareal; thing & more", "Sample &notareal; thing & more"),
])
def test_clean_text_decodes_text_that_a_feed_escaped_twice(raw, expected):
    assert fn.clean_text(raw) == expected


def test_twice_escaped_keywords_are_found_once_the_text_is_decoded():
    summary = fn.clean_text("22 futures and options (F&amp;amp;O) stocks")
    assert fn.tag_topics("Sample headline", summary, {"SEBI / capital markets": ["F&O"]}) == ["SEBI / capital markets"]


@pytest.mark.parametrize("raw, expected", [
    ("Before<SCRIPT type='x'>alert(1)</script >middle<style>p{}</STYLE>After", "Before middle After"),
    ("Before<script>never closed, so everything after it is hidden", "Before"),
    ("Kept <script that never even ends", "Kept"),
    ("One <style>a{}</style> two <script>b()</script> three <style>c{}</style> four", "One two three four"),
    ("An unclosed <![CDATA[ marker and a stray ]]> are simply dropped", "An unclosed marker and a stray are simply dropped"),
])
def test_clean_text_hidden_blocks_and_cdata_markers(raw, expected):
    assert fn.clean_text(raw) == expected


def test_clean_text_stays_fast_on_text_built_to_be_slow(monkeypatch):
    """Each of these took seconds to minutes when the patterns went back over the text again and again."""
    assert fn.MAX_TEXT_CHARS == 20_000                      # a summary is cut to 400 characters anyway
    monkeypatch.setattr(fn, "MAX_TEXT_CHARS", 2_000_000)    # take the cap away: the cleaning itself must be quick
    started = time.monotonic()
    for hostile in ("<![CDATA[" * 100_000, "<script " * 100_000, "<script>" * 100_000, "<style" * 100_000,
                    "<!--" * 100_000, "The post " * 100_000, "<a " * 100_000, "&amp;amp;" * 100_000):
        fn.clean_text(hostile)
    assert time.monotonic() - started < 10                  # in practice well under a second


def test_clean_text_looks_only_at_the_first_20000_characters():
    assert fn.clean_text("x" * 19_995 + " kept" + " dropped" * 10).endswith(" kept")


def test_clean_text_truncates_at_a_word_boundary_with_an_ellipsis():
    text = "Example Corp reported a remarkable quarter with growth everywhere"
    short = fn.clean_text(text, limit=40)
    assert short == "Example Corp reported a remarkable…"
    assert len(short) <= 40
    assert fn.clean_text(text, limit=500) == text           # short enough: untouched
    assert len(fn.clean_text("x" * 1000, limit=400)) == 400  # one endless word is simply cut


def test_clean_text_keeps_twice_escaped_markup_as_literal_characters():
    # The XML parser undoes one level of escaping; what reaches clean_text is "&lt;b&gt;".
    assert fn.clean_text("&lt;b&gt;bold&lt;/b&gt; &amp; fine") == "<b>bold</b> & fine"
    # Once-escaped markup, on the other hand, is real markup and is removed.
    assert fn.clean_text("<b>bold</b> &amp; fine") == "bold & fine"


# ============================================================================
# canonical_link and item_id
# ============================================================================

@pytest.mark.parametrize("raw, expected", [
    ("HTTPS://News.Example.COM/Path/Story-1.html", "https://news.example.com/Path/Story-1.html"),
    ("https://example.com/a?utm_source=x&utm_medium=y&id=7", "https://example.com/a?id=7"),
    ("https://example.com/a?fbclid=1&gclid=2&ref=home&mc_cid=3&mc_eid=4", "https://example.com/a"),
    ("https://example.com/a?b=2&UTM_Campaign=z&a=1#section", "https://example.com/a?b=2&a=1"),
    ("https://example.com/a#comments", "https://example.com/a"),
    ("https://example.com/a?reference=keep&q=x%20y", "https://example.com/a?reference=keep&q=x%20y"),
    ("  https://example.com:8443/a/  ", "https://example.com:8443/a/"),
    ("not a link", "not a link"),
    ("", ""),
])
def test_canonical_link(raw, expected):
    assert fn.canonical_link(raw) == expected


def test_item_id_is_twelve_hex_characters_of_the_canonical_link():
    link = "https://example.com/stories/example-corp-1"
    expected = hashlib.sha1(link.encode()).hexdigest()[:12]
    assert fn.item_id(link) == expected
    assert re.fullmatch(r"[0-9a-f]{12}", fn.item_id(link))
    assert fn.item_id("HTTPS://EXAMPLE.com/stories/example-corp-1?utm_source=rss#top") == expected
    assert fn.item_id("https://example.com/stories/example-corp-2") != expected


def test_item_id_falls_back_to_the_title_when_there_is_no_link():
    assert fn.item_id("", "Example Corp headline") == hashlib.sha1(b"Example Corp headline").hexdigest()[:12]
    assert fn.item_id("", "Example Corp headline") != fn.item_id("", "Sample Bank headline")


# ============================================================================
# parse_date
# ============================================================================

@pytest.mark.parametrize("text, expected", [
    ("Tue, 29 Dec 2026 09:10:00 +0530", utc(2026, 12, 29, 3, 40, 0)),       # RFC 822
    ("Tue, 29 Dec 2026 09:10:00 GMT", utc(2026, 12, 29, 9, 10, 0)),
    ("29 Dec 2026 09:10:00 -0500", utc(2026, 12, 29, 14, 10, 0)),
    ("2026-12-29T09:10:00Z", utc(2026, 12, 29, 9, 10, 0)),                  # ISO 8601
    ("2026-12-29T09:10:00+05:30", utc(2026, 12, 29, 3, 40, 0)),
    ("2026-12-29T09:10:00.123456Z", utc(2026, 12, 29, 9, 10, 0)),
    ("2026-12-29T09:10:00.5-08:00", utc(2026, 12, 29, 17, 10, 0)),
    ("2026-12-29", utc(2026, 12, 28, 18, 30, 0)),                           # midnight in India
    ("04 Sep, 2026 +0530", utc(2026, 9, 3, 18, 30, 0)),
    ("04 Sep, 2026, 10:30 AM IST", utc(2026, 9, 4, 5, 0, 0)),
    ("Dec 29, 2026 9:10 PM GMT", utc(2026, 12, 29, 21, 10, 0)),
    ("  Tue, 29 Dec 2026 09:10:00 +0530  ", utc(2026, 12, 29, 3, 40, 0)),
])
def test_parse_date_reads_the_usual_feed_formats(text, expected):
    parsed = fn.parse_date(text)
    assert parsed == expected
    assert parsed.utcoffset() == timedelta(0)               # always returned in UTC


@pytest.mark.parametrize("text", ["2026-12-29T09:10:00", "2026-12-29 09:10:00", "29 Dec 2026 09:10",
                                  "Tue, 29 Dec 2026 09:10:00"])
def test_parse_date_treats_a_date_without_a_zone_as_india_time(text):
    assert fn.NAIVE_TZ.utcoffset(None) == timedelta(hours=5, minutes=30)
    assert fn.parse_date(text) == utc(2026, 12, 29, 3, 40, 0)


@pytest.mark.parametrize("text", [None, "", "   ", "garbage", "sometime last week", "12345",
                                  "2026-13-45", "31 Feb 2026", "29 Foo 2026", 20261229, "x" * 500])
def test_parse_date_returns_none_for_garbage(text):
    assert fn.parse_date(text) is None


# ============================================================================
# Google News helpers
# ============================================================================

@pytest.mark.parametrize("url, expected", [
    ("https://news.google.com/rss/search?q=site:example.com", True),
    ("https://NEWS.GOOGLE.COM/rss/articles/CBMiToken?oc=5", True),
    ("https://www.google.com/search?q=news", False),
    ("https://news.google.com.evil.example/rss", False),
    ("https://example.com/news.google.com", False),
    ("", False),
    (None, False),
])
def test_is_google_news(url, expected):
    assert fn.is_google_news(url) is expected


@pytest.mark.parametrize("title, expected", [
    ("Example Corp raises funds - Sample Daily", ("Example Corp raises funds", "Sample Daily")),
    ("Profit up - but for how long? - The Example Table", ("Profit up - but for how long?", "The Example Table")),
    ("A headline without any publisher", ("A headline without any publisher", None)),
    ("Hyphenated-words stay together", ("Hyphenated-words stay together", None)),
    (" - Sample Daily", ("- Sample Daily", None)),
    ("", ("", None)),
])
def test_split_publisher_splits_on_the_last_separator(title, expected):
    assert fn.split_publisher(title) == expected


# ============================================================================
# looks_like_index_page and category_from_path
# ============================================================================

@pytest.mark.parametrize("url", [
    "https://example.com", "https://example.com/", "https://example.com/tag/funding/",
    "https://example.com/topic/ipo", "https://example.com/author/test-writer",
    "https://example.com/category/startups/", "https://example.com/category/startups/page/3/",
    "https://example.com/news/page/2", "https://example.com/search?q=example",
    "https://example.com/feed", "https://example.com/startups/rss", "https://example.com/index.html",
    "https://example.com/2026/12/", "https://economictimes.indiatimes.com/prime",
    "https://www.livemint.com/companies",
])
def test_listing_pages_are_recognised(url):
    assert fn.looks_like_index_page(url) is True


@pytest.mark.parametrize("url", [
    "https://www.livemint.com/companies/news/example-corp-acquires-sample-foods-11766990001234.html",
    "https://economictimes.indiatimes.com/prime/money-and-markets/a-slug/primearticleshow/126000100.cms",
    "https://techcrunch.com/2026/12/29/example-ai-raises-funding/",
    "https://yourstory.com/2026/12/example-ai-series-b",
    "https://startuptalky.com/example-corp-business-model/",
    "https://news.google.com/rss/articles/CBMiSyntheticToken0001?oc=5",
    "https://example.com/stories/the-author-of-a-category-defining-startup",
])
def test_article_pages_are_not_mistaken_for_listings(url):
    assert fn.looks_like_index_page(url) is False


@pytest.mark.parametrize("url, expected", [
    ("https://economictimes.indiatimes.com/prime/money-and-markets/a-slug/primearticleshow/126000100.cms",
     "Money & markets"),
    ("https://economictimes.indiatimes.com/prime/technology-and-startups/slug/primearticleshow/1.cms?from=x",
     "Technology & startups"),
    ("https://economictimes.indiatimes.com/prime/fintech-and-bfsi/slug/primearticleshow/2.cms", "Fintech & BFSI"),
    ("https://economictimes.indiatimes.com/prime/corporate-governance/slug/primearticleshow/3.cms",
     "Corporate governance"),
    ("https://economictimes.indiatimes.com/prime/energy/slug/articleshow/4.cms", "Energy"),
    # No section in the address (a home-page promo link): never guess a label.
    ("https://economictimes.indiatimes.com/prime/example-corp-promo/primearticleshow/126000500.cms", None),
    ("https://economictimes.indiatimes.com/prime/money-and-markets", None),
    ("https://economictimes.indiatimes.com/prime", None),
    ("https://economictimes.indiatimes.com/markets/stocks/news/slug/articleshow/5.cms", None),
    ("https://www.livemint.com/companies/news/example-11766990001234.html", None),
    ("", None),
])
def test_category_from_path(url, expected):
    assert fn.category_from_path(url) == expected


# ============================================================================
# drop_stale_by_id
# ============================================================================

def _et_story(number: int) -> dict:
    return story(link=f"https://economictimes.indiatimes.com/prime/energy/slug-{number}/primearticleshow/{number}.cms")


def test_drop_stale_by_id_removes_links_far_below_the_newest_id():
    items = [_et_story(126_000_100), _et_story(124_600_000), _et_story(124_400_000), _et_story(90_000_001)]
    kept = fn.drop_stale_by_id(items, r"articleshow/(\d+)", 1_500_000)
    assert [item["link"].rsplit("/", 1)[-1] for item in kept] == ["126000100.cms", "124600000.cms"]


def test_drop_stale_by_id_keeps_links_the_pattern_does_not_match():
    other = story(link="https://www.livemint.com/companies/news/example-11766990001234.html")
    items = [_et_story(126_000_100), other, _et_story(90_000_001)]
    kept = fn.drop_stale_by_id(items, r"articleshow/(\d+)", 1_500_000)
    assert kept == [items[0], other]
    assert fn.drop_stale_by_id([other], r"articleshow/(\d+)", 10) == [other]
    assert fn.drop_stale_by_id([], r"articleshow/(\d+)", 10) == []


def test_drop_stale_by_id_keeps_everything_when_the_pattern_is_unusable():
    items = [_et_story(126_000_100), _et_story(90_000_001)]
    assert fn.drop_stale_by_id(items, r"articleshow/(\d+", 1_500_000) == items      # broken pattern
    assert fn.drop_stale_by_id(items, r"articleshow/\d+", 1_500_000) == items       # no (group)


def test_drop_stale_by_id_counts_the_highest_number_known_from_elsewhere():
    items = [_et_story(125_900_000), _et_story(125_000_000)]
    pattern = r"articleshow/(\d+)"
    # Judged on their own, both are within the window of the higher one...
    assert fn.drop_stale_by_id(items, pattern, 1_500_000) == items
    # ...but the saved stories already reach 127,000,000, which makes the second one old.
    assert fn.drop_stale_by_id(items, pattern, 1_500_000, highest=127_000_000) == [items[0]]
    assert fn.drop_stale_by_id(items, pattern, 1_500_000, highest=128_000_000) == []
    # A lower number known from elsewhere, or none, changes nothing.
    assert fn.drop_stale_by_id(items, pattern, 1_500_000, highest=90_000_000) == items
    assert fn.drop_stale_by_id(items, pattern, 1_500_000, highest=None) == items
    other = story(link="https://www.livemint.com/companies/news/example-11766990001234.html")
    assert fn.drop_stale_by_id([other], pattern, 10, highest=127_000_000) == [other]     # no number: always kept


def test_highest_article_number():
    pattern = r"articleshow/(\d+)"
    items = [_et_story(124_600_000), _et_story(126_000_100), story(), {"link": None}, "text", None]
    assert fn.highest_article_number(items, pattern) == 126_000_100
    assert fn.highest_article_number([story()], pattern) is None
    assert fn.highest_article_number([], pattern) is None
    assert fn.highest_article_number(items, r"articleshow/(\d+") is None           # broken pattern


def test_the_real_window_keeps_the_home_page_stories_and_drops_the_old_section_links(real_cfg):
    """Article numbers from the first real refresh: 9 from the home page, 7 from section pages."""
    stale = real_cfg["dashboards"]["et-prime"]["stale_id"]
    home = [137133956, 136966192, 136891151, 136866812]         # the newest, and three down to 267,144 below it
    old = [136380881, 136295575, 136271731, 135965703, 135932589, 135859325, 135771193]    # 753,075 and more below
    kept = fn.drop_stale_by_id([_et_story(number) for number in home + old], stale["pattern"], stale["window"])
    assert [int(item["link"].rsplit("/", 1)[-1][:-4]) for item in kept] == home


# ============================================================================
# Keywords: _kw_pattern, tag_topics, score_valuation
# ============================================================================

@pytest.mark.parametrize("keyword, text, expected", [
    ("ipo", "A hippo walks into Example Zoo", False),
    ("ipo", "Example Corp IPO opens on Monday", True),
    ("IPO", "Example Corp's pre-IPO round", True),
    ("IPO", "Several IPOs are lined up", False),
    ("M&A", "A big M&A deal for Example Corp", True),
    ("M&A", "The FM&AG committee met", False),
    ("Q3", "Sample Bank Q3 profit rises", True),
    ("Q3", "The Q30 model was recalled", False),
    ("Sec. 7", "Plea filed under Sec. 7 of the code", True),
    ("Sec. 7", "Plea filed under Sec. 70 of the act", False),
    ("PE/VC", "PE/VC inflows hit a record", True),
    ("PE/VC", "The APE/VCR market", False),
    ("resolution plan", "The resolution   plan was approved", True),
    ("nclt", "NCLT admits Example Airlines", True),
    ("Moody's", "Moody’s cuts the outlook of Sample Power", True),
    ("raises $", "Example AI raises $30 million", True),
    ("raises $", "Sample Stream raises prices again", False),
    ("% stake", "Example Corp buys a 26% stake in Sample Foods", True),
    ("audit", "An unaudited statement", False),
    ("GST", "Example Corp gets a GST notice.", True),
    ("EV/EBITDA", "trades at 12x EV/EBITDA, analysts say", True),
    # A space in a keyword also matches a hyphen in the text...
    ("market cap", "₹3 lakh crore market-cap loss for the Example group", True),
    ("spin off", "Example Corp to spin-off its sample unit", True),
    ("stock split", "Sample Ltd announces stock-split", True),
    ("rate cut", "A rate-cut cycle begins, says Sample Securities", True),
    ("market cap", "A supermarket-capacity study", False),
    # ...but not the other way round: a keyword written with a hyphen needs the hyphen.
    ("write-down", "Write down what happened this year", False),
    ("write-down", "Example Corp takes a write-down on Sample Foods", True),
])
def test_kw_pattern(keyword, text, expected):
    assert bool(fn._kw_pattern(keyword).search(text)) is expected


def test_kw_pattern_with_an_empty_keyword_never_matches():
    assert fn._kw_pattern("   ").search("anything at all") is None


def test_tag_topics_returns_names_in_configuration_order():
    title = "Example Corp to acquire Sample Foods after NCLT clears the resolution plan"
    assert fn.tag_topics(title, "", TOPICS) == ["Insolvency / IBC", "Valuation / M&A"]
    reordered = dict(reversed(list(TOPICS.items())))
    assert fn.tag_topics(title, "", reordered) == ["Valuation / M&A", "Insolvency / IBC"]


def test_tag_topics_also_looks_at_the_summary_and_can_find_nothing():
    assert fn.tag_topics("Example Corp gets a notice", "The GST demand is disputed.", TOPICS) == ["GST"]
    assert fn.tag_topics("Example Corp opens a sample office", "Nothing special.", TOPICS) == []
    assert fn.tag_topics("A hippo story about a GSTIN-free zoo", "", {"X": ["ipo", "GST"]}) == []
    assert fn.tag_topics("Anything", "at all", {}) == []


def test_score_valuation_gives_full_weight_for_a_headline_hit():
    score, names = fn.score_valuation("Example Corp to acquire Sample Foods", "", SIGNALS)
    assert (score, names) == (3, ["M&A"])


def test_score_valuation_adds_headline_weights_and_keeps_configuration_order():
    title = "Demo Fintech raises $120 million in Series D at a $1.4 billion valuation"
    assert fn.score_valuation(title, "", SIGNALS) == (5, ["Valuation", "Funding"])


def test_score_valuation_summary_only_signal_adds_one():
    score, names = fn.score_valuation(
        "Example Corp to acquire Sample Foods",
        "The valuation is 18 times EBITDA; the repo rate is unchanged. A merger was ruled out.",
        SIGNALS)
    # M&A 3 (headline; "merger" in the summary adds nothing more) + Valuation 1 + Results 1 + Rates 1
    assert (score, names) == (6, ["M&A", "Valuation", "Results", "Rates & macro"])


def test_score_valuation_needs_a_headline_hit():
    assert fn.score_valuation("Example Corp holds its annual day",
                              "A merger, an IPO and a unicorn valuation were discussed.", SIGNALS) == (0, [])
    assert fn.score_valuation("", "", SIGNALS) == (0, [])
    assert fn.score_valuation("Example Corp files DRHP for IPO", "", {}) == (0, [])


def test_score_valuation_low_weight_signal_alone_scores_below_the_desk_threshold():
    assert fn.score_valuation("RBI keeps the repo rate unchanged, says Sample Bank", "", SIGNALS) == (1, ["Rates & macro"])


# ============================================================================
# parse_feed
# ============================================================================

def test_parse_feed_rss2_returns_every_entry_with_raw_fields():
    entries = fn.parse_feed(fixture("rss2_sample.xml"))
    assert len(entries) == 10
    first = entries[0]
    assert sorted(first) == ["link", "published", "publisher", "summary", "title"]
    assert first["title"] == "Example Corp to acquire Sample Foods & Beverages for Rs 2,300 crore"
    assert first["link"].startswith("https://News.Example.com/companies/example-corp-acquires-sample-foods-1001.html?utm_source=rss")
    assert first["published"] == "Tue, 29 Dec 2026 09:10:00 +0530"
    assert first["publisher"] is None
    assert entries[-1]["published"] is None                 # the undated entry
    assert entries[4]["link"] == ""                         # the entry without a link


def test_parse_feed_handles_cdata_and_entities():
    entries = fn.parse_feed(fixture("rss2_sample.xml"))
    assert entries[1]["title"] == "Sample Bank's Q3 net profit rises 18% <em>despite</em> higher NPAs"
    assert fn.clean_text(entries[1]["title"]) == "Sample Bank's Q3 net profit rises 18% despite higher NPAs"
    assert fn.clean_text(entries[1]["summary"]) == "Net interest margin held at 3.4%. Asset quality slipped a little."
    assert fn.clean_text(entries[0]["summary"]) == (
        "The deal puts the valuation of Sample Foods at 18 times EBITDA & awaits SEBI approval.")


def test_parse_feed_rss2_uses_a_permalink_guid_when_the_link_is_missing():
    entries = fn.parse_feed(fixture("rss2_sample.xml"))
    assert entries[2]["link"] == "https://news.example.com/companies/demo-motors-recall-1003.html"
    assert entries[0]["link"] != "example-1001"             # a non-address guid is never used


def test_parse_feed_rdf():
    entries = fn.parse_feed(fixture("rdf_sample.xml"))
    assert [entry["title"] for entry in entries] == [
        "Example Steel board approves a Rs 1,500 crore buyback",
        "Sample Realty hit by a rating downgrade on delayed repayments",
    ]
    assert entries[0]["link"] == "https://rdf.example.org/stories/example-steel-buyback-2001"
    assert entries[0]["published"] == "2026-12-28T14:30:00+05:30"
    assert entries[1]["link"] == "https://rdf.example.org/stories/sample-realty-downgrade-2002"  # from rdf:about
    assert fn.parse_date(entries[1]["published"]) == utc(2026, 12, 26, 18, 30, 0)


def test_parse_feed_atom_prefers_the_alternate_link():
    entries = fn.parse_feed(fixture("atom_sample.xml"))
    assert len(entries) == 3
    assert entries[0]["link"] == "https://atom.example.net/2026/12/demo-fintech-series-d"
    assert entries[0]["published"] == "2026-12-29T04:30:00.250Z"          # <published> wins over <updated>
    assert entries[0]["publisher"] == "Example Wire"
    assert fn.clean_text(entries[0]["title"]) == "Demo Fintech raises $120 million in Series D & turns unicorn"
    assert fn.clean_text(entries[0]["summary"]) == "The round values the made-up company at $1.4 billion."
    assert entries[1]["link"] == "https://atom.example.net/2026/12/placeholder-labs-update"
    assert entries[1]["published"] == "2026-12-28T10:00:00+05:30"         # only <updated> is present
    assert fn.clean_text(entries[1]["summary"]) == "First line of the made-up body. Second line."
    assert entries[2]["link"] == "https://atom.example.net/2026/12/sample-cloud-id-only"  # from <id>


def test_parse_feed_reads_the_publisher_from_the_source_tag():
    entries = fn.parse_feed(fixture("google_news_sample.xml"))
    assert [entry["publisher"] for entry in entries] == ["The Example Table", None, None]
    assert entries[0]["link"] == "https://news.google.com/rss/articles/CBMiSyntheticToken0001?oc=5"


def test_parse_feed_without_dates_and_empty_feed():
    undated = fn.parse_feed(fixture("feed_no_dates.xml"))
    assert [entry["published"] for entry in undated] == [None, "sometime last week"]
    assert fn.parse_feed(fixture("feed_empty.xml")) == []


def test_parse_feed_refuses_entity_declarations():
    with pytest.raises(ValueError, match="ENTITY"):
        fn.parse_feed(fixture("feed_entity.xml"))
    hidden = '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE rss [<!ENTITY a "b">]><rss><channel/></rss>'
    with pytest.raises(ValueError, match="ENTITY"):
        fn.parse_feed(hidden.encode("utf-16"))


ENTITY_FEED_TAIL = (b'DOCTYPE rss [%sENTITY a "ENTITY-EXPANDED">]><rss><channel><item><title>&a;</title>'
                    b'<link>https://example.com/stories/entity-1</link></item></channel></rss>')


@pytest.mark.parametrize("document, expected", [
    # The same attack, each time hidden from a plain search for "<!ENTITY".
    (b'<?xml version="1.0" encoding="utf-7"?>+ADwAIQ-' + ENTITY_FEED_TAIL % b"+ADwAIQ-", "unsupported text encoding"),
    (b'<?xml version="1.0" encoding="unicode_escape"?><\\x21' + ENTITY_FEED_TAIL % b"<\\x21", "unsupported text encoding"),
    (b'<?xml version="1.0" encoding="mac_arabic"?>\xbc\xa1' + ENTITY_FEED_TAIL % b"\xbc\xa1", "unsupported text encoding"),
    (b'<?xml version="1.0"' + b" " * 500 + b'encoding="mac_arabic"?>\xbc\xa1' + ENTITY_FEED_TAIL % b"\xbc\xa1",
     "unsupported text encoding"),
    # A control character inside the keyword: the repair step removes it, so the check runs again afterwards.
    (b'<?xml version="1.0"?><!' + ENTITY_FEED_TAIL % b"<!\x01", "ENTITY"),
    (b'<?xml version="1.0" encoding="UTF-8"?><!' + ENTITY_FEED_TAIL % "<!\ufffe".encode("utf-8"), "ENTITY"),
])
def test_parse_feed_refuses_entity_declarations_however_they_are_hidden(document, expected):
    with pytest.raises(ValueError, match=expected) as caught:
        fn.parse_feed(document)
    assert "refused" in str(caught.value) and len(str(caught.value)) < 160


@pytest.mark.parametrize("name, accepted", [
    ("UTF-8", "utf-8"), ("utf8", "utf-8"), ("UTF8", "utf-8"), ("utf-8-sig", "utf-8-sig"),
    ("UTF-16", "utf-16"), ("utf-16le", "utf-16-le"), ("UTF-16BE", "utf-16-be"),
    ("ISO-8859-1", "iso8859-1"), ("latin1", "iso8859-1"), ("windows-1252", "cp1252"), ("cp1252", "cp1252"),
    ("us-ascii", "ascii"), ("ASCII", "ascii"),
    ("utf-7", None), ("mac_arabic", None), ("unicode_escape", None), ("punycode", None), ("idna", None),
    ("rot13", None), ("hex", None), ("utf-32", None), ("no-such-encoding", None), ("", None), (None, None),
])
def test_only_a_short_list_of_text_encodings_is_ever_used(name, accepted):
    assert fn._known_encoding(name) == accepted


@pytest.mark.parametrize("encoding, codec", [("latin1", "latin-1"), ("windows-1252", "cp1252"),
                                             ("UTF8", "utf-8"), ("us-ascii", "ascii")])
def test_parse_feed_still_reads_the_usual_encodings_under_any_spelling(encoding, codec):
    title = "Example Cafe raises funds" if codec == "ascii" else "Example Café raises funds"
    feed = (f'<?xml version="1.0" encoding="{encoding}"?><rss><channel><item><title>{title}</title>'
            f'<link>https://example.com/stories/encoded-1</link></item></channel></rss>')
    assert fn.parse_feed(feed.encode(codec))[0]["title"] == title


def test_parse_feed_reads_at_most_a_fixed_number_of_entries(monkeypatch):
    assert fn.MAX_RAW_ENTRIES == 5_000
    monkeypatch.setattr(fn, "MAX_RAW_ENTRIES", 7)
    items = "".join(f"<item><title>Example Corp numbered story {n}</title>"
                    f"<link>https://example.com/stories/n-{n}</link></item>" for n in range(50))
    entries = fn.parse_feed(f"<rss><channel>{items}</channel></rss>".encode())
    assert [entry["title"][-1] for entry in entries] == list("0123456")


@pytest.mark.parametrize("name", ["feed_broken.xml", "page_instead_of_feed.html"])
def test_parse_feed_malformed_xml_raises_a_short_value_error(name):
    with pytest.raises(ValueError) as caught:
        fn.parse_feed(fixture(name))
    assert len(str(caught.value)) < 160 and "\n" not in str(caught.value)


@pytest.mark.parametrize("data", [b"", b"   \n ", None])
def test_parse_feed_empty_response_raises_value_error(data):
    with pytest.raises(ValueError, match="empty"):
        fn.parse_feed(data)


def test_parse_feed_rejects_xml_that_is_not_a_feed():
    with pytest.raises(ValueError, match="not an RSS or Atom feed"):
        fn.parse_feed(b"<?xml version='1.0'?><html><body><p>hello</p></body></html>")


def test_parse_feed_reads_a_latin1_feed():
    entry = fn.parse_feed(fixture("feed_latin1.xml"))[0]
    assert entry["title"] == "Example Café chain raises £5 million for its sample expansion"


def test_parse_feed_repairs_bad_bytes_bare_ampersands_and_html_entities():
    data = fixture("feed_bad_bytes.xml")
    with pytest.raises(UnicodeDecodeError):
        data.decode("utf-8")                                # the fixture really is damaged
    entry = fn.parse_feed(data)[0]
    assert entry["title"] == "Sample R&D unit of Example Corp wins a café contract"
    assert fn.clean_text(entry["summary"]) == "Bad byte here: “quoted”. A control character too: done."
    assert entry["link"] == "https://damaged.example.com/stories/sample-rd-unit-wins-contract"


def test_parse_feed_keeps_good_utf8_when_only_a_few_bytes_are_bad():
    feed = ('<?xml version="1.0" encoding="UTF-8"?><rss><channel><item><title>Example Café ₹500 crore '
            'BAD story</title><link>https://example.com/stories/mixed-bytes</link></item></channel></rss>')
    data = feed.encode("utf-8").replace(b"BAD", b"\xff\xfe")
    assert fn.parse_feed(data)[0]["title"] == "Example Café ₹500 crore \ufffd\ufffd story"


# ============================================================================
# parse_html_links
# ============================================================================

def _et_links() -> list[dict]:
    return fn.parse_html_links(fixture("et_prime_page.html"), ET_URL, "/prime/.*articleshow")


def test_parse_html_links_keeps_only_links_that_match_the_pattern():
    links = _et_links()
    assert [entry["title"] for entry in links] == [
        "Sample Bank’s Q3 results: net profit rises 18% but NPAs tick up",
        "Demo Fintech raises $120 million in Series D, turns unicorn",
        "Auditor resigns at Placeholder Infra, flags related party transactions",
        "Test Pharma to acquire Demo Biotech in an all-cash deal",
        "Example Corp promo link that has no section in its address",
        "An old evergreen explainer about Sample Power that never leaves the page",
        "Placeholder Motors' EV unit eyes an IPO & files DRHP",
    ]
    assert all(re.search("/prime/.*articleshow", entry["link"]) for entry in links)
    assert all(entry["link"].startswith("https://economictimes.indiatimes.com/prime/") for entry in links)
    assert all(entry["summary"] == "" and entry["published"] is None and entry["publisher"] is None
               for entry in links)


def test_parse_html_links_deduplicates_and_prefers_the_heading_text():
    # The first story is linked three times: by its picture (short alt text), by its
    # heading plus a "6 mins read" label, and by a "Read more" link.
    links = _et_links()
    same = [entry for entry in links if "126000100" in entry["link"]]
    assert len(same) == 1
    assert same[0]["title"] == "Sample Bank’s Q3 results: net profit rises 18% but NPAs tick up"


def test_parse_html_links_keeps_the_longest_text_for_a_repeated_link():
    page = (b'<a href="/prime/energy/slug/primearticleshow/7.cms">Example Corp short title</a>'
            b'<a href="/prime/energy/slug/primearticleshow/7.cms#x">Example Corp short title, now with more words</a>'
            b'<a href="/prime/energy/slug/primearticleshow/7.cms?utm_source=y">Example Corp medium title here</a>')
    links = fn.parse_html_links(page, ET_URL, "/prime/.*articleshow")
    assert [entry["title"] for entry in links] == ["Example Corp short title, now with more words"]


def test_parse_html_links_falls_back_to_title_and_aria_label():
    links = {entry["link"].rsplit("/", 1)[-1]: entry["title"] for entry in _et_links()}
    assert links["126000300.cms"] == "Auditor resigns at Placeholder Infra, flags related party transactions"
    assert links["126000400.cms"] == "Test Pharma to acquire Demo Biotech in an all-cash deal"


def test_parse_html_links_skips_short_titles_traps_and_non_web_links():
    text = json.dumps(_et_links())
    assert "126000600" not in text                          # "Too short" is under 15 characters
    assert "trap" not in text                               # links inside <script> and <style>
    assert "126000900" not in text                          # an article outside /prime/
    assert "javascript" not in text and "mailto" not in text


def test_parse_html_links_resolves_relative_links_and_base_tags():
    page = (b'<base href="https://cdn.example.com/site/">'
            b'<a href="stories/example-corp-relative-link-1">Example Corp relative link story</a>'
            b'<a href="//other.example.com/stories/sample-2">Sample Bank protocol-relative story</a>')
    links = fn.parse_html_links(page, "https://www.example.com/section/", "/stories/")
    assert [entry["link"] for entry in links] == [
        "https://cdn.example.com/site/stories/example-corp-relative-link-1",
        "https://other.example.com/stories/sample-2",
    ]


def test_parse_html_links_page_without_matching_links_gives_an_empty_list():
    assert fn.parse_html_links(fixture("page_no_links.html"), ET_URL, "/prime/.*articleshow") == []
    assert fn.parse_html_links(b"", ET_URL, "/prime/.*articleshow") == []
    assert fn.parse_html_links(None, ET_URL, "/prime/.*articleshow") == []


def test_parse_html_links_survives_non_utf8_bytes_and_broken_markup():
    page = ('<html><body><a href="/prime/energy/slug/primearticleshow/8.cms">Example Caf\u00e9 opens '
            'a sample outlet</a><a href="/prime/energy/x/primearticleshow/9.cms"><b>Unclosed tags '
            'everywhere in this sample').encode("latin-1") + b"\x00\x07"
    links = fn.parse_html_links(page, ET_URL, "/prime/.*articleshow")
    assert [entry["title"] for entry in links] == [
        "Example Café opens a sample outlet", "Unclosed tags everywhere in this sample"]


def test_parse_html_links_never_keeps_a_link_longer_than_2000_characters():
    assert fn.MAX_LINK_CHARS == 2_000
    long_path = "/prime/" * 300                                # 2,100 characters before the rest
    page = (f'<a href="{long_path}energy/slug/primearticleshow/7.cms">Example Corp story behind an absurd link</a>'
            f'<a href="/prime/energy/slug/primearticleshow/8.cms?x={"y" * 2_000}">Sample Bank story, absurd query</a>'
            '<a href="/prime/energy/slug/primearticleshow/9.cms">Demo Motors story behind a normal link</a>').encode()
    links = fn.parse_html_links(page, ET_URL, "/prime/.*articleshow")
    assert [entry["title"] for entry in links] == ["Demo Motors story behind a normal link"]


def test_parse_html_links_with_one_enormous_link_is_quick():
    """One 280,000-character link made the link pattern crawl for seconds; it is now skipped unread."""
    page = ('<a href="' + "/prime/" * 40_000 + '">Example Corp story behind an enormous link</a>').encode()
    started = time.monotonic()
    assert fn.parse_html_links(page, ET_URL, "/prime/.*articleshow") == []
    assert time.monotonic() - started < 2


def test_parse_html_links_looks_at_a_fixed_number_of_links(monkeypatch):
    monkeypatch.setattr(fn, "MAX_RAW_ENTRIES", 5)
    page = "".join(f'<a href="/prime/energy/slug/primearticleshow/{n}.cms">Example Corp numbered story {n}</a>'
                   for n in range(40)).encode()
    assert len(fn.parse_html_links(page, ET_URL, "/prime/.*articleshow")) == 5


def test_parse_html_links_ignores_an_exotic_charset_and_reads_the_page_as_utf8():
    """Python can decode "punycode", slowly. A page that names it is read as plain UTF-8 instead."""
    body = ('<a href="/prime/energy/slug/primearticleshow/7.cms">Example Café opens a sample outlet</a>-'
            + "kva" * 60_000)
    page = b'<meta charset="punycode">' + body.encode("utf-8")
    started = time.monotonic()
    links = fn.parse_html_links(page, ET_URL, "/prime/.*articleshow")
    assert time.monotonic() - started < 2
    assert [entry["title"] for entry in links] == ["Example Café opens a sample outlet"]


def test_parse_html_links_rejects_a_broken_pattern_clearly():
    with pytest.raises(ValueError, match="link_pattern"):
        fn.parse_html_links(b"<a href='/x'>Example Corp story here</a>", ET_URL, "(unclosed")


# ============================================================================
# normalise_items
# ============================================================================

def _rss_items() -> list[dict]:
    return fn.normalise_items(fn.parse_feed(fixture("rss2_sample.xml")), RSS_SOURCE, CFG, NOW)


def test_normalise_items_produces_contract_items_in_the_right_key_order():
    items = _rss_items()
    assert len(items) == 5
    for item in items:
        assert list(item) == ITEM_KEYS
        assert re.fullmatch(r"[0-9a-f]{12}", item["id"])
        assert item["link"].startswith("https://")
        assert item["source"] == "Test feed" and item["group"] == "Test group"
        assert item["category"] == "Companies" and item["publisher"] is None
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", item["published"])
        assert item["first_seen"] == NOW_ISO
        assert isinstance(item["val_score"], int) and item["val_score"] >= 0


def test_normalise_items_cleans_text_canonicalises_links_and_tags():
    item = next(item for item in _rss_items() if "acquire" in item["title"])
    assert item["title"] == "Example Corp to acquire Sample Foods & Beverages for Rs 2,300 crore"
    assert item["link"] == "https://news.example.com/companies/example-corp-acquires-sample-foods-1001.html?page=2"
    assert item["summary"] == "The deal puts the valuation of Sample Foods at 18 times EBITDA & awaits SEBI approval."
    assert item["published"] == "2026-12-29T03:40:00Z" and item["date_known"] is True
    assert item["topics"] == ["Valuation / M&A"]
    assert (item["val_score"], item["val_signals"]) == (5, ["M&A", "Valuation", "Results"])


def test_normalise_items_drops_non_http_links_missing_links_and_empty_titles():
    text = json.dumps(_rss_items())
    assert "javascript" not in text
    assert "has no link at all" not in text
    assert "story-without-a-headline" not in text


def test_normalise_items_skips_index_pages_and_duplicates():
    items = _rss_items()
    assert not any("/tag/" in item["link"] for item in items)
    assert sum("acquire" in item["title"] for item in items) == 1     # two copies, one id
    assert len({item["id"] for item in items}) == len(items)


def test_normalise_items_unknown_date_becomes_now_and_is_flagged():
    item = next(item for item in _rss_items() if "no date" in item["title"])
    assert item["published"] == NOW_ISO and item["date_known"] is False
    assert item["summary"] == ""
    undated = fn.normalise_items(fn.parse_feed(fixture("feed_no_dates.xml")),
                                 dict(RSS_SOURCE, url="https://undated.example.com/rss"), CFG, NOW)
    assert [(item["published"], item["date_known"]) for item in undated] == [(NOW_ISO, False)] * 2


def test_normalise_items_clamps_future_dates_to_now():
    item = next(item for item in _rss_items() if "future" in item["link"])
    assert item["published"] == NOW_ISO and item["date_known"] is True


def test_normalise_items_reads_a_naive_date_as_india_time():
    raw = [{"title": "Example Corp story with a zone-less date", "link": "https://news.example.com/stories/a-1",
            "summary": "", "published": "2026-12-29 09:10:00", "publisher": None}]
    assert fn.normalise_items(raw, RSS_SOURCE, CFG, NOW)[0]["published"] == "2026-12-29T03:40:00Z"


def test_normalise_items_limits_the_summary_to_400_characters():
    raw = [{"title": "Example Corp story with a very long summary", "link": "https://news.example.com/stories/long-1",
            "summary": "<p>" + "Sample words keep coming. " * 60 + "</p>", "published": None, "publisher": None}]
    summary = fn.normalise_items(raw, RSS_SOURCE, CFG, NOW)[0]["summary"]
    assert 350 < len(summary) <= 400 and summary.endswith("…")


def test_normalise_items_splits_the_publisher_for_google_news():
    items = fn.normalise_items(fn.parse_feed(fixture("google_news_sample.xml")), GOOGLE_SOURCE, CFG, NOW)
    assert [(item["title"], item["publisher"]) for item in items] == [
        ("Example Hospitals promoter weighs stake sale - a first look", "The Example Table"),
        ("Sample Robotics and the anatomy of a funding crunch", "Sample Daily"),
        ("Demo Gaming headline with no publisher suffix", None),
    ]
    assert all(item["summary"] == "" for item in items)     # Google only repeats the headline there
    assert all(item["category"] is None for item in items)
    assert items[0]["val_signals"] == ["M&A"]               # "stake sale" survives the split


def test_normalise_items_does_not_split_titles_of_ordinary_feeds():
    raw = [{"title": "Example Corp - a turnaround story", "link": "https://news.example.com/stories/dash-1",
            "summary": "", "published": None, "publisher": None}]
    item = fn.normalise_items(raw, RSS_SOURCE, CFG, NOW)[0]
    assert (item["title"], item["publisher"]) == ("Example Corp - a turnaround story", None)


def test_normalise_items_applies_link_pattern_to_rss_sources():
    source = dict(RSS_SOURCE, link_pattern=r"-100[12]\.html")
    items = fn.normalise_items(fn.parse_feed(fixture("rss2_sample.xml")), source, CFG, NOW)
    assert sorted(item["link"].split("-")[-1] for item in items) == ["1001.html?page=2", "1002.html"]


def test_normalise_items_takes_the_category_from_the_et_prime_path():
    items = fn.normalise_items(_et_links(), ET_SOURCE, CFG, NOW)
    by_id = {item["link"].rsplit("/", 1)[-1]: item for item in items}
    assert by_id["126000100.cms"]["category"] == "Money & markets"
    assert by_id["126000200.cms"]["category"] == "Fintech & BFSI"
    assert by_id["126000500.cms"]["category"] is None       # promo link without a section
    assert all(item["date_known"] is False and item["published"] == NOW_ISO for item in items)
    assert by_id["126000200.cms"]["val_signals"] == ["Valuation", "Funding"]


def test_normalise_items_fixed_category_is_the_fallback_for_path_categories():
    source = dict(ET_SOURCE, category="Prime")
    by_id = {item["link"].rsplit("/", 1)[-1]: item for item in fn.normalise_items(_et_links(), source, CFG, NOW)}
    assert by_id["126000500.cms"]["category"] == "Prime"
    assert by_id["126000100.cms"]["category"] == "Money & markets"


def test_normalise_items_respects_max_items_per_fetch_and_keeps_the_newest():
    source = dict(RSS_SOURCE, max_items_per_fetch=2)
    raw = [{"title": f"Example Corp numbered sample story {n}", "link": f"https://news.example.com/stories/n-{n}",
            "summary": "", "published": f"2026-12-{10 + n:02d}T00:00:00Z", "publisher": None} for n in range(1, 9)]
    items = fn.normalise_items(raw, source, CFG, NOW)
    assert [item["published"] for item in items] == ["2026-12-18T00:00:00Z", "2026-12-17T00:00:00Z"]
    assert len(fn.normalise_items(raw * 20, RSS_SOURCE, CFG, NOW)) == 8          # duplicates collapse
    many = [dict(entry, link=f"{entry['link']}-{n}") for n in range(20) for entry in raw]
    assert len(fn.normalise_items(many, RSS_SOURCE, CFG, NOW)) == 60             # the default limit


def test_normalise_items_tolerates_rubbish_input():
    raw = [None, "text", 42, {}, {"title": None, "link": None}, {"title": "Only a title, long enough"},
           {"title": "Example Corp story with odd fields", "link": "https://news.example.com/stories/odd-1",
            "summary": None, "published": 12345, "publisher": ""}]
    items = fn.normalise_items(raw, RSS_SOURCE, CFG, NOW)
    assert len(items) == 1 and items[0]["date_known"] is False and items[0]["publisher"] is None
    assert fn.normalise_items([], RSS_SOURCE, CFG, NOW) == []
    assert fn.normalise_items(None, RSS_SOURCE, CFG, NOW) == []


def test_normalise_items_resolves_relative_feed_links_and_drops_links_with_passwords():
    raw = [{"title": "Example Corp story with a relative link", "link": "/stories/relative-1"},
           {"title": "Sample Bank story with a password in the link", "link": "https://user:pw@news.example.com/s/2"}]
    items = fn.normalise_items(raw, RSS_SOURCE, CFG, NOW)
    assert [item["link"] for item in items] == ["https://news.example.com/stories/relative-1"]


def test_normalise_items_drops_links_longer_than_2000_characters():
    raw = [{"title": "Example Corp story behind an absurd link", "link": "https://news.example.com/s/" + "a" * 83_000},
           {"title": "Sample Bank story with an absurd query", "link": "https://news.example.com/s/2?x=" + "b" * 1_990},
           {"title": "Demo Motors story with a long but real link", "link": "https://news.example.com/s/" + "c" * 900}]
    items = fn.normalise_items(raw, RSS_SOURCE, CFG, NOW)
    assert [item["title"] for item in items] == ["Demo Motors story with a long but real link"]
    assert all(len(item["link"]) <= 2_000 for item in items)


def _titles(raw_titles: list[str], source: dict, cfg: dict = CFG) -> list[str]:
    raw = [{"title": title, "link": f"{source['url'].split('/rss')[0]}/stories/filter-{n}"}
           for n, title in enumerate(raw_titles)]
    return [item["title"] for item in fn.normalise_items(raw, source, cfg, NOW)]


def test_normalise_items_drops_headlines_matching_exclude_title_pattern():
    source = dict(RSS_SOURCE, exclude_title_pattern=r"share price today|^top \d+\b")
    kept = _titles(["Example Corp Share Price Today, Example Corp Stock Price Live",
                    "TOP 10 sample tools for example founders",
                    "Example Corp shares jump after a sample order",
                    "Sample Bank tops the list of example lenders"], source)
    assert kept == ["Example Corp shares jump after a sample order", "Sample Bank tops the list of example lenders"]


def test_normalise_items_drops_headlines_with_fewer_words_than_min_title_words():
    source = dict(RSS_SOURCE, min_title_words=3)
    kept = _titles(["Example Technologies", "Sample", "Example Corp profits", "Example Corp raises sample funds"], source)
    assert kept == ["Example Corp profits", "Example Corp raises sample funds"]
    assert len(_titles(["Example Technologies", "Sample"], RSS_SOURCE)) == 2      # no setting: nothing is dropped


def test_normalise_items_counts_words_after_the_publisher_is_split_off():
    source = dict(GOOGLE_SOURCE, min_title_words=3)
    raw = [{"title": "Example Technologies - Sample Daily", "link": "https://news.google.com/rss/articles/CBMiA?oc=5"},
           {"title": "Example Technologies raises funds - Sample Daily", "link": "https://news.google.com/rss/articles/CBMiB?oc=5"}]
    assert [item["title"] for item in fn.normalise_items(raw, source, CFG, NOW)] == ["Example Technologies raises funds"]


def test_a_broken_exclude_title_pattern_is_reported_clearly(monkeypatch):
    source = dict(RSS_SOURCE, exclude_title_pattern="(unclosed")
    with pytest.raises(ValueError, match="exclude_title_pattern"):
        fn.normalise_items([], source, CFG, NOW)
    serve(monkeypatch, {RSS_SOURCE["url"]: fixture("rss2_sample.xml")})
    assert "exclude_title_pattern" in fn.fetch_source(source, CFG, NOW)[1]["error"]


def test_normalise_items_cuts_a_headline_that_is_pasted_in_front_of_the_summary():
    # The shape of a real entry from the first refresh (made-up words): the description
    # repeats the whole headline and then stops in the middle of a word.
    title = ("This sample student from Example City has built test glasses that read, describe, and identify for the "
             "visually impaired")
    body = ("The Example City-based student has developed sample smart glasses designed to help visually impaired "
            "people with everyday activities such as reading and finding their way with gr")
    raw = [{"title": title, "link": "https://news.example.com/stories/glasses-1", "summary": f"{title} {body}"}]
    item = fn.normalise_items(raw, RSS_SOURCE, CFG, NOW)[0]
    assert item["summary"] == body + "…"                     # the repeat is gone; the cut-off end is marked
    # A Google News description is "Headline Publisher": there the whole summary goes, as before.
    google = [{"title": f"{title} - Sample Daily", "link": GOOGLE_LINK_1, "summary": f"{title} Sample Daily"}]
    assert fn.normalise_items(google, GOOGLE_SOURCE, CFG, NOW)[0]["summary"] == ""


@pytest.mark.parametrize("title, summary, expected", [
    # The summary is a sentence that merely begins with the same words: nothing is cut.
    ("Example Corp raises sample funds", "Example Corp raises sample funds from Demo Ventures to expand.",
     "Example Corp raises sample funds from Demo Ventures to expand."),
    ("Example Corp to acquire Sample Foods", "Example Corp to acquire Sample Foods, the company said on Monday.",
     "Example Corp to acquire Sample Foods, the company said on Monday."),
    # A full sentence after the repeated headline: the repeat goes, no ellipsis is needed.
    ("Example Corp to acquire Sample Foods", "Example Corp to acquire Sample Foods The deal closes in March.",
     "The deal closes in March."),
    # Only the headline again: the summary is empty, as before.
    ("Example Corp to acquire Sample Foods", "Example Corp to acquire Sample Foods.", ""),
    # A short headline is never treated as a pasted repeat.
    ("Example Corp wins", "Example Corp wins A large order came in.", "Example Corp wins A large order came in."),
])
def test_normalise_items_repeated_headline_rule_is_careful(title, summary, expected):
    raw = [{"title": title, "link": "https://news.example.com/stories/repeat-1", "summary": summary}]
    assert fn.normalise_items(raw, RSS_SOURCE, CFG, NOW)[0]["summary"] == expected


# ============================================================================
# fetch_source
# ============================================================================

def test_fetch_source_success_returns_items_and_a_status_record(monkeypatch):
    calls = serve(monkeypatch, {RSS_SOURCE["url"]: fixture("rss2_sample.xml")})
    items, status = fn.fetch_source(RSS_SOURCE, CFG, NOW)
    assert list(status) == SOURCE_KEYS
    assert status == {"name": "Test feed", "group": "Test group", "url": RSS_SOURCE["url"], "ok": True,
                      "fetched": 10, "kept": 5, "sample_date": NOW_ISO, "error": None}
    assert len(items) == 5
    assert calls == [{"url": RSS_SOURCE["url"], "user_agent": "test-agent/1.0", "timeout": 15}]


def test_fetch_source_sample_date_ignores_undated_items(monkeypatch):
    serve(monkeypatch, {RSS_SOURCE["url"]: fixture("feed_no_dates.xml"), ET_URL: fixture("et_prime_page.html"),
                        GOOGLE_SOURCE["url"]: fixture("google_news_sample.xml")})
    assert fn.fetch_source(RSS_SOURCE, CFG, NOW)[1]["sample_date"] is None
    items, status = fn.fetch_source(ET_SOURCE, CFG, NOW)
    assert (status["ok"], status["fetched"], status["kept"], status["sample_date"]) == (True, 7, 7, None)
    assert fn.fetch_source(GOOGLE_SOURCE, CFG, NOW)[1]["sample_date"] == "2026-12-29T02:30:00Z"


@pytest.mark.parametrize("failure, expected", [
    (fn.FetchError("HTTP 403"), "HTTP 403"),
    (fn.FetchError("timed out"), "timed out"),
    (http_error(503), "HTTP 503"),
    (TimeoutError(), "timed out"),
    (ValueError("only http:// and https:// addresses can be fetched"), "only http"),
    (RuntimeError("something nobody expected"), "RuntimeError: something nobody expected"),
    (OSError("disk on fire\nline two"), "OSError: disk on fire line two"),
    (ZeroDivisionError(), "ZeroDivisionError"),
])
def test_fetch_source_never_raises(monkeypatch, failure, expected):
    serve(monkeypatch, {RSS_SOURCE["url"]: failure})
    items, status = fn.fetch_source(RSS_SOURCE, CFG, NOW)
    assert items == []
    assert status["ok"] is False and (status["fetched"], status["kept"], status["sample_date"]) == (0, 0, None)
    assert expected in status["error"] and "\n" not in status["error"] and len(status["error"]) <= 160


@pytest.mark.parametrize("body, expected", [
    (b"<rss><channel><item><title>cut off", "XML"),
    (b"", "empty"),
    (b"<!DOCTYPE rss [<!ENTITY x 'y'>]><rss/>", "ENTITY"),
    (b"<html><body>Access denied</body></html>", "not an RSS or Atom feed"),
])
def test_fetch_source_reports_unreadable_feeds(monkeypatch, body, expected):
    serve(monkeypatch, {RSS_SOURCE["url"]: body})
    items, status = fn.fetch_source(RSS_SOURCE, CFG, NOW)
    assert items == [] and status["ok"] is False and expected in status["error"]


def test_fetch_source_empty_feed_is_a_success_with_nothing_in_it(monkeypatch):
    serve(monkeypatch, {RSS_SOURCE["url"]: fixture("feed_empty.xml")})
    items, status = fn.fetch_source(RSS_SOURCE, CFG, NOW)
    assert items == [] and status["ok"] is True and status["error"] is None
    assert (status["fetched"], status["kept"], status["sample_date"]) == (0, 0, None)


def test_fetch_source_html_page_without_matching_links_is_a_failure(monkeypatch):
    serve(monkeypatch, {ET_URL: fixture("page_no_links.html")})
    items, status = fn.fetch_source(ET_SOURCE, CFG, NOW)
    assert items == [] and status["ok"] is False
    assert status["error"] == "no matching article links found on the page"


def test_fetch_source_unknown_type_and_broken_pattern_are_reported(monkeypatch):
    serve(monkeypatch, {RSS_SOURCE["url"]: fixture("rss2_sample.xml")})
    assert "unknown source type" in fn.fetch_source(dict(RSS_SOURCE, type="json"), CFG, NOW)[1]["error"]
    assert "link_pattern" in fn.fetch_source(dict(RSS_SOURCE, link_pattern="(bad"), CFG, NOW)[1]["error"]


def test_fetch_source_is_skipped_once_the_time_budget_is_used_up(monkeypatch):
    calls = serve(monkeypatch, {RSS_SOURCE["url"]: fixture("rss2_sample.xml")})
    monkeypatch.setattr(fn, "monotonic", lambda: 1000.0)
    items, status = fn.fetch_source(RSS_SOURCE, CFG, NOW, deadline=1000.0)
    assert items == [] and status["ok"] is False
    assert status["error"] == "skipped: time budget used up"
    assert calls == []                                      # nothing was downloaded


def test_fetch_source_shortens_the_timeout_near_the_deadline(monkeypatch):
    calls = serve(monkeypatch, {RSS_SOURCE["url"]: fixture("feed_empty.xml")})
    monkeypatch.setattr(fn, "monotonic", lambda: 1000.0)
    fn.fetch_source(RSS_SOURCE, CFG, NOW, deadline=1200.0)  # plenty of time: the normal 15 s
    fn.fetch_source(RSS_SOURCE, CFG, NOW, deadline=1010.0)  # 10 s left: 5 s per attempt
    fn.fetch_source(RSS_SOURCE, CFG, NOW, deadline=1000.5)  # almost nothing left: 1 s floor
    assert [call["timeout"] for call in calls] == [15, 5, 1]


# ============================================================================
# robots.txt (asked before a web page is read)
# ============================================================================

ROBOTS_ALLOWING = b"User-agent: *\nDisallow: /search\nDisallow: /login\n"
ROBOTS_FORBIDDING = b"User-agent: *\nDisallow: /prime\n"
ET_HOME_SOURCE = dict(ET_SOURCE, name="Home page", url="https://economictimes.indiatimes.com/prime")
OUR_AGENT = "Mozilla/5.0 (compatible; news-tracker; +https://github.com/example/news-tracker)"


def test_a_page_is_read_when_robots_txt_allows_it(monkeypatch, capsys):
    calls = serve(monkeypatch, {ET_ROBOTS: ROBOTS_ALLOWING, ET_URL: fixture("et_prime_page.html")})
    items, status = fn.fetch_source(ET_SOURCE, CFG, NOW)
    assert status["ok"] is True and status["error"] is None and len(items) == 7
    # robots.txt comes first, through the same http_get as everything else, with our user agent.
    assert [call["url"] for call in calls] == [ET_ROBOTS, ET_URL]
    assert calls[0]["user_agent"] == "test-agent/1.0" and calls[0]["timeout"] == 15
    out = capsys.readouterr().out
    assert out.count("robots.txt of economictimes.indiatimes.com") == 1
    assert "/prime/money-and-markets may be read" in out


def test_a_page_is_skipped_when_robots_txt_forbids_it(monkeypatch, capsys):
    calls = serve(monkeypatch, {ET_ROBOTS: ROBOTS_FORBIDDING, ET_URL: fixture("et_prime_page.html")})
    items, status = fn.fetch_source(ET_SOURCE, CFG, NOW)
    assert items == [] and status["ok"] is False
    assert status["error"] == "not allowed by robots.txt"
    assert (status["fetched"], status["kept"], status["sample_date"]) == (0, 0, None)
    assert [call["url"] for call in calls] == [ET_ROBOTS]   # the page itself was never asked for
    out = capsys.readouterr().out
    assert out.count("robots.txt of economictimes.indiatimes.com") == 1 and "may NOT be read" in out


@pytest.mark.parametrize("code", [404, 410])
def test_a_site_without_robots_txt_allows_everything(monkeypatch, capsys, code):
    calls = serve(monkeypatch, {ET_ROBOTS: fn.FetchError(f"HTTP {code}"), ET_URL: fixture("et_prime_page.html")})
    items, status = fn.fetch_source(ET_SOURCE, CFG, NOW)
    assert status["ok"] is True and len(items) == 7
    assert [call["url"] for call in calls] == [ET_ROBOTS, ET_URL]
    assert f"there is none (HTTP {code})" in capsys.readouterr().out


@pytest.mark.parametrize("failure", [
    fn.FetchError("timed out"), fn.FetchError("HTTP 500"), fn.FetchError("HTTP 503"), fn.FetchError("HTTP 403"),
    fn.FetchError("HTTP 401"), fn.FetchError("HTTP 429"), fn.FetchError("connection failed: reset"),
    fn.FetchError("redirect to a private or local address refused"), RuntimeError("something nobody expected"),
])
def test_a_page_is_skipped_for_this_run_when_robots_txt_cannot_be_read(monkeypatch, capsys, failure):
    calls = serve(monkeypatch, {ET_ROBOTS: failure, ET_URL: fixture("et_prime_page.html")})
    items, status = fn.fetch_source(ET_SOURCE, CFG, NOW)
    assert items == [] and status["ok"] is False
    assert status["error"] == "robots.txt could not be read"
    assert [call["url"] for call in calls] == [ET_ROBOTS]   # when in doubt, the page is not read
    out = capsys.readouterr().out
    assert "could not be read" in out and "skipped in this run" in out


@pytest.mark.parametrize("body", [b"", b"   \n", b"<html><body>Page not found</body></html>",
                                  b"# only a comment\n", "Sitemap: https://example.com/sitemap.xml\n".encode()])
def test_a_robots_txt_without_rules_allows_everything(monkeypatch, body):
    serve(monkeypatch, {ET_ROBOTS: body, ET_URL: fixture("et_prime_page.html")})
    assert fn.fetch_source(ET_SOURCE, CFG, NOW)[1]["ok"] is True


def test_feeds_are_not_checked_against_robots_txt(monkeypatch, capsys):
    calls = serve(monkeypatch, {RSS_SOURCE["url"]: fixture("rss2_sample.xml"),
                                "https://news.example.com/robots.txt": b"User-agent: *\nDisallow: /\n"})
    items, status = fn.fetch_source(RSS_SOURCE, CFG, NOW)
    assert status["ok"] is True and len(items) == 5
    assert [call["url"] for call in calls] == [RSS_SOURCE["url"]]     # robots.txt was not even asked for
    assert "robots.txt" not in capsys.readouterr().out


@pytest.mark.parametrize("user_agent, expected", [
    (OUR_AGENT, "news-tracker"),
    ("Mozilla/5.0 (compatible; news-tracker)", "news-tracker"),
    ("Mozilla/5.0 (compatible; Example-Reader_2.1; +https://example.com/bot)", "Example-Reader_2.1"),
    ("test-agent/1.0", "test-agent"),
    ("PlainReader", "PlainReader"),
    ("", "news-tracker"), (None, "news-tracker"),               # nothing given: the built-in user agent
])
def test_robots_name_is_the_short_name_inside_the_user_agent(user_agent, expected):
    assert fn.robots_name(user_agent) == expected


@pytest.mark.parametrize("robots, allowed", [
    # Rules written for us by name win over the rules for everybody.
    (b"User-agent: *\nDisallow: /\n\nUser-agent: news-tracker\nAllow: /\n", True),
    (b"User-agent: *\nAllow: /\n\nUser-agent: news-tracker\nDisallow: /\n", False),
    (b"User-agent: News-Tracker\nDisallow: /prime\n", False),
    (b"User-agent: SomeOtherBot\nDisallow: /\n", True),
    (b"User-agent: *\nDisallow: /prime/money-and-markets\n", False),
    (b"User-agent: *\nDisallow: /prime/energy\n", True),
    (b"User-agent: *\nDisallow:\n", True),
])
def test_robots_txt_rules_are_matched_against_our_own_name(monkeypatch, robots, allowed):
    serve(monkeypatch, {ET_ROBOTS: robots, ET_URL: fixture("et_prime_page.html")})
    status = fn.fetch_source(ET_SOURCE, dict(CFG, user_agent=OUR_AGENT), NOW)[1]
    assert status["ok"] is allowed
    assert status["error"] == (None if allowed else "not allowed by robots.txt")


def test_robots_txt_is_asked_for_once_per_website_and_run(monkeypatch, capsys):
    calls = serve(monkeypatch, {ET_ROBOTS: b"User-agent: *\nDisallow: /prime/money\n",
                                ET_URL: fixture("et_prime_page.html"),
                                ET_HOME_SOURCE["url"]: fixture("et_prime_page.html")})
    run = fn.RunNotes()
    first = fn.fetch_source(ET_HOME_SOURCE, CFG, NOW, run=run)[1]
    second = fn.fetch_source(ET_SOURCE, CFG, NOW, run=run)[1]
    third = fn.fetch_source(ET_HOME_SOURCE, CFG, NOW, run=run)[1]
    # One file, three decisions: each page is judged on its own address.
    assert (first["ok"], second["error"], third["ok"]) == (True, "not allowed by robots.txt", True)
    assert [call["url"] for call in calls] == [ET_ROBOTS, ET_HOME_SOURCE["url"], ET_HOME_SOURCE["url"]]
    assert capsys.readouterr().out.count("robots.txt of") == 1           # and it is reported once
    # A new run asks again.
    fn.fetch_source(ET_HOME_SOURCE, CFG, NOW)
    assert [call["url"] for call in calls][-2:] == [ET_ROBOTS, ET_HOME_SOURCE["url"]]


def test_an_unreadable_robots_txt_is_remembered_for_the_rest_of_the_run(monkeypatch):
    calls = serve(monkeypatch, {ET_ROBOTS: fn.FetchError("timed out"), ET_URL: fixture("et_prime_page.html")})
    run = fn.RunNotes()
    errors = [fn.fetch_source(source, CFG, NOW, run=run)[1]["error"] for source in (ET_SOURCE, ET_HOME_SOURCE)]
    assert errors == ["robots.txt could not be read"] * 2
    assert [call["url"] for call in calls] == [ET_ROBOTS]   # not asked a second time


def test_each_website_has_its_own_robots_txt(monkeypatch):
    other = dict(ET_SOURCE, name="Other pages", url="https://pages.example.org/prime/latest")
    calls = serve(monkeypatch, {ET_ROBOTS: ROBOTS_FORBIDDING, ET_URL: fixture("et_prime_page.html"),
                                "https://pages.example.org/robots.txt": ROBOTS_ALLOWING,
                                other["url"]: fixture("et_prime_page.html")})
    run = fn.RunNotes()
    assert fn.fetch_source(ET_SOURCE, CFG, NOW, run=run)[1]["error"] == "not allowed by robots.txt"
    assert fn.fetch_source(other, CFG, NOW, run=run)[1]["ok"] is True
    assert [call["url"] for call in calls] == [ET_ROBOTS, "https://pages.example.org/robots.txt", other["url"]]


def test_robots_parser_never_goes_online_by_itself(monkeypatch):
    """The rules are handed to Python's parser line by line; its own download method is never used."""
    def forbidden(self):
        raise AssertionError("RobotFileParser.read() would open the network by itself")

    monkeypatch.setattr(fn.urllib.robotparser.RobotFileParser, "read", forbidden)
    serve(monkeypatch, {ET_ROBOTS: ROBOTS_ALLOWING, ET_URL: fixture("et_prime_page.html")})
    assert fn.fetch_source(ET_SOURCE, CFG, NOW)[1]["ok"] is True


def test_build_dashboard_and_main_share_one_robots_answer_per_run(tmp_path, monkeypatch, frozen_clock, capsys):
    pages = dict(ALL_PAGES, **{ET_ROBOTS: ROBOTS_ALLOWING, ET_HOME_SOURCE["url"]: fixture("et_prime_page.html")})
    calls = serve(monkeypatch, pages)
    config = write_config(tmp_path, dashboards={
        "alpha": {"title": "Alpha Desk", "sources": [dict(ET_SOURCE, name="Alpha pages"), ET_HOME_SOURCE]},
        "beta": {"title": "Beta Desk", "sources": [dict(ET_SOURCE, name="Beta pages")]}})
    assert run_main(tmp_path, config=config) == 0
    assert [call["url"] for call in calls] == [ET_ROBOTS, ET_URL, ET_HOME_SOURCE["url"], ET_URL]
    out = capsys.readouterr().out
    assert out.count("robots.txt of economictimes.indiatimes.com") == 1
    assert out.index("alpha: fetching") < out.index("robots.txt of") < out.index("Alpha pages")


def test_main_reports_a_page_that_robots_txt_forbids(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, dict(ALL_PAGES, **{ET_ROBOTS: ROBOTS_FORBIDDING}))
    assert run_main(tmp_path, "alpha") == 0                 # the feed of the same dashboard still worked
    alpha = json.loads((tmp_path / "data" / "alpha.json").read_text(encoding="utf-8"))
    assert [(status["ok"], status["error"]) for status in alpha["sources"]] == [
        (True, None), (False, "not allowed by robots.txt")]
    assert "FAIL not allowed by robots.txt  Alpha pages" in capsys.readouterr().out


# ============================================================================
# Being a polite reader: a pause before asking the same website again
# ============================================================================

def test_the_same_website_is_not_asked_twice_without_a_pause(monkeypatch):
    pauses: list[float] = []
    monkeypatch.setattr(fn, "_sleep", pauses.append)
    one = dict(RSS_SOURCE, name="One", url="https://www.example.com/rss/one")
    two = dict(RSS_SOURCE, name="Two", url="https://WWW.example.com/rss/two")
    elsewhere = dict(RSS_SOURCE, name="Elsewhere", url="https://other.example.org/rss")
    calls = serve(monkeypatch, {source["url"]: fixture("feed_empty.xml") for source in (one, two, elsewhere)})
    run = fn.RunNotes()
    fn.fetch_source(one, CFG, NOW, run=run)
    assert pauses == []                                     # the first request of a run never waits
    fn.fetch_source(two, CFG, NOW, run=run)
    assert pauses == [1.0]                                  # same website again: one second first
    fn.fetch_source(elsewhere, CFG, NOW, run=run)
    fn.fetch_source(one, CFG, NOW, run=run)
    assert pauses == [1.0]                                  # another website in between: no pause needed
    assert len(calls) == 4 and fn.POLITE_PAUSE == 1.0


def test_robots_txt_and_its_page_are_a_second_apart(monkeypatch):
    pauses: list[float] = []
    monkeypatch.setattr(fn, "_sleep", pauses.append)
    serve(monkeypatch, {ET_ROBOTS: ROBOTS_ALLOWING, ET_URL: fixture("et_prime_page.html")})
    assert fn.fetch_source(ET_SOURCE, CFG, NOW)[1]["ok"] is True
    assert pauses == [1.0]


def test_a_run_with_the_real_configuration_pauses_only_between_requests_to_one_website(monkeypatch, real_cfg):
    pauses: list[float] = []
    monkeypatch.setattr(fn, "_sleep", pauses.append)
    calls = serve(monkeypatch, {})                          # every address answers "HTTP 404"
    run = fn.RunNotes()
    for key, dash in real_cfg["dashboards"].items():
        fn.build_dashboard(key, dash, real_cfg, None, NOW, run=run)
    hosts = [call["url"].split("/")[2] for call in calls]
    assert len(calls) == 11                                 # 10 sources plus one robots.txt
    assert hosts.count("economictimes.indiatimes.com") == 2            # robots.txt and the one page
    assert len(pauses) == sum(1 for before, after in zip(hosts, hosts[1:]) if before == after) == 3
    assert all(call["user_agent"] == real_cfg["user_agent"] for call in calls)


# ============================================================================
# The time limit for one source (the last line of defence)
# ============================================================================

needs_alarm = pytest.mark.skipif(not hasattr(signal, "SIGALRM"), reason="this system has no alarm signal")


@needs_alarm
def test_a_source_that_takes_too_long_is_stopped(monkeypatch):
    assert fn.SOURCE_TIME_LIMIT == 90
    monkeypatch.setattr(fn, "SOURCE_TIME_LIMIT", 0.2)

    def stuck(url, user_agent, timeout=20):
        time.sleep(30)                                      # a download that never comes back
        return b""

    monkeypatch.setattr(fn, "http_get", stuck)
    started = time.monotonic()
    items, status = fn.fetch_source(RSS_SOURCE, CFG, NOW)
    assert time.monotonic() - started < 5
    assert items == [] and status["ok"] is False
    assert status["error"] == "stopped: took longer than 0.2 seconds"
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)          # the alarm is switched off again


@needs_alarm
def test_the_time_limit_also_stops_slow_reading_of_a_page(monkeypatch):
    """The stop must get through code that shrugs off ordinary errors (reading a broken page does)."""
    monkeypatch.setattr(fn, "SOURCE_TIME_LIMIT", 0.2)
    serve(monkeypatch, {ET_URL: fixture("et_prime_page.html")})

    def endless(data):
        time.sleep(30)                                      # stands in for a page built to be slow to read
        return ""

    monkeypatch.setattr(fn, "_decode_html", endless)
    started = time.monotonic()
    items, status = fn.fetch_source(ET_SOURCE, CFG, NOW)
    assert time.monotonic() - started < 5
    assert items == [] and status["error"] == "stopped: took longer than 0.2 seconds"


@needs_alarm
def test_the_time_limit_leaves_a_quick_source_and_the_old_alarm_handler_alone(monkeypatch):
    before = signal.getsignal(signal.SIGALRM)
    serve(monkeypatch, {RSS_SOURCE["url"]: fixture("rss2_sample.xml")})
    assert fn.fetch_source(RSS_SOURCE, CFG, NOW)[1]["ok"] is True
    assert signal.getsignal(signal.SIGALRM) is before
    assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)


def test_the_longest_possible_run_stays_well_inside_the_ten_minute_job_limit():
    """No download starts after the time budget, and the last source to start is stopped at its own limit."""
    assert fn.TIME_BUDGET_SECONDS + fn.SOURCE_TIME_LIMIT <= 360
    # One source at full stretch: robots.txt and the page, each tried twice, with the pauses between.
    one_source = 4 * fn.REQUEST_TIMEOUT + 2 * fn.RETRY_PAUSE + fn.POLITE_PAUSE
    assert one_source < fn.SOURCE_TIME_LIMIT


def test_fetch_source_works_outside_the_main_thread_where_no_alarm_can_be_set(monkeypatch):
    serve(monkeypatch, {RSS_SOURCE["url"]: fixture("rss2_sample.xml")})
    results: list[dict] = []
    worker = threading.Thread(target=lambda: results.append(fn.fetch_source(RSS_SOURCE, CFG, NOW)[1]))
    worker.start()
    worker.join(timeout=10)
    assert results and results[0]["ok"] is True and results[0]["kept"] == 5


# ============================================================================
# merge_items
# ============================================================================

def test_merge_keeps_first_seen_and_refreshes_title_summary_and_category():
    old = story()
    fresh = story(title="Example Corp opens a second sample office", summary="An updated summary.",
                  category="Markets", first_seen=NOW_ISO, source="Another feed")
    merged = fn.merge_items([old], [fresh], NOW, 10, 600)
    assert len(merged) == 1
    item = merged[0]
    assert list(item) == ITEM_KEYS
    assert item["first_seen"] == "2026-12-28T06:30:00Z"
    assert (item["title"], item["summary"], item["category"]) == (
        "Example Corp opens a second sample office", "An updated summary.", "Markets")
    assert item["source"] == "Test feed"                    # where it was first found stays


def test_merge_undated_fresh_copy_keeps_the_old_date():
    old = story(published="2026-12-27T10:00:00Z", date_known=False)
    fresh = story(published=NOW_ISO, date_known=False, first_seen=NOW_ISO)
    item = fn.merge_items([old], [fresh], NOW, 10, 600)[0]
    assert (item["published"], item["date_known"]) == ("2026-12-27T10:00:00Z", False)
    old_known = story(published="2026-12-27T10:00:00Z", date_known=True)
    item = fn.merge_items([old_known], [fresh], NOW, 10, 600)[0]
    assert (item["published"], item["date_known"]) == ("2026-12-27T10:00:00Z", True)


def test_merge_dated_fresh_copy_updates_the_date():
    old = story(published="2026-12-27T10:00:00Z", date_known=False, first_seen="2026-12-27T10:00:00Z")
    fresh = story(published="2026-12-26T08:00:00Z", date_known=True, first_seen=NOW_ISO)
    item = fn.merge_items([old], [fresh], NOW, 10, 600)[0]
    assert (item["published"], item["date_known"]) == ("2026-12-26T08:00:00Z", True)
    corrected = story(published="2026-12-27T09:45:00Z", date_known=True, first_seen=NOW_ISO)
    item = fn.merge_items([item], [corrected], NOW, 10, 600)[0]
    assert (item["published"], item["first_seen"]) == ("2026-12-27T09:45:00Z", "2026-12-27T10:00:00Z")


def test_merge_keeps_the_saved_date_when_the_feed_clock_runs_ahead():
    # A feed that dates a story in the future has it pulled back to "now" on every run.
    # Without this rule the story would hop to the top of the list each time.
    old = story(published="2026-12-28T06:30:00Z", date_known=True, first_seen="2026-12-28T06:30:00Z")
    fresh = story(published=NOW_ISO, date_known=True, first_seen=NOW_ISO)
    item = fn.merge_items([old], [fresh], NOW, 10, 600)[0]
    assert (item["published"], item["date_known"]) == ("2026-12-28T06:30:00Z", True)


def test_merge_takes_a_later_date_when_the_publisher_updates_a_story():
    old = story(published="2026-12-28T06:30:00Z", date_known=True, first_seen="2026-12-28T06:30:00Z")
    fresh = story(published="2026-12-29T05:00:00Z", date_known=True, first_seen=NOW_ISO)
    item = fn.merge_items([old], [fresh], NOW, 10, 600)[0]
    assert (item["published"], item["first_seen"]) == ("2026-12-29T05:00:00Z", "2026-12-28T06:30:00Z")


def test_merge_an_empty_fresh_summary_does_not_erase_the_saved_one():
    fresh = story(summary="", category=None, first_seen=NOW_ISO)
    item = fn.merge_items([story()], [fresh], NOW, 10, 600)[0]
    assert (item["summary"], item["category"]) == ("A made-up summary.", "Companies")


def test_merge_adds_new_stories_and_keeps_old_ones():
    old = story()
    new = story(link="https://news.example.com/stories/sample-bank-story-2", title="Sample Bank sample story",
                published="2026-12-29T05:00:00Z", first_seen=NOW_ISO)
    merged = fn.merge_items([old], [new], NOW, 10, 600)
    assert [item["title"] for item in merged] == ["Sample Bank sample story", "Example Corp opens a sample office"]
    assert merged[0]["first_seen"] == NOW_ISO


def test_merge_collapses_same_titles_and_prefers_the_direct_link():
    google = story(link="https://news.google.com/rss/articles/CBMiSyntheticToken0009?oc=5",
                   title="Demo Fintech raises $120 million, turns unicorn", publisher="Sample Daily",
                   published="2026-12-28T03:00:00Z", date_known=True, summary="")
    direct = story(link="https://economictimes.indiatimes.com/prime/fintech-and-bfsi/demo/primearticleshow/126000200.cms",
                   title="Demo Fintech raises $120 million - turns UNICORN!", publisher=None,
                   published=NOW_ISO, date_known=False, first_seen=NOW_ISO, summary="")
    for old, fresh in (([google], [direct]), ([direct], [google]), ([], [google, direct]), ([direct, google], [])):
        merged = fn.merge_items(old, fresh, NOW, 10, 600)
        assert len(merged) == 1
        assert merged[0]["link"] == direct["link"]
        assert merged[0]["id"] == direct["id"]
        # ...and the winner takes over the real date that only the Google copy knew.
        assert (merged[0]["published"], merged[0]["date_known"]) == ("2026-12-28T03:00:00Z", True)


def test_merge_same_title_two_direct_links_keeps_the_newest_copy():
    older = story(link="https://news.example.com/stories/daily-wrap-27", title="Sample market wrap of the day",
                  published="2026-12-27T12:00:00Z")
    newer = story(link="https://news.example.com/stories/daily-wrap-28", title="Sample Market Wrap of the Day",
                  published="2026-12-28T12:00:00Z")
    merged = fn.merge_items([older], [newer], NOW, 10, 600)
    assert [item["link"] for item in merged] == [newer["link"]]


# Real headlines from the first refresh. Google News cut the first one short after "Part".
CUMMINS_FULL = ("KYC and KYB – Cummins India: It has handled slowdowns before. Is AI data-centre cycle any "
                "different? Part 3 of 3")
CUMMINS_CUT = "KYC and KYB – Cummins India: It has handled slowdowns before. Is AI data-centre cycle any different? Part"
CUMMINS_PART_2 = ("KYC and KYB – Cummins India: From AI data centres to the balance sheet, how much cushion does "
                  "Cummins have? Part 2 of 3")
CUMMINS_LINK = ("https://economictimes.indiatimes.com/prime/kyc-and-kyb-cummins-india-it-has-handled-slowdowns-before-"
                "is-ai-data-centre-cycle-any-different-part-3-of-3/primearticleshow/137133956.cms")
CUMMINS_LINK_2 = ("https://economictimes.indiatimes.com/prime/kyc-and-kyb-cummins-india-from-ai-data-centres-to-the-"
                  "balance-sheet-how-much-cushion-does-cummins-have-part-2-of-3/primearticleshow/136966192.cms")
GOOGLE_LINK = "https://news.google.com/rss/articles/CBMiSyntheticToken00{}?oc=5"


def _undated(link: str, title: str, **changes) -> dict:
    record = story(link=link, title=title, published=NOW_ISO, date_known=False, first_seen=NOW_ISO, summary="",
                   source="Pages", group="Pages", category=None)
    record.update(changes)
    return record


def _from_google(number: int, title: str, **changes) -> dict:
    record = story(link=GOOGLE_LINK.format(number), title=title, publisher="Sample Daily", summary="",
                   published="2026-12-29T03:23:00Z", date_known=True, first_seen=NOW_ISO, source="Via Google",
                   group="Pages", category=None)
    record.update(changes)
    return record


def test_merge_joins_a_google_news_headline_that_was_cut_short_with_the_full_story():
    part_3 = _undated(CUMMINS_LINK, CUMMINS_FULL)
    part_2 = _undated(CUMMINS_LINK_2, CUMMINS_PART_2)
    google = _from_google(42, CUMMINS_CUT, publisher="The Economic Times")
    for old, fresh in (([], [part_3, part_2, google]), ([google], [part_2, part_3]), ([part_3, part_2], [google]),
                       ([part_3, part_2, google], []), ([google, part_2, part_3], [google, part_3, part_2])):
        merged = fn.merge_items(old, fresh, NOW, 10, 600)
        by_title = {item["title"]: item for item in merged}
        assert sorted(by_title) == sorted([CUMMINS_FULL, CUMMINS_PART_2])     # the cut-short copy is gone
        winner = by_title[CUMMINS_FULL]
        # The direct link and the full headline stay; the real date comes from the Google News copy.
        assert (winner["link"], winner["id"]) == (CUMMINS_LINK, part_3["id"])
        assert (winner["published"], winner["date_known"]) == ("2026-12-29T03:23:00Z", True)
        assert winner["publisher"] is None and winner["source"] == "Pages"
        # "Part 2 of 3" of the same series is a different story and is left exactly as it was.
        other = by_title[CUMMINS_PART_2]
        assert (other["link"], other["published"], other["date_known"]) == (CUMMINS_LINK_2, NOW_ISO, False)


def test_merge_does_not_join_a_cut_short_headline_that_fits_two_stories():
    # Same series, same opening words: nobody can tell which part the cut-short copy is.
    part_2 = _undated("https://news.example.com/stories/series-part-2",
                      "Example Corp and the long road back to profit after the sample crisis: Part 2 of 3")
    part_3 = _undated("https://news.example.com/stories/series-part-3",
                      "Example Corp and the long road back to profit after the sample crisis: Part 3 of 3")
    google = _from_google(43, "Example Corp and the long road back to profit after the sample crisis: Part")
    merged = fn.merge_items([], [part_2, part_3, google], NOW, 10, 600)
    assert sorted(item["link"] for item in merged) == sorted([part_2["link"], part_3["link"], google["link"]])
    assert all(not item["date_known"] for item in merged if not fn.is_google_news(item["link"]))


@pytest.mark.parametrize("short_copy, full_copy", [
    # Fewer than 40 letters and digits in common: too little to be sure it is the same story.
    (_from_google(44, "Example Corp posts its sample results"),
     _undated("https://news.example.com/stories/results-1", "Example Corp posts its sample results, and they are poor")),
    # The short copy is a direct link: only Google News cuts headlines short.
    (_undated("https://news.example.com/stories/short-1", "Sample Bank names a new chief executive after a long search"),
     _undated("https://news.example.com/stories/long-1",
              "Sample Bank names a new chief executive after a long search, and the market cheers")),
    # The full copy is no direct link either: two Google News copies are left alone.
    (_from_google(45, "Demo Motors recalls forty thousand sample scooters over a brake"),
     _from_google(46, "Demo Motors recalls forty thousand sample scooters over a brake fault found in tests")),
    # The same words but not at the start.
    (_from_google(47, "Placeholder Pharma wins approval for its sample generic drug"),
     _undated("https://news.example.com/stories/pharma-1",
              "Why Placeholder Pharma wins approval for its sample generic drug so rarely")),
])
def test_merge_joins_cut_short_headlines_only_when_it_is_safe(short_copy, full_copy):
    assert len(fn.merge_items([], [short_copy, full_copy], NOW, 10, 600)) == 2
    assert len(fn.merge_items([full_copy], [short_copy], NOW, 10, 600)) == 2


def test_merge_same_headline_twice_without_dates_keeps_the_copy_seen_first():
    """The same story under two links (a page changed its address style): id and date must not flip."""
    title = "Example Corp long read that is listed under two different links"
    first = _undated("https://economictimes.indiatimes.com/prime/example-corp-long-read/primearticleshow/126000100.cms",
                     title, published="2026-12-27T10:00:00Z", first_seen="2026-12-27T10:00:00Z")
    saved = [first]
    for run in range(1, 4):
        now = NOW + timedelta(minutes=30 * run)
        again = _undated("https://economictimes.indiatimes.com/prime/money-and-markets/example-corp-long-read/"
                         "primearticleshow/126000100.cms", title, published=fn.iso(now), first_seen=fn.iso(now),
                         category="Money & markets", summary="A summary only the second copy has.")
        saved = fn.merge_items(saved, [again], now, 10, 600)
        assert len(saved) == 1
        item = saved[0]
        assert (item["id"], item["link"]) == (first["id"], first["link"])
        assert (item["published"], item["first_seen"], item["date_known"]) == (
            "2026-12-27T10:00:00Z", "2026-12-27T10:00:00Z", False)
        # The copy that stays takes over the section and the summary it lacked.
        assert (item["category"], item["summary"]) == ("Money & markets", "A summary only the second copy has.")


def test_merge_same_headline_the_winner_keeps_its_own_section():
    one = story(link="https://news.example.com/stories/dup-1", title="Example Corp twice-listed story", category="Markets")
    two = story(link="https://news.example.com/stories/dup-2", title="Example Corp twice-listed story", category="Money",
                published="2026-12-27T06:00:00Z")
    merged = fn.merge_items([one, two], [], NOW, 10, 600)
    assert [(item["link"], item["category"]) for item in merged] == [(one["link"], "Markets")]


def _numbered(group: str, count: int, step: timedelta, start: timedelta = timedelta(0)) -> list[dict]:
    return [story(link=f"https://news.example.com/{group.lower()}/story-{n}", title=f"Example Corp {group} story number {n}",
                  group=group, source=f"{group} feed", published=fn.iso(NOW - start - step * n)) for n in range(1, count + 1)]


def test_merge_keeps_only_the_newest_stories_of_each_group_when_a_share_is_set():
    busy = _numbered("Busy", 20, timedelta(minutes=1))                       # twenty stories in twenty minutes
    quiet = _numbered("Quiet", 3, timedelta(days=1))                         # three in three days
    counts = lambda items: {group: sum(item["group"] == group for item in items) for group in ("Busy", "Quiet")}
    # Without a share per group the busy feed pushes the quiet one out completely.
    assert counts(fn.merge_items(busy + quiet, [], NOW, 10, 8)) == {"Busy": 8, "Quiet": 0}
    # With a share, each group keeps its newest five at most.
    merged = fn.merge_items(busy[:10] + quiet, busy[10:], NOW, 10, 600, max_per_group=5)
    assert counts(merged) == {"Busy": 5, "Quiet": 3}
    assert [item["title"][-1] for item in merged if item["group"] == "Busy"] == ["1", "2", "3", "4", "5"]
    # The share is applied first, the overall limit after it.
    merged = fn.merge_items(busy + quiet, [], NOW, 10, 6, max_per_group=5)
    assert counts(merged) == {"Busy": 5, "Quiet": 1}
    keys = [(item["published"], item["id"]) for item in merged]
    assert keys == sorted(keys, key=lambda key: key[0], reverse=True)       # still newest first
    # Nonsense values mean "no share".
    for nothing in (None, 0, -3, "5", True):
        assert len(fn.merge_items(busy + quiet, [], NOW, 10, 600, max_per_group=nothing)) == 23


def test_merge_never_cuts_an_undated_story_that_this_run_still_found():
    link = "https://news.example.com/stories/long-read-that-stays-listed"
    long_ago = fn.iso(NOW - timedelta(days=12))
    saved = _undated(link, "Example Corp long read that stays on its page", published=long_ago, first_seen=long_ago)
    found_again = _undated(link, "Example Corp long read that stays on its page")
    newer = _numbered("Busy", 5, timedelta(hours=1))
    merged = fn.merge_items([saved] + newer, [found_again], NOW, 10, 3, max_per_group=2)
    # It is older than the 10 days and beyond every limit, and still it stays: dropped, it
    # would come straight back from its page as a "new" story with today's date.
    assert [item["link"] for item in merged] == [newer[0]["link"], newer[1]["link"], link]
    kept = merged[-1]                                       # it has simply sunk to the end
    assert (kept["published"], kept["first_seen"], kept["date_known"]) == (long_ago, long_ago, False)
    # Once its page no longer lists it, the ordinary rules apply again.
    assert link not in [item["link"] for item in fn.merge_items(merged, [], NOW, 10, 3)]


def test_merge_protection_is_only_for_stories_found_without_a_date():
    link = "https://news.example.com/stories/dated-and-old"
    old_date = fn.iso(NOW - timedelta(days=12))
    saved = story(link=link, title="Example Corp dated story that a feed keeps listing", published=old_date)
    found_again = story(link=link, title="Example Corp dated story that a feed keeps listing", published=old_date,
                        first_seen=NOW_ISO)
    # A dated story cannot come back as new (it would be dropped again at once), so it needs no protection.
    assert fn.merge_items([saved], [found_again], NOW, 10, 600) == []
    assert fn.merge_items([], [found_again], NOW, 10, 600) == []


def test_merge_keeps_a_story_dated_by_another_copy_while_its_page_still_lists_it():
    """A page story that got its real date from Google News is found WITHOUT a date on every run."""
    old_date = fn.iso(NOW - timedelta(days=11))
    saved = _undated(CUMMINS_LINK, CUMMINS_FULL, published=old_date, date_known=True, first_seen=old_date)
    found_again = _undated(CUMMINS_LINK, CUMMINS_FULL)
    merged = fn.merge_items([saved], [found_again], NOW, 10, 600)
    assert [(item["published"], item["date_known"], item["first_seen"]) for item in merged] == [(old_date, True, old_date)]


def test_merge_protects_a_story_when_another_copy_of_it_is_the_one_still_listed():
    title = "Example Corp long read that is listed under two different links"
    long_ago = fn.iso(NOW - timedelta(days=12))
    saved = _undated("https://news.example.com/stories/first-address", title, published=long_ago, first_seen=long_ago)
    other_address = _undated("https://news.example.com/sections/markets/second-address", title)
    merged = fn.merge_items([saved], [other_address], NOW, 10, 600)
    assert [(item["link"], item["published"]) for item in merged] == [(saved["link"], long_ago)]


def test_merge_holds_the_stories_of_a_source_that_failed_for_three_extra_days():
    def aged(days: float, source: str, number: int) -> dict:
        when = fn.iso(NOW - timedelta(days=days))
        return _undated(f"https://news.example.com/stories/held-{number}", f"Example Corp held story number {number}",
                        published=when, first_seen=when, source=source)

    assert fn.HOLD_DAYS == 3
    saved = [aged(9, "Pages", 1), aged(11, "Pages", 2), aged(12.9, "Pages", 3), aged(13.1, "Pages", 4),
             aged(11, "Other pages", 5)]
    held = fn.merge_items(saved, [], NOW, 10, 600, failed_sources={"Pages"})
    # Its page could not be read in this run, so nobody knows whether stories 2 and 3 are
    # still listed. They get three more days; story 5 (another source) and story 4 do not.
    assert [item["title"][-1] for item in held] == ["1", "2", "3"]
    assert [item["title"][-1] for item in fn.merge_items(saved, [], NOW, 10, 600)] == ["1"]
    # Held stories are not counted out by the limits either.
    newer = _numbered("Busy", 4, timedelta(hours=1))
    limited = fn.merge_items(saved + newer, [], NOW, 10, 2, failed_sources=["Pages"])
    assert [item["title"][-1] for item in limited if item["source"] == "Pages"] == ["1", "2", "3"]
    assert sum(item["source"] == "Busy feed" for item in limited) == 2


def test_merge_drops_saved_stories_with_absurdly_long_links_and_heals_twice_escaped_text():
    bloated = story(link="https://news.example.com/s/" + "a" * 83_000, title="Example Corp story saved with a bloated link")
    junk = story(link="https://news.example.com/stories/junk-1", title="Sample Oil &amp; Gas loses two officers",
                 summary="Its supply network and growth potential.&nbsp;")
    merged = fn.merge_items([bloated, junk], [], NOW, 10, 600)
    assert [(item["title"], item["summary"]) for item in merged] == [
        ("Sample Oil & Gas loses two officers", "Its supply network and growth potential.")]


def test_merge_does_not_collapse_different_titles_or_titles_without_letters():
    one = story(link="https://news.example.com/stories/one", title="!!!")
    two = story(link="https://news.example.com/stories/two", title="???")
    three = story(link="https://news.example.com/stories/three", title="Example Corp story three")
    assert len(fn.merge_items([one, two, three], [], NOW, 10, 600)) == 3


def test_merge_drops_stories_older_than_the_retention_period():
    keep = story(link="https://news.example.com/stories/keep", title="Example Corp kept story",
                 published=fn.iso(NOW - timedelta(days=9, hours=23)))
    edge = story(link="https://news.example.com/stories/edge", title="Example Corp story exactly at the limit",
                 published=fn.iso(NOW - timedelta(days=10)))
    drop = story(link="https://news.example.com/stories/drop", title="Example Corp dropped story",
                 published=fn.iso(NOW - timedelta(days=10, seconds=1)))
    merged = fn.merge_items([keep, edge, drop], [], NOW, 10, 600)
    assert [item["link"].rsplit("/", 1)[-1] for item in merged] == ["keep", "edge"]
    assert [item["link"].rsplit("/", 1)[-1] for item in fn.merge_items([keep, edge, drop], [], NOW, 3, 600)] == []


def test_merge_keeps_only_the_newest_max_items():
    stories = [story(link=f"https://news.example.com/stories/n-{n}", title=f"Example Corp numbered story {n}",
                     published=fn.iso(NOW - timedelta(hours=n))) for n in range(1, 11)]
    merged = fn.merge_items(stories[5:], stories[:5], NOW, 10, 4)
    assert [item["title"][-1] for item in merged] == ["1", "2", "3", "4"]


def test_merge_sorts_newest_first_and_breaks_ties_by_id():
    stories = [story(link=f"https://news.example.com/stories/tie-{n}", title=f"Example Corp tie story {n}",
                     published="2026-12-28T06:00:00Z") for n in range(6)]
    stories.append(story(link="https://news.example.com/stories/newest", title="Example Corp newest story",
                         published="2026-12-29T01:00:00Z"))
    merged = fn.merge_items(stories[::2], stories[1::2], NOW, 10, 600)
    assert merged[0]["title"] == "Example Corp newest story"
    tied = [item["id"] for item in merged[1:]]
    assert tied == sorted(tied) and len(tied) == 6
    again = fn.merge_items(list(reversed(stories)), [], NOW, 10, 600)
    assert again == merged                                  # the input order does not matter


def test_merge_does_not_change_its_inputs():
    old, fresh = [story()], [story(title="Example Corp changed title", first_seen=NOW_ISO)]
    before = json.dumps([old, fresh], sort_keys=True)
    fn.merge_items(old, fresh, NOW, 10, 600)
    assert json.dumps([old, fresh], sort_keys=True) == before


def test_merge_ignores_damaged_saved_entries():
    damaged = [None, "text", 7, {}, {"title": "No link here"}, {"title": "", "link": "https://example.com/s/1"},
               {"title": "Bad link", "link": "javascript:alert(1)"},
               {"title": "Example Corp story saved by an older version", "link": "https://example.com/stories/legacy-1",
                "published": "not a date"}]
    merged = fn.merge_items(damaged, [], NOW, 10, 600)
    assert len(merged) == 1
    item = merged[0]
    assert list(item) == ITEM_KEYS
    assert item["id"] == fn.item_id("https://example.com/stories/legacy-1")
    assert (item["published"], item["date_known"], item["first_seen"]) == (NOW_ISO, False, NOW_ISO)
    assert (item["summary"], item["topics"], item["val_score"], item["val_signals"]) == ("", [], 0, [])
    assert fn.merge_items(None, None, NOW, 10, 600) == []


# ============================================================================
# build_dashboard
# ============================================================================

DASH = {
    "title": "Alpha Desk",
    "stale_id": {"pattern": r"articleshow/(\d+)", "window": 1_500_000},
    "sources": [
        dict(RSS_SOURCE, name="Alpha feed", group="Feeds"),
        dict(ET_SOURCE, name="Alpha pages", group="Pages"),
        dict(GOOGLE_SOURCE, name="Alpha Google", group="Feeds"),
    ],
}
PAGES = {
    RSS_SOURCE["url"]: fixture("rss2_sample.xml"),
    ET_URL: fixture("et_prime_page.html"),
    GOOGLE_SOURCE["url"]: fixture("google_news_sample.xml"),
}


def test_build_dashboard_returns_the_contract_object(monkeypatch):
    serve(monkeypatch, PAGES)
    data = fn.build_dashboard("alpha", DASH, CFG, None, NOW)
    assert list(data) == TOP_KEYS
    assert (data["key"], data["title"], data["generated_at"], data["retention_days"]) == (
        "alpha", "Alpha Desk", NOW_ISO, 10)
    assert data["groups"] == ["Feeds", "Pages"]             # distinct, in configuration order
    assert data["topics"] == list(TOPICS) and data["signals"] == list(SIGNALS)
    assert [list(status) for status in data["sources"]] == [SOURCE_KEYS] * 3
    assert [status["name"] for status in data["sources"]] == ["Alpha feed", "Alpha pages", "Alpha Google"]
    assert all(list(item) == ITEM_KEYS for item in data["items"])
    assert len(data["items"]) == 5 + 6 + 3
    json.dumps(data)                                        # everything is plain JSON


def test_build_dashboard_items_are_sorted_newest_first_then_by_id(monkeypatch):
    serve(monkeypatch, PAGES)
    items = fn.build_dashboard("alpha", DASH, CFG, None, NOW)["items"]
    keys = [(item["published"], item["id"]) for item in items]
    assert keys == sorted(sorted(keys, key=lambda key: key[1]), key=lambda key: key[0], reverse=True)
    assert len({item["published"] for item in items}) < len(items)     # there really are ties


def test_build_dashboard_applies_the_stale_id_filter(monkeypatch):
    serve(monkeypatch, PAGES)
    data = fn.build_dashboard("alpha", DASH, CFG, None, NOW)
    assert not any("90000001" in item["link"] for item in data["items"])
    pages_status = data["sources"][1]
    assert (pages_status["fetched"], pages_status["kept"]) == (7, 6)
    without = fn.build_dashboard("alpha", {k: v for k, v in DASH.items() if k != "stale_id"}, CFG, None, NOW)
    assert any("90000001" in item["link"] for item in without["items"])


def test_build_dashboard_records_failures_and_carries_on(monkeypatch):
    serve(monkeypatch, dict(PAGES, **{ET_URL: fn.FetchError("HTTP 403")}))
    data = fn.build_dashboard("alpha", DASH, CFG, None, NOW)
    assert [status["ok"] for status in data["sources"]] == [True, False, True]
    assert data["sources"][1]["error"] == "HTTP 403"
    assert len(data["items"]) == 5 + 3


def test_build_dashboard_keeps_saved_stories_and_their_dates_between_runs(monkeypatch):
    serve(monkeypatch, PAGES)
    first = fn.build_dashboard("alpha", DASH, CFG, None, NOW)
    later = NOW + timedelta(hours=3)
    second = fn.build_dashboard("alpha", DASH, CFG, first, later)
    assert second["generated_at"] == "2026-12-29T09:00:00Z"
    assert [item["id"] for item in second["items"]] == [item["id"] for item in first["items"]]
    for before, after in zip(first["items"], second["items"]):
        assert after["first_seen"] == before["first_seen"] == NOW_ISO
        if not before["date_known"]:
            assert after["published"] == before["published"]          # undated stories do not jump
    # A third run where every source fails still returns the archive unchanged.
    serve(monkeypatch, {})
    third = fn.build_dashboard("alpha", DASH, CFG, second, later + timedelta(hours=1))
    assert third["items"] == second["items"]
    assert not any(status["ok"] for status in third["sources"])


def test_build_dashboard_retags_the_whole_archive_when_keywords_change(monkeypatch):
    serve(monkeypatch, {})                                  # nothing new arrives
    saved = {"items": [story(title="Example Corp wins a sample widget order", summary="Widgets for Sample Bank.",
                             topics=["A topic that no longer exists"], val_score=9, val_signals=["Gone"])]}
    cfg = dict(CFG, topics={"Widgets": ["widget order"]},
               valuation_signals={"Orders": {"weight": 4, "keywords": ["wins"]}})
    item = fn.build_dashboard("alpha", DASH, cfg, saved, NOW)["items"][0]
    assert (item["topics"], item["val_score"], item["val_signals"]) == (["Widgets"], 4, ["Orders"])
    item = fn.build_dashboard("alpha", DASH, CFG, saved, NOW)["items"][0]
    assert (item["topics"], item["val_score"], item["val_signals"]) == ([], 0, [])


def test_build_dashboard_passes_the_deadline_to_every_source(monkeypatch):
    calls = serve(monkeypatch, PAGES)
    monkeypatch.setattr(fn, "monotonic", lambda: 500.0)
    data = fn.build_dashboard("alpha", DASH, CFG, None, NOW, deadline=400.0)
    assert calls == []
    assert [status["error"] for status in data["sources"]] == ["skipped: time budget used up"] * 3


# ---- runs over many days: what stays, what goes, and what must never come back as new ----

PAGES_DASH = {
    "title": "Alpha Desk",
    "stale_id": {"pattern": r"articleshow/(\d+)", "window": 300_000},
    "sources": [dict(ET_SOURCE, name="Alpha pages", group="Pages"),
                dict(RSS_SOURCE, name="Alpha feed", group="Feeds"),
                dict(GOOGLE_SOURCE, name="Alpha Google", group="Pages")],
}
LONG_READ = "Example Corp long read that stays on its page for weeks"
EMPTY_FEED = b"<rss><channel></channel></rss>"


def _page(*links: tuple[int, str], section: str = "") -> bytes:
    """A page that lists the given (article number, headline) pairs, the way ET Prime does."""
    return "".join(f'<a href="/prime/{section}slug-{number}/primearticleshow/{number}.cms">{title}</a>\n'
                   for number, title in links).encode()


def _feed(*entries: tuple[str, str, datetime | None], google: bool = False) -> bytes:
    """A small feed of (headline, link, date or None) entries."""
    items = []
    for title, link, when in entries:
        date = f"<pubDate>{when.strftime('%a, %d %b %Y %H:%M:%S GMT')}</pubDate>" if when else ""
        shown = f"{title} - Sample Daily" if google else title
        items.append(f"<item><title>{shown.replace('&', '&amp;')}</title><link>{link}</link>{date}</item>")
    return ("<rss><channel>" + "".join(items) + "</channel></rss>").encode()


def _watched(data: dict, number: int = 126_000_100) -> dict | None:
    found = [item for item in data["items"] if f"/{number}.cms" in item["link"]]
    assert len(found) <= 1
    return found[0] if found else None


def test_an_undated_story_that_stays_listed_never_comes_back_as_new(monkeypatch):
    """Twelve days of runs. The page keeps listing the story; its dates must never change."""
    serve(monkeypatch, {ET_URL: _page((126_000_100, LONG_READ)), RSS_SOURCE["url"]: EMPTY_FEED,
                        GOOGLE_SOURCE["url"]: EMPTY_FEED})
    data, seen, positions = None, set(), []
    for hours in range(0, 12 * 24 + 1, 2):                   # a run every two hours
        now = NOW + timedelta(hours=hours)
        data = fn.build_dashboard("alpha", PAGES_DASH, CFG, data, now)
        item = _watched(data)
        assert item is not None, f"the story was dropped after {hours} hours"
        seen.add((item["published"], item["first_seen"], item["date_known"], item["id"]))
    assert seen == {(NOW_ISO, NOW_ISO, False, fn.item_id(
        "https://economictimes.indiatimes.com/prime/slug-126000100/primearticleshow/126000100.cms"))}
    # When the page finally drops the link, the story leaves for good (it is 12 days old).
    serve(monkeypatch, {ET_URL: _page((126_000_900, "Sample Bank story that replaced the long read")),
                        RSS_SOURCE["url"]: EMPTY_FEED, GOOGLE_SOURCE["url"]: EMPTY_FEED})
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, data, NOW + timedelta(days=12, hours=2))
    assert _watched(data) is None and len(data["items"]) == 1


def test_a_busy_feed_cannot_push_a_listed_undated_story_out_and_back_in(monkeypatch):
    """Real case: Mint's volume pushed undated ET Prime stories past max_items; they returned as "new"."""
    cfg = dict(CFG, max_items=20)
    data, seen = None, set()
    for run in range(60):                                   # sixty half-hourly runs, four new dated stories each
        now = NOW + timedelta(minutes=30 * run)
        flood = _feed(*[(f"Example Corp flood story {run}-{n}", f"https://news.example.com/stories/flood-{run}-{n}",
                         now - timedelta(minutes=n + 1)) for n in range(4)])
        serve(monkeypatch, {ET_URL: _page((126_000_100, LONG_READ)), RSS_SOURCE["url"]: flood,
                            GOOGLE_SOURCE["url"]: EMPTY_FEED})
        data = fn.build_dashboard("alpha", PAGES_DASH, cfg, data, now)
        item = _watched(data)
        assert item is not None, f"the story was pushed out in run {run}"
        seen.add((item["published"], item["first_seen"]))
        assert len(data["items"]) <= 21                     # the limit, plus the one protected story
    assert seen == {(NOW_ISO, NOW_ISO)}
    assert data["items"][-1]["title"] == LONG_READ          # it sank to the end; it did not jump to the top
    assert data["sources"][0]["kept"] == 1


def test_one_failed_run_at_the_wrong_moment_does_not_bring_a_story_back_as_new(monkeypatch):
    good = {ET_URL: _page((126_000_100, LONG_READ)), RSS_SOURCE["url"]: EMPTY_FEED, GOOGLE_SOURCE["url"]: EMPTY_FEED}
    bad = dict(good, **{ET_URL: fn.FetchError("HTTP 503")})
    serve(monkeypatch, good)
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, None, NOW)
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, data, NOW + timedelta(days=9, hours=23))
    # Just past the tenth day the page cannot be read for one run...
    serve(monkeypatch, bad)
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, data, NOW + timedelta(days=10, hours=1))
    assert data["sources"][0]["ok"] is False
    assert _watched(data) is not None                       # ...and the story is held, not dropped
    # ...then it answers again and still lists the story: same story, same dates.
    serve(monkeypatch, good)
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, data, NOW + timedelta(days=10, hours=2))
    item = _watched(data)
    assert (item["published"], item["first_seen"]) == (NOW_ISO, NOW_ISO)
    # A page that stays unreadable does not keep its stories for ever: three extra days, no more.
    serve(monkeypatch, bad)
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, data, NOW + timedelta(days=12, hours=23))
    assert _watched(data) is not None
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, data, NOW + timedelta(days=13, hours=1))
    assert _watched(data) is None


def test_a_story_dated_through_google_news_keeps_that_date_while_its_page_lists_it(monkeypatch):
    """The real pair: the page gives the full headline and no date, Google News a cut headline and the date."""
    page = _page((126_000_100, CUMMINS_FULL), (125_990_000, CUMMINS_PART_2))
    google = _feed((CUMMINS_CUT, GOOGLE_LINK.format(42), NOW - timedelta(hours=4)), google=True)
    serve(monkeypatch, {ET_URL: page, RSS_SOURCE["url"]: EMPTY_FEED, GOOGLE_SOURCE["url"]: google})
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, None, NOW)
    assert sorted(item["title"] for item in data["items"]) == sorted([CUMMINS_FULL, CUMMINS_PART_2])
    item = _watched(data)
    assert item["link"].endswith("/126000100.cms") and item["source"] == "Alpha pages"
    assert (item["published"], item["date_known"], item["first_seen"]) == ("2026-12-29T02:00:00Z", True, NOW_ISO)
    assert _watched(data, 125_990_000)["date_known"] is False                # part 2 was left alone
    statuses = {status["name"]: (status["fetched"], status["kept"]) for status in data["sources"]}
    assert statuses == {"Alpha pages": (2, 2), "Alpha feed": (0, 0), "Alpha Google": (1, 0)}
    # Google News forgets the story after a week; the page lists it for twelve days.
    serve(monkeypatch, {ET_URL: page, RSS_SOURCE["url"]: EMPTY_FEED, GOOGLE_SOURCE["url"]: EMPTY_FEED})
    for days in (1, 5, 9, 10.5, 11, 12):
        data = fn.build_dashboard("alpha", PAGES_DASH, CFG, data, NOW + timedelta(days=days))
        item = _watched(data)
        assert item is not None, f"dropped after {days} days"
        assert (item["published"], item["date_known"], item["first_seen"]) == ("2026-12-29T02:00:00Z", True, NOW_ISO)


def test_new_undated_stories_are_listed_newest_article_number_first(monkeypatch):
    page = _page((126_000_300, "Example Corp story with the third number"),
                 (126_000_100, "Sample Bank story with the lowest number"),
                 (126_000_500, "Demo Motors story with the highest number"),
                 (126_000_200, "Placeholder Pharma story with the second number"))
    serve(monkeypatch, {ET_URL: page, RSS_SOURCE["url"]: EMPTY_FEED, GOOGLE_SOURCE["url"]: EMPTY_FEED})
    first = fn.build_dashboard("alpha", PAGES_DASH, CFG, None, NOW)
    order = [(item["link"].rsplit("/", 1)[-1], item["published"]) for item in first["items"]]
    # One second apart, the highest number (the newest story) last and therefore on top.
    assert order == [("126000500.cms", "2026-12-29T06:00:00Z"), ("126000300.cms", "2026-12-29T05:59:59Z"),
                     ("126000200.cms", "2026-12-29T05:59:58Z"), ("126000100.cms", "2026-12-29T05:59:57Z")]
    assert all(item["first_seen"] == NOW_ISO and item["date_known"] is False for item in first["items"])
    # An hour later two more links appear. Only they get times; the saved ones keep theirs.
    later = NOW + timedelta(hours=1)
    serve(monkeypatch, {ET_URL: page + _page((126_000_800, "Example Corp story that arrived later"),
                                             (126_000_900, "Sample Bank story that arrived last")),
                        RSS_SOURCE["url"]: EMPTY_FEED, GOOGLE_SOURCE["url"]: EMPTY_FEED})
    second = fn.build_dashboard("alpha", PAGES_DASH, CFG, first, later)
    order = [(item["link"].rsplit("/", 1)[-1], item["published"]) for item in second["items"]]
    assert order[:2] == [("126000900.cms", "2026-12-29T07:00:00Z"), ("126000800.cms", "2026-12-29T06:59:59Z")]
    assert second["items"][2:] == first["items"]
    # Without a stale_id pattern nothing is known about article numbers: all carry the time of the run.
    plain = {key: value for key, value in PAGES_DASH.items() if key != "stale_id"}
    assert {item["published"] for item in fn.build_dashboard("alpha", plain, CFG, None, NOW)["items"]} == {NOW_ISO}


def test_a_failed_page_cannot_make_old_links_look_new(monkeypatch):
    """The newest article numbers come from one page. When it fails, the other page's old links stay out."""
    front = dict(ET_SOURCE, name="Front page", group="Pages", url="https://economictimes.indiatimes.com/prime")
    dash = {"title": "Alpha Desk", "stale_id": {"pattern": r"articleshow/(\d+)", "window": 300_000},
            "sources": [front, dict(ET_SOURCE, name="Section page", group="Pages")]}
    newest = _page((137_133_956, "Example Corp story with the newest number"),
                   (136_866_812, "Sample Bank story from about ten days ago"))
    old_links = _page((136_380_881, "Demo Motors story that is weeks old by now"),
                      (135_771_193, "Placeholder Pharma story that is older still"), section="energy/")
    serve(monkeypatch, {front["url"]: newest, ET_URL: old_links})
    first = fn.build_dashboard("alpha", dash, CFG, None, NOW)
    assert [(status["fetched"], status["kept"]) for status in first["sources"]] == [(2, 2), (2, 0)]
    serve(monkeypatch, {front["url"]: fn.FetchError("HTTP 403"), ET_URL: old_links})
    second = fn.build_dashboard("alpha", dash, CFG, first, NOW + timedelta(minutes=30))
    assert [status["ok"] for status in second["sources"]] == [False, True]
    assert second["sources"][1]["kept"] == 0                # still judged against the newest number ever seen
    assert second["items"] == first["items"]
    serve(monkeypatch, {front["url"]: newest, ET_URL: old_links})
    third = fn.build_dashboard("alpha", dash, CFG, second, NOW + timedelta(minutes=60))
    assert third["items"] == first["items"]


def test_the_stale_rule_also_clears_old_links_out_of_the_saved_archive(monkeypatch):
    def saved_story(number: int, source: str) -> dict:
        link = f"https://economictimes.indiatimes.com/prime/slug-{number}/primearticleshow/{number}.cms"
        return _undated(link, f"Example Corp saved story number {number}", source=source,
                        published="2026-12-29T05:30:00Z", first_seen="2026-12-29T05:30:00Z")

    # Saved half an hour ago under a much wider window: two recent links and two that are weeks old.
    saved = {"items": [saved_story(137_133_956, "Alpha pages"), saved_story(136_866_812, "Alpha pages"),
                       saved_story(136_380_881, "A page that is no longer read"),
                       saved_story(135_771_193, "A page that is no longer read")]}
    serve(monkeypatch, {ET_URL: _page((137_133_956, "Example Corp saved story number 137133956")),
                        RSS_SOURCE["url"]: EMPTY_FEED, GOOGLE_SOURCE["url"]: EMPTY_FEED})
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, saved, NOW)
    assert sorted(item["link"].rsplit("/", 1)[-1] for item in data["items"]) == ["136866812.cms", "137133956.cms"]
    wide = dict(PAGES_DASH, stale_id={"pattern": r"articleshow/(\d+)", "window": 1_500_000})
    assert len(fn.build_dashboard("alpha", wide, CFG, saved, NOW)["items"]) == 4


def test_build_dashboard_survives_a_damaged_archive(monkeypatch):
    damaged = {"items": [None, "text", 7, {}, {"id": ["not", "text"], "title": "Odd id", "link": 5},
                         {"id": {"a": 1}, "title": "Example Corp story saved with a broken id",
                          "link": "https://economictimes.indiatimes.com/prime/slug-126000050/primearticleshow/126000050.cms"},
                         {"title": "Sample Bank story saved with a bloated link", "link": "https://example.com/" + "x" * 5_000}]}
    serve(monkeypatch, {ET_URL: _page((126_000_100, LONG_READ)), RSS_SOURCE["url"]: EMPTY_FEED,
                        GOOGLE_SOURCE["url"]: EMPTY_FEED})
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, damaged, NOW)
    assert sorted(item["title"] for item in data["items"]) == [LONG_READ, "Example Corp story saved with a broken id"]
    assert all(list(item) == ITEM_KEYS and re.fullmatch(r"[0-9a-f]{12}", item["id"]) for item in data["items"])
    for broken in ({"items": "not a list"}, {"items": None}, [], "text", None):
        assert len(fn.build_dashboard("alpha", PAGES_DASH, CFG, broken, NOW)["items"]) == 1


def test_status_kept_counts_only_stories_that_are_in_the_file(monkeypatch):
    """Real case: "Entrackr OK 17 fetched, 17 kept" next to a section chip saying 11."""
    when = NOW - timedelta(hours=2)
    feed = _feed(("Example Corp raises sample funds from Demo Ventures", "https://news.example.com/stories/twice-a", when),
                 ("Example Corp raises sample funds from Demo Ventures", "https://news.example.com/stories/twice-b", when),
                 ("Sample Bank posts a sample profit this quarter", "https://news.example.com/stories/once", when),
                 ("Demo Motors story that is far too old to keep", "https://news.example.com/stories/old",
                  NOW - timedelta(days=30)))
    google = _feed(("Sample Bank posts a sample profit this quarter", GOOGLE_LINK.format(51), when),
                   ("Placeholder Pharma story only Google has", GOOGLE_LINK.format(52), when), google=True)
    serve(monkeypatch, {ET_URL: fn.FetchError("HTTP 403"), RSS_SOURCE["url"]: feed, GOOGLE_SOURCE["url"]: google})
    data = fn.build_dashboard("alpha", PAGES_DASH, CFG, None, NOW)
    assert len(data["items"]) == 3
    statuses = {status["name"]: (status["ok"], status["fetched"], status["kept"]) for status in data["sources"]}
    # Four came from the feed: one is a second copy of a headline, one is too old. Two came
    # from Google News: one lost to the direct link with the same headline.
    assert statuses == {"Alpha pages": (False, 0, 0), "Alpha feed": (True, 4, 2), "Alpha Google": (True, 2, 1)}
    for status in data["sources"]:
        in_file = sum(item["source"] == status["name"] for item in data["items"])
        assert status["kept"] == in_file


def test_headline_rules_also_clean_the_saved_archive(monkeypatch):
    saved = {"items": [
        story(link=GOOGLE_LINK.format(61), title="Example Technologies", source="Alpha Google", group="Pages"),
        story(link=GOOGLE_LINK.format(62), title="Example Corp Share Price Today, Example Corp Stock Price Live",
              source="Alpha Google", group="Pages"),
        story(link=GOOGLE_LINK.format(63), title="Example Technologies raises sample funds", source="Alpha Google",
              group="Pages"),
        story(link="https://news.example.com/stories/two-words", title="Sample Technologies", source="Alpha feed",
              group="Feeds"),
        story(link="https://news.example.com/stories/gone", title="Demo Technologies", source="A feed that is gone",
              group="Feeds"),
    ]}
    dash = dict(PAGES_DASH, sources=[
        PAGES_DASH["sources"][0], PAGES_DASH["sources"][1],
        dict(PAGES_DASH["sources"][2], min_title_words=3, exclude_title_pattern="share price today")])
    serve(monkeypatch, {})                                  # nothing new arrives
    titles = sorted(item["title"] for item in fn.build_dashboard("alpha", dash, CFG, saved, NOW)["items"])
    # Only the stories of the source that has the rules are judged by them.
    assert titles == ["Demo Technologies", "Example Technologies raises sample funds", "Sample Technologies"]
    assert len(fn.build_dashboard("alpha", PAGES_DASH, CFG, saved, NOW)["items"]) == 5


def test_build_dashboard_applies_the_share_per_group(monkeypatch):
    when = NOW - timedelta(hours=1)
    feed = _feed(*[(f"Example Corp feed story number {n}", f"https://news.example.com/stories/share-{n}",
                    when - timedelta(minutes=n)) for n in range(12)])
    serve(monkeypatch, {ET_URL: _page((126_000_100, LONG_READ)), RSS_SOURCE["url"]: feed,
                        GOOGLE_SOURCE["url"]: EMPTY_FEED})
    data = fn.build_dashboard("alpha", dict(PAGES_DASH, max_items_per_group=5), CFG, None, NOW)
    counts = {group: sum(item["group"] == group for item in data["items"]) for group in data["groups"]}
    assert counts == {"Pages": 1, "Feeds": 5}
    assert data["sources"][1]["fetched"] == 12 and data["sources"][1]["kept"] == 5
    assert len(fn.build_dashboard("alpha", PAGES_DASH, CFG, None, NOW)["items"]) == 13


def test_empty_dashboard_has_settings_but_no_stories():
    data = fn.empty_dashboard("alpha", DASH, CFG)
    assert list(data) == TOP_KEYS
    assert data == {"key": "alpha", "title": "Alpha Desk", "generated_at": None, "retention_days": 10,
                    "groups": ["Feeds", "Pages"], "topics": list(TOPICS), "signals": list(SIGNALS),
                    "sources": [], "items": []}


# ============================================================================
# main, writing files
# ============================================================================

ALPHA_FEED = "https://alpha.example.com/rss"
BETA_FEED = "https://beta.example.com/atom"


def write_config(tmp_path: Path, **changes) -> Path:
    config = {
        "retention_days": 10, "max_items": 600, "user_agent": "test-agent/1.0",
        "topics": TOPICS, "valuation_signals": SIGNALS,
        "dashboards": {
            "alpha": {"title": "Alpha Desk", "stale_id": {"pattern": r"articleshow/(\d+)", "window": 1_500_000},
                      "sources": [
                          {"name": "Alpha feed", "type": "rss", "url": ALPHA_FEED, "group": "Feeds", "category": "Companies"},
                          dict(ET_SOURCE, name="Alpha pages"),
                      ]},
            "beta": {"title": "Beta Desk",
                     "sources": [{"name": "Beta feed", "type": "rss", "url": BETA_FEED, "group": "Beta"}]},
        },
    }
    config.update(changes)
    path = tmp_path / "sources.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


ALL_PAGES = {ALPHA_FEED: fixture("rss2_sample.xml"), ET_URL: fixture("et_prime_page.html"),
             BETA_FEED: fixture("atom_sample.xml")}


def run_main(tmp_path: Path, *extra: str, config: Path | None = None) -> int:
    config = config or write_config(tmp_path)
    return fn.main(["--config", str(config), "--data-dir", str(tmp_path / "data"), *extra])


@pytest.fixture
def frozen_clock(monkeypatch):
    monkeypatch.setattr(fn, "utc_now", lambda: NOW)


def test_main_writes_both_dashboards(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, ALL_PAGES)
    assert run_main(tmp_path) == 0
    assert sorted(path.name for path in (tmp_path / "data").iterdir()) == ["alpha.json", "beta.json"]
    alpha = json.loads((tmp_path / "data" / "alpha.json").read_text(encoding="utf-8"))
    beta = json.loads((tmp_path / "data" / "beta.json").read_text(encoding="utf-8"))
    assert list(alpha) == TOP_KEYS and list(beta) == TOP_KEYS
    assert (alpha["key"], alpha["title"], alpha["generated_at"]) == ("alpha", "Alpha Desk", NOW_ISO)
    assert len(alpha["items"]) == 11 and len(beta["items"]) == 3
    assert beta["items"][0]["publisher"] == "Example Wire"
    out = capsys.readouterr().out
    assert "ok    10 fetched,   5 kept  Alpha feed" in out
    assert "ok     7 fetched,   6 kept  Alpha pages" in out
    assert "Traceback" not in out


def test_main_output_file_format(tmp_path, monkeypatch, frozen_clock):
    serve(monkeypatch, ALL_PAGES)
    run_main(tmp_path)
    raw = (tmp_path / "data" / "alpha.json").read_bytes()
    text = raw.decode("utf-8")
    data = json.loads(text)
    assert text == json.dumps(data, ensure_ascii=False, indent=1) + "\n"
    assert text.startswith('{\n "key": "alpha",\n "title": "Alpha Desk",\n "generated_at": "2026-12-29T06:00:00Z",')
    assert "’" in text and "\\u2019" not in text            # real characters, not escape codes
    assert all(list(item) == ITEM_KEYS for item in data["items"])
    assert all(list(status) == SOURCE_KEYS for status in data["sources"])


def test_main_output_is_identical_when_nothing_changed(tmp_path, monkeypatch, frozen_clock):
    serve(monkeypatch, ALL_PAGES)
    run_main(tmp_path)
    first = (tmp_path / "data" / "alpha.json").read_bytes()
    run_main(tmp_path)
    assert (tmp_path / "data" / "alpha.json").read_bytes() == first
    # One hour later, with the same feeds, only the time stamp of the run moves.
    monkeypatch.setattr(fn, "utc_now", lambda: NOW + timedelta(hours=1))
    run_main(tmp_path)
    later = json.loads((tmp_path / "data" / "alpha.json").read_text(encoding="utf-8"))
    assert later["generated_at"] == "2026-12-29T07:00:00Z"
    assert later["items"] == json.loads(first)["items"]


def test_main_leaves_the_file_untouched_when_every_source_failed(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, ALL_PAGES)
    run_main(tmp_path)
    before = {path.name: path.read_bytes() for path in (tmp_path / "data").iterdir()}
    capsys.readouterr()
    monkeypatch.setattr(fn, "utc_now", lambda: NOW + timedelta(hours=1))
    serve(monkeypatch, {ALPHA_FEED: fn.FetchError("HTTP 403"), ET_URL: fn.FetchError("timed out"),
                        BETA_FEED: fn.FetchError("connection failed: no route")})
    assert run_main(tmp_path) == 1
    assert {path.name: path.read_bytes() for path in (tmp_path / "data").iterdir()} == before
    out = capsys.readouterr().out
    assert "FAIL HTTP 403  Alpha feed" in out and "FAIL timed out  Alpha pages" in out
    assert "FAIL connection failed: no route  Beta feed" in out
    assert out.count("every source failed") == 2 and "Traceback" not in out


def test_main_writes_the_dashboard_that_worked_and_skips_the_one_that_failed(tmp_path, monkeypatch, frozen_clock):
    serve(monkeypatch, ALL_PAGES)
    run_main(tmp_path)
    alpha_before = (tmp_path / "data" / "alpha.json").read_bytes()
    monkeypatch.setattr(fn, "utc_now", lambda: NOW + timedelta(hours=1))
    serve(monkeypatch, {BETA_FEED: fixture("atom_sample.xml")})        # both alpha sources now fail
    assert run_main(tmp_path) == 0
    assert (tmp_path / "data" / "alpha.json").read_bytes() == alpha_before
    beta = json.loads((tmp_path / "data" / "beta.json").read_text(encoding="utf-8"))
    assert beta["generated_at"] == "2026-12-29T07:00:00Z"


def test_main_one_failed_source_does_not_block_the_dashboard(tmp_path, monkeypatch, frozen_clock):
    serve(monkeypatch, dict(ALL_PAGES, **{ET_URL: fn.FetchError("HTTP 403")}))
    assert run_main(tmp_path) == 0
    alpha = json.loads((tmp_path / "data" / "alpha.json").read_text(encoding="utf-8"))
    assert [(status["ok"], status["error"]) for status in alpha["sources"]] == [(True, None), (False, "HTTP 403")]
    assert len(alpha["items"]) == 5


def test_main_dry_run_writes_nothing(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, ALL_PAGES)
    assert run_main(tmp_path, "--dry-run") == 0
    assert not (tmp_path / "data").exists()
    out = capsys.readouterr().out
    assert "dry run, nothing written" in out and "Alpha feed" in out and "Beta feed" in out


def test_main_dry_run_returns_1_when_nothing_could_be_fetched(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, {})
    assert run_main(tmp_path, "--dry-run") == 1
    assert not (tmp_path / "data").exists()
    out = capsys.readouterr().out
    assert out.count("FAIL HTTP 404") == 3 and "Nothing could be fetched" in out


def test_main_can_refresh_a_single_dashboard(tmp_path, monkeypatch, frozen_clock):
    calls = serve(monkeypatch, ALL_PAGES)
    assert run_main(tmp_path, "beta") == 0
    assert [path.name for path in (tmp_path / "data").iterdir()] == ["beta.json"]
    assert [call["url"] for call in calls] == [BETA_FEED]


def test_main_rejects_an_unknown_dashboard_and_a_bad_configuration(tmp_path, monkeypatch, frozen_clock, capsys):
    calls = serve(monkeypatch, ALL_PAGES)
    assert run_main(tmp_path, "gamma") == 2
    assert "unknown dashboard: gamma" in capsys.readouterr().out
    broken = tmp_path / "broken.json"
    broken.write_text("{ this is not json", encoding="utf-8")
    assert run_main(tmp_path, config=broken) == 2
    assert run_main(tmp_path, config=tmp_path / "missing.json") == 2
    http_only = write_config(tmp_path, dashboards={"alpha": {"title": "A", "sources": [
        {"name": "Plain", "type": "rss", "url": "http://plain.example.com/rss", "group": "G"}]}})
    assert run_main(tmp_path, config=http_only) == 2
    assert "must start with https://" in capsys.readouterr().out
    assert calls == [] and not (tmp_path / "data").exists()


def test_main_starts_fresh_when_the_saved_file_is_damaged(tmp_path, monkeypatch, frozen_clock, capsys):
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "beta.json").write_text("{ half a file", encoding="utf-8")
    serve(monkeypatch, ALL_PAGES)
    assert run_main(tmp_path, "beta") == 0
    assert len(json.loads((tmp_path / "data" / "beta.json").read_text(encoding="utf-8"))["items"]) == 3
    assert "WARNING could not read" in capsys.readouterr().out


def test_main_stops_downloading_when_the_time_budget_is_used_up(tmp_path, monkeypatch, frozen_clock, capsys):
    clock = {"now": 0.0}
    monkeypatch.setattr(fn, "monotonic", lambda: clock["now"])
    assert fn.TIME_BUDGET_SECONDS == 240

    asked: list[str] = []

    def slow_http_get(url, user_agent, timeout=20):
        clock["now"] += 100.0                               # every download "takes" 100 seconds
        asked.append(url)
        if url.endswith("/robots.txt"):
            raise fn.FetchError("HTTP 404")                 # no robots.txt: everything may be read
        return ALL_PAGES[url]

    monkeypatch.setattr(fn, "http_get", slow_http_get)
    assert run_main(tmp_path) == 0
    alpha = json.loads((tmp_path / "data" / "alpha.json").read_text(encoding="utf-8"))
    # The feed starts at 0 s, the page's robots.txt at 100 s and the page itself at 200 s.
    assert [status["ok"] for status in alpha["sources"]] == [True, True]
    assert asked == [ALPHA_FEED, ET_ROBOTS, ET_URL]         # robots.txt counted against the budget too
    assert not (tmp_path / "data" / "beta.json").exists()                  # reached at 300 s: skipped
    assert "FAIL skipped: time budget used up  Beta feed" in capsys.readouterr().out


def test_main_skips_a_page_when_reading_robots_txt_used_up_the_time_budget(tmp_path, monkeypatch, frozen_clock, capsys):
    clock = {"now": 0.0}
    monkeypatch.setattr(fn, "monotonic", lambda: clock["now"])
    asked: list[str] = []

    def slow_http_get(url, user_agent, timeout=20):
        clock["now"] += 130.0
        asked.append(url)
        if url.endswith("/robots.txt"):
            raise fn.FetchError("HTTP 404")
        return ALL_PAGES[url]

    monkeypatch.setattr(fn, "http_get", slow_http_get)
    assert run_main(tmp_path, "alpha") == 0
    assert asked == [ALPHA_FEED, ET_ROBOTS]                 # at 260 s the page itself is no longer asked for
    assert "FAIL skipped: time budget used up  Alpha pages" in capsys.readouterr().out


def test_main_survives_an_unexpected_fault_in_one_dashboard(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, ALL_PAGES)
    real_build = fn.build_dashboard

    def faulty(key, *args, **kwargs):
        if key == "alpha":
            raise RuntimeError("a bug nobody expected")
        return real_build(key, *args, **kwargs)

    monkeypatch.setattr(fn, "build_dashboard", faulty)
    assert run_main(tmp_path) == 0
    assert [path.name for path in (tmp_path / "data").iterdir()] == ["beta.json"]
    captured = capsys.readouterr()
    assert "ERROR alpha: unexpected problem" in captured.out


def test_write_json_atomic_replaces_the_file_in_one_step(tmp_path, monkeypatch):
    target = tmp_path / "nested" / "alpha.json"
    fn.write_json_atomic(target, {"key": "alpha", "items": ["₹ café"]})
    assert target.read_text(encoding="utf-8") == '{\n "key": "alpha",\n "items": [\n  "₹ café"\n ]\n}\n'
    assert [path.name for path in target.parent.iterdir()] == ["alpha.json"]     # no temp file left

    replaced: list[tuple[str, str]] = []
    real_replace = os.replace
    monkeypatch.setattr(os, "replace", lambda src, dst: (replaced.append((str(src), str(dst))), real_replace(src, dst))[1])
    fn.write_json_atomic(target, {"key": "alpha", "items": []})
    assert len(replaced) == 1
    temp_name, final_name = replaced[0]
    assert final_name == str(target) and Path(temp_name).parent == target.parent and temp_name != final_name


def test_write_json_atomic_keeps_the_old_file_when_the_swap_fails(tmp_path, monkeypatch):
    target = tmp_path / "alpha.json"
    target.write_text("OLD CONTENT", encoding="utf-8")

    def broken_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError, match="disk full"):
        fn.write_json_atomic(target, {"key": "alpha"})
    assert target.read_text(encoding="utf-8") == "OLD CONTENT"
    assert [path.name for path in tmp_path.iterdir()] == ["alpha.json"]          # temp file cleaned up


def test_write_json_atomic_refuses_a_file_larger_than_3_mb(tmp_path):
    assert fn.MAX_FILE_BYTES == 3 * 1024 * 1024
    target = tmp_path / "alpha.json"
    target.write_text("OLD CONTENT", encoding="utf-8")
    with pytest.raises(ValueError, match="the limit is 3 MB"):
        fn.write_json_atomic(target, {"key": "alpha", "items": ["x" * 1000] * 4000})       # about 4 MB
    assert target.read_text(encoding="utf-8") == "OLD CONTENT"
    assert [path.name for path in tmp_path.iterdir()] == ["alpha.json"]          # nothing else was created
    with pytest.raises(ValueError):
        fn.write_json_atomic(tmp_path / "new-folder" / "beta.json", {"items": ["é" * 1000] * 2000})   # bytes count
    assert not (tmp_path / "new-folder").exists()
    fn.write_json_atomic(target, {"key": "alpha", "items": ["x" * 1000] * 2000})           # about 2 MB is fine
    assert target.stat().st_size > 2_000_000


def test_main_keeps_the_old_file_when_the_new_one_would_be_far_too_big(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, ALL_PAGES)
    assert run_main(tmp_path) == 0
    before = {path.name: path.read_bytes() for path in (tmp_path / "data").iterdir()}
    capsys.readouterr()
    monkeypatch.setattr(fn, "utc_now", lambda: NOW + timedelta(hours=1))
    monkeypatch.setattr(fn, "MAX_FILE_BYTES", len(before["beta.json"]) + 50)     # room for beta, not for alpha
    assert run_main(tmp_path) == 1                          # a refused file is a failure worth a red mark
    after = {path.name: path.read_bytes() for path in (tmp_path / "data").iterdir()}
    assert after["alpha.json"] == before["alpha.json"] and sorted(after) == ["alpha.json", "beta.json"]
    assert json.loads(after["beta.json"])["generated_at"] == "2026-12-29T07:00:00Z"   # the other one was written
    out = capsys.readouterr().out
    assert "ERROR alpha: could not write" in out and "the old file stays" in out and "refused" in out
    assert "Traceback" not in out


def test_main_reports_a_file_that_cannot_be_written(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, ALL_PAGES)

    def broken_replace(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    assert run_main(tmp_path) == 1
    assert "could not write" in capsys.readouterr().out


# ============================================================================
# --init-empty
# ============================================================================

def test_init_empty_writes_empty_contract_files_without_any_download(tmp_path, monkeypatch, capsys):
    calls = serve(monkeypatch, ALL_PAGES)
    assert run_main(tmp_path, "--init-empty") == 0
    assert calls == []
    for key, title, groups in (("alpha", "Alpha Desk", ["Feeds", "Pages"]), ("beta", "Beta Desk", ["Beta"])):
        text = (tmp_path / "data" / f"{key}.json").read_text(encoding="utf-8")
        data = json.loads(text)
        assert list(data) == TOP_KEYS
        assert data == {"key": key, "title": title, "generated_at": None, "retention_days": 10,
                        "groups": groups, "topics": list(TOPICS), "signals": list(SIGNALS),
                        "sources": [], "items": []}
        assert text == json.dumps(data, ensure_ascii=False, indent=1) + "\n"


def test_init_empty_never_overwrites_a_file_that_has_stories(tmp_path, monkeypatch, frozen_clock, capsys):
    serve(monkeypatch, ALL_PAGES)
    run_main(tmp_path, "beta")
    before = (tmp_path / "data" / "beta.json").read_bytes()
    assert run_main(tmp_path, "--init-empty") == 0
    assert (tmp_path / "data" / "beta.json").read_bytes() == before
    assert json.loads((tmp_path / "data" / "alpha.json").read_text(encoding="utf-8"))["items"] == []
    assert "already holds 3 stories" in capsys.readouterr().out


def test_init_empty_with_the_real_configuration(tmp_path):
    assert fn.main(["--init-empty", "--data-dir", str(tmp_path)]) == 0
    prime = json.loads((tmp_path / "et-prime.json").read_text(encoding="utf-8"))
    web = json.loads((tmp_path / "website-news.json").read_text(encoding="utf-8"))
    assert (prime["key"], prime["title"], prime["groups"]) == ("et-prime", "Business Desk", ["ET Prime", "Mint"])
    assert (web["key"], web["title"]) == ("website-news", "Startups & Tech")
    assert web["groups"] == ["The CapTable", "YourStory", "StartupTalky", "Entrackr", "TechCrunch"]
    for data in (prime, web):
        assert list(data) == TOP_KEYS
        assert (data["generated_at"], data["sources"], data["items"], data["retention_days"]) == (None, [], [], 10)
        assert data["topics"] == SPEC_TOPICS and data["signals"] == list(SPEC_WEIGHTS)


# ============================================================================
# sources.json (the real configuration) and the shipped data files
# ============================================================================

SPEC_TOPICS = ["Insolvency / IBC", "GST", "Income tax", "MCA / ROC", "SEBI / capital markets",
               "RBI / banking", "Audit / accounting", "Valuation / M&A", "Budget / policy"]
SPEC_WEIGHTS = {"M&A": 3, "Valuation": 3, "Funding": 2, "IPO": 2, "Buyback & payout": 2, "Results": 2,
                "Rates & macro": 1, "Distress": 2, "Ratings": 2, "Rules": 2, "PE / VC": 2}
ET_SECTIONS = ["technology-and-startups", "money-and-markets", "consumer", "corporate-governance",
               "economy-and-policy", "energy", "environment", "fintech-and-bfsi", "infrastructure",
               "media-and-communications", "pharma-and-healthcare", "transportation"]
TOO_BROAD = {"tax", "taxes", "deal", "deals", "bank", "banks", "banking", "loan", "loans", "policy", "market",
             "markets", "company", "companies", "share", "shares", "stock", "stocks", "fund", "funds",
             "rate", "rates", "growth", "india", "news", "startup", "startups", "raises", "raise",
             "rules", "exit", "default", "upgrade", "stake", "accounting", "budget", "results", "profit"}


@pytest.fixture(scope="module")
def real_cfg() -> dict:
    return fn.load_config(ROOT / "sources.json")


def test_sources_json_is_valid(real_cfg):
    assert fn.validate_config(real_cfg) == []
    assert list(real_cfg) == ["retention_days", "max_items", "user_agent", "topics", "valuation_signals", "dashboards"]
    assert (real_cfg["retention_days"], real_cfg["max_items"]) == (10, 600)
    assert real_cfg["user_agent"].startswith("Mozilla/5.0")
    assert list(real_cfg["dashboards"]) == ["et-prime", "website-news"]
    # A neutral name: publishers are named as sources only, never as the title of a page.
    assert real_cfg["dashboards"]["et-prime"]["title"] == "Business Desk"
    assert real_cfg["dashboards"]["website-news"]["title"] == "Startups & Tech"
    # Mint alone publishes 100 to 185 stories a day; without a share per group it pushed everything else out.
    assert real_cfg["dashboards"]["et-prime"]["max_items_per_group"] == 420
    assert real_cfg["dashboards"]["website-news"]["max_items_per_group"] == 200


def test_sources_json_topics_and_signal_weights_match_the_specification(real_cfg):
    assert list(real_cfg["topics"]) == SPEC_TOPICS
    weights = {name: rule["weight"] for name, rule in real_cfg["valuation_signals"].items()}
    assert weights == SPEC_WEIGHTS and list(weights) == list(SPEC_WEIGHTS)
    assert all(isinstance(weight, int) and not isinstance(weight, bool) and weight > 0 for weight in weights.values())


def test_sources_json_source_entries_are_well_formed(real_cfg):
    for key, dash in real_cfg["dashboards"].items():
        names = [source["name"] for source in dash["sources"]]
        assert len(names) == len(set(names)), f"duplicate source name in {key}"
        for source in dash["sources"]:
            assert source["type"] in ("rss", "html")
            assert source["url"].startswith("https://")
            assert source["group"].strip() and source["name"].strip()
            assert set(source) <= {"name", "type", "url", "group", "category", "link_pattern",
                                   "category_from_path", "max_items_per_fetch",
                                   "exclude_title_pattern", "min_title_words"}
            for setting in ("link_pattern", "exclude_title_pattern"):
                if setting in source:
                    re.compile(source[setting])
            if "min_title_words" in source:
                assert isinstance(source["min_title_words"], int) and source["min_title_words"] > 0
        assert set(dash) <= {"title", "stale_id", "max_items_per_group", "sources"}
        if "stale_id" in dash:
            assert re.compile(dash["stale_id"]["pattern"]).groups == 1
            assert isinstance(dash["stale_id"]["window"], int) and dash["stale_id"]["window"] > 0


def test_sources_json_et_prime_dashboard_lists_the_home_page_and_the_feeds(real_cfg):
    dash = real_cfg["dashboards"]["et-prime"]
    # About ten days of article numbers, the same depth as the archive.
    assert dash["stale_id"] == {"pattern": r"articleshow/(\d+)", "window": 300_000}
    pages = [source for source in dash["sources"] if source["type"] == "html"]
    # Only the home page is read. The twelve section pages all returned the same links and
    # added only weeks-old stories, at the price of 576 page requests a day to one publisher.
    assert [source["url"] for source in pages] == ["https://economictimes.indiatimes.com/prime"]
    assert not any(section in source["url"] for source in dash["sources"] for section in ET_SECTIONS)
    home = pages[0]
    assert (home["name"], home["group"]) == ("ET Prime — Home", "ET Prime")
    assert home["link_pattern"] == "/prime/.*articleshow" and home["category_from_path"] is True
    assert [source["name"] for source in dash["sources"] if source["group"] == "ET Prime"] == [
        "ET Prime — Home", "ET Prime — Google News"]
    feeds = {source["name"]: source for source in dash["sources"] if source["type"] == "rss"}
    assert feeds["ET Prime — Google News"]["url"] == (
        "https://news.google.com/rss/search?q=site:economictimes.indiatimes.com/prime+when:7d&hl=en-IN&gl=IN&ceid=IN:en")
    assert feeds["ET Prime — Google News"]["group"] == "ET Prime"
    mint = [(source["url"], source["category"], source["group"]) for source in feeds.values() if source["group"] == "Mint"]
    assert mint == [("https://www.livemint.com/rss/companies", "Companies", "Mint"),
                    ("https://www.livemint.com/rss/markets", "Markets", "Mint"),
                    ("https://www.livemint.com/rss/money", "Money", "Mint")]
    assert fn.empty_dashboard("et-prime", dash, real_cfg)["groups"] == ["ET Prime", "Mint"]


@pytest.mark.parametrize("section", ET_SECTIONS)
def test_links_that_carry_a_section_are_still_labelled(real_cfg, section):
    """The section pages are no longer read, but a link from the home page may still name its section."""
    home = real_cfg["dashboards"]["et-prime"]["sources"][0]
    link = f"https://economictimes.indiatimes.com/prime/{section}/a-made-up-slug/primearticleshow/126000100.cms"
    raw = [{"title": "Example Corp story that names its section in the link", "link": link}]
    item = fn.normalise_items(raw, home, real_cfg, NOW)[0]
    assert item["category"] == fn.category_from_path(link) and item["category"]
    assert item["category"][0].isupper() and "-" not in item["category"]


def test_sources_json_website_news_dashboard_lists_every_feed(real_cfg):
    sources = real_cfg["dashboards"]["website-news"]["sources"]
    assert [(source["name"], source["group"], source["type"], source["url"]) for source in sources] == [
        ("The CapTable", "The CapTable", "rss",
         "https://news.google.com/rss/search?q=site:the-captable.com+when:7d&hl=en-IN&gl=IN&ceid=IN:en"),
        ("YourStory", "YourStory", "rss", "https://yourstory.com/feed"),
        ("StartupTalky", "StartupTalky", "rss", "https://startuptalky.com/rss/"),
        ("Entrackr", "Entrackr", "rss",
         "https://news.google.com/rss/search?q=site:entrackr.com+when:2d&hl=en-IN&gl=IN&ceid=IN:en"),
        ("TechCrunch", "TechCrunch", "rss", "https://techcrunch.com/feed/"),
    ]


def test_sources_json_keyword_lists_are_clean_and_not_too_broad(real_cfg):
    lists = dict(real_cfg["topics"])
    lists.update({f"signal {name}": rule["keywords"] for name, rule in real_cfg["valuation_signals"].items()})
    for name, keywords in lists.items():
        assert len(keywords) >= 15, f"{name} has too few keywords to be useful"
        lowered = [keyword.lower() for keyword in keywords]
        assert all(keyword == keyword.strip() and keyword for keyword in keywords), name
        assert len(lowered) == len(set(lowered)), f"{name} repeats a keyword"
        assert not set(lowered) & TOO_BROAD, f"{name} uses a keyword that would tag almost everything"
        for keyword in keywords:
            fn._kw_pattern(keyword)                         # every keyword must compile


@pytest.mark.parametrize("title, expected_topics", [
    ("NCLT admits insolvency plea against Example Airlines; resolution professional appointed", ["Insolvency / IBC"]),
    ("GST Council may ease input tax credit rules for Example Textiles", ["GST"]),
    ("CBDT extends ITR filing deadline, says Sample Advisors", ["Income tax"]),
    ("MCA asks Registrar of Companies to inspect Demo Realty", ["MCA / ROC"]),
    ("Example Insurance files DRHP with SEBI for its IPO", ["SEBI / capital markets"]),
    ("RBI holds repo rate; Sample Bank NPAs fall", ["RBI / banking"]),
    ("NFRA pulls up the auditor of Sample Housing", ["Audit / accounting"]),
    ("Example Corp to acquire Sample Foods at a rich valuation", ["Valuation / M&A"]),
    ("Union Budget wishlist: Sample Chamber seeks a cut in customs duty", ["Budget / policy"]),
])
def test_real_keywords_tag_typical_headlines(real_cfg, title, expected_topics):
    assert fn.tag_topics(title, "", real_cfg["topics"]) == expected_topics


@pytest.mark.parametrize("title", [
    "ITC Ltd launches a sample biscuit brand in Example City",          # ITC the company is not "input tax credit"
    "TCS wins a large sample contract from Example Airlines",           # TCS the company is not a tax
    "A hippo named Example escapes from Sample Zoo",                    # "ipo" inside another word
    "Example Bank opens a sample branch in Demo Town",                  # a bare "bank" tags nothing
    "Sample Stream raises prices again for its premium plan",           # "raises" alone is not funding
    "Example Corp signs a deal with Sample Ltd to supply test widgets", # a bare "deal" tags nothing
    "Demo Devices unveils a thinner, lighter test phone",
    "Placeholder Motors accounting for 40% of sample scooter sales",    # "accounting for" is not accounting
    "The AIs are coming, says Example Labs founder",
])
def test_real_keywords_leave_ordinary_headlines_untagged(real_cfg, title):
    assert fn.tag_topics(title, "", real_cfg["topics"]) == []
    assert fn.score_valuation(title, "", real_cfg["valuation_signals"]) == (0, [])


@pytest.mark.parametrize("title, expected", [
    ("Example Corp to acquire 51% stake in Sample Foods for ₹2,300 crore", (3, ["M&A"])),
    ("Demo Fintech raises $120 million in Series D at $1.4 billion valuation, turns unicorn", (5, ["Valuation", "Funding"])),
    ("Placeholder Motors' EV unit files DRHP for ₹3,000 crore IPO", (2, ["IPO"])),
    ("Example Steel board approves ₹1,500 crore buyback and special dividend", (2, ["Buyback & payout"])),
    ("Sample Bank Q3 results: net profit rises 18%", (2, ["Results"])),
    ("RBI holds repo rate at 5.25%, says Sample Securities", (1, ["Rates & macro"])),
    ("Sample Airlines defaults on lease payments; lessors move NCLT", (2, ["Distress"])),
    ("Moody’s revises Placeholder Power outlook to negative", (2, ["Ratings"])),
    ("SEBI proposes new disclosure norms for Example Exchange members", (2, ["Rules"])),
    ("Private equity firms circle Example Hospitals", (2, ["PE / VC"])),
    ("TCS announces ₹17,000 crore buyback, says Example Wire", (2, ["Buyback & payout"])),
])
def test_real_valuation_keywords_score_typical_headlines(real_cfg, title, expected):
    assert fn.score_valuation(title, "", real_cfg["valuation_signals"]) == expected


def _real_source(cfg: dict, name: str) -> dict:
    return next(source for dash in cfg["dashboards"].values() for source in dash["sources"] if source["name"] == name)


def _kept_by(cfg: dict, name: str, google_titles: list[str]) -> list[str]:
    """Run headlines, as the feed of the real source ``name`` gives them, through the real rules."""
    source = _real_source(cfg, name)
    google = fn.is_google_news(source["url"])
    raw = [{"title": title, "published": "Tue, 29 Dec 2026 04:00:00 GMT",
            "link": GOOGLE_LINK.format(n) if google else f"https://startuptalky.com/sample-story-{n}/"}
           for n, title in enumerate(google_titles)]
    return [item["title"] for item in fn.normalise_items(raw, source, cfg, NOW)]


def test_the_three_google_news_sources_have_headline_rules(real_cfg):
    searches = [source for dash in real_cfg["dashboards"].values() for source in dash["sources"]
                if fn.is_google_news(source["url"])]
    assert [source["name"] for source in searches] == ["ET Prime — Google News", "The CapTable", "Entrackr"]
    assert all(source["min_title_words"] == 3 for source in searches)
    assert "exclude_title_pattern" in searches[0]


def test_real_non_articles_from_the_et_prime_search_are_dropped(real_cfg):
    # Word for word what the search returned in the first refresh: two pages that are not articles.
    kept = _kept_by(real_cfg, "ET Prime — Google News", [
        "Prime Focus News - Prime Focus Announcement, Latest News on Prime Focus - The Economic Times",
        "Prime Property Share Price Today, Prime Property Stock Price Live NSE/BSE Updates - The Economic Times",
        CUMMINS_CUT + " - The Economic Times",
        "Why Example Corp's latest news on tariffs matters less than its share price - The Economic Times",
        "The Sample question - The Economic Times",
    ])
    assert kept == [CUMMINS_CUT, "Why Example Corp's latest news on tariffs matters less than its share price",
                    "The Sample question"]


def test_bare_company_names_from_the_entrackr_search_are_dropped(real_cfg):
    kept = _kept_by(real_cfg, "Entrackr", [
        "MTAP Technologies - Entrackr",                         # real: a page that is only a company name
        "KleeNest - Entrackr",                                  # real, same kind
        "FarEye files DRHP for OFS-only IPO; Microsoft, Elevation and DHL among sellers - Entrackr",
        "Exclusive: MoveInSync to acquire MTAP Technologies, plans public company conversion - Entrackr",
        "Homecare startup KleeNest raises $2.4 Mn led by Sharrp Ventures - Entrackr",
        "Olyv reports Rs 500 Cr income in FY26; profits tripples - Entrackr",
        "Example turns profitable - Entrackr",                  # three words is already a headline
    ])
    assert kept == [
        "FarEye files DRHP for OFS-only IPO; Microsoft, Elevation and DHL among sellers",
        "Exclusive: MoveInSync to acquire MTAP Technologies, plans public company conversion",
        "Homecare startup KleeNest raises $2.4 Mn led by Sharrp Ventures",
        "Olyv reports Rs 500 Cr income in FY26; profits tripples",
        "Example turns profitable",
    ]
    assert _kept_by(real_cfg, "The CapTable", ["The CapTable - The CapTable", "Premium - The CapTable",
                                               "What backing 65 startups taught Shanti Mohan about angel investing - The CapTable"]
                    ) == ["What backing 65 startups taught Shanti Mohan about angel investing"]


def test_startuptalky_evergreen_lists_and_guides_are_dropped_and_its_stories_kept(real_cfg):
    evergreen = [                                               # real titles from the first refresh
        "Indian Startups Funding and Investors Data for 2026 (Updated Weekly)",
        "US Funding and Investors Data for 2026 (Updated Weekly)",
        "10 Best AI Tools for Technical SEO in 2026",
        "Top 10 URL Shorteners | Benefits of Using URL Shortener",
        "How to Start a Profitable Tea Stall Business in India: Step-by-Step Guide to Earn ₹1,000/Day",
    ]
    stories = [                                                 # real news stories and founder interviews
        "Defence-Tech Startup UNMANND Raises $5 Million to Take FURY Towards Deployment",
        "Nikhil Kamath Thinks Trust Could Be the Next Moat in E-commerce. Is India Ready?",
        "HOCCO secures ₹460 crore investment from Sofina to expand its national footprint and strengthen "
        "manufacturing infrastructure",
        "How Avneet Singh Is Building Medusa Beverages in India's Complex Beer Market",
        "Manish Khemmka on India's Steel Boom: Market Challenges, Growth Drivers & What Lies Ahead",
        "Rajeev Agrawal on Transforming Retail Payments and the Future of Offline Shopping",
        "From Reward Points to Customer Relationships: Deepak Tomar on Novus Loyalty's Vision",
        "Agnishwar Jayaprakash on How Garuda Aerospace Is Shaping India's Drone Revolution",
        "Ashish Pandey on Building an Organised Retail Network Without Franchise Fees",
    ]
    assert _kept_by(real_cfg, "StartupTalky", evergreen + stories) == stories
    # Made-up headlines of the same kinds, and near misses that must stay.
    assert _kept_by(real_cfg, "StartupTalky", [
        "Best 7 sample tools for example founders", "25 Top Example Startups to Watch",
        "How To Register a Sample Company in Example City", "Sample State Startup Data (Updated Monthly)",
        "Example Corp tops 10 million sample users", "How Example Corp became the top sample brand",
        "Sample Bank shows how to win back example customers",
    ]) == ["Example Corp tops 10 million sample users", "How Example Corp became the top sample brand",
           "Sample Bank shows how to win back example customers"]


@pytest.mark.parametrize("title, summary, topics, desk", [
    # Real headlines (and the telling part of their summaries) from the first refresh.
    # The day's biggest deal was missing from the valuation desk:
    ("SMBC to raise Yes Bank stake above 51% — why Japan’s biggest banks are eyeing Indian lenders",
     "Sumitomo Mitsui Banking Corporation plans to raise its stake in Yes Bank from 24.99% to 51% through a deal "
     "valued at more than 1.3 trillion yen, including an open offer for minority shareholders. The acquisition "
     "would make Yes Bank a subsidiary.",
     ["SEBI / capital markets", "Valuation / M&A"], (4, ["M&A", "Valuation"])),
    ("Saudi Prince Alwaleed’s Kingdom Holding sells $2 billion in global stocks, trims stakes in Meta, Uber, Citigroup",
     "The divestments are part of its strategy to reshape its portfolio.", ["Valuation / M&A"], (3, ["M&A"])),
    ("Tata Group's 2026 roller coaster: ₹3 lakh crore market-cap loss, TCS selloff and 10 defining events | Experts decode",
     "", ["Valuation / M&A"], (3, ["Valuation"])),
    ("Platinum Equity eyes controlling stake in DifGen Pharma in $175 mn deal", "", ["Valuation / M&A"], (3, ["M&A"])),
    # Staff "buyouts" are not a takeover, and a "brand audit" or "website audits" are not an audit:
    ("IBM’s relocation-or-exit move, Microsoft’s voluntary buyouts: What December 31 means for employees", "", [], (0, [])),
    ("Mint Explainer: Who is responsible for the Himalayas' growing plastic problem?",
     "A waste and brand audit across more than 80 Himalayan locations found packaging linked to some of India’s "
     "biggest FMCG companies among the discarded waste.", [], (0, [])),
    ("10 Best AI Tools for Technical SEO in 2026",
     "Discover the best AI tools for technical SEO in 2026 to simplify website audits.", [], (0, [])),
    # Broker tips ("Check target price") led the desk, above every real deal:
    ("Mukul Agrawal portfolio stock up 440% in 5 years, SBI Sec bullish on Daawat rice maker, LT Foods | Check target price",
     "LT Foods shares fell 0.28% on Tuesday, despite SBI Securities’ positive outlook.", [], (0, [])),
    ("Stock to buy: Timken India shares gain 9% in a year; Can the small-cap stock gain momentum? Expert view, target price",
     "", [], (0, [])),
    # Stories in the reader's own field that carried no tag at all:
    ("‘Absolutely unwarranted’: IIFL’s Nirmal Jain slams tax notice", "", ["Income tax"], (0, [])),
    ("Proxy adviser questions independence of Sundaram Clayton board; shares slide 10%", "", ["MCA / ROC"], (0, [])),
    ("Tata Trusts to meet on 4 January after Maharashtra Charity Commissioner sets deadline to resolve disputes",
     "The conflict has stalled Tata Sons’ AGM and added to uncertainty.", ["MCA / ROC"], (0, [])),
    ("India-EU trade deal: Unexpected products that show where the real opportunity lies", "", ["Budget / policy"], (0, [])),
    ("How Sebi plans to overhaul governance architecture of exchanges, clearing houses", "",
     ["SEBI / capital markets"], (2, ["Rules"])),
    # Results headlines without a quarter or a year in them:
    ("The deeper data points behind PhonePe's first profit", "", [], (2, ["Results"])),
    ("Fast&Up parent Fullife crosses Rs 400 Cr in total income; spends Rs 150 Cr on ads", "", [], (2, ["Results"])),
    ("Olyv reports Rs 500 Cr income in FY26; profits tripples", "", [], (2, ["Results"])),
    # Kept on purpose (the reviewers' wider cuts would have lost them):
    ("Policies put electronics sector in top gear in 2026, exports to cross $60B by end of FY27", "", [], (2, ["Results"])),
    ("US markets today: Meta shares fall continues in pre-market session; Facebook parent doubles AI investment "
     "opting layoffs", "", [], (2, ["Distress"])),
])
def test_real_keywords_on_headlines_from_the_first_refresh(real_cfg, title, summary, topics, desk):
    assert fn.tag_topics(title, summary, real_cfg["topics"]) == topics
    assert fn.score_valuation(title, summary, real_cfg["valuation_signals"]) == desk


@pytest.mark.parametrize("title, topics, desk", [
    # Made-up headlines that mark the edges of the keyword edits.
    ("KKR nears $2 billion Sample Healthium buyout", ["Valuation / M&A"], (5, ["M&A", "PE / VC"])),
    ("PE buyouts hit a record in 2026, says Example Research", ["Valuation / M&A"], (3, ["M&A"])),
    ("Example Fund raises its stake in Sample Bank to 9.9%", ["Valuation / M&A"], (3, ["M&A"])),
    ("What is at stake for India in the sample trade talks", [], (0, [])),
    ("Example Telecom raises the stakes in the sample price war", [], (0, [])),
    ("Govt to stake claim on Example Telecom's spectrum dues", [], (0, [])),
    ("RBI orders audit at Example Bank over derivative losses", ["RBI / banking", "Audit / accounting"], (0, [])),
    ("Example Bank audit flags ₹2,000 crore discrepancy", ["Audit / accounting"], (0, [])),
    ("Independent audit finds no wrongdoing at Sample Finance", ["Audit / accounting"], (0, [])),
    ("Forensic audit of Demo Realty's books ordered", ["Audit / accounting"], (0, [])),
    ("Govt orders safety checks and a cabin audit across Example Air's fleet", [], (0, [])),
    ("Example Edtech lays off 500 employees", [], (2, ["Distress"])),
    ("Sample Securities keeps its buy rating on Example Motors", [], (0, [])),
    ("CRISIL revises Sample Power's outlook; stable outlook retained on Example Steel", [], (2, ["Ratings"])),
    ("Sample SaaS crosses Rs 1,000 Cr scale in FY26, slashes losses by 60%", [], (2, ["Results"])),
    ("The 50-30-20 rule to manage your sample salary", [], (0, [])),
    ("7 golden rules for first-time example investors", [], (0, [])),
    ("Example Motors gets ₹1,200 crore GST tax demand", ["GST", "Income tax"], (0, [])),
    ("Example Corp announces the date of its AGM", ["MCA / ROC"], (0, [])),
])
def test_real_keyword_edits_keep_their_limits(real_cfg, title, topics, desk):
    assert fn.tag_topics(title, "", real_cfg["topics"]) == topics
    assert fn.score_valuation(title, "", real_cfg["valuation_signals"]) == desk


def test_validate_config_accepts_and_checks_the_new_settings():
    def config(**dash_changes) -> dict:
        source = {"name": "Feed", "type": "rss", "url": "https://a.example.com/rss", "group": "A"}
        source.update(dash_changes.pop("source", {}))
        dash = {"title": "Alpha", "sources": [source]}
        dash.update(dash_changes)
        return {"topics": {"GST": ["GST"]}, "valuation_signals": {}, "dashboards": {"alpha": dash}}

    good = config(max_items_per_group=420, source={"exclude_title_pattern": r"share price today|^top \d+", "min_title_words": 3})
    assert fn.validate_config(good) == []
    for bad_value in (0, -1, "420", 1.5, True, None):
        assert "max_items_per_group" in "\n".join(fn.validate_config(config(max_items_per_group=bad_value)))
        assert "min_title_words" in "\n".join(fn.validate_config(config(source={"min_title_words": bad_value})))
    for bad_pattern in ("(unclosed", "", "   ", 7, None, ["a"]):
        problems = fn.validate_config(config(source={"exclude_title_pattern": bad_pattern}))
        assert len(problems) == 1 and "exclude_title_pattern" in problems[0] and "'Feed'" in problems[0]


def test_validate_config_explains_problems_in_plain_words():
    broken = {
        "retention_days": 0,
        "topics": {"GST": []},
        "valuation_signals": {"M&A": {"weight": "3", "keywords": ["merger"]}},
        "dashboards": {
            "Bad Key": {"title": "", "stale_id": {"pattern": "(", "window": 10}, "sources": [
                {"name": "Same", "type": "rss", "url": "https://a.example.com/rss", "group": "A"},
                {"name": "Same", "type": "xml", "url": "http://b.example.com/rss", "group": "",
                 "link_pattern": "(unclosed", "max_items_per_fetch": 0, "category_from_path": "yes"},
            ]},
            "empty": {"title": "Empty", "sources": []},
        },
    }
    text = "\n".join(fn.validate_config(broken))
    for expected in ("retention_days", "topic 'GST'", "weight must be a whole number", "file name",
                     "needs a \"title\"", "stale_id", "used twice", "\"rss\" or \"html\"",
                     "must start with https://", "needs a \"group\"", "link_pattern", "max_items_per_fetch",
                     "category_from_path", "'empty': needs a non-empty"):
        assert expected in text, expected
    assert fn.validate_config({"topics": {}, "valuation_signals": {}}) == ["dashboards: at least one dashboard is needed"]


def test_shipped_data_files_follow_the_contract(real_cfg):
    """The files start EMPTY and are later filled by the scheduled refresh; both must be valid."""
    for key in real_cfg["dashboards"]:
        path = ROOT / "data" / f"{key}.json"
        assert path.exists(), f"{path} is missing (run: python3 scripts/fetch_news.py --init-empty)"
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
        assert list(data) == TOP_KEYS
        assert data["key"] == key and text.endswith("\n")
        assert isinstance(data["items"], list) and isinstance(data["sources"], list)
        assert all(list(item) == ITEM_KEYS for item in data["items"])
        assert all(list(status) == SOURCE_KEYS for status in data["sources"])
        if data["generated_at"] is None:
            assert data["items"] == [] and data["sources"] == []
