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
storage/database.py
───────────────────
Initialises the PostgreSQL database and provides typed helpers for:
  - logging news signals
  - recording trades (open + close)
  - portfolio snapshots

Connection retry policy:
  get_conn() retries up to 3 times with 1s back-off on operational errors
  (connection refused, server restart, transient TCP drop). It does NOT
  retry programmer errors (bad SQL, type mismatches).
"""

import logging
import time
import psycopg2
import psycopg2.extras
import psycopg2.errors
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional
import pytz
from config.settings import cfg

_LONDON = pytz.timezone("Europe/London")
_DB_RETRIES = 3
_DB_RETRY_DELAY = 1.0  # seconds


def _now_london() -> str:
    """Current time as an ISO string in London local time (handles BST/GMT automatically)."""
    return datetime.now(_LONDON).isoformat()

logger = logging.getLogger(__name__)


@contextmanager
def get_conn():
    """
    Context manager that yields a psycopg2 connection, commits on clean exit,
    and rolls back + closes on exception.

    Retries up to _DB_RETRIES times on OperationalError (transient TCP/server
    issues). Raises immediately on all other errors.
    """
    last_exc: Exception | None = None
    for attempt in range(1, _DB_RETRIES + 1):
        try:
            conn = psycopg2.connect(cfg.db_url)
            conn.cursor_factory = psycopg2.extras.RealDictCursor
            break
        except psycopg2.OperationalError as exc:
            last_exc = exc
            if attempt < _DB_RETRIES:
                logger.warning(
                    "DB connection failed (attempt %d/%d): %s — retrying in %.1fs",
                    attempt, _DB_RETRIES, exc, _DB_RETRY_DELAY,
                )
                time.sleep(_DB_RETRY_DELAY * attempt)
            else:
                logger.error(
                    "DB connection failed after %d attempts: %s", _DB_RETRIES, exc
                )
                raise
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """Create all tables if they don't exist yet."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS news_signals (
                    id               SERIAL PRIMARY KEY,
                    article_id       TEXT,
                    ticker           TEXT    NOT NULL,
                    headline         TEXT    NOT NULL,
                    source           TEXT,
                    sentiment        TEXT    NOT NULL,
                    confidence       INTEGER NOT NULL,
                    acted_on         INTEGER NOT NULL DEFAULT 0,
                    rejection_reason TEXT,
                    published_at     TEXT,
                    fetched_at       TEXT    NOT NULL,
                    created_at       TEXT    NOT NULL
                )
            """)
            cur.execute("""
                ALTER TABLE news_signals
                ADD COLUMN IF NOT EXISTS rejection_reason TEXT
            """)
            cur.execute("""
                ALTER TABLE news_signals
                ADD COLUMN IF NOT EXISTS rejection_code TEXT
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS trades (
                    id              SERIAL PRIMARY KEY,
                    mode            TEXT    NOT NULL DEFAULT 'demo',
                    ticker          TEXT    NOT NULL,
                    signal_id       INTEGER REFERENCES news_signals(id),
                    quantity        REAL    NOT NULL,
                    buy_price       REAL    NOT NULL,
                    sell_price      REAL,
                    buy_time        TEXT    NOT NULL,
                    sell_time       TEXT,
                    exit_reason     TEXT,
                    profit_loss     REAL,
                    profit_loss_pct REAL,
                    status          TEXT    NOT NULL DEFAULT 'open',
                    buy_order_id    TEXT,
                    sell_order_id   TEXT,
                    buy_net_gbp     REAL,
                    sell_net_gbp    REAL,
                    buy_fx_rate     REAL,
                    sell_fx_rate    REAL,
                    buy_fees_gbp    REAL,
                    sell_fees_gbp   REAL
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS portfolio_snapshots (
                    id          SERIAL PRIMARY KEY,
                    total_value REAL    NOT NULL,
                    cash        REAL,
                    snapshot_at TEXT    NOT NULL
                )
            """)
            # ── v14 migrations ────────────────────────────────────────────────
            # tp_order_id: the resting take-profit LIMIT order placed right
            # after the buy fills. The monitor checks its status each cycle;
            # it must be cancelled before any stop-loss/time-stop sell.
            # LEGACY as of v20 (exit inversion): new trades rest a STOP
            # instead; the column remains so trades opened under the old
            # regime are still managed correctly across the deploy.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS tp_order_id TEXT
            """)
            # ── v20 migration ────────────────────────────────────────────────
            # stop_order_id: the resting STOP (stop-market) sell placed right
            # after the buy fills — the loss side executes broker-side with
            # zero polling latency; the profit side is polled instead. Must be
            # cancelled before any TP/time-stop/EOD sell, and is replaced once
            # with a breakeven stop at the ratchet trigger.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS stop_order_id TEXT
            """)
            # ratchet_armed (v20.1): the breakeven ratchet fired for this
            # trade. Persisted ON the row — an in-memory flag silently
            # regressed protection to the original −2% polled stop after a
            # service restart. 0/1 integer.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS ratchet_armed INTEGER NOT NULL DEFAULT 0
            """)
            # session (v21.1): which trading session the entry fired in
            # (regular / premarket / afterhours). Persisting it explicitly —
            # rather than always deriving from buy_time — makes "is after-hours
            # actually profitable?" a first-class GROUP BY and matches how
            # exit_reason is already stored on the row.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS session TEXT
            """)
            # Excursion tracking (v21.10): the highest and lowest price the
            # position reached while open, as a % of the buy price.
            #   max_favorable_pct (MFE) — best unrealised gain before exit
            #   max_adverse_pct   (MAE) — worst unrealised loss before exit
            # WHY: the flat time-stop demonstrably cuts live winners (FSS,
            # 2026-07-30: exited +0.73% at the 120-min stop, closed +5.01%),
            # but a trailing-stop replacement could only be backtested over 8
            # trades because yfinance retains 1-min bars for ~30 days — the
            # bootstrap came back +0.51%/trade with a 95% CI of [-0.38, +1.30]
            # (not significant). The monitor already computes the live price
            # every 5s; persisting the running extremes makes the trailing-stop
            # question answerable from OUR OWN data in ~30 trades instead of
            # being permanently capped by a vendor's retention window.
            # Pure observability: no exit decision reads these columns.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS max_favorable_pct REAL
            """)
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS max_adverse_pct REAL
            """)
            # signal_price (v21.16): the price observed at the FIRST evaluation
            # of the signal that produced this trade — what the entry would
            # have cost if we had not waited for momentum confirmation.
            #
            # WHY a column rather than a report query: the cost of waiting is
            # currently only estimable from `sentiment_scores` forward returns,
            # which sample the price at 5/15/60/120 min and therefore cannot
            # see the path in between. That sampling is what makes the
            # buy-at-signal simulation optimistic about its stop-out rate (it
            # measured 33% where live is 48%) — the one number that decides
            # whether entering at the signal is profitable. buy_price -
            # signal_price on a real row settles it directly, per trade, with
            # no vendor retention window and no interpolation.
            #
            # NULL for every pre-v21.16 row and for any entry whose first look
            # produced no usable quote (the graduated pre-market hand-off
            # carries a synthetic current_price of 0.0). Pure observability:
            # no entry, exit or sizing decision reads this column.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS signal_price REAL
            """)
            # ── Entry provenance (v21.16) ────────────────────────────────────
            # HOW was this entry authorised? signal_price records what waiting
            # COST, but not which decision path produced the trade — and those
            # are different questions. A trade that confirmed on its first look
            # because momentum was already present and one that confirmed
            # because the momentum floor was skipped for its catalyst both show
            # a wait cost of ~zero, so price alone cannot separate the v21.16
            # treatment group from the control. Without these columns the
            # change is unfalsifiable in hindsight.
            #
            #   entry_reason         — 'momentum_confirmed' (floor passed on its
            #                          own merits), 'momentum_skipped' (v21.16
            #                          bypass: the floor would have rejected),
            #                          'premarket_gap' (gap-and-go path).
            #   entry_momentum_pct   — the actual momentum reading the decision
            #                          was made on, so the outcome can be
            #                          regressed against it rather than only
            #                          bucketed. A 'momentum_skipped' row has
            #                          this < MIN_PRICE_MOVE_PCT by definition.
            #   entry_delay_seconds  — seconds from the signal's first
            #                          evaluation to the fill. 0 means it never
            #                          waited; a large value is the re-eval
            #                          queue. Makes "did it wait, and how
            #                          long?" a number rather than an inference
            #                          from signal_price == buy_price.
            #
            # NULL on every pre-v21.16 row. Pure observability: no entry, exit
            # or sizing decision reads any of them.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS entry_reason TEXT
            """)
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS entry_momentum_pct REAL
            """)
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS entry_delay_seconds INTEGER
            """)
            # ── Manual positions (v22) ───────────────────────────────────────
            # origin: who opened the position. 'strategy' — the news pipeline;
            # 'manual' — bought by hand and adopted by monitor/manual_positions.py
            # for trailing-stop management.
            #
            # WHY a column and not just `mode`: a manual position lives in the
            # live account while the strategy runs demo, so `mode` separates
            # them TODAY — but only by coincidence of configuration. Every risk
            # gate (kill switch, loss streak, max positions, ticker cooldown)
            # and the strategy's own exit rules (take-profit, time stop, EOD
            # flatten) must never see a hand-opened position, whatever the
            # modes are set to, and its result must never enter the strategy's
            # performance record. NOT NULL DEFAULT 'strategy' labels every
            # existing row correctly in one statement.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS origin TEXT NOT NULL DEFAULT 'strategy'
            """)
            # trail_high_price: highest CONFIRMED price since adoption (the
            # trailing stop's anchor). trail_stop_price: the stop level in
            # force — resting at the broker, or polled if placement failed.
            # Both are persisted so a restart resumes the trail instead of
            # resetting it to the buy price, and both are widen-only in SQL
            # (raise_manual_trail) so no bug or race can ever lower the stop.
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS trail_high_price REAL
            """)
            cur.execute("""
                ALTER TABLE trades
                ADD COLUMN IF NOT EXISTS trail_stop_price REAL
            """)
            # One-time backfill (v21.2): every pre-v21.1 row was a regular-hours
            # entry (extended-hours trading didn't exist before 2026-07-17), so
            # stamp them instead of re-deriving session from buy_time in every
            # report query — the read-side CASE used fixed 09:30/16:00
            # boundaries that disagreed with the calendar-aware session model
            # on early-close days and had no overnight bucket. The date guard
            # keeps this idempotent AND leaves any post-v21.1 NULL visible:
            # a NULL session on a new row is a bug worth seeing, not a value
            # to paper over.
            cur.execute("""
                UPDATE trades SET session = 'regular'
                WHERE session IS NULL AND buy_time < '2026-07-17'
            """)
            # catalyst_type on signals: which catalyst class Claude assigned.
            cur.execute("""
                ALTER TABLE news_signals
                ADD COLUMN IF NOT EXISTS catalyst_type TEXT
            """)
            # catalyst_magnitude: 1–5 relative-to-market-cap impact score.
            # (The matching sentiment_scores / premarket_candidates migrations
            # live AFTER those tables' CREATE statements below — an ALTER that
            # runs before its CREATE crashes init_db on a fresh database.)
            cur.execute("""
                ALTER TABLE news_signals
                ADD COLUMN IF NOT EXISTS catalyst_magnitude INTEGER
            """)
            # Eval-loop table: EVERY Claude classification (positive, neutral,
            # negative) is stored here; a nightly job fills in forward returns
            # so prompt changes can be measured, not guessed.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS sentiment_scores (
                    id             SERIAL PRIMARY KEY,
                    article_id     TEXT,
                    ticker         TEXT    NOT NULL,
                    headline       TEXT,
                    sentiment      TEXT    NOT NULL,
                    confidence     REAL    NOT NULL,
                    catalyst_type  TEXT,
                    already_moved  INTEGER NOT NULL DEFAULT 0,
                    published_at   TEXT,
                    scored_at      TEXT    NOT NULL,
                    fwd_return_5m  REAL,
                    fwd_return_15m REAL,
                    fwd_return_60m REAL,
                    returns_computed_at TEXT
                )
            """)
            cur.execute("""
                ALTER TABLE sentiment_scores
                ADD COLUMN IF NOT EXISTS catalyst_magnitude INTEGER
            """)
            # Longer-horizon forward returns (added 2026-07-20): the 60-min panel
            # showed the tradeable-catalyst edge (guidance_raise +3.8%/60m,
            # fda_approval +1.1%/60m) still CLIMBING at the 60-min mark, so the
            # 60-min time-stop was clipping it mid-development. These two columns
            # measure how far the edge actually runs, to size the hold horizon on
            # a large sample instead of a one-week yfinance backtest.
            cur.execute("""
                ALTER TABLE sentiment_scores
                ADD COLUMN IF NOT EXISTS fwd_return_120m REAL
            """)
            cur.execute("""
                ALTER TABLE sentiment_scores
                ADD COLUMN IF NOT EXISTS fwd_return_eod REAL
            """)
            # v22.2 ticker attribution: was this row's ticker the SUBJECT of the
            # article (TRUE), merely tagged on it (FALSE), or did the model give
            # no attribution (NULL — also every row written before v22.2)? The
            # stored `sentiment` is already the verdict this ticker inherits
            # (neutral unless TRUE), so existing studies stay correct; this
            # column explains WHY a leg is neutral and lets mis-tagging be
            # measured. Two demo trades bought the wrong company before it.
            cur.execute("""
                ALTER TABLE sentiment_scores
                ADD COLUMN IF NOT EXISTS is_subject BOOLEAN
            """)
            # ── Classifier shadow mode (v21.14) ───────────────────────────────
            # Qwen-Flash runs alongside EVERY Claude batch. Claude's verdict is
            # the only one that ever reaches a trading decision; Qwen's is
            # recorded here so the two can be compared on real production
            # traffic instead of a synthetic benchmark.
            #
            # Motivation: Claude is the sole external dependency with no
            # fallback, and it returned empty classification lists for 25
            # consecutive cycles on 2026-08-04 and 58 cycles (98 min) on
            # 2026-08-06. Before trusting a fallback we need evidence on three
            # axes — latency, liveness, and prediction quality.
            #
            # One row per classifier API CALL, both providers. This is the
            # latency + liveness record: `ok=false` rows ARE the outage data,
            # so failures must be written just as faithfully as successes.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS classifier_calls (
                    id            SERIAL PRIMARY KEY,
                    provider      TEXT    NOT NULL,
                    model         TEXT,
                    called_at     TEXT    NOT NULL,
                    batch_size    INTEGER NOT NULL,
                    latency_ms    INTEGER,
                    ok            BOOLEAN NOT NULL,
                    scored_count  INTEGER NOT NULL DEFAULT 0,
                    error_type    TEXT,
                    error_detail  TEXT,
                    tokens_in     INTEGER,
                    tokens_out    INTEGER,
                    tokens_cached INTEGER
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_classifier_calls_provider_time
                ON classifier_calls (provider, called_at)
            """)
            # One row per article Qwen classified. Deliberately does NOT carry
            # forward-return columns: a forward return is a property of the
            # ticker and timestamp, not of the model that scored it, so the
            # comparison joins to sentiment_scores on article_id and reuses the
            # values already computed there. Duplicating them would let the two
            # copies drift.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS qwen_scores (
                    id                 SERIAL PRIMARY KEY,
                    article_id         TEXT,
                    ticker             TEXT    NOT NULL,
                    headline           TEXT,
                    sentiment          TEXT    NOT NULL,
                    confidence         REAL    NOT NULL,
                    catalyst_type      TEXT,
                    already_moved      INTEGER NOT NULL DEFAULT 0,
                    catalyst_magnitude INTEGER,
                    model              TEXT,
                    scored_at          TEXT    NOT NULL
                )
            """)
            # An article is scored once per provider. The UNIQUE index lets the
            # writer use ON CONFLICT DO NOTHING, so a retried or overlapping
            # batch can never double-count and skew the agreement statistics.
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS idx_qwen_scores_article
                ON qwen_scores (article_id)
            """)

            # Pre-market watchlist: news scored before the open, evaluated at
            # open + open_block with gap/momentum confirmation. status:
            # pending → traded | rejected | expired.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS premarket_candidates (
                    id            SERIAL PRIMARY KEY,
                    article_id    TEXT,
                    ticker        TEXT    NOT NULL,
                    headline      TEXT,
                    catalyst_type TEXT,
                    confidence    REAL,
                    published_at  TEXT,
                    created_at    TEXT    NOT NULL,
                    status        TEXT    NOT NULL DEFAULT 'pending',
                    eval_note     TEXT
                )
            """)
            cur.execute("""
                ALTER TABLE premarket_candidates
                ADD COLUMN IF NOT EXISTS catalyst_magnitude INTEGER
            """)
            # Liveness heartbeat: one row per job, updated every cycle.
            # Grafana alerts when last_beat_at goes stale (see docs/algorithm.md).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS heartbeat (
                    job          TEXT PRIMARY KEY,
                    last_beat_at TEXT NOT NULL
                )
            """)
            # System events: degradation/outage markers the system would
            # otherwise fail SILENTLY on (the 2026-06-23 root cause — 9 sessions
            # of zero trades with green heartbeats). One row per occurrence:
            #   twelvedata_credits_exhausted | claude_outage |
            #   claude_billing_error | claude_auth_error | zero_trade_session
            # Grafana/alerting reads this so a data-pipeline collapse is visible
            # instead of looking like a quiet, healthy market day. Severity is
            # 'warning' | 'critical' so an alert rule can filter.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS system_events (
                    id          SERIAL PRIMARY KEY,
                    event_type  TEXT NOT NULL,
                    severity    TEXT NOT NULL DEFAULT 'warning',
                    detail      TEXT,
                    created_at  TEXT NOT NULL,
                    event_day   TEXT NOT NULL
                )
            """)
            # Atomic one-row-per-(type, day) dedup: a UNIQUE index + ON CONFLICT
            # in record_system_event closes the SELECT-then-INSERT race where two
            # threads (8-worker premarket pool, or startup racing the cron) both
            # see no row and both insert. event_day is the London calendar date.
            cur.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS ux_system_events_type_day
                ON system_events (event_type, event_day)
            """)

            # v22.3 — when each news source FIRST delivered each article: the
            # Alpaca push (`alpaca_ws`) and the Massive poll (`massive_rest`).
            # This is the measurement that decides whether the push is worth
            # keeping, so it is a real TIMESTAMPTZ (sub-second, arithmetic in
            # SQL) rather than the London ISO text the older tables use. The
            # two feeds may not share article ids, so url and title are stored
            # for joining. One row per (article, source).
            cur.execute("""
                CREATE TABLE IF NOT EXISTS news_arrivals (
                    article_id   TEXT        NOT NULL,
                    source       TEXT        NOT NULL,
                    url          TEXT,
                    title        TEXT,
                    published_at TIMESTAMPTZ,
                    received_at  TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (article_id, source)
                )
            """)
            cur.execute("""
                CREATE INDEX IF NOT EXISTS idx_news_arrivals_received
                ON news_arrivals (received_at)
            """)
    logger.info("Database initialised at %s", cfg.db_url.split("@")[-1])


# ── News signals ──────────────────────────────────────────────────────────────

def is_article_seen(article_id: str, ticker: str) -> bool:
    """Return True if this (article, ticker) pair has already been processed."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM news_signals WHERE article_id = %s AND ticker = %s LIMIT 1",
                (article_id, ticker),
            )
            return cur.fetchone() is not None


def save_signal(
    ticker: str,
    headline: str,
    source: str,
    sentiment: str,
    confidence: int,
    article_id: str | None = None,
    published_at: str | None = None,
    fetched_at: str | None = None,
    catalyst_type: str | None = None,
    catalyst_magnitude: int | None = None,
) -> int:
    """Insert a news signal. Returns the new row id."""
    now = _now_london()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO news_signals
                   (article_id, ticker, headline, source, sentiment, confidence,
                    published_at, fetched_at, created_at, catalyst_type,
                    catalyst_magnitude)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                   RETURNING id""",
                (article_id, ticker, headline, source, sentiment, confidence,
                 published_at, fetched_at or now, now, catalyst_type,
                 catalyst_magnitude),
            )
            return cur.fetchone()["id"]


def mark_signal_acted_on(signal_id: int) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE news_signals SET acted_on = 1 WHERE id = %s", (signal_id,)
            )


def set_rejection_reason(signal_id: int, reason: str, code: str | None = None) -> None:
    """Store the rejection reason and optional short code for a signal that was not traded."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE news_signals SET rejection_reason = %s, rejection_code = %s WHERE id = %s",
                (reason, code, signal_id),
            )


def clear_rejection(signal_id: int) -> None:
    """
    Remove a signal's recorded rejection — used when a transiently-rejected
    signal (low_volume/low_momentum) passes confirmation on a later re-check
    and proceeds to trade. Leaving the stale rejection in place would make the
    analytics count a traded signal as a rejected one.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE news_signals SET rejection_reason = NULL, rejection_code = NULL WHERE id = %s",
                (signal_id,),
            )


# ── Trades ────────────────────────────────────────────────────────────────────

def open_trade(
    ticker: str,
    signal_id: int,
    quantity: float,
    buy_price: float,
    buy_order_id: str | None = None,
    buy_net_gbp: float | None = None,
    buy_fx_rate: float | None = None,
    buy_fees_gbp: float | None = None,
    session: str | None = None,
    signal_price: float | None = None,
    entry_reason: str | None = None,
    entry_momentum_pct: float | None = None,
    entry_delay_seconds: int | None = None,
) -> int:
    """
    Record an opening buy. Returns the trade id.

    `signal_price` (v21.16) is the price at the signal's first evaluation; see
    the column comment in init_db(). None when unknown — never substitute
    buy_price, which would silently report a wait cost of zero.

    `entry_reason` / `entry_momentum_pct` / `entry_delay_seconds` (v21.16)
    record HOW the entry was authorised, so the two entry paths stay
    distinguishable in the trade history long after the logs have rotated.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO trades
                   (mode, ticker, signal_id, quantity, buy_price, buy_time, status,
                    buy_order_id, buy_net_gbp, buy_fx_rate, buy_fees_gbp, session,
                    signal_price, entry_reason, entry_momentum_pct,
                    entry_delay_seconds)
                   VALUES (%s, %s, %s, %s, %s, %s, 'open', %s, %s, %s, %s, %s, %s,
                           %s, %s, %s)
                   RETURNING id""",
                (cfg.trading_mode, ticker, signal_id, quantity, buy_price,
                 _now_london(),
                 buy_order_id, buy_net_gbp, buy_fx_rate, buy_fees_gbp, session,
                 signal_price, entry_reason, entry_momentum_pct,
                 entry_delay_seconds),
            )
            row_id = cur.fetchone()["id"]
            # buy_price is in USD (T212 quotes US equities in USD); GBP cash
            # impact is tracked separately in buy_net_gbp.
            logger.info("Trade opened: %s × %.4f @ $%.4f", ticker, quantity, buy_price)
            return row_id


def _pnl_from_cashflows(
    buy_net_gbp: float,
    sell_net_gbp: float,
) -> tuple[float, float]:
    """
    Return (pnl_gbp, pnl_pct) from broker cash-flow values.

    Trading APIs differ on sign convention: some report a buy as a positive
    cost, others as a negative wallet impact. For a long-only close, the only
    invariant we can rely on is economic direction: buy = cost, sell =
    proceeds. Using absolute values keeps the daily kill switch correct under
    either convention while preserving the raw broker values in the DB.
    """
    cost = abs(float(buy_net_gbp))
    proceeds = abs(float(sell_net_gbp))
    pnl = proceeds - cost
    pnl_pct = (pnl / cost) * 100 if cost > 0 else 0.0
    return pnl, pnl_pct


def close_trade(
    trade_id: int,
    sell_price: float,
    exit_reason: str,
    sell_order_id: str | None = None,
    sell_net_gbp: float | None = None,
    sell_fx_rate: float | None = None,
    sell_fees_gbp: float | None = None,
) -> None:
    """Record the close of an open trade and calculate P&L."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT buy_price, quantity, buy_net_gbp FROM trades WHERE id = %s", (trade_id,)
            )
            row = cur.fetchone()
            if not row:
                logger.error("Trade %d not found", trade_id)
                return

            buy_price = row["buy_price"]
            quantity = row["quantity"]
            buy_net_gbp_stored = row["buy_net_gbp"]

            # Use real GBP cash flows when available; fall back to USD price diff.
            # Cash-flow signs are normalized in _pnl_from_cashflows(); this is
            # critical for the daily kill switch because broker APIs often
            # report buys as negative wallet impacts and sells as positive ones.
            if sell_net_gbp is not None and buy_net_gbp_stored is not None:
                pnl, pnl_pct = _pnl_from_cashflows(buy_net_gbp_stored, sell_net_gbp)
            else:
                pnl = (sell_price - buy_price) * quantity
                pnl_pct = ((sell_price - buy_price) / buy_price) * 100

            cur.execute(
                """UPDATE trades SET
                   sell_price = %s, sell_time = %s, exit_reason = %s,
                   profit_loss = %s, profit_loss_pct = %s, status = 'closed',
                   sell_order_id = %s, sell_net_gbp = %s, sell_fx_rate = %s, sell_fees_gbp = %s
                   WHERE id = %s""",
                (sell_price, _now_london(), exit_reason, pnl, pnl_pct,
                 sell_order_id, sell_net_gbp, sell_fx_rate, sell_fees_gbp, trade_id),
            )
            logger.info(
                "Trade %d closed: reason=%s P&L=£%.2f (%.2f%%)",
                trade_id, exit_reason, pnl, pnl_pct,
            )


def get_open_trades() -> list[dict]:
    """Return currently open STRATEGY trades for the active trading mode only.

    v22: hand-opened positions (origin='manual') are excluded — this list
    drives the strategy monitor's take-profit, time stop and EOD flatten, none
    of which may ever act on a position you opened yourself."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM trades WHERE status = 'open' AND mode = %s "
                "AND origin = 'strategy'",
                (cfg.trading_mode,),
            )
            return [dict(r) for r in cur.fetchall()]


def was_recently_traded(ticker: str, hours: int = 24) -> bool:
    """Return True if this ticker has an open trade or was bought within the last `hours`."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM trades
                   WHERE ticker = %s
                   AND mode = %s
                   AND origin = 'strategy'
                   AND (status = 'open'
                        OR buy_time::timestamptz >= (NOW() - make_interval(hours => %s)))
                   LIMIT 1""",
                (ticker, cfg.trading_mode, hours),
            )
            return cur.fetchone() is not None


# ── Risk-control queries (v14) ────────────────────────────────────────────────
# All three back the portfolio-level gates in main.py: max open positions,
# max trades per day, and the daily loss kill switch.

def count_open_trades() -> int:
    """Number of currently open positions in the active trading mode."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) AS n FROM trades WHERE status = 'open' AND mode = %s "
                "AND origin = 'strategy'",
                (cfg.trading_mode,),
            )
            return int(cur.fetchone()["n"])


def count_trades_today() -> int:
    """Number of positions opened today (London calendar day, matching buy_time storage)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COUNT(*) AS n FROM trades
                   WHERE mode = %s
                     AND origin = 'strategy'
                     AND (buy_time::timestamptz AT TIME ZONE 'Europe/London')::date =
                         (NOW() AT TIME ZONE 'Europe/London')::date""",
                (cfg.trading_mode,),
            )
            return int(cur.fetchone()["n"])


_NYSE_CALENDAR = None  # lazily built once; mcal.get_calendar loads the full holiday set


def _nyse_calendar():
    """Module-cached NYSE calendar (mcal.get_calendar is expensive; build once)."""
    global _NYSE_CALENDAR
    if _NYSE_CALENDAR is None:
        import pandas_market_calendars as mcal
        _NYSE_CALENDAR = mcal.get_calendar("NYSE")
    return _NYSE_CALENDAR


def trading_days_since_last_trade() -> int | None:
    """
    Count COMPLETED NYSE sessions strictly after the most recent trade's entry.

    Backs the zero-trade-drought alert: a long stretch with signals flowing but
    no NEW entries is the silent-failure signature (2026-06-23: 9 sessions, last
    trade 2026-06-10). Returns 0 when the last entry was today or no session has
    closed since it, a positive count for an idle streak, and None when there are
    no trades at all (fresh DB — nothing to compare against).

    NOTE: this counts from the last ENTRY (buy_time), so a position bought N
    sessions ago and still held open is reported as an N-session entry-drought —
    that is intentional (the alert is about entries drying up, not about whether
    any position is held).

    Off-by-one safety (the reason this counts CLOSED sessions, not calendar
    days): the startup call can run at any hour, including between London midnight
    and the NYSE close, when the London calendar date is already "tomorrow" while
    today's US session has not finished. Bounding by sessions whose market_close
    is in the past avoids counting a not-yet-finished session as elapsed.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT MAX((buy_time::timestamptz AT TIME ZONE 'Europe/London')::date) AS d
                   FROM trades WHERE mode = %s AND origin = 'strategy'
                   AND buy_time IS NOT NULL""",
                (cfg.trading_mode,),
            )
            row = cur.fetchone()
    last = row["d"] if row else None
    if last is None:
        return None
    # No try/except here: a calendar-library failure must propagate rather than
    # collapse to None, since None already has a legitimate meaning above ("no
    # trades exist yet") that check_zero_trade_drought() reads as "don't alert."
    # A silently-swallowed calendar exception would defeat this exact tripwire —
    # the caller (main.py::check_zero_trade_drought) already wraps this whole
    # call in a try/except that logs at WARNING and bails, which is the correct
    # place to handle it.
    import pandas as pd
    now_utc = pd.Timestamp.now(tz="UTC")
    # Look from the day after the last entry through ~2 weeks ahead (covers any
    # realistic drought + holidays); end-bound generously, then filter by close.
    start = (last + timedelta(days=1)).isoformat()
    end = (now_utc.date() + timedelta(days=1)).isoformat()
    sched = _nyse_calendar().schedule(start_date=start, end_date=end)
    if sched.empty:
        return 0
    # Count only sessions whose close has already passed — a session still in
    # progress (or yet to open) is not an "elapsed" idle session.
    closed = sched[sched["market_close"] <= now_utc]
    return int(len(closed))


def drought_alerted_on_earlier_day() -> bool:
    """
    Has the CURRENT zero-trade drought already raised its critical alert on an
    earlier day? (v22.2)

    "Current drought" = every day after the most recent strategy entry. Today is
    excluded on purpose: a second check later the same day must re-attempt the
    critical row (which the per-day UNIQUE index then de-dupes), not downgrade
    to the daily warning on the very day the drought was first reported.

    Lets check_zero_trade_drought() alert ONCE per drought instead of once per
    day. Between 2026-08-26 and 2026-11-12 the critical event fired on 21 days;
    every one was a quiet stretch between earnings seasons, and a real
    orphan-position alert sat among them. Raises on a DB error — the caller
    treats an unanswerable question as "not yet alerted", i.e. it stays loud.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM system_events
                   WHERE event_type = 'zero_trade_session'
                     AND event_day < %s
                     AND event_day > COALESCE((
                         SELECT MAX((buy_time::timestamptz AT TIME ZONE 'Europe/London')::date)::text
                         FROM trades WHERE mode = %s AND origin = 'strategy'
                           AND buy_time IS NOT NULL), '')
                   LIMIT 1""",
                (_now_london()[:10], cfg.trading_mode),
            )
            return cur.fetchone() is not None


def get_loss_streak() -> tuple[int, str | None]:
    """
    Consecutive LOSING closed trades counting back from the most recent one,
    plus the sell_time of that most recent trade.

    Backs the losing-streak cooldown (v21.17). The daily kill switch measures
    the SIZE of the damage; this measures its SHAPE. Four stop-outs in a row
    usually means the regime is wrong today — a market where our catalyst edge
    is being overwhelmed by something else — not that the fifth signal is bad.
    Freqtrade ships the same idea as `StoplossGuard`; we had no equivalent, so
    the only thing standing between a bad tape and ten consecutive losses was
    MAX_TRADES_PER_DAY.

    Returns (0, None) when the most recent trade was a winner.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT profit_loss_pct, sell_time FROM trades
                   WHERE mode = %s AND origin = 'strategy'
                     AND status = 'closed' AND sell_time IS NOT NULL
                   ORDER BY sell_time DESC LIMIT 20""",
                (cfg.trading_mode,),
            )
            rows = cur.fetchall()
    streak, last_sell = 0, None
    for row in rows:
        pnl = row["profit_loss_pct"]
        # NULL P&L is unknown, not a loss — stop counting rather than guess.
        if pnl is None or float(pnl) >= 0:
            break
        if last_sell is None:
            last_sell = row["sell_time"]
        streak += 1
    return streak, last_sell


def get_drawdown_from_peak(lookback_days: int = 30) -> tuple[float, float, float] | None:
    """
    Return (current_value, peak_value, drawdown_pct) from portfolio_snapshots,
    or None when there aren't enough snapshots to judge.

    `drawdown_pct` is negative when below the peak.

    Backs the drawdown circuit breaker (v21.17). MAX_DAILY_LOSS_PCT resets at
    midnight, so a strategy losing 1.9% a day indefinitely never trips
    anything — it just bleeds. Peak-to-trough equity decline is the standard
    risk metric precisely because it is the one a daily limit cannot see.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT total_value, snapshot_at FROM portfolio_snapshots
                   WHERE snapshot_at::timestamptz >= NOW() - make_interval(days => %s)
                   ORDER BY snapshot_at""",
                (int(lookback_days),),
            )
            rows = cur.fetchall()
    values = [float(r["total_value"]) for r in rows
              if r["total_value"] is not None and float(r["total_value"]) > 0]
    # Two snapshots cannot describe a peak-to-trough path; refuse to answer
    # rather than report a meaningless drawdown from a single reading.
    if len(values) < 3:
        return None
    current = values[-1]
    peak = max(values)
    if peak <= 0:
        return None
    return current, peak, (current - peak) / peak * 100.0


def get_today_realized_pnl() -> float:
    """
    Sum of realized P&L (GBP) for trades CLOSED today. Backs the daily kill
    switch: once this drops below −(max_daily_loss_pct% of portfolio), no new
    positions are opened until tomorrow. Realized-only by design — unrealized
    swings on open positions shouldn't toggle the switch on and off.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT COALESCE(SUM(profit_loss), 0) AS pnl FROM trades
                   WHERE mode = %s
                     AND origin = 'strategy'
                     AND status = 'closed'
                     AND sell_time IS NOT NULL
                     AND (sell_time::timestamptz AT TIME ZONE 'Europe/London')::date =
                         (NOW() AT TIME ZONE 'Europe/London')::date""",
                (cfg.trading_mode,),
            )
            return float(cur.fetchone()["pnl"])


def set_tp_order_id(trade_id: int, tp_order_id: str | None) -> None:
    """Attach (or clear) the resting take-profit limit order id on a trade.

    Legacy (pre-v20) trades only — new trades rest a stop, not a TP."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE trades SET tp_order_id = %s WHERE id = %s",
                (tp_order_id, trade_id),
            )


def set_stop_order_id(trade_id: int, stop_order_id: str | None) -> None:
    """Attach (or clear) the resting stop-loss order id on a trade (v20)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE trades SET stop_order_id = %s WHERE id = %s",
                (stop_order_id, trade_id),
            )


def set_ratchet_armed(trade_id: int) -> None:
    """Mark the breakeven ratchet as fired for a trade (v20.1, durable —
    survives restarts so the polled-breakeven fallback can't regress)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE trades SET ratchet_armed = 1 WHERE id = %s",
                (trade_id,),
            )


def update_trade_excursion(trade_id: int, gain_pct: float) -> None:
    """
    Record one observed unrealised P&L reading against a trade's running
    extremes (v21.10 — MFE/MAE instrumentation).

    Widen-only, computed in SQL via GREATEST/LEAST so concurrent or
    out-of-order updates can never narrow an extreme already seen, and so a
    monitor restart mid-position resumes from the persisted values rather
    than resetting them. NULL-safe: COALESCE seeds the first reading.

    Pure observability — no exit decision reads these columns. See the
    schema comment in init_db() for why this exists.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE trades
                      SET max_favorable_pct = GREATEST(COALESCE(max_favorable_pct, %s), %s),
                          max_adverse_pct   = LEAST(COALESCE(max_adverse_pct, %s), %s)
                    WHERE id = %s""",
                (gain_pct, gain_pct, gain_pct, gain_pct, trade_id),
            )


# ── Manual positions (v22) ────────────────────────────────────────────────────
# Positions bought by hand and adopted by monitor/manual_positions.py. Every
# write below is scoped `origin = 'manual'` in its WHERE clause, so none of them
# can modify a strategy trade even if handed a strategy trade's id.

def open_manual_trade(
    ticker: str,
    quantity: float,
    buy_price: float,
    mode: str,
    buy_time: str,
    trail_high_price: float,
    trail_stop_price: float,
) -> int:
    """
    Record a hand-opened position the manager has just adopted. Returns the id.

    Quantity and price come from the BROKER's portfolio entry, not from a fill
    this system observed — so buy_net_gbp / fx / fees are unknown and stay NULL,
    and close_trade() falls back to the USD price difference for its P&L.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO trades
                   (mode, origin, ticker, quantity, buy_price, buy_time, status,
                    trail_high_price, trail_stop_price)
                   VALUES (%s, 'manual', %s, %s, %s, %s, 'open', %s, %s)
                   RETURNING id""",
                (mode, ticker, quantity, buy_price, buy_time,
                 trail_high_price, trail_stop_price),
            )
            row_id = cur.fetchone()["id"]
            logger.info(
                "Manual trade adopted: %s × %.4f @ $%.4f (mode=%s, id=%d)",
                ticker, quantity, buy_price, mode, row_id,
            )
            return row_id


def get_open_manual_trades(mode: str) -> list[dict]:
    """Open hand-opened positions in `mode`'s account, oldest first."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM trades
                   WHERE status = 'open' AND origin = 'manual' AND mode = %s
                   ORDER BY id""",
                (mode,),
            )
            return [dict(r) for r in cur.fetchall()]


def raise_manual_trail(
    trade_id: int,
    high: float | None = None,
    stop: float | None = None,
) -> None:
    """
    Raise the trailing anchor and/or the stop level. WIDEN-ONLY, in SQL.

    GREATEST() ignores a NULL argument in PostgreSQL, so passing None for
    either value leaves that column untouched, and a lower value than the one
    already stored is silently ignored. A trailing stop that can be LOWERED —
    by a restart that recomputes from the buy price, a stale quote, or two
    writers racing — is not a trailing stop, so the database refuses it.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE trades
                      SET trail_high_price = GREATEST(trail_high_price, %s),
                          trail_stop_price = GREATEST(trail_stop_price, %s)
                    WHERE id = %s AND origin = 'manual'""",
                (high, stop, trade_id),
            )


def update_manual_position(trade_id: int, quantity: float, buy_price: float) -> None:
    """Follow a size change made by hand (bought more / sold part) in the app."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE trades SET quantity = %s, buy_price = %s
                    WHERE id = %s AND origin = 'manual' AND status = 'open'""",
                (quantity, buy_price, trade_id),
            )


# ── Sentiment eval loop (v14) ─────────────────────────────────────────────────

def save_sentiment_scores(rows: list[dict]) -> None:
    """
    Persist a batch of Claude classifications (one row per article+ticker).
    Called for EVERY scored article regardless of sentiment — this is the
    dataset the nightly forward-returns job and prompt evaluation run on.
    """
    if not rows:
        return
    now = _now_london()
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO sentiment_scores
                   (article_id, ticker, headline, sentiment, confidence,
                    catalyst_type, already_moved, catalyst_magnitude,
                    published_at, scored_at, is_subject)
                   VALUES (%(article_id)s, %(ticker)s, %(headline)s, %(sentiment)s,
                           %(confidence)s, %(catalyst_type)s, %(already_moved)s,
                           %(catalyst_magnitude)s, %(published_at)s, %(scored_at)s,
                           %(is_subject)s)""",
                [{**r, "already_moved": int(r.get("already_moved", False)),
                  "catalyst_magnitude": r.get("catalyst_magnitude"),
                  "is_subject": r.get("is_subject"),
                  "scored_at": now}
                 for r in rows],
            )


def get_scores_missing_returns(limit: int = 500) -> list[dict]:
    """Scored articles that don't yet have forward returns computed."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT * FROM sentiment_scores
                   WHERE returns_computed_at IS NULL
                   ORDER BY id ASC LIMIT %s""",
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]


# Deploy date of the forward-return open-anchoring fix. Rows computed BEFORE
# this date by the old publish-time anchoring recorded exact-zero returns for
# every out-of-session article (both window endpoints resolved to the same
# first RTH bar). returns_computed_at is ISO text, so comparing against this
# date prefix is lexicographically correct.
_FWD_RETURN_FIX_DEPLOYED = "2026-07-03"


def reset_contaminated_forward_returns(cutoff: str = _FWD_RETURN_FIX_DEPLOYED) -> int:
    """
    One-time repair for the pre-fix anchoring bug: null out returns for rows
    whose 5/15/60-min forward returns are ALL exactly 0.0 and were computed
    before the fix deployed, so the nightly job recomputes them with the
    corrected open-anchoring. Genuine all-zero rows are vanishingly rare (a
    stock printing identical closes across all three windows) and recomputing
    them is harmless. Self-limiting: recomputed rows carry a fresh
    returns_computed_at past the cutoff and never match again; rows already
    older than yfinance's ~30-day 1-min window resolve to NULL and are marked
    computed, ending their participation.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE sentiment_scores
                   SET fwd_return_5m = NULL, fwd_return_15m = NULL,
                       fwd_return_60m = NULL, returns_computed_at = NULL
                   WHERE returns_computed_at IS NOT NULL
                     AND returns_computed_at < %s
                     AND fwd_return_5m = 0
                     AND fwd_return_15m = 0
                     AND fwd_return_60m = 0""",
                (cutoff,),
            )
            return cur.rowcount


# Deploy date of the 120m/EOD forward-return columns (added 2026-07-20). Rows
# computed BEFORE this date carry NULL in the new columns because the old job
# never measured those horizons. reset_for_extended_returns() re-opens the
# recent (still in yfinance's 1-min window) subset once so they refill with all
# five horizons; self-limiting exactly like _FWD_RETURN_FIX_DEPLOYED.
_FWD_RETURN_120M_DEPLOYED = "2026-07-20"


def update_forward_returns(
    score_id: int,
    r5: float | None,
    r15: float | None,
    r60: float | None,
    r120: float | None = None,
    reod: float | None = None,
) -> None:
    """
    Fill in the forward returns for one scored article.

    COALESCE-guarded so a recompute that comes back NULL for a horizon (e.g. a
    transient yfinance miss, or a late-day article whose 120-min window runs
    past the close) never clobbers a value an earlier run already measured.
    returns_computed_at is always advanced, so the row leaves the pending set.
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE sentiment_scores
                   SET fwd_return_5m   = COALESCE(%s, fwd_return_5m),
                       fwd_return_15m  = COALESCE(%s, fwd_return_15m),
                       fwd_return_60m  = COALESCE(%s, fwd_return_60m),
                       fwd_return_120m = COALESCE(%s, fwd_return_120m),
                       fwd_return_eod  = COALESCE(%s, fwd_return_eod),
                       returns_computed_at = %s
                   WHERE id = %s""",
                (r5, r15, r60, r120, reod, _now_london(), score_id),
            )


def reset_for_extended_returns(
    cutoff: str = _FWD_RETURN_120M_DEPLOYED, lookback_days: int = 25
) -> int:
    """
    One-time backfill of the 120m/EOD columns onto RECENT already-computed rows.

    Only rows scored within the last `lookback_days` are eligible — beyond
    yfinance's ~30-day 1-min history there is no data to fetch, so re-opening
    older rows would just churn them to NULL. Clearing returns_computed_at pushes
    the eligible rows back through the normal nightly path, where they recompute
    with all five horizons. Self-limiting: reprocessed rows get a fresh
    returns_computed_at at/after the cutoff and never match this predicate again
    (so late-day rows whose 120m window is genuinely unavailable are not retried
    forever). scored_at / returns_computed_at are ISO text; prefix comparison is
    lexicographically correct.
    """
    floor_day = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE sentiment_scores
                   SET returns_computed_at = NULL
                   WHERE returns_computed_at IS NOT NULL
                     AND returns_computed_at < %s
                     AND fwd_return_120m IS NULL
                     AND scored_at >= %s""",
                (cutoff, floor_day),
            )
            return cur.rowcount


# Deploy date of the forward_returns ticker-symbol fix (2026-07-22): the
# nightly job used to derive the yfinance symbol with a naive
# `ticker.split("_")[0]`, which mangles any T212 code that isn't the plain
# SYMBOL_US_EQ shape (FLY1_US_EQ, SMCIl_EQ, ETF "_EQ"-without-"_US" codes,
# ...) into a nonexistent ticker — yfinance then fails ("possibly delisted")
# and the row is permanently marked computed with all-NULL returns. Found via
# the 2026-07-22 SMCI investigation: 61 distinct malformed ticker codes, 400+
# poisoned rows, 5,000+ log errors over the prior 30 days. The fix reuses
# trading.executor.t212_to_symbol (already correct, already used by the live
# quote path) instead of reimplementing the split here.
_TICKER_FIX_DEPLOYED = "2026-07-22"


def reset_for_ticker_fix(
    cutoff: str = _TICKER_FIX_DEPLOYED, lookback_days: int = 25
) -> int:
    """
    One-time repair for the naive-symbol-split bug: null out returns_computed_at
    for rows whose forward returns are ALL NULL (the failure signature — a
    malformed symbol never got a single bar back from yfinance) and were
    computed before the fix deployed, so the nightly job recomputes them with
    the corrected t212_to_symbol mapping. Rows whose no-data outcome is
    genuine (real delisting, OTC, too-recent IPO) simply fail again — harmless,
    and self-limiting: recomputed rows carry a fresh returns_computed_at at/after
    the cutoff and never match this predicate again. Only rows scored within
    lookback_days are eligible — beyond yfinance's ~30-day 1-min window there is
    no data to recover regardless of the symbol fix.
    """
    floor_day = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE sentiment_scores
                   SET returns_computed_at = NULL
                   WHERE returns_computed_at IS NOT NULL
                     AND returns_computed_at < %s
                     AND fwd_return_5m IS NULL
                     AND fwd_return_15m IS NULL
                     AND fwd_return_60m IS NULL
                     AND fwd_return_120m IS NULL
                     AND fwd_return_eod IS NULL
                     AND scored_at >= %s""",
                (cutoff, floor_day),
            )
            return cur.rowcount


# ── Pre-market candidates (v14) ───────────────────────────────────────────────

def is_premarket_candidate_seen(article_id: str, ticker: str) -> bool:
    """Dedup predicate for the pre-market scanner (mirrors is_article_seen)."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM premarket_candidates WHERE article_id = %s AND ticker = %s LIMIT 1",
                (article_id, ticker),
            )
            return cur.fetchone() is not None


def save_premarket_candidate(
    article_id: str, ticker: str, headline: str,
    catalyst_type: str, confidence: float, published_at: str,
    catalyst_magnitude: int | None = None,
) -> int:
    """Add a scored pre-market article to the at-open watchlist."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO premarket_candidates
                   (article_id, ticker, headline, catalyst_type, confidence,
                    published_at, created_at, status, catalyst_magnitude)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s)
                   RETURNING id""",
                (article_id, ticker, headline, catalyst_type, confidence,
                 published_at, _now_london(), catalyst_magnitude),
            )
            return cur.fetchone()["id"]


def get_pending_premarket_candidates() -> list[dict]:
    """All watchlist entries awaiting at-open evaluation."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM premarket_candidates WHERE status = 'pending' ORDER BY confidence DESC"
            )
            return [dict(r) for r in cur.fetchall()]


def update_premarket_candidate(candidate_id: int, status: str, eval_note: str | None = None) -> None:
    """Mark a candidate traded / rejected / expired after at-open evaluation."""
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE premarket_candidates SET status = %s, eval_note = %s WHERE id = %s",
                (status, eval_note, candidate_id),
            )


# ── Heartbeat (v14) ───────────────────────────────────────────────────────────

def touch_heartbeat(job: str) -> None:
    """
    Record liveness for a scheduler job. The 2026-06-11 outage (18h crash
    loop) went unnoticed because nothing watched the process — Grafana now
    alerts when this timestamp goes stale (query in docs/algorithm.md).
    """
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO heartbeat (job, last_beat_at) VALUES (%s, %s)
                   ON CONFLICT (job) DO UPDATE SET last_beat_at = EXCLUDED.last_beat_at""",
                (job, _now_london()),
            )


# ── System events (v17: outage/degradation observability) ──────────────────────

# Event types that mean the system CANNOT trade even though it's "up". These are
# the silent-failure class — recording them is what turns a 9-session zero-trade
# drought into something an alert fires on. Kept here so callers use stable names.
_CRITICAL_EVENT_TYPES = {
    "twelvedata_credits_exhausted",
    "claude_billing_error",
    "claude_auth_error",
    # Raised ONCE per drought (v22.2) — on the first day it crosses
    # ZERO_TRADE_ALERT_SESSIONS. Every later day of the same drought records
    # `zero_trade_session_ongoing` instead, deliberately NOT in this set: the
    # drought stays visible in the events panel without paging every day. It
    # stays critical at all because it is the tripwire for failures nothing
    # else detects (June 2026: nine silent sessions behind a data collapse);
    # demoting it outright would make that failure silent again.
    "zero_trade_session",
    # Truncation produces the identical operational state to a billing error —
    # no scores, therefore no signals, therefore no trades — and unlike an empty
    # batch it CANNOT self-heal: the remedy is a code change and a redeploy.
    # It was landing at 'warning' while the documented Grafana alert queries
    # `WHERE severity = 'critical'`, so a session-long scoring blackout raised
    # no alert at all.
    "claude_truncated_batch",
    # A reconciliation divergence means our record of what we own and the
    # broker's disagree, and neither direction can self-heal.
    #
    # `orphan_position` (broker holds it, DB does not) is the more dangerous of
    # the two: nothing manages that position — no resting stop, no take-profit,
    # no time stop, no EOD flatten — because every one of those is driven off a
    # DB row that does not exist. On 2026-09-08 a PM_US_EQ limit buy filled
    # while `get_order_status()` returned None (the lookup failed, which is NOT
    # the same as "absent"), the cancel then failed because the order had
    # already filled, and `open_trade()` was never reached. Reconciliation
    # detected it correctly 60 seconds later and logged CRITICAL every minute
    # for 29 hours — roughly 1,650 times — but recorded NO system_event, so the
    # documented Grafana alert (which queries severity='critical' in
    # system_events) never fired and the position sat unmanaged until it was
    # noticed by eye. Detection was never the problem; notification was.
    #
    # `phantom_position` (DB holds it, broker does not) is the mirror: we
    # believe we are exposed when we are not, so the daily-loss and drawdown
    # gates are reasoning about a position that isn't there.
    "orphan_position",
    "phantom_position",
    # v22 manual positions — each means a REAL-MONEY position is, or may be,
    # without the protection you think it has:
    #   manual_stop_unprotected   — regular hours, no resting stop for minutes
    #   manual_below_stop         — price is already below the configured stop,
    #                               so no stop can be placed (a sell stop above
    #                               the market is not a valid order)
    #   manual_account_unreachable — the account's API key does not work, so
    #                               nothing can be adopted or protected at all
    # The informational ones (adopted / closed / standing by for your own
    # order) stay 'warning'.
    "manual_stop_unprotected",
    "manual_below_stop",
    "manual_account_unreachable",
    # NOT critical, and deliberately so (v21.16): `claude_cache_ineffective`
    # means every call is paying full input price for a rubric that should be
    # cached — a cost regression, not a trading outage. Nothing stops being
    # scored and no trade is affected. Adding it here would page a human out of
    # hours for a billing inefficiency and dilute the signal of the four event
    # types above, each of which means the system has stopped working. It is
    # surfaced as a Grafana panel ("Prompt cache hit rate") instead. This
    # exclusion is a decision, not the v21.15.1 oversight repeating itself.
    #
    # Also NOT critical, for the same reason (v22.3): `alpaca_news_unavailable`
    # (credentials/plan refused) and `alpaca_news_down` (not streaming for 10
    # min). The Massive poll keeps running throughout, so a dead push stream
    # costs a few seconds of latency and no coverage — not a trading outage.
}


def record_classifier_call(provider: str, model: str, batch_size: int,
                           latency_ms: int | None, ok: bool,
                           scored_count: int = 0,
                           error_type: str | None = None,
                           error_detail: str | None = None,
                           tokens_in: int | None = None,
                           tokens_out: int | None = None,
                           tokens_cached: int | None = None) -> None:
    """
    Record one classifier API call — the latency and liveness dataset.

    Best-effort: any failure here is swallowed. Observability must never break
    the news path, and it especially must not turn a Claude outage into a
    second, self-inflicted failure.

    FAILED calls matter as much as successful ones — `ok=false` rows are the
    liveness record. Never skip writing one because the call errored.
    """
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO classifier_calls
                       (provider, model, called_at, batch_size, latency_ms, ok,
                        scored_count, error_type, error_detail,
                        tokens_in, tokens_out, tokens_cached)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (provider, model, _now_london(), batch_size, latency_ms, ok,
                     scored_count, error_type,
                     (error_detail or "")[:500] or None,
                     tokens_in, tokens_out, tokens_cached),
                )
    except Exception as exc:
        logger.debug("Could not record classifier_call for %s: %s", provider, exc)


def save_qwen_scores(rows: list[dict], model: str) -> int:
    """
    Persist shadow-mode Qwen classifications. Returns rows actually inserted.

    ON CONFLICT DO NOTHING against the UNIQUE(article_id) index: an article is
    scored once per provider, so a retried or overlapping batch cannot
    double-count and skew the agreement statistics against Claude.

    Best-effort — shadow data is never worth failing a news cycle over.
    """
    if not rows:
        return 0
    now = _now_london()
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """INSERT INTO qwen_scores
                       (article_id, ticker, headline, sentiment, confidence,
                        catalyst_type, already_moved, catalyst_magnitude,
                        model, scored_at)
                       VALUES (%(article_id)s, %(ticker)s, %(headline)s,
                               %(sentiment)s, %(confidence)s, %(catalyst_type)s,
                               %(already_moved)s, %(catalyst_magnitude)s,
                               %(model)s, %(scored_at)s)
                       ON CONFLICT (article_id) DO NOTHING""",
                    [{**r,
                      "already_moved": int(r.get("already_moved", False)),
                      "catalyst_magnitude": r.get("catalyst_magnitude"),
                      "model": model, "scored_at": now}
                     for r in rows],
                )
                return cur.rowcount or 0
    except Exception as exc:
        logger.debug("Could not save qwen_scores: %s", exc)
        return 0


def save_news_arrivals(rows: list[dict]) -> int:
    """
    Persist first-sighting times per news source (v22.3). Returns rows inserted.

    ON CONFLICT DO NOTHING: the first sighting is the measurement, so a later
    duplicate (a restart re-seeing the same article) must never overwrite it.

    Raises on a database error, unlike its best-effort siblings: the caller
    keeps the rows and retries on the next flush, so a short outage loses
    nothing.
    """
    if not rows:
        return 0
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.executemany(
                """INSERT INTO news_arrivals
                   (article_id, source, url, title, published_at, received_at)
                   VALUES (%(article_id)s, %(source)s, %(url)s, %(title)s,
                           %(published_at)s, %(received_at)s)
                   ON CONFLICT (article_id, source) DO NOTHING""",
                rows,
            )
            return cur.rowcount or 0


def record_system_event(event_type: str, detail: str = "") -> None:
    """
    Append a system event (outage / degradation marker). Best-effort: any failure
    is swallowed so observability can never break the trading/news path.

    Severity is derived from the event type — billing/auth/credit-exhaustion are
    'critical' (no self-heal, needs a human), everything else 'warning'.
    De-dupes within the same London day: at most one row per (event_type, day),
    enforced ATOMICALLY by a UNIQUE(event_type, event_day) index + ON CONFLICT
    DO NOTHING, so concurrent callers (8-worker premarket pool, or startup racing
    the cron) can't both insert.
    """
    severity = "critical" if event_type in _CRITICAL_EVENT_TYPES else "warning"
    try:
        now = _now_london()
        event_day = now[:10]  # 'YYYY-MM-DD' prefix of the London ISO ts
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO system_events
                           (event_type, severity, detail, created_at, event_day)
                       VALUES (%s, %s, %s, %s, %s)
                       ON CONFLICT (event_type, event_day) DO NOTHING""",
                    (event_type, severity, detail[:500], now, event_day),
                )
                inserted = cur.rowcount > 0
        if inserted:
            logger.info("system_event recorded: [%s/%s] %s", severity, event_type, detail[:120])
    except Exception as exc:
        logger.debug("record_system_event(%s) failed: %s", event_type, exc)


# ── Portfolio snapshots ───────────────────────────────────────────────────────

def save_snapshot(total_value: float, cash: Optional[float] = None) -> None:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO portfolio_snapshots (total_value, cash, snapshot_at)
                   VALUES (%s, %s, %s)""",
                (total_value, cash, _now_london()),
            )

