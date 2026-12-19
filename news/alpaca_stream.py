# Licensed to ParallaxTech Ltd under one or more contributor licence
# agreements. See the NOTICE file distributed with this work for additional
# information regarding copyright ownership.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""
news/alpaca_stream.py
─────────────────────
Real-time news PUSHED over Alpaca's WebSocket (v22.3), alongside the Massive
REST poll.

Why: the poll is our latency. Measured over 30 days of regular-hours articles,
Benzinga's timestamp → our verdict was p50 7.2s / p90 11.2s, and roughly 5s of
that is waiting for the next 10-second poll. A push connection delivers each
item the moment the vendor has it, so that wait disappears.

What it is NOT: a new source of stories. Alpaca's stream carries Benzinga plus
other providers (fiscal.ai, moomoo, …). Only `source == "benzinga"` items are
kept — the same newsroom the classifier, its filters and every measurement in
this repo were built on. Widening the input is a strategy change (and the
strategy has no measurable edge — docs/RESULTS.md); this is a delivery change.

How it fits:
  * A daemon thread holds the connection: connect → auth → subscribe to `*`,
    then read. Every failure is retried with backoff; the thread never exits on
    its own. Nothing here can block or break the news cycle.
  * Each Benzinga item is converted to the Massive article shape (the dict
    `news/fetcher.py` already consumes) and kept in a short-lived buffer.
    `fetch_all_news()` merges the buffer with its REST results — REST wins when
    both carry an article — and the fetcher's cross-source dedup means one
    story is scored once, whichever feed delivered it first.
  * `on_article` (wired by main.py) asks the scheduler to run the news cycle
    NOW instead of at the next 10-second tick.
  * Arrival times are recorded per source in `news_arrivals`, so whether the
    push is actually earlier is MEASURED (`python -m analysis.news_latency`),
    not assumed. Speed claims on vendor pages are marketing until timed.

Failure policy: the REST poll is untouched and keeps running, so a dead stream
costs latency, never coverage. Its events are therefore WARNINGS, not critical:
  * `alpaca_news_unavailable` — the server refused our credentials or plan
    (402 / 409 / 410, or HTTP 401/403 at the handshake). Needs a human; retried
    every 30 minutes.
  * `alpaca_news_down` — not streaming for 10 minutes for any other reason.

Inert unless ALPACA_API_KEY and ALPACA_API_SECRET are both set.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Callable

from config.settings import cfg

logger = logging.getLogger(__name__)

# The auth frame carries the API secret. websockets logs every frame, and the
# handshake headers, at DEBUG — so its loggers are pinned at WARNING whatever
# the root level is, and the connection gets its own quiet logger too.
logging.getLogger("websockets").setLevel(logging.WARNING)
_WS_LOGGER = logging.getLogger("news.alpaca_stream.ws")
_WS_LOGGER.setLevel(logging.WARNING)

SOURCE_ALPACA = "alpaca_ws"
SOURCE_MASSIVE = "massive_rest"

# ── Timing ────────────────────────────────────────────────────────────────────
_HANDSHAKE_TIMEOUT_SECONDS = 15.0   # Alpaca drops an unauthenticated client at 10s
_RECV_SLICE_SECONDS = 5.0           # read in slices so flushes/alerts/stop run
_BACKOFF_INITIAL_SECONDS = 1.0
_BACKOFF_MAX_SECONDS = 60.0
_STABLE_SESSION_SECONDS = 60.0      # a session this long resets the backoff
_CONNECTION_LIMIT_RETRY_SECONDS = 30.0
_REJECTED_RETRY_SECONDS = 1800.0    # credentials/plan refused: a human must act
_DOWN_ALERT_SECONDS = 600.0
_FLUSH_INTERVAL_SECONDS = 30.0
_STATS_INTERVAL_SECONDS = 3600.0

# 402 auth failed · 409 insufficient subscription · 410 invalid subscribe action
# for this feed. Each is a property of the account, not of the moment.
_REJECTED_CODES = {402, 409, 410}
_CONNECTION_LIMIT_CODE = 406
_REJECTED_HTTP = -1          # sentinel: HTTP 401/403 at the handshake

# ── Buffer limits ─────────────────────────────────────────────────────────────
_BUFFER_MAX_ITEMS = 2000
_BUFFER_MAX_AGE_SECONDS = 900.0
_ARRIVALS_MAX_PENDING = 5000

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"\s+")


class StreamError(Exception):
    """An error the server reported in-band, or a failed handshake step."""

    def __init__(self, code: int | None, msg: str):
        super().__init__(f"{code}: {msg}" if code is not None else msg)
        self.code = code
        self.msg = msg


# ── Message → article ────────────────────────────────────────────────────────

def _plain_text(value) -> str:
    if not isinstance(value, str):
        return ""
    return _SPACE_RE.sub(" ", _TAG_RE.sub(" ", value)).strip()


def to_article(msg) -> dict | None:
    """
    Convert one Alpaca news message into the Massive/Benzinga article shape.

    Returns None for anything that is not a usable Benzinga news item: control
    messages, other providers, items with no id or headline, or a payload that
    is not a dict at all. Hostile input must never raise — one bad frame cannot
    be allowed to take the connection down.
    """
    if not isinstance(msg, dict) or msg.get("T") != "n":
        return None
    source = msg.get("source")
    if not isinstance(source, str) or source.strip().lower() != "benzinga":
        return None
    raw_id = msg.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)) or str(raw_id).strip() == "":
        return None
    headline = msg.get("headline")
    if not isinstance(headline, str) or not headline.strip():
        return None
    symbols = msg.get("symbols")
    tickers = [s for s in symbols if isinstance(s, str) and s] if isinstance(symbols, list) else []
    body = _plain_text(msg.get("content"))
    # `summary` "may be first sentence of content, may be empty"; `content`
    # "might contain HTML". The classifier is shown a short teaser, never markup.
    teaser = _plain_text(msg.get("summary")) or body[:300]
    created = msg.get("created_at")
    url = msg.get("url")
    return {
        "benzinga_id": str(raw_id).strip(),
        "title": headline.strip(),
        "teaser": teaser,
        "body": body,
        "tickers": tickers,
        "published": created if isinstance(created, str) else "",
        "url": url if isinstance(url, str) else "",
        "_source": SOURCE_ALPACA,
    }


def _norm_url(url) -> str:
    if not isinstance(url, str) or not url.strip():
        return ""
    u = url.strip().lower().split("#", 1)[0].split("?", 1)[0].rstrip("/")
    for prefix in ("https://", "http://"):
        if u.startswith(prefix):
            u = u[len(prefix):]
    if u.startswith("www."):
        u = u[4:]
    return u


def _norm_title(title) -> str:
    if not isinstance(title, str):
        return ""
    return _SPACE_RE.sub(" ", title).strip().lower()


def match_keys(article: dict) -> set[str]:
    """
    Keys that identify the same story across the two feeds.

    The id alone is not trusted: Alpaca's docs call `id` a "News article ID"
    without saying it is Benzinga's, and the stream now mixes providers. The
    URL and the headline are what both feeds demonstrably share.
    """
    keys = set()
    aid = article.get("benzinga_id")
    if aid not in (None, ""):
        keys.add(f"id:{aid}")
    url = _norm_url(article.get("url"))
    if url:
        keys.add(f"url:{url}")
    title = _norm_title(article.get("title"))
    if title:
        keys.add(f"title:{title}")
    return keys


# ── Buffer of pushed articles ────────────────────────────────────────────────

class PushBuffer:
    """
    Pushed articles, kept for the fetcher to merge. Thread-safe.

    Not drained on read: if a scoring attempt fails (Claude outage), the next
    cycle must still see the article, exactly as a REST refetch would. The
    fetcher's session dedup is what stops it being scored twice. Entries age
    out after 15 minutes, well past the fetcher's 3-minute freshness window.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._items: OrderedDict[str, tuple[dict, float]] = OrderedDict()

    def add(self, article: dict) -> bool:
        """Store an article; False if this id is already held (first copy wins)."""
        aid = article["benzinga_id"]
        now = self._clock()
        with self._lock:
            self._prune(now)
            if aid in self._items:
                return False
            self._items[aid] = (article, now)
            while len(self._items) > _BUFFER_MAX_ITEMS:
                self._items.popitem(last=False)
            return True

    def recent(self, max_age_seconds: float) -> list[dict]:
        now = self._clock()
        with self._lock:
            self._prune(now)
            return [dict(a) for a, t in self._items.values() if now - t <= max_age_seconds]

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def _prune(self, now: float) -> None:
        while self._items:
            _, (_, t) = next(iter(self._items.items()))
            if now - t <= _BUFFER_MAX_AGE_SECONDS:
                break
            self._items.popitem(last=False)


# ── Arrival log (the measurement) ────────────────────────────────────────────

class ArrivalLog:
    """
    First time each source delivered each article. Thread-safe.

    Rows are buffered in memory and written in batches by the stream thread, so
    neither the news cycle nor the socket reader waits on the database. The
    pending list is bounded: if the database is unreachable for a long time the
    oldest rows are dropped rather than growing without limit.
    """

    def __init__(self, wall: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self._wall = wall
        self._lock = threading.Lock()
        self._day = None
        self._seen: set[tuple[str, str]] = set()
        self._pending: list[dict] = []

    def note(self, source: str, articles) -> int:
        """Record first sightings; returns how many were new."""
        now = self._wall()
        added = 0
        with self._lock:
            if self._day != now.date():
                self._day = now.date()
                self._seen = set()
            for a in articles:
                if not isinstance(a, dict):
                    continue
                aid = str(a.get("benzinga_id") or "").strip()
                if not aid or (source, aid) in self._seen:
                    continue
                self._seen.add((source, aid))
                self._pending.append({
                    "article_id": aid,
                    "source": source,
                    "url": (a.get("url") or None) if isinstance(a.get("url"), str) else None,
                    "title": (a.get("title") or "")[:300] if isinstance(a.get("title"), str) else None,
                    "published_at": _parse_ts(a.get("published")),
                    "received_at": now,
                })
                added += 1
            overflow = len(self._pending) - _ARRIVALS_MAX_PENDING
            if overflow > 0:
                del self._pending[:overflow]
        return added

    def drain(self) -> list[dict]:
        with self._lock:
            rows, self._pending = self._pending, []
        return rows

    def requeue(self, rows: list[dict]) -> None:
        """Put rows back after a failed write (bounded like note())."""
        if not rows:
            return
        with self._lock:
            self._pending = rows + self._pending
            overflow = len(self._pending) - _ARRIVALS_MAX_PENDING
            if overflow > 0:
                del self._pending[:overflow]

    def reset(self) -> None:
        with self._lock:
            self._day = None
            self._seen = set()
            self._pending = []


def _parse_ts(value) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


# ── The connection ───────────────────────────────────────────────────────────

def _default_connect(url: str, **kwargs):
    from websockets.sync.client import connect
    return connect(url, **kwargs)


def _http_status(exc: Exception) -> int | None:
    """HTTP status of a rejected handshake (websockets.InvalidStatus), if any."""
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    return status if isinstance(status, int) else None


class AlpacaNewsStream:
    """
    One background thread that keeps a news WebSocket open for the life of the
    process. Every collaborator is injectable so the protocol, the backoff and
    the alerting can be tested without a network.
    """

    def __init__(self, key: str, secret: str, url: str, *,
                 buffer: PushBuffer, arrivals: ArrivalLog,
                 on_article: Callable[[dict], None] | None = None,
                 connect: Callable = _default_connect,
                 clock: Callable[[], float] = time.monotonic,
                 save_arrivals: Callable[[list[dict]], int] | None = None,
                 record_event: Callable[[str, str], None] | None = None,
                 sleep: Callable[[float], object] | None = None):
        self._key = key
        self._secret = secret
        self._url = url
        self._buffer = buffer
        self._arrivals = arrivals
        self._on_article = on_article
        self._connect = connect
        self._clock = clock
        self._save_arrivals = save_arrivals
        self._record_event = record_event
        self._stop = threading.Event()
        self._sleep = sleep if sleep is not None else self._stop.wait
        self._thread: threading.Thread | None = None

        self.streaming = False
        self._down_since: float | None = clock()
        self._down_alerted = False
        self._last_flush = clock()
        self._last_stats = clock()
        self._stats = {"benzinga": 0, "other": 0, "duplicates": 0}

    # ── lifecycle ────────────────────────────────────────────────────────────
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="alpaca-news", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)

    # ── main loop ────────────────────────────────────────────────────────────
    def _run(self) -> None:
        backoff = _BACKOFF_INITIAL_SECONDS
        while not self._stop.is_set():
            started = self._clock()
            code: int | None = None
            rejected: str | None = None
            what = ""
            try:
                self._session()
                if self._stop.is_set():
                    break
                what = "ended"
            except StreamError as exc:
                code = exc.code
                what = f"error ({exc})"
                if code in _REJECTED_CODES:
                    rejected = f"server error {code}: {exc.msg}"
            except Exception as exc:  # network, handshake, anything
                status = _http_status(exc)
                what = f"dropped ({type(exc).__name__}: {exc})"
                if status in (401, 403):
                    code = _REJECTED_HTTP
                    rejected = f"handshake refused with HTTP {status}"
            finally:
                self._mark_down()

            # A healthy session earns a fresh start: the drop that ends an
            # hour-long connection is a new incident, not the next in a series.
            if self._clock() - started >= _STABLE_SESSION_SECONDS:
                backoff = _BACKOFF_INITIAL_SECONDS
            delay = self._delay_for(code, backoff)
            if rejected is not None:
                self._rejected(rejected)
            else:
                logger.warning("Alpaca news stream %s — reconnecting in %.0fs", what, delay)
            if delay == backoff:
                backoff = min(backoff * 2, _BACKOFF_MAX_SECONDS)
            self._wait(delay)
        self._flush(force=True)

    @staticmethod
    def _delay_for(code: int | None, backoff: float) -> float:
        if code in _REJECTED_CODES or code == _REJECTED_HTTP:
            return _REJECTED_RETRY_SECONDS
        if code == _CONNECTION_LIMIT_CODE:
            # Another client holds the account's single connection — commonly
            # the previous process during a deploy restart. It frees itself.
            return max(_CONNECTION_LIMIT_RETRY_SECONDS, backoff)
        return backoff

    def _rejected(self, detail: str) -> None:
        logger.error(
            "Alpaca news stream REFUSED (%s) — check ALPACA_API_KEY / "
            "ALPACA_API_SECRET and that the account's data plan includes news. "
            "The Massive poll is unaffected; retrying in %.0f min.",
            detail, _REJECTED_RETRY_SECONDS / 60,
        )
        self._event("alpaca_news_unavailable", detail)

    def _session(self) -> None:
        """One connection, from handshake until it ends. Raises on any failure."""
        with self._connect(
            self._url,
            open_timeout=_HANDSHAKE_TIMEOUT_SECONDS,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_size=2 ** 22,
            logger=_WS_LOGGER,
        ) as ws:
            self._await(ws, lambda m: m.get("T") == "success" and m.get("msg") == "connected",
                        "connected")
            ws.send(json.dumps({"action": "auth", "key": self._key, "secret": self._secret}))
            self._await(ws, lambda m: m.get("T") == "success" and m.get("msg") == "authenticated",
                        "authenticated")
            ws.send(json.dumps({"action": "subscribe", "news": ["*"]}))
            self._await(ws, lambda m: m.get("T") == "subscription"
                        and "*" in (m.get("news") or []), "subscription")
            self._mark_up()

            while not self._stop.is_set():
                try:
                    raw = ws.recv(timeout=_RECV_SLICE_SECONDS)
                except TimeoutError:
                    self._housekeeping()
                    continue
                for msg in self._decode(raw):
                    if msg.get("T") == "error":
                        raise StreamError(msg.get("code"), str(msg.get("msg", "")))
                    if msg.get("T") == "n":
                        self._handle_news(msg)
                self._housekeeping()

    def _await(self, ws, want: Callable[[dict], bool], step: str) -> None:
        deadline = self._clock() + _HANDSHAKE_TIMEOUT_SECONDS
        while True:
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise StreamError(None, f"handshake timed out waiting for '{step}'")
            try:
                raw = ws.recv(timeout=remaining)
            except TimeoutError:
                raise StreamError(None, f"handshake timed out waiting for '{step}'") from None
            for msg in self._decode(raw):
                if msg.get("T") == "error":
                    raise StreamError(msg.get("code"), str(msg.get("msg", "")))
                if want(msg):
                    return

    @staticmethod
    def _decode(raw) -> list[dict]:
        if isinstance(raw, (bytes, bytearray)):
            try:
                raw = raw.decode("utf-8")
            except UnicodeDecodeError:
                return []
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            logger.debug("Alpaca news: undecodable frame ignored")
            return []
        if isinstance(data, dict):
            data = [data]
        if not isinstance(data, list):
            return []
        return [m for m in data if isinstance(m, dict)]

    def _handle_news(self, msg: dict) -> None:
        article = to_article(msg)
        if article is None:
            self._stats["other"] += 1
            return
        self._stats["benzinga"] += 1
        self._arrivals.note(SOURCE_ALPACA, [article])
        if not self._buffer.add(article):
            self._stats["duplicates"] += 1     # an update re-sent under the same id
            return
        logger.info("Alpaca push: [%s] %s", ",".join(article["tickers"][:4]) or "-",
                    article["title"][:90])
        if self._on_article is not None:
            try:
                self._on_article(article)
            except Exception as exc:
                logger.debug("on_article callback failed: %s", exc)

    # ── state, alerting, flushing ────────────────────────────────────────────
    def _mark_up(self) -> None:
        if self._down_since is not None and self._down_alerted:
            logger.info("Alpaca news stream recovered after %.0fs",
                        self._clock() - self._down_since)
        else:
            logger.info("Alpaca news stream connected — subscribed to all news")
        self.streaming = True
        self._down_since = None
        self._down_alerted = False

    def _mark_down(self) -> None:
        self.streaming = False
        if self._down_since is None:
            self._down_since = self._clock()

    def _check_down(self) -> None:
        if self._down_since is None or self._down_alerted:
            return
        down_for = self._clock() - self._down_since
        if down_for >= _DOWN_ALERT_SECONDS:
            self._down_alerted = True
            logger.error("Alpaca news stream has not been streaming for %.0f min — "
                         "news still arrives via the Massive poll, just later.",
                         down_for / 60)
            self._event("alpaca_news_down", f"not streaming for {down_for / 60:.0f} min")

    def _housekeeping(self) -> None:
        self._flush()
        self._check_down()
        now = self._clock()
        if now - self._last_stats >= _STATS_INTERVAL_SECONDS:
            s = self._stats
            logger.info("Alpaca news, last hour: %d Benzinga item(s) (%d re-sent), "
                        "%d from other providers ignored",
                        s["benzinga"], s["duplicates"], s["other"])
            self._stats = {"benzinga": 0, "other": 0, "duplicates": 0}
            self._last_stats = now

    def _flush(self, force: bool = False) -> None:
        now = self._clock()
        if not force and now - self._last_flush < _FLUSH_INTERVAL_SECONDS:
            return
        self._last_flush = now
        rows = self._arrivals.drain()
        if not rows or self._save_arrivals is None:
            return
        try:
            self._save_arrivals(rows)
        except Exception as exc:
            logger.debug("Could not save news arrivals (%d rows): %s", len(rows), exc)
            self._arrivals.requeue(rows)

    def _event(self, event_type: str, detail: str) -> None:
        if self._record_event is None:
            return
        try:
            self._record_event(event_type, detail)
        except Exception as exc:
            logger.debug("Could not record %s: %s", event_type, exc)

    def _wait(self, seconds: float) -> None:
        """Sleep, but keep flushing and alerting, and wake at once on stop()."""
        end = self._clock() + seconds
        while not self._stop.is_set():
            remaining = end - self._clock()
            if remaining <= 0:
                return
            self._sleep(min(remaining, _RECV_SLICE_SECONDS))
            self._housekeeping()


# ── Module-level wiring (one stream per process) ─────────────────────────────

_buffer = PushBuffer()
_arrivals = ArrivalLog()
_stream: AlpacaNewsStream | None = None


def enabled() -> bool:
    return bool(cfg.alpaca_api_key and cfg.alpaca_api_secret)


def start(on_article: Callable[[dict], None] | None = None) -> bool:
    """Start the stream if configured. Returns True when a stream is running."""
    global _stream
    if not enabled():
        logger.info("Alpaca news stream: off (ALPACA_API_KEY / ALPACA_API_SECRET not set)")
        return False
    if not cfg.alpaca_news_url.startswith("wss://"):
        # The auth frame carries the secret; never send it over plaintext.
        logger.error("Alpaca news stream: refusing non-TLS URL %r", cfg.alpaca_news_url)
        return False
    if _stream is not None:
        return True
    from storage.database import record_system_event, save_news_arrivals
    _stream = AlpacaNewsStream(
        cfg.alpaca_api_key, cfg.alpaca_api_secret, cfg.alpaca_news_url,
        buffer=_buffer, arrivals=_arrivals, on_article=on_article,
        save_arrivals=save_news_arrivals, record_event=record_system_event,
    )
    _stream.start()
    logger.info("Alpaca news stream: starting (%s)", cfg.alpaca_news_url)
    return True


def stop() -> None:
    global _stream
    if _stream is not None:
        _stream.stop()
        _stream = None


def recent_articles(max_age_seconds: float) -> list[dict]:
    """Pushed Benzinga articles received within the window (copies)."""
    return _buffer.recent(max_age_seconds)


def note_rest_arrivals(articles) -> None:
    """Record the REST poll's first sightings — only while a stream runs, since
    the arrival table exists to compare the two."""
    if _stream is not None:
        _arrivals.note(SOURCE_MASSIVE, articles)


def reset_state() -> None:
    """Tests only: forget buffered articles and arrivals."""
    _buffer.clear()
    _arrivals.reset()
