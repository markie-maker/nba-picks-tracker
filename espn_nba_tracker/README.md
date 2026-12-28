# ESPN NBA Fantasy & Betting Picks Tracker

Automatically checks ESPN's daily fantasy basketball & NBA betting picks article **30 minutes before the first NBA game of the day** (skipping days with no games), saves picks and BPI projections into a local **SQLite database** (`nba_picks.db`), auto-grades past picks against ESPN's box scores, and builds an interactive visual dashboard (`dashboard.html`).

## 1. Quick Start

```bash
pip install -r requirements.txt
python3 seed_today.py        # Optional: pre-loads Dec 21, 2026 verified pending picks
python3 tracker.py --now     # Fetch today's live ESPN picks right now
```

Then open **`dashboard.html`** in any browser to view:
- Overall **Win %**, **Units**, and **ROI**
- **Win % by Author** (handles rotating ESPN authors automatically)
- **Win % by Bet Type** (Points, Rebounds, Assists, 3-Pointers, Spread, Total O/U, Moneyline)
- **Author × Bet Type Breakdown** (so you can see exactly which bet type each author excels at)
- Filterable **Tracked Picks Ledger**

## 2. Run Daily 30 Minutes Before the First NBA Game

### macOS / Linux (`cron`)
Run `crontab -e` and add a morning trigger that checks today's NBA slate, exits immediately if there are no games, or sleeps until **30 minutes before the first tipoff**:

```cron
0 8 * * * cd /path/to/espn_nba_tracker && /usr/bin/python3 tracker.py --wait --minutes-before 30 >> tracker.log 2>&1
```

Optional: add an overnight settlement run to grade yesterday's finished games:
```cron
30 2 * * * cd /path/to/espn_nba_tracker && /usr/bin/python3 tracker.py --settle-only >> tracker.log 2>&1
```

### Windows (Task Scheduler)
Create a daily task at **8:00 AM** running:
- **Program:** `python`
- **Arguments:** `tracker.py --wait --minutes-before 30`
- **Start in:** `C:\path\to\espn_nba_tracker`

## 3. Useful Commands

| Command | What it does |
| --- | --- |
| `python3 tracker.py --wait` | Checks today's schedule, sleeps until 30 min before Game 1, fetches picks, grades past games, rebuilds dashboard. |
| `python3 tracker.py --now` | Fetches immediately and rebuilds dashboard. |
| `python3 tracker.py --settle-only` | Grades pending picks from finished NBA games and rebuilds dashboard. |
| `python3 tracker.py --dashboard-only` | Rebuilds `dashboard.html` from `nba_picks.db`. |
| `python3 tracker.py --grade 12 win` | Manually grades pick ID `#12` as `win`, `loss`, or `push`. |


## Twice-Daily Auto-Update Schedule

Run the continuous 2×/day loop so picks and results update automatically without manual intervention:

```bash
python3 tracker.py --daily
```

- **Run 1 (Pre-game):** 30 minutes before the first NBA game of the day — fetches ESPN's daily picks article, parses picks and odds, saves them to `nba_picks.db`, and rebuilds `dashboard.html`.
- **Run 2 (Post-game):** 30 minutes after the last NBA game finishes (polling ESPN's scoreboard if a game goes to overtime) — grades completed picks against official box scores and rebuilds `dashboard.html` so logged bets auto-settle.
- Skips days with no NBA games scheduled.

Customize the timing with `--minutes-before` and `--minutes-after`, or run just the post-game settle with:

```bash
python3 tracker.py --postgame-wait
```


## Cloud Automation — GitHub Actions

The repository's root `.github/workflows/nba_tracker.yml` checks ESPN's scoreboard every 15 minutes near the earliest NBA tipoffs, then fetches the article once in the window around 30 minutes before Game 1. GitHub's scheduler is best-effort, so the fetch can be up to 15 minutes early or late. Starting at the first tipoff, hourly checks grade any completed picks. These checks use the NBA date in Eastern Time and skip dates without games.

When the tracker changes `nba_picks.db` or `dashboard.html`, it commits those files and explicitly starts the Pages workflow. The Pages workflow publishes `espn_nba_tracker/`, including its `index.html` redirect and generated dashboard. No deployment runs for no-op schedule checks.

To enable deployment, go to **Settings → Pages → Build and deployment** and set **Source** to **GitHub Actions**. The tracker workflow needs repository workflow permissions to write contents and dispatch the Pages workflow. You can trigger a fetch anytime from **Actions → NBA Picks Tracker → Run workflow**.
