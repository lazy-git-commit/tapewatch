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
v22.4 — a filled stop must never become a stream of sells into nothing.

Trade #89 (LEU, 2026-12-07): the resting stop filled 50 seconds after entry,
but the fill had not reached the demo account's order history inside
_fetch_fill's 30-second window. The monitor read the stop as expired, fell back
to polled exits, and from then on every polled sell was refused
`selling-equity-not-owned` — a limit POST plus a market POST every 5 seconds,
about 11,500 order requests per trading day for twelve days — while
reconciliation could only raise `phantom_position`.

The properties tested here:
  * a vanished stop is closed when the broker confirms we hold nothing, kept
    (presumed live) when the broker can't be read, and only reverted to
    polled exits when the shares are demonstrably still there;
  * a "not owned" refusal never falls back to a second order, never escalates,
    and closes the trade from the broker's own order history;
  * with no fill to be found nothing is booked at an invented price, and sells
    for the trade pause instead of repeating every cycle.
"""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import monitor.position_monitor as mon
from trading.executor import OrderResult, T212HTTPError

NOT_OWNED_BODY = ('{"code":"selling-equity-not-owned","clarification":'
                  '"You are selling more than you own, owned: 0"}')


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def _trade(**over):
    t = {"id": 89, "ticker": "LEU_US_EQ", "quantity": 3.704, "buy_price": 85.09,
         "buy_time": (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(),
         "stop_order_id": None, "tp_order_id": None, "ratchet_armed": 0}
    t.update(over)
    return t


def _history_item(oid, side="SELL", type_="STOP", price=82.79, at=None, qty=-3.704,
                  ticker="LEU_US_EQ", fill=True):
    item = {"order": {"id": oid, "ticker": ticker, "side": side, "type": type_,
                      "quantity": qty, "status": "FILLED"}}
    if fill:
        item["fill"] = {"price": price, "quantity": qty,
                        "filledAt": _iso(at or datetime.now(timezone.utc) - timedelta(hours=2)),
                        "walletImpact": {"netValue": 240.1, "fxRate": 1.27, "taxes": []}}
    return item


# ── 1. Recognising the refusal ───────────────────────────────────────────────

class TestNotOwnedIsRecognised:

    @pytest.mark.parametrize("exc,expected", [
        (T212HTTPError(400, NOT_OWNED_BODY), True),
        (T212HTTPError(400, '{"code":"SellingEquityNotOwned"}'), True),
        (T212HTTPError(400, '{"code":"InsufficientFreeForStocksBuy"}'), False),
        (T212HTTPError(404, NOT_OWNED_BODY), False),
        (T212HTTPError(429, ""), False),
        (RuntimeError("HTTP 400 - selling-equity-not-owned"), True),
        (RuntimeError("timeout"), False),
    ])
    def test_classification(self, exc, expected):
        from trading.executor import _is_not_owned
        assert _is_not_owned(exc) is expected


class TestSellDoesNotRetryANotOwnedRefusal:

    def _sell(self, post, **kw):
        import trading.executor as ex
        with patch.object(ex, "_post", post), patch.object(ex.time, "sleep"):
            return ex.sell("LEU_US_EQ", 3.704, 82.0, "time_stop", **kw)

    def test_limit_refusal_returns_not_owned_without_a_market_order(self):
        post = MagicMock(side_effect=T212HTTPError(400, NOT_OWNED_BODY))
        result = self._sell(post)
        assert result.success is False and result.not_owned is True
        assert post.call_count == 1                       # was 2: limit + market

    def test_market_refusal_is_flagged_too(self):
        post = MagicMock(side_effect=T212HTTPError(400, NOT_OWNED_BODY))
        result = self._sell(post, force_market=True)
        assert result.not_owned is True and post.call_count == 1

    def test_other_limit_rejections_still_fall_back_to_market(self):
        post = MagicMock(side_effect=[T212HTTPError(400, '{"code":"precision"}'),
                                      T212HTTPError(400, '{"code":"precision"}')])
        result = self._sell(post)
        assert post.call_count == 2 and result.not_owned is False


# ── 2. Finding the fill the 30-second window missed ──────────────────────────

class TestFindSellFill:

    def _find(self, items, since=None, order_id=None, get=None):
        import trading.executor as ex
        get = get or MagicMock(return_value={"items": items})
        since = since or datetime.now(timezone.utc) - timedelta(hours=3)
        with patch.object(ex, "_get", get):
            return ex.find_sell_fill("LEU_US_EQ", since, order_id=order_id), get

    def test_asks_for_this_ticker_only(self):
        _, get = self._find([])
        assert "ticker=LEU_US_EQ" in get.call_args.args[0]

    def test_first_filled_sell_after_the_buy(self):
        now = datetime.now(timezone.utc)
        items = [
            # A BUY inside the window and earliest of all: only the side check excludes it.
            _history_item("buy", side="BUY", type_="MARKET", qty=3.7,
                          at=now - timedelta(hours=2, minutes=30)),
            _history_item("later", type_="MARKET", price=90, at=now - timedelta(minutes=30)),
            _history_item("stop", type_="STOP", price=82.79, at=now - timedelta(hours=2)),
            _history_item("old", type_="STOP", price=70, at=now - timedelta(days=9)),
            _history_item("pending", fill=False),
        ]
        hit, _ = self._find(items)
        assert hit["order_id"] == "stop" and hit["type"] == "STOP"
        assert hit["fill"]["price"] == 82.79

    def test_legacy_negative_quantity_counts_as_a_sell(self):
        item = _history_item("s", side="", qty=-3.704)
        del item["order"]["side"]
        hit, _ = self._find([item])
        assert hit["order_id"] == "s"

    def test_named_order_wins_regardless_of_time(self):
        items = [_history_item("x", at=datetime.now(timezone.utc) - timedelta(days=30))]
        hit, _ = self._find(items, order_id="x")
        assert hit["order_id"] == "x"

    def test_other_tickers_are_ignored(self):
        hit, _ = self._find([_history_item("o", ticker="NUE_US_EQ")])
        assert hit is None

    def test_history_failure_is_none_not_an_exception(self):
        hit, _ = self._find(None, get=MagicMock(side_effect=T212HTTPError(429, "")))
        assert hit is None

    def test_hostile_history_is_survived(self):
        hit, _ = self._find([None, "x", {"fill": "bad"}, {"order": {}, "fill": {}},
                             _history_item("s", at=None)])
        assert hit is not None and hit["order_id"] == "s"


# ── 3. A vanished stop: ask the broker before deciding ───────────────────────

class TestGoneStopChecksTheBroker:

    def _gone(self, positions, history_hit=None):
        trade = _trade(stop_order_id="59200760136")
        with patch.object(mon, "_fetch_fill", return_value=None) as fetch, \
             patch.object(mon, "get_broker_positions", return_value=positions), \
             patch.object(mon, "find_sell_fill", return_value=history_hit) as find, \
             patch.object(mon, "close_trade") as close, \
             patch.object(mon, "set_stop_order_id") as set_stop, \
             patch.object(mon, "update_trade_excursion"):
            outcome = mon._handle_gone_resting_order(trade, "59200760136", "stop")
        return outcome, trade, close, set_stop, fetch, find

    def test_flat_at_the_broker_closes_from_the_history_fill(self):
        hit = {"order_id": "59200760136", "type": "STOP",
               "fill": {"price": 82.79, "walletImpact": {"netValue": 240.1, "fxRate": 1.27}}}
        outcome, _, close, set_stop, fetch, find = self._gone({}, hit)
        assert outcome == mon.GONE_CLOSED
        args, kwargs = close.call_args
        assert args[1:] == (82.79, "stop_loss")
        assert kwargs["sell_order_id"] == "59200760136"
        assert kwargs["sell_net_gbp"] == 240.1
        assert fetch.call_count == 1                 # no second 30-second poll
        assert find.call_args.kwargs["order_id"] == "59200760136"
        set_stop.assert_not_called()

    def test_flat_without_history_closes_at_the_stop_price_as_an_estimate(self):
        outcome, trade, close, _, fetch, _ = self._gone({"OTHER_US_EQ": 1.0}, None)
        assert outcome == mon.GONE_CLOSED
        assert close.call_args.args[1] == pytest.approx(mon._stop_threshold(trade))
        assert fetch.call_count == 1

    def test_a_zero_quantity_row_counts_as_flat(self):
        outcome, *_ = self._gone({"LEU_US_EQ": 0.0})
        assert outcome == mon.GONE_CLOSED

    def test_unreadable_portfolio_decides_nothing(self):
        outcome, trade, close, set_stop, _, _ = self._gone(None)
        assert outcome == mon.GONE_UNKNOWN
        close.assert_not_called()
        set_stop.assert_not_called()
        assert trade["stop_order_id"] == "59200760136"   # still presumed live

    def test_shares_still_held_reverts_as_before(self):
        outcome, trade, close, set_stop, _, _ = self._gone({"LEU_US_EQ": 3.704})
        assert outcome == mon.GONE_REVERTED
        close.assert_not_called()
        set_stop.assert_called_once_with(89, None)

    def test_cancel_before_sell_only_proceeds_on_a_confirmed_expiry(self):
        trade = _trade(stop_order_id="s1")
        for outcome, safe in ((mon.GONE_REVERTED, True), (mon.GONE_UNKNOWN, False),
                              (mon.GONE_CLOSED, False)):
            with patch.object(mon, "cancel_order", return_value=False), \
                 patch.object(mon, "get_order_status", return_value="GONE"), \
                 patch.object(mon, "_handle_gone_resting_order", return_value=outcome):
                assert mon._cancel_resting_before_sell(dict(trade)) is safe

    def test_ratchet_does_not_place_a_stop_while_undecided(self):
        trade = _trade(stop_order_id="s1",
                       buy_time=(datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat())
        with patch.object(mon, "cancel_order", return_value=False), \
             patch.object(mon, "get_order_status", return_value="GONE"), \
             patch.object(mon, "_handle_gone_resting_order", return_value=mon.GONE_UNKNOWN), \
             patch.object(mon, "place_stop_loss") as place, \
             patch.object(mon, "set_ratchet_armed") as armed:
            mon._maybe_ratchet_stop(trade, current_price=trade["buy_price"] * 1.05)
        place.assert_not_called()
        armed.assert_not_called()


# ── 4. The monitor loop, end to end ──────────────────────────────────────────

def _run(trades, sell_result=None, positions=None, history=None, status=None,
         price=80.0):
    sell_mock = MagicMock(return_value=sell_result or OrderResult(
        success=True, ticker="LEU_US_EQ", quantity=3.704, price=price,
        order_id="s1", error=None))
    with patch.object(mon, "touch_heartbeat"), \
         patch.object(mon, "get_open_trades", return_value=trades), \
         patch.object(mon, "_reconcile_positions"), \
         patch.object(mon, "get_broker_positions", return_value=positions), \
         patch.object(mon, "find_sell_fill", return_value=history), \
         patch.object(mon, "get_order_status", return_value=status), \
         patch.object(mon, "_fetch_fill", return_value=None), \
         patch.object(mon, "cancel_order", return_value=True), \
         patch.object(mon, "get_trading_session", return_value="regular"), \
         patch.object(mon, "minutes_until_close", return_value=200.0), \
         patch.object(mon, "get_current_price", return_value=price), \
         patch.object(mon, "sell", sell_mock), \
         patch.object(mon, "close_trade") as close_mock, \
         patch.object(mon, "set_stop_order_id"), \
         patch.object(mon, "update_trade_excursion"), \
         patch.object(mon, "record_system_event") as event_mock:
        mon.monitor_positions()
    return sell_mock, close_mock, event_mock


_NOT_OWNED = OrderResult(success=False, ticker="LEU_US_EQ", quantity=3.704, price=80.0,
                         order_id=None, error="HTTP 400 - " + NOT_OWNED_BODY, not_owned=True)


class TestTheLeuScenario:

    def test_trade_89_closes_from_its_real_stop_fill(self):
        """The production state on deploy day: no resting id (cleared on
        12-07), time-stop long due, shares long gone, the stop's fill now in
        the history. One cycle must end it — at the real price, as a stop."""
        hit = {"order_id": "59200760136", "type": "STOP",
               "fill": {"price": 82.79, "walletImpact": {"netValue": 240.1, "fxRate": 1.27}}}
        sell, close, events = _run([_trade()], sell_result=_NOT_OWNED, positions={}, history=hit)
        assert sell.call_count == 1
        args, kwargs = close.call_args
        assert args == (89, 82.79, "stop_loss")
        assert kwargs["sell_order_id"] == "59200760136"
        assert not any(c.args[0] == "exit_stuck" for c in events.call_args_list)

    def test_a_non_stop_order_is_recorded_as_closed_at_broker(self):
        hit = {"order_id": "m1", "type": "MARKET", "fill": {"price": 83.0}}
        _, close, _ = _run([_trade()], sell_result=_NOT_OWNED, positions={}, history=hit)
        assert close.call_args.args[2] == "closed_at_broker"

    def test_no_fill_in_history_pauses_instead_of_hammering(self):
        sell, close, events = _run([_trade()], sell_result=_NOT_OWNED, positions={}, history=None)
        close.assert_not_called()
        assert 89 in mon._sell_paused_until
        assert mon._sell_fail_counts.get(89) is None       # not a retry-and-escalate case
        sell2, _, _ = _run([_trade()], sell_result=_NOT_OWNED, positions={})
        sell2.assert_not_called()                          # paused
        mon._sell_paused_until[89] = 0.0                   # pause elapsed
        sell3, _, _ = _run([_trade()], sell_result=_NOT_OWNED, positions={})
        assert sell3.call_count == 1

    @pytest.mark.parametrize("positions", [None, {"LEU_US_EQ": 3.704}])
    def test_refusal_without_a_confirmed_flat_book_closes_nothing(self, positions):
        _, close, _ = _run([_trade()], sell_result=_NOT_OWNED, positions=positions,
                           history={"order_id": "x", "type": "STOP", "fill": {"price": 82.0}})
        close.assert_not_called()
        assert 89 in mon._sell_paused_until

    def test_an_ordinary_failed_sell_still_escalates(self):
        failed = OrderResult(success=False, ticker="LEU_US_EQ", quantity=3.704, price=80.0,
                             order_id="o", error="limit sell unfilled — cancelled for retry")
        for _ in range(mon._SELL_ESCALATE_AFTER):
            _run([_trade()], sell_result=failed, positions={})
        assert mon._sell_fail_counts[89] == mon._SELL_ESCALATE_AFTER
        assert 89 not in mon._sell_paused_until

    def test_undecided_gone_stop_blocks_the_polled_stop(self):
        """Price far below the stop, resting stop vanished, portfolio unreadable:
        the order is presumed live — no polled sell into a position that may
        already be gone."""
        trade = _trade(stop_order_id="59200760136",
                       buy_time=(datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat())
        mon._last_status_check.pop(89, None)
        sell, close, _ = _run([trade], status="GONE", positions=None, price=70.0)
        sell.assert_not_called()
        close.assert_not_called()
        assert trade["stop_order_id"] == "59200760136"

    def test_closing_clears_a_live_pause(self):
        """A pause that has NOT elapsed must still be dropped when the trade
        closes — an expired one is popped by the loop anyway, which is why
        this sets it in the future and closes through the resolver."""
        import time as _t
        mon._sell_paused_until[89] = _t.monotonic() + 999
        hit = {"order_id": "s", "type": "STOP", "fill": {"price": 82.79}}
        with patch.object(mon, "get_broker_positions", return_value={}), \
             patch.object(mon, "find_sell_fill", return_value=hit), \
             patch.object(mon, "close_trade"), \
             patch.object(mon, "update_trade_excursion"):
            assert mon._resolve_not_owned(_trade(), "time_stop") is True
        assert 89 not in mon._sell_paused_until
