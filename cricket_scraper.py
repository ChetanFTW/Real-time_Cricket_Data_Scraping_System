"""
Real-time Cricket Data Scraping System
=======================================
Scrapes match schedules from CREX, monitors upcoming matches,
and automatically triggers live + scorecard scraping when matches begin.

Usage:
    pip install -r requirements.txt
    python cricket_scraper.py

Requirements:
    playwright>=1.40.0
    apscheduler>=3.10.0
    rich>=13.0.0
    aiofiles>=23.0.0

Install browsers:
    playwright install chromium
"""

import asyncio
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

# ── third-party ───────────────────────────────────────────────────────────────
try:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from playwright.async_api import (
        Browser,
        BrowserContext,
        Page,
        Playwright,
        async_playwright,
    )
    from rich.console import Console
    from rich.logging import RichHandler
    from rich.table import Table
except ImportError as exc:
    print(
        f"[ERROR] Missing dependency: {exc}\n"
        "Run: pip install playwright apscheduler rich aiofiles && playwright install chromium"
    )
    sys.exit(1)

# ── logging ───────────────────────────────────────────────────────────────────
console = Console()
logging.basicConfig(
    level=logging.INFO,
    format="%(message)s",
    handlers=[RichHandler(console=console, rich_tracebacks=True, markup=True)],
)
log = logging.getLogger("cricket")

# ── constants ─────────────────────────────────────────────────────────────────
SCHEDULE_URL = "https://crex.live/fixtures/match-list"
OUTPUT_DIR = Path("cricket_data")
POLL_INTERVAL_SECONDS = 60          # how often we re-check the schedule
LIVE_POLL_INTERVAL_SECONDS = 30     # how often live / scorecard tabs are refreshed
PAGE_TIMEOUT_MS = 30_000
BROWSER_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-blink-features=AutomationControlled",
]
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


# ══════════════════════════════════════════════════════════════════════════════
# Helpers
# ══════════════════════════════════════════════════════════════════════════════

def slugify(text: str) -> str:
    """Turn arbitrary text into a safe filename fragment."""
    return re.sub(r"[^\w\-]", "_", text.strip())[:80]


def save_json(path: Path, data: dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, indent=2)
    log.debug("Saved → %s", path)


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat()


async def safe_text(page: Page, selector: str, default: str = "") -> str:
    try:
        el = page.locator(selector).first
        return (await el.inner_text(timeout=5_000)).strip()
    except Exception:
        return default


async def safe_all_text(page: Page, selector: str) -> list[str]:
    try:
        els = page.locator(selector)
        count = await els.count()
        return [(await els.nth(i).inner_text()).strip() for i in range(count)]
    except Exception:
        return []


async def click_tab(page: Page, tab_name: str) -> bool:
    """Click a named tab and wait for network to settle. Returns success flag."""
    try:
        tab = page.get_by_role("tab", name=re.compile(tab_name, re.IGNORECASE))
        if not await tab.count():
            # fallback: look for any element whose text matches
            tab = page.locator(f"text={tab_name}").first
        await tab.click(timeout=8_000)
        await page.wait_for_load_state("networkidle", timeout=PAGE_TIMEOUT_MS)
        return True
    except Exception as exc:
        log.warning("Could not click tab '%s': %s", tab_name, exc)
        return False


# ══════════════════════════════════════════════════════════════════════════════
# Scrapers
# ══════════════════════════════════════════════════════════════════════════════

class ScheduleScraper:
    """Scrapes the CREX match-list page and returns structured match records."""

    def __init__(self, context: BrowserContext) -> None:
        self._context = context

    async def fetch(self) -> list[dict]:
        page = await self._context.new_page()
        matches: list[dict] = []
        try:
            await page.goto(SCHEDULE_URL, timeout=PAGE_TIMEOUT_MS, wait_until="networkidle")
            await page.wait_for_selector(".match-card, .fixture-card, [class*='match']", timeout=PAGE_TIMEOUT_MS)

            # ── collect all match cards ────────────────────────────────────
            # CREX uses React; selectors may vary – we try several patterns.
            card_selectors = [
                ".match-card",
                ".fixture-card",
                "[class*='match-item']",
                "[class*='fixture-item']",
                "[class*='matchCard']",
            ]
            cards = None
            for sel in card_selectors:
                candidate = page.locator(sel)
                if await candidate.count() > 0:
                    cards = candidate
                    break

            if cards is None:
                log.warning("No match cards found on schedule page")
                return []

            count = await cards.count()
            log.info("Found %d match cards on schedule page", count)

            for i in range(count):
                card = cards.nth(i)
                try:
                    match_data = await self._parse_card(card, page)
                    if match_data:
                        matches.append(match_data)
                except Exception as exc:
                    log.debug("Error parsing card %d: %s", i, exc)

        except Exception as exc:
            log.error("Schedule scrape failed: %s", exc)
        finally:
            await page.close()

        return matches

    async def _parse_card(self, card, page: Page) -> Optional[dict]:
        """Extract all available fields from a single match card."""
        try:
            # text content of the whole card (fallback)
            card_text = await card.inner_text()
        except Exception:
            return None

        # href / link
        link = ""
        try:
            anchor = card.locator("a").first
            href = await anchor.get_attribute("href", timeout=3_000)
            if href:
                link = href if href.startswith("http") else f"https://crex.live{href}"
        except Exception:
            pass

        # Try to extract fine-grained fields; fall back to raw text
        teams = await safe_all_text(page, ".team-name, [class*='team'] span")
        date_str = await safe_text(page, "[class*='date'], [class*='time']")
        venue = await safe_text(page, "[class*='venue'], [class*='ground']")
        series = await safe_text(page, "[class*='series'], [class*='tournament']")
        status = await safe_text(page, "[class*='status'], [class*='matchStatus']")

        return {
            "match_url": link,
            "teams": teams if teams else self._extract_teams(card_text),
            "date": date_str or self._extract_date(card_text),
            "venue": venue,
            "series": series,
            "status": status,
            "raw_text": card_text,
            "scraped_at": now_utc(),
        }

    @staticmethod
    def _extract_teams(text: str) -> list[str]:
        # simple heuristic: lines that look like team names
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        return lines[:2] if len(lines) >= 2 else lines

    @staticmethod
    def _extract_date(text: str) -> str:
        pattern = r"\d{1,2}[\s\-/]\w+[\s\-/]\d{2,4}|\w+\s+\d{1,2},\s+\d{4}"
        m = re.search(pattern, text)
        return m.group(0) if m else ""


class MatchDetailScraper:
    """Scrapes all four tabs of a single match detail page."""

    def __init__(self, context: BrowserContext) -> None:
        self._context = context

    async def scrape_all(self, match_url: str, match_id: str) -> dict:
        """Scrape Match Info + Squads (pre-match static data)."""
        page = await self._context.new_page()
        result: dict = {"match_id": match_id, "url": match_url, "scraped_at": now_utc()}
        try:
            await page.goto(match_url, timeout=PAGE_TIMEOUT_MS, wait_until="networkidle")

            result["match_info"] = await self._scrape_match_info(page)
            result["squads"] = await self._scrape_squads(page)

        except Exception as exc:
            log.error("Detail scrape failed for %s: %s", match_url, exc)
            result["error"] = str(exc)
        finally:
            await page.close()
        return result

    async def scrape_live(self, match_url: str, match_id: str) -> dict:
        """Scrape Live + Scorecard tabs (called during/after match)."""
        page = await self._context.new_page()
        result: dict = {"match_id": match_id, "url": match_url, "scraped_at": now_utc()}
        try:
            await page.goto(match_url, timeout=PAGE_TIMEOUT_MS, wait_until="networkidle")
            result["live"] = await self._scrape_live_tab(page)
            result["scorecard"] = await self._scrape_scorecard_tab(page)
        except Exception as exc:
            log.error("Live scrape failed for %s: %s", match_url, exc)
            result["error"] = str(exc)
        finally:
            await page.close()
        return result

    # ── tab scrapers ──────────────────────────────────────────────────────────

    async def _scrape_match_info(self, page: Page) -> dict:
        await click_tab(page, "Match Info")
        await asyncio.sleep(1)

        info: dict = {}
        # key-value rows inside match-info sections
        rows = page.locator("[class*='info-row'], [class*='matchInfo'] tr, [class*='detail'] li")
        count = await rows.count()
        for i in range(count):
            try:
                row_text = await rows.nth(i).inner_text()
                parts = row_text.split("\n")
                if len(parts) == 2:
                    info[parts[0].strip()] = parts[1].strip()
                elif len(parts) == 1:
                    info[f"field_{i}"] = parts[0].strip()
            except Exception:
                pass

        # fallback: grab full section text
        if not info:
            info["raw"] = await safe_text(page, "[class*='matchInfo'], [class*='match-info'], main")
        return info

    async def _scrape_squads(self, page: Page) -> dict:
        await click_tab(page, "Squad")
        await asyncio.sleep(1)

        squads: dict = {}
        # each team's player list
        team_sections = page.locator("[class*='squad-team'], [class*='squadTeam'], [class*='playing-xi']")
        count = await team_sections.count()
        for i in range(count):
            section = team_sections.nth(i)
            try:
                team_name = await safe_text(page, f"[class*='squad-team']:nth-child({i+1}) [class*='team-name']")
                players = await safe_all_text(page, f"[class*='squad-team']:nth-child({i+1}) [class*='player-name'], [class*='player']")
                squads[team_name or f"team_{i}"] = players
            except Exception:
                pass

        if not squads:
            squads["raw"] = await safe_text(page, "[class*='squad'], [class*='Squad'], main")
        return squads

    async def _scrape_live_tab(self, page: Page) -> dict:
        await click_tab(page, "Live")
        await asyncio.sleep(2)  # live data may take a moment to populate

        live: dict = {}
        # commentary / ball-by-ball
        commentary_items = page.locator("[class*='commentary'], [class*='ball-comment'], [class*='over']")
        count = await commentary_items.count()
        entries = []
        for i in range(min(count, 100)):  # cap at 100 entries for efficiency
            try:
                entries.append(await commentary_items.nth(i).inner_text())
            except Exception:
                pass
        live["commentary"] = entries

        # current score headline
        live["current_score"] = await safe_text(page, "[class*='scorecard-header'], [class*='live-score'], [class*='currentScore']")
        live["crr"] = await safe_text(page, "[class*='crr'], [class*='run-rate']")
        live["last_wicket"] = await safe_text(page, "[class*='last-wicket'], [class*='lastWicket']")

        if not any(live.values()):
            live["raw"] = await safe_text(page, "main")
        return live

    async def _scrape_scorecard_tab(self, page: Page) -> dict:
        await click_tab(page, "Scorecard")
        await asyncio.sleep(1)

        scorecard: dict = {"innings": []}
        innings_sections = page.locator("[class*='innings'], [class*='Innings']")
        count = await innings_sections.count()

        for i in range(count):
            inn_section = innings_sections.nth(i)
            batting_rows = inn_section.locator("tr[class*='bat'], [class*='batsman'], [class*='batter']")
            bowling_rows = inn_section.locator("tr[class*='bowl'], [class*='bowler']")

            batsmen = []
            bat_count = await batting_rows.count()
            for j in range(bat_count):
                try:
                    batsmen.append(await batting_rows.nth(j).inner_text())
                except Exception:
                    pass

            bowlers = []
            bowl_count = await bowling_rows.count()
            for j in range(bowl_count):
                try:
                    bowlers.append(await bowling_rows.nth(j).inner_text())
                except Exception:
                    pass

            scorecard["innings"].append({"batsmen": batsmen, "bowlers": bowlers})

        if not scorecard["innings"]:
            scorecard["raw"] = await safe_text(page, "[class*='scorecard'], [class*='Scorecard'], main")

        return scorecard


# ══════════════════════════════════════════════════════════════════════════════
# Orchestrator
# ══════════════════════════════════════════════════════════════════════════════

class CricketMonitor:
    """
    Polls the match schedule, stores static data, and schedules live jobs
    for each match that is about to start.
    """

    def __init__(self) -> None:
        self._scheduler = AsyncIOScheduler(timezone="UTC")
        self._playwright: Optional[Playwright] = None
        self._browser: Optional[Browser] = None
        self._context: Optional[BrowserContext] = None
        self._active_live_jobs: set[str] = set()   # match_ids with running live jobs
        self._known_matches: dict[str, dict] = {}   # match_id → match record

    # ── lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> None:
        OUTPUT_DIR.mkdir(exist_ok=True)
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(
            headless=True,
            args=BROWSER_ARGS,
        )
        self._context = await self._browser.new_context(
            user_agent=USER_AGENT,
            locale="en-US",
            viewport={"width": 1280, "height": 800},
            java_script_enabled=True,
        )

        self._scheduler.add_job(
            self._poll_schedule,
            "interval",
            seconds=POLL_INTERVAL_SECONDS,
            id="schedule_poll",
            next_run_time=datetime.now(timezone.utc),   # run immediately on start
        )
        self._scheduler.start()

        log.info("[bold green]Cricket Monitor started[/bold green] – polling every %ds", POLL_INTERVAL_SECONDS)
        try:
            # keep alive
            while True:
                await asyncio.sleep(10)
        except (KeyboardInterrupt, asyncio.CancelledError):
            log.info("Shutting down …")
        finally:
            await self._shutdown()

    async def _shutdown(self) -> None:
        self._scheduler.shutdown(wait=False)
        if self._context:
            await self._context.close()
        if self._browser:
            await self._browser.close()
        if self._playwright:
            await self._playwright.stop()

    # ── schedule poll ─────────────────────────────────────────────────────────

    async def _poll_schedule(self) -> None:
        log.info("Polling match schedule …")
        scraper = ScheduleScraper(self._context)
        matches = await scraper.fetch()

        if not matches:
            log.warning("No matches returned from schedule page")
            return

        self._display_matches(matches)
        save_json(OUTPUT_DIR / "schedule.json", {"updated_at": now_utc(), "matches": matches})

        for match in matches:
            url = match.get("match_url", "")
            if not url:
                continue

            match_id = slugify(url.split("/")[-1] or url[-30:])
            self._known_matches[match_id] = match

            # Scrape static info (match info + squads) if not done yet
            static_path = OUTPUT_DIR / match_id / "static.json"
            if not static_path.exists():
                asyncio.create_task(self._scrape_static(url, match_id))

            # Schedule live scraping if match is starting soon / already live
            self._maybe_schedule_live(match, match_id, url)

    # ── static scrape ─────────────────────────────────────────────────────────

    async def _scrape_static(self, url: str, match_id: str) -> None:
        log.info("Scraping static data for match [cyan]%s[/cyan]", match_id)
        detail_scraper = MatchDetailScraper(self._context)
        data = await detail_scraper.scrape_all(url, match_id)
        save_json(OUTPUT_DIR / match_id / "static.json", data)
        log.info("Static data saved for %s", match_id)

    # ── live scheduling ───────────────────────────────────────────────────────

    def _maybe_schedule_live(self, match: dict, match_id: str, url: str) -> None:
        """Register a periodic live-scrape job if the match is live or imminent."""
        if match_id in self._active_live_jobs:
            return

        status = (match.get("status") or "").lower()
        is_live = any(kw in status for kw in ("live", "in progress", "ongoing", "started"))
        is_today = self._is_today(match.get("date", ""))

        if is_live or is_today:
            job_id = f"live_{match_id}"
            self._scheduler.add_job(
                self._scrape_live,
                "interval",
                seconds=LIVE_POLL_INTERVAL_SECONDS,
                id=job_id,
                args=[url, match_id],
                next_run_time=datetime.now(timezone.utc),
                replace_existing=True,
            )
            self._active_live_jobs.add(match_id)
            log.info("Live scraping job scheduled for match [yellow]%s[/yellow]", match_id)

    async def _scrape_live(self, url: str, match_id: str) -> None:
        log.info("Live scrape → %s", match_id)
        detail_scraper = MatchDetailScraper(self._context)
        data = await detail_scraper.scrape_live(url, match_id)

        # Save timestamped snapshot + overwrite latest
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        save_json(OUTPUT_DIR / match_id / "snapshots" / f"{ts}.json", data)
        save_json(OUTPUT_DIR / match_id / "live_latest.json", data)

        # Stop live polling if match is complete
        status = (self._known_matches.get(match_id, {}).get("status") or "").lower()
        if any(kw in status for kw in ("result", "completed", "abandoned", "cancelled")):
            job_id = f"live_{match_id}"
            if self._scheduler.get_job(job_id):
                self._scheduler.remove_job(job_id)
            self._active_live_jobs.discard(match_id)
            log.info("Match %s finished – live polling stopped", match_id)

    # ── utilities ─────────────────────────────────────────────────────────────

    @staticmethod
    def _is_today(date_str: str) -> bool:
        """Rough heuristic: does the date string contain today's date components?"""
        if not date_str:
            return False
        today = datetime.now(timezone.utc)
        return str(today.day) in date_str and today.strftime("%b").lower() in date_str.lower()

    @staticmethod
    def _display_matches(matches: list[dict]) -> None:
        table = Table(title="Upcoming / Live Matches", show_lines=True)
        table.add_column("#", style="dim")
        table.add_column("Teams")
        table.add_column("Date")
        table.add_column("Status")
        table.add_column("URL", overflow="fold")
        for i, m in enumerate(matches[:20], 1):   # cap display at 20
            teams = " vs ".join(m.get("teams") or []) or "—"
            table.add_row(
                str(i),
                teams,
                m.get("date") or "—",
                m.get("status") or "—",
                m.get("match_url") or "—",
            )
        console.print(table)


# ══════════════════════════════════════════════════════════════════════════════
# Entry point
# ══════════════════════════════════════════════════════════════════════════════

async def main() -> None:
    monitor = CricketMonitor()
    await monitor.start()


if __name__ == "__main__":
    asyncio.run(main())
