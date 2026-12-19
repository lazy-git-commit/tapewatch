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
Which news feed delivers first? Alpaca push vs Massive poll (v22.3).

Reads `news_arrivals` — no API calls, no side effects. Each row is the FIRST
time one source delivered one article, stamped on the same host clock:

    alpaca_ws     the moment the WebSocket frame arrived
    massive_rest  the moment the poll that first contained it returned

The poll's time therefore INCLUDES our wait for the next poll, which is the
point: the question is when the system could first act, not when the vendor
indexed the story.

Articles are paired across sources on id, then URL, then headline, because
Alpaca's docs do not say its ids are Benzinga's. The report says which key
paired each article, which answers that question from data.

Only pairs whose Massive sighting fell inside US regular hours are judged by
default: the poll runs every 10s then, every 60s in the pre-market scan, and
not at all overnight, so an out-of-hours "lead" measures our schedule, not
the feed.

USAGE
    python -m analysis.news_latency                # last 7 days, regular hours
    python -m analysis.news_latency --days 30 --all-hours
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime, time as dtime

import pytz

from news.alpaca_stream import _norm_url
from storage.database import get_conn

_ET = pytz.timezone("America/New_York")
_RTH = (dtime(9, 30), dtime(16, 0))


def _rows(sql: str, params=()) -> list[dict]:
    with get_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(sql, params)
            return [dict(r) for r in cur.fetchall()]


def _pct(values: list[float], q: float):
    if not values:
        return None
    s = sorted(values)
    return s[min(int(round(q * (len(s) - 1))), len(s) - 1)]


def _norm(value) -> str:
    return " ".join(value.split()).lower() if isinstance(value, str) else ""


def in_regular_hours(ts: datetime) -> bool:
    """Weekday 09:30–16:00 ET. Holidays/early closes are not excluded (analysis only)."""
    et = ts.astimezone(_ET)
    return et.weekday() < 5 and _RTH[0] <= et.time() < _RTH[1]


def pair_arrivals(rows: list[dict]) -> dict:
    """
    Pair alpaca_ws and massive_rest sightings of the same story.

    Returns {"pairs": [{lead_s, massive_at, alpaca_at, key}], "alpaca_only": n,
    "massive_only": n}. lead_s > 0 means the push arrived first.
    """
    alpaca = [r for r in rows if r.get("source") == "alpaca_ws"]
    massive = [r for r in rows if r.get("source") == "massive_rest"]
    by = {"id": {}, "url": {}, "title": {}}
    for r in alpaca:
        for kind, val in (("id", str(r.get("article_id") or "")),
                          ("url", _norm_url(r.get("url"))),
                          ("title", _norm(r.get("title")))):
            if val:
                by[kind].setdefault(val, r)

    used: set[int] = set()
    pairs = []
    massive_only = 0
    for m in massive:
        match = None
        for kind, val in (("id", str(m.get("article_id") or "")),
                          ("url", _norm_url(m.get("url"))),
                          ("title", _norm(m.get("title")))):
            cand = by[kind].get(val) if val else None
            if cand is not None and id(cand) not in used:
                match = (kind, cand)
                break
        if match is None:
            massive_only += 1
            continue
        kind, a = match
        used.add(id(a))
        pairs.append({
            "key": kind,
            "massive_at": m["received_at"],
            "alpaca_at": a["received_at"],
            "lead_s": (m["received_at"] - a["received_at"]).total_seconds(),
        })
    return {"pairs": pairs, "alpaca_only": len(alpaca) - len(used),
            "massive_only": massive_only}


def delivery_delays(rows: list[dict], source: str, rth_only: bool) -> list[float]:
    """Seconds from the vendor's published timestamp to our receipt."""
    out = []
    for r in rows:
        if r.get("source") != source or r.get("published_at") is None:
            continue
        if rth_only and not in_regular_hours(r["received_at"]):
            continue
        out.append((r["received_at"] - r["published_at"]).total_seconds())
    return out


def summarise(rows: list[dict], rth_only: bool = True) -> dict:
    paired = pair_arrivals(rows)
    pairs = [p for p in paired["pairs"]
             if not rth_only or in_regular_hours(p["massive_at"])]
    leads = [p["lead_s"] for p in pairs]
    keys: dict[str, int] = {}
    for p in pairs:
        keys[p["key"]] = keys.get(p["key"], 0) + 1
    return {
        "pairs": len(pairs),
        "alpaca_first": sum(1 for x in leads if x > 0),
        "lead_p10": _pct(leads, 0.10),
        "lead_p50": _pct(leads, 0.50),
        "lead_p90": _pct(leads, 0.90),
        "paired_by": keys,
        "alpaca_only": paired["alpaca_only"],
        "massive_only": paired["massive_only"],
        "delay": {
            src: {"n": len(d), "p50": _pct(d, 0.5), "p90": _pct(d, 0.9)}
            for src in ("alpaca_ws", "massive_rest")
            for d in (delivery_delays(rows, src, rth_only),)
        },
    }


def _fmt(x) -> str:
    return "—" if x is None else f"{x:+.1f}s"


def main() -> int:
    logging.basicConfig(level=logging.WARNING)
    ap = argparse.ArgumentParser(description="Alpaca push vs Massive poll arrival times")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--all-hours", action="store_true",
                    help="include pairs outside US regular hours")
    args = ap.parse_args()

    rows = _rows(
        """SELECT article_id, source, url, title, published_at, received_at
           FROM news_arrivals
           WHERE received_at >= NOW() - make_interval(days => %s)""",
        (args.days,),
    )
    s = summarise(rows, rth_only=not args.all_hours)
    scope = "all hours" if args.all_hours else "US regular hours"

    print(f"\nNEWS ARRIVALS — last {args.days} days, {scope}")
    print("=" * 64)
    if not s["pairs"]:
        print("No article was seen by both feeds yet. Is the stream running?")
        print(f"  alpaca-only: {s['alpaca_only']}   massive-only: {s['massive_only']}")
        return 0
    share = 100.0 * s["alpaca_first"] / s["pairs"]
    print(f"Seen by both feeds: {s['pairs']}   (paired by {s['paired_by']})")
    print(f"Push arrived first: {s['alpaca_first']} ({share:.0f}%)")
    print(f"Push lead (Massive time − Alpaca time): p10 {_fmt(s['lead_p10'])}  "
          f"p50 {_fmt(s['lead_p50'])}  p90 {_fmt(s['lead_p90'])}")
    print("  positive = the push was earlier; the poll's figure includes its own wait")
    print(f"Only one feed: alpaca {s['alpaca_only']}, massive {s['massive_only']} "
          "(window edges, and Alpaca keeps only source=benzinga)")
    print("\nPublished → received, per feed:")
    for src, d in s["delay"].items():
        print(f"  {src:13s} n={d['n']:<5d} p50 {_fmt(d['p50'])}  p90 {_fmt(d['p90'])}")
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
