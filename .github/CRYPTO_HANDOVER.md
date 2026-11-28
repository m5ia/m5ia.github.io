# Crypto desk: handover

You are taking over the upkeep of a personal crypto trading dashboard at **m5ia.com/crypto**, which lives in this repo (`m5ia/m5ia.github.io`, served by GitHub Pages). Your job is to keep the hourly data refresh healthy and fix things when they break. This file is the full brief.

## Ground rules

- **Never link `/crypto` or `/crypto/guide.html` from the main site** (`index.html` or any other page). Both pages are personal and carry `noindex`.
- **No em dashes in any copy.** Use commas, colons or full stops.
- **No secrets in the repo.** It is public.
- Ask the owner before changing what the dashboard shows or how indicators are calculated. Routine fixes to keep data flowing are fine.
- The repo `.gitignore` ignores `*.html`. Any new HTML page needs a `!path` exception (see the existing `!crypto/index.html` and `!crypto/guide.html`).

## How it works

```
cron-job.org (every hour at :05, primary)  ─┐
GitHub cron "7 * * * *" (backup, unreliable)─┼─> workflow .github/workflows/crypto-data.yml
                                             │     runs scripts/fetch_crypto.py (stdlib Python 3.12)
                                             │     writes crypto/data.json + crypto/history.json
                                             │     commits as github-actions[bot] if changed, pushes
                                             └─> GitHub Pages redeploys, crypto/index.html reads data.json
```

| File | What it is |
|---|---|
| `scripts/fetch_crypto.py` | Fetches the data, computes all indicators, writes the JSON. Standard library only. |
| `.github/workflows/crypto-data.yml` | The refresh job. Triggers: `schedule` and `workflow_dispatch`. Concurrency group `crypto-data`. |
| `crypto/data.json` | What the page reads. Rewritten every run. |
| `crypto/history.json` | Rolling cache (Binance daily/hourly rows, Hyperliquid daily funding). Changes about once a day. |
| `crypto/index.html` | The dashboard (Chart.js 4.4.1 from cdnjs). The header shows "Updated X ago", red when older than 150 minutes. |
| `crypto/guide.html` | The owner's guide to reading the indicators. Linked only from the dashboard header. |

### Triggers

- **Primary: cron-job.org**, a job named "crypto m5ia", every hour at minute 5 (Europe/London). It POSTs to `https://api.github.com/repos/m5ia/m5ia.github.io/actions/workflows/crypto-data.yml/dispatches` with body `{"ref":"master"}`. It authenticates with a fine-grained GitHub token, scoped to this repo only with **Actions: Read and write**. **The token has no expiry.** The owner holds the cron-job.org account and the token. If dispatches start returning 401/403/404, the token was revoked or lost scope, and the owner has to fix it. cron-job.org emails the owner on failure.
- **Backup: GitHub `schedule`** at `7 * * * *`. GitHub skips many of these, so don't rely on it.
- Two runs in one hour are harmless. They queue behind each other, and the second commits nothing if the data is unchanged.

### Data sources

- **Hyperliquid public info API** (`POST https://api.hyperliquid.xyz/info`): `metaAndAssetCtxs`, `candleSnapshot` (1h, 1d) and `fundingHistory`. No key is needed. It sometimes returns 500s for a few seconds. `hl()` retries 5 times with backoff 3/6/12/24s.
- **Binance public data archive** (`data.binance.vision`, daily `metrics` zips for BTCUSDT/ETHUSDT/SOLUSDT): open interest, long/short ratios, taker ratio. Each day's file is published the next day, so "Binance thru" normally lags by about 1 day. The live Binance and Bybit APIs block US IPs, including GitHub runners, so don't switch to them. The archive works from runners (confirmed 26 Nov 2026).
- Coins: `COINS = ["BTC", "ETH", "SOL"]`.

### Failure handling already in place

- If one coin fails after all retries, that coin keeps its previous snapshot and the run still succeeds. The run fails only if every coin fails.
- If the Binance archive or Hyperliquid funding history fails, the script keeps the cached history and carries on.
- Zero or blank rows in the Binance archive are skipped.

## Health checks

```bash
gh run list --workflow=crypto-data.yml --limit 24      # expect one run per hour at about :05
gh run view <id> --log | grep "binance thru"            # one summary line per coin
curl -s https://m5ia.com/crypto/data.json | python3 -c "import json,sys;d=json.load(sys.stdin);print(d['updatedAt'])"
```

Healthy looks like this:
- A successful `workflow_dispatch` run every hour around :05.
- `updatedAt` under about 70 minutes old.
- `binance thru` equal to yesterday or the day before (UTC).
- `liq bins` above 0 for every coin.

## Playbook

| Symptom | Likely cause | Action |
|---|---|---|
| No runs for hours | cron-job.org job disabled or token broken | Check the Actions tab for dispatch runs. Ask the owner to check cron-job.org history. A manual `gh workflow run crypto-data.yml` works in the meantime. |
| Run failed with HTTPError 500/502/429 from Hyperliquid | Upstream blip | Usually self-heals next hour. If it persists for more than 3 hours, check for an API change. |
| `binance thru` stuck more than 2 days back | Archive late, path changed, or blocked from runners | Try the URL in `BV` with curl for yesterday's date. A 404 means not published yet. If it's blocked, tell the owner (it needs another source). |
| Push rejected / rebase conflict in the commit step | Someone pushed at the same time | The step already does `git pull --rebase`. Re-run. If `data.json` conflicts, take the newer version. |
| KeyError or ValueError in the script | Hyperliquid response shape changed | Fix the parsing in `fetch_crypto.py`. Test locally with `python3 scripts/fetch_crypto.py`, then `git checkout -- crypto/data.json crypto/history.json` before committing so you don't commit stale local data. |
| Node or actions deprecation warnings | Action versions aging | Bump `actions/checkout` / `actions/setup-python` (currently v7) and verify with a manual run. |
| `history.json` growing every hour | Something is writing partial-day data into the cache | It should only change once a day. Investigate before the repo bloats. |

## What the indicators are (short version, details in the script and in `crypto/guide.html`)

- **Trend score** (mid-term, long-term): EMA/SMA position components, each clamped to ±1, averaged and scaled ×100.
- **Market gauges**: percentile ranks blended 60% 1-year / 40% 6-month. Funding bias (FB), OI pressure (OIP) and tension (T = 0.55·OIP + 0.30·2|FB−50| + 0.15·pct|ΔOI|).
- **Squeeze risk**: 0.40 crowding + 0.35 OIP + 0.25 move against the crowded side.
- **Flows**: price vs OI direction classification on Binance daily data.
- **Liquidation map** (modeled, not real liquidation data): hourly Binance OI increases are split by taker ratio across leverage tiers 5/10/25/50/100x (weights 15/30/25/20/10%), with maintenance margin 0.5%. Levels are removed when Hyperliquid 1h candles trade through them. 0.5% bins, ±30% range, 30-day lookback.
- Hyperliquid funding baseline is 0.00125%/h (about 10.95%/yr), which is neutral, not "longs paying".

## History

- 25 Nov 2026: dashboard built, with an hourly GitHub cron. Trend, gauges, squeeze and liquidation map added. Guide added.
- 26 Nov 2026: GitHub cron found to be skipping most runs, so cron-job.org was added as the primary trigger. Actions bumped to v7. Binance archive confirmed reachable from runners.
- 28 Nov 2026: a 16:05 UTC run failed on a Hyperliquid 500. Added longer backoff and per-coin fallback.

## Possible next steps (not started, ask the owner first)

- More coins.
- Short AI-written commentary on the current readings.
