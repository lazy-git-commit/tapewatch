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
v22.3 — real-time news pushed over Alpaca's WebSocket, alongside the poll.

The properties that matter, each tested below:
  * only Benzinga items enter the pipeline (the stream mixes providers);
  * a pushed story is scored ONCE, whichever feed delivered it first, even
    when the two feeds give it different ids — and the poll's own behaviour
    is unchanged when there is no push;
  * the stream can never take the service down: hostile frames are dropped,
    every failure reconnects with backoff, a refused key backs off for 30 min;
  * a push wakes the news cycle through the scheduler, so max_instances=1
    still holds, and a burst during a running cycle costs one extra cycle;
  * the API secret never reaches a log line.
"""

import json
import logging
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import news.alpaca_stream as al
from news.alpaca_stream import (
    AlpacaNewsStream, ArrivalLog, PushBuffer, StreamError, to_article,
)


def _now_z(offset_s: float = 0) -> str:
    t = datetime.now(timezone.utc) + timedelta(seconds=offset_s)
    return t.isoformat().replace("+00:00", "Z")


def _news(aid=101, headline="Acme Raises FY26 Guidance", source="benzinga",
          symbols=("ACME",), url=None, summary="Acme lifts its outlook.",
          content="<p>Acme <b>raised</b> guidance.</p>"):
    return {"T": "n", "id": aid, "headline": headline, "summary": summary,
            "author": "Benzinga Newsdesk", "created_at": _now_z(),
            "updated_at": _now_z(), "content": content,
            "url": url or f"https://www.benzinga.com/news/26/12/{aid}/acme",
            "symbols": list(symbols), "source": source}


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class FakeWS:
    """Scripted server. Each item is a frame (str), an Exception to raise, or
    the string "TIMEOUT"; when the script runs out, recv() raises
    ConnectionError so the session ends like a dropped socket."""

    def __init__(self, frames, clock=None, advance=0.0):
        self.frames = list(frames)
        self.sent = []
        self.clock = clock
        self.advance = advance

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def send(self, data):
        self.sent.append(json.loads(data))

    def recv(self, timeout=None):
        if self.clock is not None:
            self.clock.t += self.advance
        if not self.frames:
            raise ConnectionError("socket closed")
        f = self.frames.pop(0)
        if f == "TIMEOUT":
            raise TimeoutError()
        if isinstance(f, Exception):
            raise f
        return f


def _handshake():
    return [json.dumps([{"T": "success", "msg": "connected"}]),
            json.dumps([{"T": "success", "msg": "authenticated"}]),
            json.dumps([{"T": "subscription", "news": ["*"]}])]


def _stream(connect, clock=None, **kw):
    clock = clock or FakeClock()
    s = AlpacaNewsStream(
        "KEY-ID", "TOP-SECRET-VALUE", "wss://example.test/news",
        buffer=kw.pop("buffer", PushBuffer(clock)),
        arrivals=kw.pop("arrivals", ArrivalLog()),
        connect=connect, clock=clock, **kw,
    )
    return s, clock


# ── 1. Message conversion ────────────────────────────────────────────────────

class TestOnlyBenzingaArticlesAreKept:

    def test_benzinga_item_becomes_a_massive_shaped_article(self):
        a = to_article(_news(aid=4242, symbols=("ACME", "XYZ")))
        assert a["benzinga_id"] == "4242"
        assert a["title"] == "Acme Raises FY26 Guidance"
        assert a["tickers"] == ["ACME", "XYZ"]
        assert a["teaser"] == "Acme lifts its outlook."
        assert a["published"].endswith("Z")
        assert a["_source"] == "alpaca_ws"

    def test_markup_never_reaches_the_classifier(self):
        a = to_article(_news(summary="", content="<p>Acme <b>raised</b>\n guidance.</p>"))
        assert a["teaser"] == "Acme raised guidance."
        assert "<" not in a["body"]

    @pytest.mark.parametrize("source", ["fiscal.ai", "moomoo", "", None, 7])
    def test_other_providers_are_ignored(self, source):
        assert to_article(_news(source=source)) is None

    def test_source_match_is_case_insensitive(self):
        assert to_article(_news(source=" Benzinga ")) is not None

    @pytest.mark.parametrize("msg", [
        None, [], "n", 5,
        {"T": "success", "msg": "connected"},
        {"T": "n", "source": "benzinga", "headline": "h"},                 # no id
        {"T": "n", "source": "benzinga", "id": True, "headline": "h"},     # bool id
        {"T": "n", "source": "benzinga", "id": 1, "headline": None},
        {"T": "n", "source": "benzinga", "id": 1, "headline": "   "},
        {"T": "n", "source": "benzinga", "id": {"x": 1}, "headline": "h"},
    ])
    def test_hostile_messages_are_dropped_not_raised(self, msg):
        assert to_article(msg) is None

    def test_hostile_fields_are_sanitised(self):
        a = to_article({"T": "n", "source": "benzinga", "id": 9, "headline": "h",
                        "symbols": "ACME", "content": 5, "summary": None,
                        "created_at": 123, "url": ["x"]})
        assert a["tickers"] == []           # a bare string is not iterated as letters
        assert a["teaser"] == "" and a["body"] == ""
        assert a["published"] == "" and a["url"] == ""

    def test_non_string_symbols_are_filtered(self):
        a = to_article(_news(symbols=("ACME", None, 3, "")))
        assert a["tickers"] == ["ACME"]


# ── 2. Buffer and arrival log ────────────────────────────────────────────────

class TestPushBuffer:

    def test_first_copy_wins_and_updates_are_not_rebuffered(self):
        b = PushBuffer(FakeClock())
        assert b.add(to_article(_news(aid=1, headline="first"))) is True
        assert b.add(to_article(_news(aid=1, headline="update"))) is False
        assert [a["title"] for a in b.recent(60)] == ["first"]

    def test_window_and_expiry(self):
        clock = FakeClock()
        b = PushBuffer(clock)
        b.add(to_article(_news(aid=1)))
        clock.t += 200
        b.add(to_article(_news(aid=2)))
        assert [a["benzinga_id"] for a in b.recent(300)] == ["1", "2"]
        assert [a["benzinga_id"] for a in b.recent(100)] == ["2"]
        clock.t += al._BUFFER_MAX_AGE_SECONDS + 1
        assert b.recent(10_000) == []

    def test_bounded(self):
        b = PushBuffer(FakeClock())
        for i in range(al._BUFFER_MAX_ITEMS + 10):
            b.add(to_article(_news(aid=i)))
        assert len(b.recent(10_000)) == al._BUFFER_MAX_ITEMS

    def test_reads_are_copies(self):
        b = PushBuffer(FakeClock())
        b.add(to_article(_news(aid=1)))
        b.recent(60)[0]["title"] = "mutated"
        assert b.recent(60)[0]["title"] != "mutated"


class TestArrivalLog:

    def test_first_sighting_per_source_only(self):
        log = ArrivalLog()
        art = to_article(_news(aid=7))
        assert log.note("alpaca_ws", [art]) == 1
        assert log.note("alpaca_ws", [art]) == 0
        assert log.note("massive_rest", [{"benzinga_id": "7", "title": "t"}]) == 1
        rows = log.drain()
        assert [(r["article_id"], r["source"]) for r in rows] == [
            ("7", "alpaca_ws"), ("7", "massive_rest")]
        assert rows[0]["published_at"].tzinfo is not None
        assert log.drain() == []

    def test_daily_reset(self):
        day = [datetime(2026, 12, 18, 15, tzinfo=timezone.utc)]
        log = ArrivalLog(wall=lambda: day[0])
        log.note("alpaca_ws", [{"benzinga_id": "1"}])
        day[0] += timedelta(days=1)
        assert log.note("alpaca_ws", [{"benzinga_id": "1"}]) == 1

    def test_hostile_rows_skipped_and_pending_bounded(self, monkeypatch):
        monkeypatch.setattr(al, "_ARRIVALS_MAX_PENDING", 3)
        log = ArrivalLog()
        assert log.note("massive_rest", [None, "x", {"benzinga_id": ""}, {}]) == 0
        log.note("massive_rest", [{"benzinga_id": str(i)} for i in range(5)])
        assert [r["article_id"] for r in log.drain()] == ["2", "3", "4"]

    def test_rest_arrivals_recorded_only_while_a_stream_runs(self):
        al.note_rest_arrivals([{"benzinga_id": "1"}])
        assert al._arrivals.drain() == []
        al._stream = object()
        al.note_rest_arrivals([{"benzinga_id": "1"}])
        assert len(al._arrivals.drain()) == 1


# ── 3. The protocol ──────────────────────────────────────────────────────────

class TestHandshakeAndDelivery:

    def test_authenticates_subscribes_and_delivers(self):
        woken = []
        ws = FakeWS(_handshake() + [json.dumps([_news(aid=5), _news(aid=6, source="moomoo")])])
        s, _ = _stream(lambda url, **kw: ws, on_article=woken.append)
        with pytest.raises(ConnectionError):
            s._session()
        assert ws.sent[0] == {"action": "auth", "key": "KEY-ID", "secret": "TOP-SECRET-VALUE"}
        assert ws.sent[1] == {"action": "subscribe", "news": ["*"]}
        assert [a["benzinga_id"] for a in woken] == ["5"]          # moomoo ignored
        assert [a["benzinga_id"] for a in s._buffer.recent(60)] == ["5"]
        assert [r["source"] for r in s._arrivals.drain()] == ["alpaca_ws"]

    def test_nothing_is_sent_before_the_server_says_connected(self):
        ws = FakeWS(["TIMEOUT"])
        s, clock = _stream(lambda url, **kw: ws)
        ws.clock, ws.advance = clock, al._HANDSHAKE_TIMEOUT_SECONDS + 1
        with pytest.raises(StreamError, match="connected"):
            s._session()
        assert ws.sent == []

    def test_streaming_flag_follows_the_subscription(self):
        ws = FakeWS(_handshake())
        s, _ = _stream(lambda url, **kw: ws)
        seen = []
        orig = s._mark_up

        def spy():
            orig()
            seen.append(s.streaming)
        s._mark_up = spy
        with pytest.raises(ConnectionError):
            s._session()
        assert seen == [True]

    def test_in_band_error_during_auth_is_raised_with_its_code(self):
        ws = FakeWS([_handshake()[0], json.dumps([{"T": "error", "code": 402, "msg": "auth failed"}])])
        s, _ = _stream(lambda url, **kw: ws)
        with pytest.raises(StreamError) as e:
            s._session()
        assert e.value.code == 402

    def test_an_update_resent_under_the_same_id_wakes_nothing(self):
        woken = []
        ws = FakeWS(_handshake() + [json.dumps([_news(aid=5)]), json.dumps([_news(aid=5)])])
        s, _ = _stream(lambda url, **kw: ws, on_article=woken.append)
        with pytest.raises(ConnectionError):
            s._session()
        assert len(woken) == 1

    def test_a_failing_callback_does_not_drop_the_connection(self):
        def boom(_a):
            raise RuntimeError("scheduler gone")
        ws = FakeWS(_handshake() + [json.dumps([_news(aid=1)]), json.dumps([_news(aid=2)])])
        s, _ = _stream(lambda url, **kw: ws, on_article=boom)
        with pytest.raises(ConnectionError):       # ended by the script, not by boom
            s._session()
        assert len(s._buffer.recent(60)) == 2

    @pytest.mark.parametrize("frame", [
        b"\xff\xfe", "not json", "null", "42", json.dumps({"T": "n"}),
        json.dumps([None, 3, "x", {"T": "n", "id": 1}]),
    ])
    def test_hostile_frames_are_survived(self, frame):
        ws = FakeWS(_handshake() + [frame, json.dumps([_news(aid=9)])])
        s, _ = _stream(lambda url, **kw: ws)
        with pytest.raises(ConnectionError):
            s._session()
        assert [a["benzinga_id"] for a in s._buffer.recent(60)] == ["9"]

    def test_secret_never_reaches_a_log_line(self, caplog):
        caplog.set_level(logging.DEBUG)
        ws = FakeWS(_handshake() + [json.dumps([{"T": "error", "code": 402, "msg": "auth failed"}])])
        s, _ = _stream(lambda url, **kw: ws, record_event=lambda *a: None)
        s._wait = lambda secs: s._stop.set()
        s._run()
        assert caplog.records                     # something was logged…
        assert "TOP-SECRET-VALUE" not in caplog.text   # …and never the secret

    def test_websockets_frame_logging_is_silenced(self):
        # The EXPLICIT level, not the effective one: pytest's root logger is
        # already at WARNING, so an effective-level check passes with the pin
        # deleted. Production runs the root at INFO or lower.
        assert logging.getLogger("websockets").level == logging.WARNING
        assert al._WS_LOGGER.level == logging.WARNING

    def test_connection_uses_the_quiet_logger_and_a_ping(self):
        kwargs = {}

        def connect(url, **kw):
            kwargs.update(kw)
            raise ConnectionError("no network")
        s, _ = _stream(connect)
        with pytest.raises(ConnectionError):
            s._session()
        assert kwargs["logger"] is al._WS_LOGGER
        assert kwargs["ping_interval"] and kwargs["ping_timeout"]


# ── 4. Reconnecting, backing off, alerting ───────────────────────────────────

def _drive(s, sessions):
    """Run _run() synchronously; record each delay; stop after `sessions`."""
    delays = []

    def wait(secs):
        delays.append(secs)
        if len(delays) >= sessions:
            s._stop.set()
    s._wait = wait
    s._run()
    return delays


class TestReconnectPolicy:

    def test_network_failures_back_off_exponentially_to_a_ceiling(self):
        def connect(url, **kw):
            raise ConnectionError("down")
        s, _ = _stream(connect)
        assert _drive(s, 8) == [1, 2, 4, 8, 16, 32, 60, 60]

    def test_a_long_session_resets_the_backoff(self):
        clock = FakeClock()
        script = iter([
            lambda: (_ for _ in ()).throw(ConnectionError("x")),
            lambda: (_ for _ in ()).throw(ConnectionError("x")),
            lambda: FakeWS(_handshake() + ["TIMEOUT"] * 20, clock=clock, advance=5),  # ~100s up
            lambda: (_ for _ in ()).throw(ConnectionError("x")),
        ])
        s, _ = _stream(lambda url, **kw: next(script)(), clock=clock)
        assert _drive(s, 4) == [1, 2, 1, 2]

    @pytest.mark.parametrize("code", [402, 409, 410])
    def test_refused_credentials_back_off_30_minutes_and_record_once(self, code):
        events = []
        ws_frames = lambda: FakeWS([_handshake()[0],
                                    json.dumps([{"T": "error", "code": code, "msg": "no"}])])
        s, _ = _stream(lambda url, **kw: ws_frames(),
                       record_event=lambda t, d: events.append((t, d)))
        delays = _drive(s, 2)
        assert delays == [al._REJECTED_RETRY_SECONDS] * 2
        assert [t for t, _ in events] == ["alpaca_news_unavailable"] * 2  # DB de-dupes per day
        assert all(str(code) in d for _, d in events)

    @pytest.mark.parametrize("status", [401, 403])
    def test_refused_handshake_is_treated_as_refused_credentials(self, status):
        events = []

        def connect(url, **kw):
            exc = Exception("rejected")
            exc.response = SimpleNamespace(status_code=status)
            raise exc
        s, _ = _stream(connect, record_event=lambda t, d: events.append(t))
        assert _drive(s, 1) == [al._REJECTED_RETRY_SECONDS]
        assert events == ["alpaca_news_unavailable"]

    def test_connection_limit_waits_for_the_old_client(self):
        events = []
        s, _ = _stream(lambda url, **kw: FakeWS([_handshake()[0], _handshake()[1],
                       json.dumps([{"T": "error", "code": 406, "msg": "connection limit exceeded"}])]),
                       record_event=lambda t, d: events.append(t))
        delays = _drive(s, 2)
        assert all(d >= al._CONNECTION_LIMIT_RETRY_SECONDS for d in delays)
        assert events == []                      # transient: not "unavailable"

    def test_stop_ends_the_loop_and_flushes(self):
        saved = []
        s, _ = _stream(lambda url, **kw: (_ for _ in ()).throw(ConnectionError("x")),
                       save_arrivals=saved.append)
        s._arrivals.note("alpaca_ws", [{"benzinga_id": "1"}])
        _drive(s, 1)
        assert saved and saved[0][0]["article_id"] == "1"


class TestDownAlert:

    def test_alerts_once_after_ten_minutes_and_rearms_on_recovery(self):
        events = []
        s, clock = _stream(lambda url, **kw: None, record_event=lambda t, d: events.append(t))
        clock.t += al._DOWN_ALERT_SECONDS - 1
        s._check_down()
        assert events == []
        clock.t += 2
        s._check_down()
        s._check_down()
        assert events == ["alpaca_news_down"]
        s._mark_up()
        s._mark_down()
        clock.t += al._DOWN_ALERT_SECONDS + 1
        s._check_down()
        assert events == ["alpaca_news_down", "alpaca_news_down"]

    def test_waiting_out_a_backoff_still_alerts(self):
        events = []
        s, clock = _stream(lambda url, **kw: None, record_event=lambda t, d: events.append(t),
                           sleep=lambda secs: setattr(clock, "t", clock.t + secs))
        s._wait(al._DOWN_ALERT_SECONDS + 10)
        assert events == ["alpaca_news_down"]

    def test_events_are_warnings_not_pages(self):
        from storage.database import _CRITICAL_EVENT_TYPES
        assert "alpaca_news_down" not in _CRITICAL_EVENT_TYPES
        assert "alpaca_news_unavailable" not in _CRITICAL_EVENT_TYPES


class TestArrivalFlush:

    def test_flushes_on_its_interval(self):
        saved = []
        s, clock = _stream(lambda url, **kw: None, save_arrivals=saved.append)
        s._arrivals.note("alpaca_ws", [{"benzinga_id": "1"}])
        s._flush()
        assert saved == []
        clock.t += al._FLUSH_INTERVAL_SECONDS
        s._flush()
        assert len(saved) == 1

    def test_a_failed_write_keeps_the_rows(self):
        def fail(rows):
            raise RuntimeError("db down")
        s, clock = _stream(lambda url, **kw: None, save_arrivals=fail)
        s._arrivals.note("alpaca_ws", [{"benzinga_id": "1"}])
        s._flush(force=True)
        assert [r["article_id"] for r in s._arrivals.drain()] == ["1"]


# ── 5. Module wiring ─────────────────────────────────────────────────────────

class TestStartIsGuarded:

    def test_off_without_both_keys(self):
        from config.settings import cfg
        with patch.object(cfg, "alpaca_api_key", "k"), patch.object(cfg, "alpaca_api_secret", ""), \
             patch.object(AlpacaNewsStream, "start") as start:
            assert al.start() is False
        start.assert_not_called()

    def test_refuses_a_plaintext_url(self):
        from config.settings import cfg
        with patch.object(cfg, "alpaca_api_key", "k"), patch.object(cfg, "alpaca_api_secret", "s"), \
             patch.object(cfg, "alpaca_news_url", "ws://stream.example/news"), \
             patch.object(AlpacaNewsStream, "start") as start:
            assert al.start() is False
        start.assert_not_called()

    def test_starts_once_with_both_keys(self):
        from config.settings import cfg
        with patch.object(cfg, "alpaca_api_key", "k"), patch.object(cfg, "alpaca_api_secret", "s"), \
             patch.object(AlpacaNewsStream, "start") as start:
            assert al.start() is True
            assert al.start() is True
        assert start.call_count == 1

    def test_settings_strip_whitespace_and_default_to_tls(self, monkeypatch):
        from config.settings import Settings
        monkeypatch.setenv("ALPACA_API_KEY", "  k \n")
        monkeypatch.setenv("ALPACA_API_SECRET", " ")
        monkeypatch.delenv("ALPACA_NEWS_URL", raising=False)
        s = Settings()
        assert s.alpaca_api_key == "k" and s.alpaca_api_secret == ""
        assert s.alpaca_news_url == "wss://stream.data.alpaca.markets/v1beta1/news"


# ── 6. The fetcher: one story, scored once ───────────────────────────────────

_CATALOGUE = {"ACME": "ACME_US_EQ", "XYZ": "XYZ_US_EQ"}


@pytest.fixture
def catalogue(monkeypatch):
    import trading.executor as ex
    monkeypatch.setattr(ex, "_symbol_to_t212", dict(_CATALOGUE))
    monkeypatch.setattr(ex, "_t212_to_symbol", {v: k for k, v in _CATALOGUE.items()})
    monkeypatch.setattr(ex, "_t212_to_name", {"ACME_US_EQ": "Acme", "XYZ_US_EQ": "Xyz"})


@pytest.fixture(autouse=True)
def _fresh_fetcher_state():
    import news.fetcher as f
    f._scored_articles.update({"date": None, "ids": set(), "keys": {}})
    f._ticker_history.update({"date": None, "tickers": {}})
    yield


def _rest(aid, title="Acme Raises FY26 Guidance", url=None, teaser="rest teaser", tickers=("ACME",)):
    return {"benzinga_id": aid, "title": title, "teaser": teaser, "tickers": list(tickers),
            "url": url or f"https://www.benzinga.com/news/26/12/{aid}/acme",
            "published": _now_z(-5)}


def _push(aid, **kw):
    al._buffer.add(to_article(_news(aid=aid, **kw)))


def _positive(aid, subjects=("ACME",)):
    return {"id": aid, "subject_tickers": list(subjects), "sentiment": "positive",
            "confidence": 0.9, "catalyst_type": "guidance_raise",
            "already_moved": False, "catalyst_magnitude": 3}


def _cycle(rest, classify=_positive):
    """One fetch_all_news() with the real filters; Claude answers positive for
    every article it is sent. Returns (items, ids sent to Claude, user msg)."""
    import news.fetcher as f
    from config.settings import cfg
    sent = []

    def fake_create(**kwargs):
        content = kwargs["messages"][0]["content"]
        ids = re.findall(r"^ID (\S+):", content, flags=re.M)
        sent.extend(ids)
        block = SimpleNamespace(type="tool_use",
                                input={"classifications": [classify(i) for i in ids]})
        return SimpleNamespace(content=[block], stop_reason="tool_use",
                               usage=SimpleNamespace(input_tokens=1, output_tokens=1,
                                                     cache_read_input_tokens=0,
                                                     cache_creation_input_tokens=0))
    with patch.object(cfg, "min_sentiment_confidence", 7), \
         patch.object(cfg, "tradeable_catalysts", ["guidance_raise"]), \
         patch.object(cfg, "min_catalyst_magnitude", 2), \
         patch.object(cfg, "blocklist", []), \
         patch("news.fetcher._fetch", return_value=rest), \
         patch("news.fetcher._claude") as claude, \
         patch("news.fetcher.save_sentiment_scores"):
        claude.messages.create.side_effect = fake_create
        items = f.fetch_all_news(seen_checker=lambda a, t: False)
        msgs = [c.kwargs["messages"][0]["content"] for c in claude.messages.create.call_args_list]
    return items, sent, "\n".join(msgs)


class TestPushedArticlesReachTheClassifier:

    def test_id_format_is_what_the_fake_parses(self, catalogue):
        """Guard for the helper itself: the fake must see the ids it answers."""
        _, sent, msg = _cycle([_rest("r1")])
        assert sent == ["r1"], msg

    def test_pushed_article_trades_before_the_poll_has_it(self, catalogue):
        _push(501)
        items, sent, _ = _cycle([])
        assert sent == ["501"]
        assert [(i.article_id, i.ticker) for i in items] == [("501", "ACME_US_EQ")]

    def test_pushed_articles_survive_a_massive_outage(self, catalogue):
        _push(502)
        items, sent, _ = _cycle(None)                 # REST returned garbage
        assert sent == ["502"] and len(items) == 1

    def test_same_story_in_both_feeds_is_scored_once_using_the_rest_copy(self, catalogue):
        _push(600, url="https://www.benzinga.com/news/26/12/600/acme", summary="push teaser")
        _, sent, msg = _cycle([_rest("600", teaser="rest teaser")])
        assert sent == ["600"]
        assert "rest teaser" in msg and "push teaser" not in msg

    def test_different_ids_same_url_scored_once_in_one_cycle(self, catalogue):
        url = "https://www.benzinga.com/news/26/12/49000001/acme-raises"
        _push(100536145, url=url + "?utm=alpaca", headline="Acme Raises FY26 Guidance!")
        _, sent, _ = _cycle([_rest("49000001", url=url)])
        assert sent == ["49000001"]

    def test_push_first_then_poll_with_another_id_is_not_rescored(self, catalogue):
        _push(100536146, headline="Acme Raises FY26 Guidance")
        _, first, _ = _cycle([])
        al.reset_state()
        _, second, _ = _cycle([_rest("49000002", title="Acme  raises FY26 guidance",
                                     url="https://www.benzinga.com/x/49000002")])
        assert first == ["100536146"] and second == []

    def test_poll_first_then_push_with_another_id_is_not_rescored(self, catalogue):
        _, first, _ = _cycle([_rest("49000003")])
        _push(100536147, url="https://www.benzinga.com/news/26/12/49000003/acme/")
        _, second, _ = _cycle([])
        assert first == ["49000003"] and second == []

    def test_poll_only_behaviour_is_unchanged(self, catalogue):
        """Two Massive articles sharing a headline are still both scored: the
        URL/headline match applies ACROSS feeds only."""
        _, sent, _ = _cycle([_rest("a1"), _rest("a2")])
        assert sent == ["a1", "a2"]

    def test_poll_only_behaviour_is_unchanged_across_cycles(self, catalogue):
        """Same, a cycle apart — where a leaking cross-feed rule would bite."""
        _, first, _ = _cycle([_rest("a1")])
        _, second, _ = _cycle([_rest("a2")])
        assert first == ["a1"] and second == ["a2"]

    def test_failed_scoring_leaves_the_pushed_article_for_the_next_cycle(self, catalogue):
        import news.fetcher as f
        _push(700)
        with patch("news.fetcher._batch_score_sentiment", return_value={}), \
             patch("news.fetcher._fetch", return_value=[]):
            assert f.fetch_all_news(seen_checker=lambda a, t: False) == []
        _, sent, _ = _cycle([])
        assert sent == ["700"]

    def test_pushed_articles_go_through_every_prefilter(self, catalogue):
        _push(801, headline="Acme Analysts Raise Their Forecasts Following Q3 Results")
        _push(802, symbols=("ACME", "XYZ", "AAA", "BBB"))     # roundup
        _push(803, headline="Acme Raises FY26 Guidance", symbols=())
        _, sent, _ = _cycle([])
        assert sent == []

    def test_stale_pushes_are_dropped_by_the_freshness_window(self, catalogue):
        art = to_article(_news(aid=901))
        art["published"] = _now_z(-600)
        al._buffer.add(art)
        _, sent, _ = _cycle([])
        assert sent == []


class TestRestArrivalsAreMeasured:

    def test_every_rest_article_is_noted(self, catalogue):
        al._stream = object()
        _cycle([_rest("r1"), _rest("r2")])
        assert sorted(r["article_id"] for r in al._arrivals.drain()) == ["r1", "r2"]


# ── 7. Waking the news cycle ─────────────────────────────────────────────────

def _ev(code, job_id="news_cycle"):
    return SimpleNamespace(code=code, job_id=job_id)


class TestNewsCycleWaker:

    def _waker(self):
        import main
        sched = MagicMock()
        return main.NewsCycleWaker(sched), sched

    def test_wake_when_idle_pulls_the_cycle_forward(self):
        w, sched = self._waker()
        w.wake()
        sched.modify_job.assert_called_once()
        assert sched.modify_job.call_args.args == ("news_cycle",)
        nrt = sched.modify_job.call_args.kwargs["next_run_time"]
        assert abs((datetime.now(timezone.utc) - nrt).total_seconds()) < 5

    def test_burst_during_a_running_cycle_costs_one_rerun(self):
        from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_SUBMITTED
        w, sched = self._waker()
        w.listener(_ev(EVENT_JOB_SUBMITTED))
        for _ in range(5):
            w.wake()
        sched.modify_job.assert_not_called()
        w.listener(_ev(EVENT_JOB_EXECUTED))
        assert sched.modify_job.call_count == 1
        w.listener(_ev(EVENT_JOB_SUBMITTED))
        w.listener(_ev(EVENT_JOB_EXECUTED))
        assert sched.modify_job.call_count == 1       # pending was consumed

    @pytest.mark.parametrize("end", ["EVENT_JOB_ERROR", "EVENT_JOB_MISSED"])
    def test_errors_and_misfires_also_finish_a_run(self, end):
        import apscheduler.events as ev
        w, sched = self._waker()
        w.listener(_ev(ev.EVENT_JOB_SUBMITTED))
        w.wake()
        w.listener(_ev(getattr(ev, end)))
        assert sched.modify_job.call_count == 1
        w.wake()
        assert sched.modify_job.call_count == 2       # idle again, not stuck

    def test_executed_before_submitted_does_not_stick(self):
        from apscheduler.events import EVENT_JOB_EXECUTED, EVENT_JOB_SUBMITTED
        w, sched = self._waker()
        w.listener(_ev(EVENT_JOB_EXECUTED))
        w.listener(_ev(EVENT_JOB_SUBMITTED))
        w.wake()
        sched.modify_job.assert_called_once()

    def test_other_jobs_are_ignored(self):
        from apscheduler.events import EVENT_JOB_SUBMITTED
        w, sched = self._waker()
        w.listener(_ev(EVENT_JOB_SUBMITTED, job_id="monitor"))
        w.wake()
        sched.modify_job.assert_called_once()

    def test_a_scheduler_error_is_swallowed(self):
        w, sched = self._waker()
        sched.modify_job.side_effect = RuntimeError("shut down")
        w.wake()

    def test_setup_scheduler_wires_the_listener(self):
        import main
        sched = main.setup_scheduler()
        assert isinstance(sched.news_waker, main.NewsCycleWaker)
        from apscheduler.events import (
            EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED, EVENT_JOB_SUBMITTED,
        )
        masks = [m for cb, m in sched._listeners if cb == sched.news_waker.listener]
        assert len(masks) == 1
        for code in (EVENT_JOB_SUBMITTED, EVENT_JOB_EXECUTED, EVENT_JOB_ERROR, EVENT_JOB_MISSED):
            assert masks[0] & code
        sched.remove_all_jobs()

    def test_a_real_scheduler_runs_the_cycle_on_wake(self):
        """End to end with APScheduler itself: a 5-minute interval job runs
        within a second of wake(), and never twice at once."""
        import threading
        import time as _time
        import main
        from apscheduler.events import (
            EVENT_JOB_ERROR, EVENT_JOB_EXECUTED, EVENT_JOB_MISSED, EVENT_JOB_SUBMITTED,
        )
        from apscheduler.schedulers.background import BackgroundScheduler
        from apscheduler.triggers.interval import IntervalTrigger

        ran = threading.Event()
        active, peak = [0], [0]
        lock = threading.Lock()

        def job():
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            _time.sleep(0.05)
            with lock:
                active[0] -= 1
            ran.set()

        sched = BackgroundScheduler(timezone="UTC")
        sched.add_job(job, IntervalTrigger(seconds=300), id="news_cycle",
                      max_instances=1, coalesce=True, misfire_grace_time=15)
        w = main.NewsCycleWaker(sched)
        sched.add_listener(w.listener, EVENT_JOB_SUBMITTED | EVENT_JOB_EXECUTED
                           | EVENT_JOB_ERROR | EVENT_JOB_MISSED)
        sched.start()
        try:
            for _ in range(5):
                w.wake()
            assert ran.wait(3)
            _time.sleep(0.3)
        finally:
            sched.shutdown(wait=True)
        assert peak[0] == 1


# ── 8. Storage and the latency report ────────────────────────────────────────

class TestArrivalStorage:

    def test_first_sighting_is_never_overwritten(self):
        from storage import database as db
        cur = MagicMock()
        cur.rowcount = 1
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur

        @contextmanager
        def fake_conn():
            yield conn
        row = {"article_id": "1", "source": "alpaca_ws", "url": None, "title": "t",
               "published_at": None, "received_at": datetime.now(timezone.utc)}
        with patch.object(db, "get_conn", fake_conn):
            assert db.save_news_arrivals([row]) == 1
        sql = cur.executemany.call_args.args[0]
        assert "ON CONFLICT (article_id, source) DO NOTHING" in sql

    def test_table_is_created(self):
        import inspect
        from storage import database as db
        src = inspect.getsource(db.init_db)
        assert "CREATE TABLE IF NOT EXISTS news_arrivals" in src
        assert "PRIMARY KEY (article_id, source)" in src


class TestLatencyReport:

    def _row(self, aid, source, at, url=None, title="t", pub=None):
        return {"article_id": aid, "source": source, "url": url, "title": title,
                "published_at": pub, "received_at": at}

    def test_pairs_by_id_then_url_then_title_and_signs_the_lead(self):
        from analysis.news_latency import summarise
        t0 = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)     # 10:00 ET
        rows = [
            self._row("1", "alpaca_ws", t0, title="a"),
            self._row("1", "massive_rest", t0 + timedelta(seconds=6), title="a"),
            self._row("900", "alpaca_ws", t0, url="https://www.benzinga.com/x/2?u=1", title="b"),
            self._row("2", "massive_rest", t0 + timedelta(seconds=4), url="https://benzinga.com/x/2", title="b2"),
            self._row("901", "alpaca_ws", t0 + timedelta(seconds=3), title="Same  Headline"),
            self._row("3", "massive_rest", t0 + timedelta(seconds=1), title="same headline"),
            self._row("4", "massive_rest", t0, title="only massive"),
            self._row("902", "alpaca_ws", t0, title="only alpaca"),
        ]
        s = summarise(rows)
        assert s["pairs"] == 3
        assert s["paired_by"] == {"id": 1, "url": 1, "title": 1}
        assert s["alpaca_first"] == 2
        assert s["lead_p50"] == 4.0
        assert (s["alpaca_only"], s["massive_only"]) == (1, 1)

    def test_per_feed_delays_respect_the_hours_filter(self):
        from analysis.news_latency import summarise
        day = datetime(2026, 12, 17, 15, 0, tzinfo=timezone.utc)      # 10:00 ET
        night = datetime(2026, 12, 17, 3, 0, tzinfo=timezone.utc)     # 22:00 ET
        rows = [self._row("1", "alpaca_ws", day, pub=day - timedelta(seconds=2)),
                self._row("2", "alpaca_ws", night, pub=night - timedelta(seconds=90))]
        assert summarise(rows)["delay"]["alpaca_ws"] == {"n": 1, "p50": 2.0, "p90": 2.0}
        assert summarise(rows, rth_only=False)["delay"]["alpaca_ws"]["n"] == 2

    def test_out_of_hours_pairs_are_excluded_by_default(self):
        from analysis.news_latency import summarise
        night = datetime(2026, 12, 17, 3, 0, tzinfo=timezone.utc)     # 22:00 ET
        rows = [self._row("1", "alpaca_ws", night),
                self._row("1", "massive_rest", night + timedelta(seconds=60))]
        assert summarise(rows)["pairs"] == 0
        assert summarise(rows, rth_only=False)["pairs"] == 1
