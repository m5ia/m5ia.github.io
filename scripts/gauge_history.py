#!/usr/bin/env python3
"""Daily history of every desk gauge, written to crypto/gauges_daily.csv.

Each row is computed as of the end of that UTC day, using only data that
existed by then (no look-ahead), with the same formulas as the live desk.

  python scripts/gauge_history.py            full rebuild from START (slow, ~3k downloads)

The hourly job (fetch_crypto.py) calls append_new_days() to add each new day
once its Binance archive files are published.

Differences from the live desk, by design:
- Funding bias uses the mean Hyperliquid funding of that UTC day (the desk uses
  the rolling last 24h).
- 24h move for squeeze risk is the daily close-to-close change of that day.
- Liquidation levels are swept with Binance 1h klines (the desk uses Hyperliquid
  1h candles, which only go back ~200 days). Prices differ by a few basis points.
"""
import csv
import io
import os
import sys
import urllib.error
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_crypto as fc  # noqa: E402

START = date(2025, 6, 1)
CSV_PATH = os.path.join(fc.ROOT, "gauges_daily.csv")
KL_DAILY = "https://data.binance.vision/data/futures/um/daily/klines/{s}/1h/{s}-1h-{d}.zip"
KL_MONTHLY = "https://data.binance.vision/data/futures/um/monthly/klines/{s}/1h/{s}-1h-{m}.zip"
TOP_N = 3

COLUMNS = (
    ["date", "coin", "close", "change_pct", "trend_mid", "trend_long",
     "funding_hourly_mean", "funding_ann_pct", "funding_bias",
     "oi_binance_coins", "oi_binance_usd", "oi_change_pct", "oi_pressure", "market_tension",
     "squeeze_long", "squeeze_short",
     "ls_top_position", "ls_top_account", "ls_global_account", "taker_buy_sell",
     "liq_long_total_usd", "liq_short_total_usd"]
    + [f"liq_above_{i}_{f}" for i in range(1, TOP_N + 1) for f in ("price", "usd", "dist_pct")]
    + [f"liq_below_{i}_{f}" for i in range(1, TOP_N + 1) for f in ("price", "usd", "dist_pct")]
)


def day_ms(d):
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp() * 1000)


def utc_date(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).date()


# ---------------------------------------------------------------- Binance 1h klines
def _zip_csv(url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "m5ia-crypto"})
            with urllib.request.urlopen(req, timeout=30) as r:
                z = zipfile.ZipFile(io.BytesIO(r.read()))
            with z.open(z.namelist()[0]) as f:
                return list(csv.reader(io.TextIOWrapper(f, "utf-8")))
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
        except Exception:
            pass
    return None


def _parse_klines(rows):
    out = []
    for row in rows or []:
        if not row or not row[0].isdigit():
            continue  # header line in newer files
        out.append([int(row[0]), float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])])
    return out


def klines_daily(symbol, days):
    """1h klines for a list of dates from daily files. Returns (klines, set of dates found)."""
    with ThreadPoolExecutor(max_workers=12) as ex:
        res = list(ex.map(lambda d: (d, _zip_csv(KL_DAILY.format(s=symbol, d=d.isoformat()))), days))
    out, found = [], set()
    for d, rows in res:
        if rows:
            found.add(d)
            out += _parse_klines(rows)
    return sorted(out), found


def klines_range(symbol, start, end):
    """1h klines from start to end (dates): monthly files where complete, daily files after."""
    months, d = [], start.replace(day=1)
    this_month = end.replace(day=1)
    while d < this_month:
        months.append(d.strftime("%Y-%m"))
        d = (d + timedelta(days=32)).replace(day=1)
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = list(ex.map(lambda m: (m, _zip_csv(KL_MONTHLY.format(s=symbol, m=m))), months))
    out, missing_days = [], []
    for m, rows in res:
        if rows:
            out += _parse_klines(rows)
        else:  # monthly file not out yet: fall back to that month's daily files
            md = date.fromisoformat(m + "-01")
            while md.strftime("%Y-%m") == m and md <= end:
                missing_days.append(md)
                md += timedelta(days=1)
    d = this_month
    while d <= end:
        missing_days.append(d)
        d += timedelta(days=1)
    extra, _ = klines_daily(symbol, missing_days)
    seen, merged = set(), []
    for k in sorted(out + extra):
        if k[0] not in seen:
            seen.add(k[0])
            merged.append(k)
    return merged


# ---------------------------------------------------------------- one row
def top_zones(liq, mark, above):
    """Largest TOP_N modeled zones: short liquidations above price, long liquidations below."""
    if not liq:
        return []
    idx = 3 if above else 2
    bins = [b for b in liq["bins"] if (b[0] >= mark if above else b[1] <= mark) and b[idx] > 0]
    bins.sort(key=lambda b: -b[idx])
    return [{"price": round((b[0] + b[1]) / 2, 6), "usd": b[idx],
             "dist_pct": round(((b[0] + b[1]) / 2 / mark - 1) * 100, 2)} for b in bins[:TOP_N]]


def row_for_day(coin, d, bn_daily, bn_hourly, fund_daily, d_candles, klines):
    """Gauges for coin as of the end of UTC day d, or None if inputs for d are missing."""
    ds = d.isoformat()
    bnd = [x for x in bn_daily if x["d"] <= ds][-fc.HIST_DAYS:]
    fund = [f for f in fund_daily if f[0] <= ds][-fc.HIST_DAYS:]
    candles = [k for k in d_candles if utc_date(k[0]) <= d]
    if not bnd or bnd[-1]["d"] != ds or not fund or fund[-1][0] != ds or not candles or utc_date(candles[-1][0]) != d:
        return None
    closes = [k[4] for k in candles]
    if len(closes) < 2:
        return None
    mark = closes[-1]
    change = (closes[-1] / closes[-2] - 1) * 100
    trend = fc.trend_scores(closes) or {}
    g = fc.gauges(bnd, fund, fund[-1][1], change, closes)
    end = day_ms(d) + fc.DAY
    liq = fc.liquidation_map([h for h in bn_hourly if h[0] < end], [k for k in klines if k[0] < end], mark, now=end)
    last = bnd[-1]
    prev_oi = bnd[-2]["oi"] if len(bnd) > 1 else None
    row = {
        "date": ds, "coin": coin, "close": mark, "change_pct": fc.r(change, 3),
        "trend_mid": trend.get("mid", {}).get("score"), "trend_long": trend.get("long", {}).get("score"),
        "funding_hourly_mean": f"{fund[-1][1]:.8f}", "funding_ann_pct": fc.r(fund[-1][1] * 24 * 365 * 100, 2),
        "funding_bias": g["fundingBias"],
        "oi_binance_coins": round(last["oi"], 2), "oi_binance_usd": round(last["oi"] * last["px"]),
        "oi_change_pct": fc.r((last["oi"] / prev_oi - 1) * 100, 3) if prev_oi else None,
        "oi_pressure": g["oiPressure"], "market_tension": g["tension"],
        "squeeze_long": (g["squeezeLong"] or {}).get("score"), "squeeze_short": (g["squeezeShort"] or {}).get("score"),
        "ls_top_position": fc.r(last["lsTop"], 4), "ls_top_account": fc.r(last["lsTopAcc"], 4),
        "ls_global_account": fc.r(last["lsGlobal"], 4), "taker_buy_sell": fc.r(last["taker"], 4),
        "liq_long_total_usd": liq["longTotal"] if liq else None, "liq_short_total_usd": liq["shortTotal"] if liq else None,
    }
    for side, above in (("above", True), ("below", False)):
        zones = top_zones(liq, mark, above)
        for i in range(TOP_N):
            z = zones[i] if i < len(zones) else {}
            for f in ("price", "usd", "dist_pct"):
                row[f"liq_{side}_{i + 1}_{f}"] = z.get(f)
    return row


# ---------------------------------------------------------------- csv io
def read_csv():
    try:
        with open(CSV_PATH, newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def write_csv(rows):
    rows = sorted(rows, key=lambda x: (x["date"], fc.COINS.index(x["coin"]) if x["coin"] in fc.COINS else 99))
    with open(CSV_PATH, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for row in rows:
            w.writerow({k: ("" if row.get(k) is None else row.get(k)) for k in COLUMNS})


# ---------------------------------------------------------------- hourly append
def append_new_days(inputs):
    """Add rows for days not yet in the CSV. inputs: {coin: (bn_daily, bn_hourly, fund_daily, d_candles)}.

    Uses the hourly job's caches (365 days of daily data, 45 days of hourly OI), which
    is all a new day needs. Returns the number of rows added.
    """
    rows = read_csv()
    if not rows:
        return 0  # no baseline yet: run the full rebuild first
    added = 0
    for coin, (bn_daily, bn_hourly, fund_daily, d_candles) in inputs.items():
        done = {x["date"] for x in rows if x["coin"] == coin}
        last_done = max(done) if done else (START - timedelta(days=1)).isoformat()
        todo = [date.fromisoformat(x["d"]) for x in bn_daily if x["d"] > last_done]
        if not todo:
            continue
        window = [todo[0] - timedelta(days=fc.LIQ_LOOKBACK_DAYS + 1) + timedelta(days=i)
                  for i in range((todo[-1] - todo[0]).days + fc.LIQ_LOOKBACK_DAYS + 2)]
        klines, found = klines_daily(coin + "USDT", window)
        for d in todo:
            if not bn_hourly or bn_hourly[0][0] > day_ms(d) - fc.LIQ_LOOKBACK_DAYS * fc.DAY:
                print(f"{coin} {d}: hourly OI cache too short for the liq map; run gauge_history.py to rebuild")
                break
            if d not in found:
                break  # kline file for d not published yet; try next hour
            row = row_for_day(coin, d, bn_daily, bn_hourly, fund_daily, d_candles, klines)
            if not row:
                break
            rows.append(row)
            added += 1
    if added:
        write_csv(rows)
    return added


# ---------------------------------------------------------------- full rebuild
def hl_funding_daily(coin, start):
    rows, cursor = [], day_ms(start)
    while True:
        batch = fc.hl({"type": "fundingHistory", "coin": coin, "startTime": cursor})
        if not batch:
            break
        rows += batch
        if len(batch) < 500:
            break
        cursor = batch[-1]["time"] + 1
    days, seen = {}, set()
    for f in rows:
        if f["time"] in seen:
            continue
        seen.add(f["time"])
        s = days.setdefault(utc_date(f["time"]).isoformat(), [0.0, 0])
        s[0] += float(f["fundingRate"])
        s[1] += 1
    today = datetime.now(timezone.utc).date().isoformat()
    return [[d, v[0] / v[1], v[1]] for d, v in sorted(days.items()) if v[1] and d < today]


def rebuild():
    today = datetime.now(timezone.utc).date()
    hist_start = START - timedelta(days=fc.HIST_DAYS + 5)
    rows = []
    for coin in fc.COINS:
        symbol = coin + "USDT"
        print(f"{coin}: Hyperliquid daily candles and funding")
        d_candles = fc.hl({"type": "candleSnapshot", "req": {"coin": coin, "interval": "1d",
                           "startTime": day_ms(START) - 400 * fc.DAY, "endTime": day_ms(today)}})
        d_candles = [[k["t"], float(k["o"]), float(k["h"]), float(k["l"]), float(k["c"]), float(k["v"])] for k in d_candles]
        fund_daily = hl_funding_daily(coin, hist_start)

        days = [hist_start + timedelta(days=i) for i in range((today - hist_start).days)]
        print(f"{coin}: {len(days)} Binance metrics files")
        with ThreadPoolExecutor(max_workers=16) as ex:
            res = list(ex.map(lambda d: (d, fc.bv_day(symbol, d)), days))
        bn_daily, bn_hourly = [], []
        for d, raw in res:
            parsed = fc.parse_bv_rows(d, raw) if raw else None
            if parsed:
                bn_daily.append(parsed[0])
                bn_hourly += parsed[1]
        print(f"{coin}: Binance 1h klines")
        klines = klines_range(symbol, START - timedelta(days=fc.LIQ_LOOKBACK_DAYS + 2), today - timedelta(days=1))
        kl_days = {utc_date(k[0]) for k in klines}

        d, n = START, 0
        while d < today:
            if d in kl_days:
                row = row_for_day(coin, d, bn_daily, bn_hourly, fund_daily, d_candles, klines)
                if row:
                    rows.append(row)
                    n += 1
            d += timedelta(days=1)
        print(f"{coin}: {n} days, {rows[-1]['date'] if n else '-'} latest")
    write_csv(rows)
    print(f"wrote {len(rows)} rows to {CSV_PATH}")


if __name__ == "__main__":
    rebuild()
