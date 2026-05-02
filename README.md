# Real-time Cricket Data Scraping System

Scrapes match schedules from [CREX](https://crex.live), monitors upcoming matches, and auto-triggers live + scorecard scraping when matches begin.

## Setup

```bash
pip install -r requirements.txt
playwright install chromium
```

## Run

```bash
python cricket_scraper.py
```

## How it works

1. **Schedule poll** – every 60 s, fetches `crex.live/fixtures/match-list` and saves `cricket_data/schedule.json`.
2. **Static scrape** – for each new match, scrapes the **Match Info** and **Squads** tabs once and saves to `cricket_data/<match_id>/static.json`.
3. **Live scrape** – for matches that are live or today, polls **Live** + **Scorecard** tabs every 30 s. Each snapshot is saved to `cricket_data/<match_id>/snapshots/<timestamp>.json` and `cricket_data/<match_id>/live_latest.json`.
4. Live polling **stops automatically** when the match result/status indicates completion.

## Output structure

```
cricket_data/
├── schedule.json                  # full match list
└── <match_id>/
    ├── static.json                # match info + squads
    ├── live_latest.json           # most recent live snapshot
    └── snapshots/
        └── 20240601T123000Z.json  # timestamped live snapshots
```

## Design decisions

- **Playwright (async)** – handles JavaScript-rendered React pages that `requests`/`BeautifulSoup` can't see.
- **APScheduler** – decoupled, async-safe cron/interval jobs; no busy loops.
- **Single browser context, multiple pages** – avoids re-authenticating or re-loading browser state for every scrape.
- **Timestamped snapshots** – preserves full ball-by-ball history without overwriting previous states.
- **Graceful shutdown** – `KeyboardInterrupt` is caught cleanly; browser and scheduler shut down properly.

## Possible follow-up answers

| Question | Answer |
|---|---|
| Why Playwright? | CREX is a React SPA; the data isn't in the raw HTML. Playwright drives a real browser. |
| Resource optimisation | Share one `BrowserContext`, limit commentary to 100 entries, use `networkidle` wait instead of fixed sleeps, stop live polling on match completion. |
| Further speed improvements | Run multiple page scrapers concurrently with `asyncio.gather`, add Redis caching, or use CREX's internal API if discoverable via DevTools. |
| Given more time | Add a database (SQLite/Postgres), expose a REST API, write proper tests with `pytest-playwright`, add retry/back-off, parse player stats into structured models. |
# Real-time_Cricket_Data_Scraping_System
