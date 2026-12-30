"""Daily per-coin mentions and sentiment from AssetFeed for the historical provider.

Run once before a backtest::

    uv run python -m nexus_data.historical.assetfeed

Needs ``ASSETFEED_API_KEY``. Rows go to ``data/fixtures/assetfeed_daily.jsonl`` and
``HistoricalNexusProvider`` exposes them as ``kol_heatmap`` for retail_hype_tracker.
Counts for day D are stored under D+1, so a bar never sees its own day or later.

API: https://assetfeed.com/market-data/api?utm_source=github&utm_medium=pr&utm_campaign=integrations&utm_content=ai-market-maker
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from datetime import date, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any

import httpx

from nexus_data.historical.catalog import data_root

API_URL = "https://api.assetfeed.com/api/v2/get_chart_data"
DEFAULT_COINS = {"BTC": "bitcoin", "ETH": "ethereum", "SOL": "solana"}
DEFAULT_DAYS = 7
_MIN_BASELINE_DAYS = 4
_BASELINE_SPAN_DAYS = 10
_PROBLEMS = {
    401: "AssetFeed refused the API key (HTTP 401). Check ASSETFEED_API_KEY.",
    403: "AssetFeed refused the request (HTTP 403). Check ASSETFEED_API_KEY; "
    "if you asked for more history, try --days 7.",
    429: "AssetFeed request limit reached (HTTP 429). Try again later.",
}


def rows_path(root: Path | None = None) -> Path:
    return (root or data_root()) / "fixtures" / "assetfeed_daily.jsonl"


def _fetch_series(client: httpx.Client, slug: str, kind: str, days: int) -> dict[str, float | None]:
    """``{date: value}`` for one coin; a null value means too few posts to tell."""
    resp = client.get(
        API_URL, params={"class": "crypto", "identifier": slug, "kind": kind, "days": days}
    )
    if resp.status_code in _PROBLEMS:
        raise RuntimeError(_PROBLEMS[resp.status_code])
    if resp.status_code != 200:
        raise RuntimeError(f"AssetFeed {kind} for {slug}: HTTP {resp.status_code}")
    body = resp.json()
    if not body.get("success"):
        raise RuntimeError(f"AssetFeed {kind} for {slug}: {body.get('error')}")
    return {str(p["date"]): p.get("value") for p in body["data"]["series"]}


def fetch_coins(
    coins: dict[str, str], *, days: int, client: httpx.Client
) -> dict[str, dict[str, dict[str, Any]]]:
    """``{observed_day: {symbol: {mention_count, sentiment_index?}}}``."""
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for symbol, slug in coins.items():
        mentions = _fetch_series(client, slug, "mentions", days)
        index = _fetch_series(client, slug, "index", days)
        for day, count in mentions.items():
            if count is None:
                continue
            rec: dict[str, Any] = {"mention_count": int(count)}
            if index.get(day) is not None:
                rec["sentiment_index"] = index[day]
            out.setdefault(day, {})[symbol] = rec
    return out


def _read_rows(path: Path) -> dict[str, dict[str, Any]]:
    """Stored rows keyed by the bar date they become available on."""
    if not path.is_file():
        return {}
    rows = (json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line)
    return {row["date"]: row for row in rows}


@lru_cache(maxsize=2)
def _cached_rows(path_str: str) -> dict[str, dict[str, Any]]:
    return _read_rows(Path(path_str))


def write_rows(fetched: dict[str, dict[str, dict[str, Any]]], *, root: Path | None = None) -> Path:
    """Merge into the stored rows, so repeated runs build up a longer history."""
    path = rows_path(root)
    rows = _read_rows(path)
    for observed, coins in fetched.items():
        available = (date.fromisoformat(observed) + timedelta(days=1)).isoformat()
        row = rows.setdefault(available, {"date": available, "observed": observed, "coins": {}})
        row["coins"].update(coins)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(json.dumps(rows[d]) + "\n" for d in sorted(rows)), encoding="utf-8")
    tmp.replace(path)
    _cached_rows.cache_clear()
    return path


def _mention_z(rows: dict[str, dict[str, Any]], day: str, symbol: str) -> float | None:
    """Weekday mentions against recent weekdays; no score for weekends or short history."""
    row = rows[day]
    if date.fromisoformat(row["observed"]).weekday() >= 5:
        return None
    baseline: list[int] = []
    for back in range(1, _BASELINE_SPAN_DAYS + 1):
        prev = rows.get((date.fromisoformat(day) - timedelta(days=back)).isoformat())
        if not prev or date.fromisoformat(prev["observed"]).weekday() >= 5:
            continue
        rec = prev["coins"].get(symbol)
        if rec:
            baseline.append(rec["mention_count"])
    if len(baseline) < _MIN_BASELINE_DAYS:
        return None
    mean = statistics.fmean(baseline)
    if mean <= 0:
        return None
    # Floor the spread at 10% of the mean: a few very similar days must not inflate the score.
    spread = max(statistics.pstdev(baseline), 0.1 * mean)
    z = (row["coins"][symbol]["mention_count"] - mean) / spread
    return round(max(-3.0, min(3.0, z)), 2)


def load_heatmap_rows(day: str, *, root: Path | None = None) -> list[dict[str, Any]]:
    """Heatmap rows for one bar date. Coins without a sentiment value are left out."""
    rows = _cached_rows(str(rows_path(root)))
    out: list[dict[str, Any]] = []
    for symbol, rec in ((rows.get(day) or {}).get("coins") or {}).items():
        index = rec.get("sentiment_index")
        if index is None:
            continue
        cell: dict[str, Any] = {
            "symbol": f"{symbol}USDT",
            "mention_count": rec["mention_count"],
            # Proxy: the 0-100 sentiment index scaled to 0-1, not a share of bullish posts.
            "bullish_ratio": index / 100.0,
        }
        z = _mention_z(rows, day, symbol)
        if z is not None:
            cell["mention_z_score"] = z
        out.append(cell)
    return out


def _parse_coin(value: str) -> tuple[str, str]:
    symbol, _, slug = value.partition("=")
    symbol = symbol.strip().upper()
    slug = slug.strip() or DEFAULT_COINS.get(symbol, "")
    if not symbol or not slug:
        raise argparse.ArgumentTypeError(f"use SYMBOL=slug for {value!r}, e.g. BTC=bitcoin")
    return symbol, slug


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(prog="python -m nexus_data.historical.assetfeed")
    parser.add_argument(
        "--coin",
        action="append",
        type=_parse_coin,
        help="SYMBOL or SYMBOL=slug, repeatable (default: BTC, ETH, SOL)",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_DAYS,
        choices=(3, 7, 14, 30, 90, 180, 365),
        help="days of history to request (default: 7)",
    )
    args = parser.parse_args(argv)

    load_dotenv()
    key = (os.getenv("ASSETFEED_API_KEY") or "").strip()
    if not key:
        print("Set ASSETFEED_API_KEY first.", file=sys.stderr)
        return 1

    coins = dict(args.coin) if args.coin else DEFAULT_COINS
    try:
        with httpx.Client(headers={"Authorization": f"Bearer {key}"}, timeout=30.0) as client:
            fetched = fetch_coins(coins, days=args.days, client=client)
    except (httpx.HTTPError, RuntimeError, KeyError, ValueError) as e:
        print(f"Nothing written: {e}", file=sys.stderr)
        return 1
    if not fetched:
        print("Nothing written: AssetFeed returned no days.", file=sys.stderr)
        return 1

    path = write_rows(fetched)
    first, last = (date.fromisoformat(d) + timedelta(days=1) for d in (min(fetched), max(fetched)))
    print(f"Wrote {path}: bar dates {first} to {last}. Other bar dates are unchanged.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
