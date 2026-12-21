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


## Cloud Automation (No Computer Needed) — GitHub + GitHub Actions

This bundle includes `.github/workflows/nba_tracker.yml` and `index.html` so you can run the tracker **free in the cloud** and open the live dashboard from your phone:

1. Create a **new GitHub repository** (e.g., `nba-picks-tracker`).
2. Upload/push all files from this folder (make sure the hidden `.github/workflows/nba_tracker.yml` folder is included).
3. Go to **Settings → Actions → General → Workflow permissions** and enable **Read and write permissions**.
4. Go to **Settings → Pages → Build and deployment**, set **Source** to **Deploy from a branch**, pick **`main`** / **`/ (root)`**, and click **Save**.
5. Wait ~1 minute — your live mobile-friendly dashboard will be at `https://<your-username>.github.io/<repo-name>/`.

GitHub Actions automatically runs **twice daily**:
- **22:00 UTC** (2:00 PM PST / 5:00 PM EST): Fetches ESPN's daily picks article and rebuilds `dashboard.html`.
- **09:00 UTC** (1:00 AM PST / 4:00 AM EST): Grades completed picks against official NBA box scores and rebuilds `dashboard.html` so your logged bets auto-settle.
- You can also trigger a run anytime from **Actions → NBA Picks Tracker → Run workflow**.
