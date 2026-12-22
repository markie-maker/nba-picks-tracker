#!/usr/bin/env python3
"""
ESPN NBA Fantasy & Betting Picks Tracker
-----------------------------------------
Checks ESPN's daily fantasy basketball & NBA betting picks article 30 minutes
before the first NBA game of the day, stores picks and BPI projections in SQLite,
auto-grades completed games using ESPN's public scoreboard/boxscore APIs, and
generates an interactive visual dashboard (dashboard.html) showing win % by
author and by bet type.
"""

from __future__ import annotations

import argparse
import datetime as dt
import html as html_lib
import json
import os
import re
import sqlite3
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    print(
        "Missing dependencies. Install them with:\n"
        "  pip install -r requirements.txt",
        file=sys.stderr,
    )
    sys.exit(1)


DEFAULT_ARTICLE_URL = (
    "https://www.espn.com/fantasy/basketball/story/_/id/50849542/"
    "fantasy-basketball-tips-nba-betting-picks-today"
)
SCOREBOARD_API = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
)
SUMMARY_API = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"
)
FANTASY_NEWS_API = (
    "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/news"
)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}

DEFAULT_DB = Path("nba_picks.db")
DEFAULT_DASHBOARD = Path("dashboard.html")


# ---------------------------------------------------------------------------
# Database Layer
# ---------------------------------------------------------------------------

def init_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            article_date TEXT NOT NULL,
            url TEXT NOT NULL,
            title TEXT,
            author TEXT NOT NULL,
            published_at TEXT,
            fetched_at TEXT NOT NULL,
            UNIQUE(article_date, url)
        );

        CREATE TABLE IF NOT EXISTS picks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            article_id INTEGER REFERENCES articles(id),
            game_date TEXT NOT NULL,
            author TEXT NOT NULL,
            bet_type TEXT NOT NULL,
            entity_name TEXT NOT NULL,
            selection TEXT NOT NULL,
            line REAL,
            odds INTEGER,
            raw_text TEXT NOT NULL,
            rationale TEXT,
            status TEXT NOT NULL DEFAULT 'pending',
            actual_value REAL,
            profit_units REAL DEFAULT 0.0,
            graded_at TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(game_date, author, raw_text)
        );

        CREATE TABLE IF NOT EXISTS bpi_projections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            game_date TEXT NOT NULL,
            matchup TEXT NOT NULL,
            spread_line TEXT,
            moneyline TEXT,
            total_line TEXT,
            bpi_text TEXT,
            created_at TEXT NOT NULL,
            UNIQUE(game_date, matchup)
        );

        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_date TEXT NOT NULL,
            first_game_utc TEXT,
            target_check_utc TEXT,
            executed_at TEXT NOT NULL,
            picks_added INTEGER DEFAULT 0,
            picks_graded INTEGER DEFAULT 0,
            notes TEXT
        );
        """
    )
    conn.commit()
    return conn


# ---------------------------------------------------------------------------
# Odds & Math Helpers
# ---------------------------------------------------------------------------

def american_odds_to_implied_prob(odds: Optional[int]) -> Optional[float]:
    if odds is None or odds == 0:
        return None
    if odds < 0:
        return abs(odds) / (abs(odds) + 100.0)
    return 100.0 / (odds + 100.0)


def calculate_profit_units(status: str, odds: Optional[int]) -> float:
    """Profit/loss assuming 1.00 unit risked per bet."""
    if status == "push" or status == "pending":
        return 0.0
    if status == "loss":
        return -1.0
    if status == "win":
        if odds is None or odds == 0:
            return 0.9091  # default -110
        if odds > 0:
            return round(odds / 100.0, 4)
        return round(100.0 / abs(odds), 4)
    return 0.0


def normalize_dash(text: str) -> str:
    """Replace unicode minus/dashes with ASCII '-'."""
    return (
        text.replace("\u2212", "-")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
        .replace("\xa0", " ")
        .strip()
    )


# ---------------------------------------------------------------------------
# Bet Classification & Parsing
# ---------------------------------------------------------------------------

BET_TYPE_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("Player Prop - 3-Pointers", re.compile(r"\b(3-pointer|3-pointers|3pt|3-pt|threes|made threes)\b", re.I)),
    ("Player Prop - PRA", re.compile(r"\b(points\s*\+\s*rebounds\s*\+\s*assists|pra|pts\+reb\+ast)\b", re.I)),
    ("Player Prop - P+R", re.compile(r"\b(points\s*\+\s*rebounds|p\+r|pts\+reb)\b", re.I)),
    ("Player Prop - P+A", re.compile(r"\b(points\s*\+\s*assists|p\+a|pts\+ast)\b", re.I)),
    ("Player Prop - R+A", re.compile(r"\b(rebounds\s*\+\s*assists|r\+a|reb\+ast)\b", re.I)),
    ("Player Prop - Points", re.compile(r"\b(points|pts)\b", re.I)),
    ("Player Prop - Rebounds", re.compile(r"\b(rebounds|rebs|reb)\b", re.I)),
    ("Player Prop - Assists", re.compile(r"\b(assists|asts|ast)\b", re.I)),
    ("Player Prop - Steals", re.compile(r"\b(steals|stls|stl)\b", re.I)),
    ("Player Prop - Blocks", re.compile(r"\b(blocks|blks|blk)\b", re.I)),
    ("Player Prop - Double-Double", re.compile(r"\b(double-double|double double)\b", re.I)),
    ("Player Prop - Triple-Double", re.compile(r"\b(triple-double|triple double)\b", re.I)),
    ("Total (O/U)", re.compile(r"\b(game total|total points|over/under)\b", re.I)),
    ("Moneyline", re.compile(r"\b(moneyline|ml|to win|straight up)\b", re.I)),
    ("Spread", re.compile(r"\b(spread|ats|covers?)\b", re.I)),
]


def parse_pick_line(raw_line: str) -> Optional[Dict[str, Any]]:
    """
    Parse an ESPN betting pick string into structured fields.
    Examples handled:
      - "LeBron James OVER 17.5 points (-104)"
      - "LaMelo Ball 4+ 3-pointers (-115)"
      - "Victor Wembanyama OVER 11.5 rebounds (-131)"
      - "Celtics -5.5 (-110)"
      - "Knicks at Cavs OVER 219.5 (-110)"
      - "76ers ML (-124)"
    """
    cleaned = normalize_dash(raw_line)
    if len(cleaned) < 6 or len(cleaned) > 180:
        return None

    # Extract odds like (-104) or (+125), allowing trailing "at Warriors" / "vs. Pistons"
    odds: Optional[int] = None
    odds_match = re.search(
        r"\(([+-]?\d{3,4})\)(?:\s+(?:at|vs\.?)\s+[A-Za-z0-9 .'-]+)?\s*$",
        cleaned,
        re.I,
    )
    if odds_match:
        try:
            odds = int(odds_match.group(1))
        except ValueError:
            odds = None
        core = cleaned[: odds_match.start()].strip()
    else:
        core = cleaned

    # 1) Player prop OVER/UNDER: "Name OVER 17.5 points"
    m_ou = re.match(
        r"^(?P<entity>.+?)\s+(?P<sel>OVER|UNDER)\s+(?P<line>\d+(?:\.\d+)?)\s+(?P<stat>.+)$",
        core,
        re.I,
    )
    if m_ou:
        entity = m_ou.group("entity").strip()
        sel = m_ou.group("sel").upper()
        line = float(m_ou.group("line"))
        stat = m_ou.group("stat").strip()
        bet_type = classify_bet_type(stat)
        # Game totals often contain " at " or " vs "
        if (" at " in entity.lower() or " vs" in entity.lower()) and bet_type == "Player Prop - Points":
            bet_type = "Total (O/U)"
        return {
            "entity_name": entity,
            "selection": sel,
            "line": line,
            "odds": odds,
            "bet_type": bet_type,
            "raw_text": cleaned,
        }

    # 2) Milestone / alt prop: "LaMelo Ball 4+ 3-pointers"
    m_plus = re.match(
        r"^(?P<entity>.+?)\s+(?P<line>\d+(?:\.\d+)?)\+\s+(?P<stat>.+)$",
        core,
        re.I,
    )
    if m_plus:
        entity = m_plus.group("entity").strip()
        line = float(m_plus.group("line"))
        stat = m_plus.group("stat").strip()
        bet_type = classify_bet_type(stat)
        return {
            "entity_name": entity,
            "selection": f"{int(line) if line.is_integer() else line}+",
            "line": line,
            "odds": odds,
            "bet_type": bet_type,
            "raw_text": cleaned,
        }

    # 3) Spread pick: "76ers -1.5" or "Hornets +5.5"
    m_spread = re.match(
        r"^(?P<entity>[A-Za-z0-9 .'-]+?)\s+(?P<line>[+-]\d+(?:\.\d+)?)\s*(?:spread|ATS)?$",
        core,
        re.I,
    )
    if m_spread and odds is not None:
        return {
            "entity_name": m_spread.group("entity").strip(),
            "selection": "SPREAD",
            "line": float(m_spread.group("line")),
            "odds": odds,
            "bet_type": "Spread",
            "raw_text": cleaned,
        }

    # 4) Moneyline pick: "76ers ML" or "76ers moneyline"
    m_ml = re.match(
        r"^(?P<entity>[A-Za-z0-9 .'-]+?)\s+(?:ML|moneyline)$",
        core,
        re.I,
    )
    if m_ml:
        return {
            "entity_name": m_ml.group("entity").strip(),
            "selection": "ML",
            "line": None,
            "odds": odds,
            "bet_type": "Moneyline",
            "raw_text": cleaned,
        }

    return None


def classify_bet_type(stat_text: str) -> str:
    for label, pattern in BET_TYPE_PATTERNS:
        if pattern.search(stat_text):
            return label
    return "Other"


# ---------------------------------------------------------------------------
# ESPN Schedule & Article Fetching
# ---------------------------------------------------------------------------

def get_nba_games(date_yyyymmdd: str) -> List[Dict[str, Any]]:
    """Fetch NBA games for a specific date from ESPN's public scoreboard API."""
    resp = requests.get(
        SCOREBOARD_API,
        params={"dates": date_yyyymmdd},
        headers=HEADERS,
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    return data.get("events", [])


def get_first_game_time_utc(events: List[Dict[str, Any]]) -> Optional[dt.datetime]:
    """Return the earliest tipoff datetime (UTC) across a list of NBA events."""
    times: List[dt.datetime] = []
    for ev in events:
        raw_date = ev.get("date")
        if not raw_date:
            continue
        iso = raw_date.replace("Z", "+00:00")
        try:
            times.append(dt.datetime.fromisoformat(iso).astimezone(dt.timezone.utc))
        except ValueError:
            continue
    return min(times) if times else None


def get_last_game_time_utc(events: List[Dict[str, Any]]) -> Optional[dt.datetime]:
    """Return the latest tipoff datetime (UTC) across a list of NBA events."""
    times: List[dt.datetime] = []
    for ev in events:
        raw_date = ev.get("date")
        if not raw_date:
            continue
        iso = raw_date.replace("Z", "+00:00")
        try:
            times.append(dt.datetime.fromisoformat(iso).astimezone(dt.timezone.utc))
        except ValueError:
            continue
    return max(times) if times else None


def all_games_final(events: List[Dict[str, Any]]) -> bool:
    """Return True when every NBA game in events is marked completed."""
    if not events:
        return True
    for ev in events:
        completed = ev.get("status", {}).get("type", {}).get("completed", False)
        if not completed:
            return False
    return True


def discover_daily_article_url(fallback_url: str = DEFAULT_ARTICLE_URL) -> str:
    """
    Use ESPN's news API to locate the latest daily fantasy basketball tips /
    betting picks article if the story ID ever changes.
    """
    try:
        resp = requests.get(FANTASY_NEWS_API, headers=HEADERS, timeout=15)
        if resp.ok:
            articles = resp.json().get("articles", [])
            for art in articles:
                headline = (art.get("headline") or "").lower()
                links = art.get("links", {}).get("web", {})
                href = links.get("href", "")
                if (
                    ("fantasy" in headline and "bet" in headline)
                    or "fantasy-basketball-tips-nba-betting-picks" in href
                ):
                    return href
    except Exception:
        pass
    return fallback_url


def fetch_article_html(url: str) -> str:
    """Fetch ESPN article HTML, preferring ESPN's public news API when a story ID is present."""
    m = re.search(r"/(?:story/_/id/|id=)(\d+)", url)
    if m:
        story_id = m.group(1)
        for api_url in (
            f"https://now.core.api.espn.com/v1/sports/news/{story_id}",
            f"https://content.core.api.espn.com/v1/sports/news/{story_id}",
        ):
            try:
                api_resp = requests.get(api_url, headers=HEADERS, timeout=20)
                if api_resp.ok:
                    data = api_resp.json()
                    hl = (data.get("headlines") or [data])[0]
                    story_html = hl.get("story") or ""
                    headline = hl.get("headline") or ""
                    byline = hl.get("byline") or ""
                    published = hl.get("published") or ""
                    if story_html:
                        return (
                            f"<!DOCTYPE html><html><head>"
                            f"<meta name='author' content='{byline}'/>"
                            f"<meta property='article:published_time' content='{published}'/>"
                            f"</head><body><h1>{headline}</h1>"
                            f"<div class='author'>{byline}</div>"
                            f"<div class='article-body'>{story_html}</div>"
                            f"</body></html>"
                        )
            except Exception:
                pass

    resp = requests.get(url, headers=HEADERS, timeout=25)
    resp.raise_for_status()
    return resp.text


def parse_espn_article(page_html: str, default_date: str) -> Dict[str, Any]:
    """
    Extract article metadata (title, author, published_at), betting picks, and
    BPI game projections from an ESPN fantasy basketball / betting article.
    """
    soup = BeautifulSoup(page_html, "html.parser")

    # Title
    title_el = soup.find("h1")
    title = title_el.get_text(" ", strip=True) if title_el else "ESPN Fantasy Basketball Tips"

    # Author
    author = "Unknown Author"
    author_el = soup.select_one(
        ".author, .article-authors .author, [data-testid='author-name'], .byline__name"
    )
    if author_el:
        author = author_el.get_text(" ", strip=True)
    else:
        meta_author = soup.find("meta", attrs={"name": "author"})
        if meta_author and meta_author.get("content"):
            author = meta_author["content"].strip()
    # Strip trailing ", ESPN" or leading "By "
    author = re.sub(r"^By\s+", "", author, flags=re.I)
    author = re.sub(r",?\s*ESPN.*$", "", author, flags=re.I).strip()

    # Published timestamp
    published_at: Optional[str] = None
    article_date = default_date
    for meta_key in ("DC.date.issued", "article:published_time", "og:updated_time"):
        m = soup.find("meta", attrs={"name": meta_key}) or soup.find(
            "meta", attrs={"property": meta_key}
        )
        if m and m.get("content"):
            published_at = m["content"].strip()
            dm = re.match(r"^(\d{4}-\d{2}-\d{2})", published_at)
            if dm:
                article_date = dm.group(1)
            break

    # Article body container
    body = (
        soup.select_one(".article-body")
        or soup.select_one("article")
        or soup.body
    )

    picks: List[Dict[str, Any]] = []
    projections: List[Dict[str, Any]] = []

    if body:
        elements = body.find_all(["h2", "h3", "h4", "p", "li"])
        section = "intro"
        pending_pick: Optional[Dict[str, Any]] = None
        current_proj: Optional[Dict[str, Any]] = None

        for el in elements:
            text = normalize_dash(el.get_text(" ", strip=True))
            if not text:
                continue
            tag = el.name.lower()

            # Detect section switches
            if tag in ("h2", "h3", "h4"):
                low = text.lower()
                if (
                    any(k in low for k in ("best bet", "nba bet", "bets to make", "today's bet", "betting", "picks", "prop", "wager"))
                    and "editor" not in low
                    and "fantasy add" not in low
                    and "stream team" not in low
                ):
                    section = "bets"
                    continue
                if "projection" in low and "injury" in low:
                    section = "projections"
                    if pending_pick:
                        picks.append(pending_pick)
                        pending_pick = None
                    continue
                if "stream team" in low or "fantasy add" in low:
                    section = "fantasy"
                    continue

            if section == "bets":
                # Check if this heading/bold paragraph is a pick line
                strong_text = ""
                if tag in ("h3", "h4"):
                    strong_text = text
                else:
                    first_strong = el.find(["strong", "b"])
                    if first_strong:
                        cand = normalize_dash(first_strong.get_text(" ", strip=True))
                        if len(cand) >= len(text) * 0.65:
                            strong_text = cand
                parsed = parse_pick_line(strong_text or text)
                if parsed:
                    if pending_pick:
                        picks.append(pending_pick)
                    pending_pick = parsed
                    pending_pick["rationale"] = ""
                elif pending_pick and len(text) > 25:
                    pending_pick["rationale"] = (
                        (pending_pick["rationale"] + " " + text).strip()
                    )

            elif section == "projections":
                if " at " in text and len(text) < 80 and not text.lower().startswith(
                    ("line:", "moneyline:", "total:", "bpi")
                ):
                    if current_proj and current_proj.get("matchup"):
                        projections.append(current_proj)
                    current_proj = {
                        "matchup": text,
                        "spread_line": None,
                        "moneyline": None,
                        "total_line": None,
                        "bpi_text": None,
                    }
                elif current_proj:
                    low = text.lower()
                    if low.startswith("line:"):
                        current_proj["spread_line"] = text[5:].strip()
                    elif low.startswith("moneyline:"):
                        current_proj["moneyline"] = text[10:].strip()
                    elif low.startswith("total:"):
                        current_proj["total_line"] = text[6:].strip()
                    elif low.startswith("bpi projection:"):
                        current_proj["bpi_text"] = text[15:].strip()

        if pending_pick:
            picks.append(pending_pick)
        if current_proj and current_proj.get("matchup"):
            projections.append(current_proj)

    # Fallback: if heading detection didn't match, scan elements that contain explicit odds (-XXX / +XXX)
    if not picks and body:
        seen_raw = set()
        for el in body.find_all(["h3", "h4", "p", "li", "strong", "b"]):
            text = normalize_dash(el.get_text(" ", strip=True))
            if not text or not re.search(r"\([+-]?\d{3,4}\)", text):
                continue
            cand = text
            first_strong = el.find(["strong", "b"]) if el.name not in ("strong", "b") else None
            if first_strong:
                st = normalize_dash(first_strong.get_text(" ", strip=True))
                if re.search(r"\([+-]?\d{3,4}\)", st):
                    cand = st
            parsed = parse_pick_line(cand)
            if parsed and parsed["raw_text"] not in seen_raw:
                seen_raw.add(parsed["raw_text"])
                parsed["rationale"] = ""
                picks.append(parsed)

    if not picks and body:
        hdrs = [normalize_dash(h.get_text(" ", strip=True)) for h in body.find_all(["h2", "h3"])[:8]]
        print(f"[parse] 0 picks parsed. Headings seen: {hdrs}")

    return {
        "article_date": article_date,
        "title": title,
        "author": author,
        "published_at": published_at,
        "picks": picks,
        "projections": projections,
    }


def save_article_data(
    conn: sqlite3.Connection, url: str, parsed: Dict[str, Any]
) -> int:
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    conn.execute(
        """
        INSERT INTO articles (article_date, url, title, author, published_at, fetched_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT(article_date, url) DO UPDATE SET
            title = excluded.title,
            author = excluded.author,
            published_at = excluded.published_at,
            fetched_at = excluded.fetched_at
        """,
        (
            parsed["article_date"],
            url,
            parsed["title"],
            parsed["author"],
            parsed["published_at"],
            now_iso,
        ),
    )
    art_row = conn.execute(
        "SELECT id FROM articles WHERE article_date = ? AND url = ?",
        (parsed["article_date"], url),
    ).fetchone()
    article_id = int(art_row["id"])

    added = 0
    for p in parsed["picks"]:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO picks (
                article_id, game_date, author, bet_type, entity_name,
                selection, line, odds, raw_text, rationale, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                article_id,
                parsed["article_date"],
                parsed["author"],
                p["bet_type"],
                p["entity_name"],
                p["selection"],
                p["line"],
                p["odds"],
                p["raw_text"],
                p.get("rationale", ""),
                now_iso,
            ),
        )
        added += cur.rowcount

    for proj in parsed.get("projections", []):
        conn.execute(
            """
            INSERT INTO bpi_projections (
                game_date, matchup, spread_line, moneyline, total_line, bpi_text, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(game_date, matchup) DO UPDATE SET
                spread_line = excluded.spread_line,
                moneyline = excluded.moneyline,
                total_line = excluded.total_line,
                bpi_text = excluded.bpi_text
            """,
            (
                parsed["article_date"],
                proj["matchup"],
                proj.get("spread_line"),
                proj.get("moneyline"),
                proj.get("total_line"),
                proj.get("bpi_text"),
                now_iso,
            ),
        )

    conn.commit()
    return added


# ---------------------------------------------------------------------------
# Automated Grading / Settlement
# ---------------------------------------------------------------------------

def _normalize_name(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()


def fetch_player_boxscores_for_date(game_date_iso: str) -> Tuple[Dict[str, Dict[str, float]], List[Dict[str, Any]]]:
    """
    Returns (player_stats_map, team_game_results) for all FINAL NBA games on YYYY-MM-DD.
    player_stats_map keys are normalized player names -> dict of stat totals.
    """
    yyyymmdd = game_date_iso.replace("-", "")
    events = get_nba_games(yyyymmdd)
    player_stats: Dict[str, Dict[str, float]] = {}
    team_games: List[Dict[str, Any]] = []

    for ev in events:
        status_state = (
            ev.get("status", {}).get("type", {}).get("state", "").lower()
        )
        if status_state != "post":
            continue

        comp = (ev.get("competitions") or [{}])[0]
        competitors = comp.get("competitors", [])
        if len(competitors) == 2:
            t_info = []
            for c in competitors:
                team = c.get("team", {})
                t_info.append(
                    {
                        "name": team.get("displayName", ""),
                        "short": team.get("shortDisplayName", ""),
                        "score": float(c.get("score") or 0),
                    }
                )
            team_games.append(
                {
                    "teams": t_info,
                    "total": t_info[0]["score"] + t_info[1]["score"],
                }
            )

        event_id = ev.get("id")
        if not event_id:
            continue
        try:
            s_resp = requests.get(
                SUMMARY_API,
                params={"event": event_id},
                headers=HEADERS,
                timeout=20,
            )
            s_resp.raise_for_status()
            summary = s_resp.json()
        except Exception:
            continue

        for team_block in summary.get("boxscore", {}).get("players", []):
            for stat_group in team_block.get("statistics", []):
                labels = [lbl.upper() for lbl in stat_group.get("labels", [])]
                for athlete_row in stat_group.get("athletes", []):
                    raw_name = athlete_row.get("athlete", {}).get("displayName", "")
                    if not raw_name:
                        continue
                    did_not_play = bool(athlete_row.get("didNotPlay"))
                    dnp_reason = athlete_row.get("reason") or "DNP / Injury"
                    raw_stats = athlete_row.get("stats", [])
                    if did_not_play or not raw_stats or len(raw_stats) != len(labels):
                        player_stats[_normalize_name(raw_name)] = {"DNP": 1.0, "REASON": dnp_reason}
                        continue
                    mapped: Dict[str, float] = {}
                    for lbl, val in zip(labels, raw_stats):
                        if "-" in val and lbl in ("3PT", "FG", "FT"):
                            made = val.split("-")[0]
                            try:
                                mapped[lbl] = float(made)
                            except ValueError:
                                pass
                        else:
                            try:
                                mapped[lbl] = float(val)
                            except ValueError:
                                pass
                    if mapped.get("MIN", 1.0) == 0.0:
                        player_stats[_normalize_name(raw_name)] = {"DNP": 1.0, "REASON": "DNP (0 min)"}
                        continue
                    if "PTS" in mapped and "REB" in mapped and "AST" in mapped:
                        mapped["PRA"] = mapped["PTS"] + mapped["REB"] + mapped["AST"]
                        mapped["PR"] = mapped["PTS"] + mapped["REB"]
                        mapped["PA"] = mapped["PTS"] + mapped["AST"]
                        mapped["RA"] = mapped["REB"] + mapped["AST"]
                    player_stats[_normalize_name(raw_name)] = mapped

    return player_stats, team_games


BET_TYPE_TO_STAT_KEY = {
    "Player Prop - Points": "PTS",
    "Player Prop - Rebounds": "REB",
    "Player Prop - Assists": "AST",
    "Player Prop - 3-Pointers": "3PT",
    "Player Prop - Steals": "STL",
    "Player Prop - Blocks": "BLK",
    "Player Prop - PRA": "PRA",
    "Player Prop - P+R": "PR",
    "Player Prop - P+A": "PA",
    "Player Prop - R+A": "RA",
}


def grade_value(actual: float, selection: str, line: float) -> str:
    sel = selection.upper()
    if sel == "OVER":
        if actual > line:
            return "win"
        if actual < line:
            return "loss"
        return "push"
    if sel == "UNDER":
        if actual < line:
            return "win"
        if actual > line:
            return "loss"
        return "push"
    if sel.endswith("+"):
        return "win" if actual >= line else "loss"
    return "pending"


def settle_pending_picks(conn: sqlite3.Connection) -> int:
    """Attempt to auto-grade pending picks for dates with FINAL NBA games."""
    rows = conn.execute(
        "SELECT DISTINCT game_date FROM picks WHERE status = 'pending' ORDER BY game_date"
    ).fetchall()
    if not rows:
        return 0

    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    graded_count = 0

    for r in rows:
        gdate = r["game_date"]
        try:
            player_stats, team_games = fetch_player_boxscores_for_date(gdate)
        except Exception as exc:
            print(f"[settle] Skipping {gdate}: {exc}", file=sys.stderr)
            continue
        if not player_stats and not team_games:
            continue

        try:
            all_final = all_games_final(get_nba_games(gdate.replace("-", "")))
        except Exception:
            all_final = False

        pending = conn.execute(
            "SELECT * FROM picks WHERE game_date = ? AND status = 'pending'",
            (gdate,),
        ).fetchall()

        for p in pending:
            bet_type = p["bet_type"]
            status = "pending"
            actual: Optional[float] = None
            void_note: Optional[str] = None

            if bet_type in BET_TYPE_TO_STAT_KEY and p["line"] is not None:
                stat_key = BET_TYPE_TO_STAT_KEY[bet_type]
                norm_player = _normalize_name(p["entity_name"])
                p_stats = player_stats.get(norm_player)
                if p_stats and p_stats.get("DNP"):
                    status = "push"
                    actual = None
                    void_note = f"Voided: {p_stats.get('REASON', 'DNP / Injury')}"
                elif p_stats and stat_key in p_stats:
                    actual = p_stats[stat_key]
                    status = grade_value(actual, p["selection"], float(p["line"]))
                elif p_stats is None and all_final:
                    status = "push"
                    actual = None
                    void_note = "Voided: DNP / Injury (did not play)" 

            elif bet_type in ("Spread", "Moneyline"):
                norm_team = _normalize_name(p["entity_name"])
                for tg in team_games:
                    t0, t1 = tg["teams"][0], tg["teams"][1]
                    for target, opp in ((t0, t1), (t1, t0)):
                        if norm_team in _normalize_name(target["name"]) or norm_team in _normalize_name(target["short"]):
                            diff = target["score"] - opp["score"]
                            if bet_type == "Moneyline":
                                actual = diff
                                status = "win" if diff > 0 else ("loss" if diff < 0 else "push")
                            elif p["line"] is not None:
                                adj = diff + float(p["line"])
                                actual = diff
                                status = "win" if adj > 0 else ("loss" if adj < 0 else "push")
                            break

            elif bet_type == "Total (O/U)" and p["line"] is not None:
                norm_match = _normalize_name(p["entity_name"])
                for tg in team_games:
                    t0, t1 = tg["teams"][0], tg["teams"][1]
                    if (
                        _normalize_name(t0["short"]) in norm_match
                        and _normalize_name(t1["short"]) in norm_match
                    ):
                        actual = tg["total"]
                        status = grade_value(actual, p["selection"], float(p["line"]))
                        break

            if status != "pending":
                profit = calculate_profit_units(status, p["odds"])
                new_rationale = p["rationale"] or ""
                if void_note and "[Voided:" not in new_rationale:
                    new_rationale = f"{new_rationale} [{void_note}]".strip()
                conn.execute(
                    """
                    UPDATE picks
                    SET status = ?, actual_value = ?, profit_units = ?, rationale = ?, graded_at = ?
                    WHERE id = ?
                    """,
                    (status, actual, profit, new_rationale, now_iso, p["id"]),
                )
                graded_count += 1

    conn.commit()
    return graded_count


def manual_grade(conn: sqlite3.Connection, pick_id: int, status: str) -> None:
    row = conn.execute("SELECT * FROM picks WHERE id = ?", (pick_id,)).fetchone()
    if not row:
        raise SystemExit(f"No pick found with id={pick_id}")
    profit = calculate_profit_units(status, row["odds"])
    conn.execute(
        "UPDATE picks SET status = ?, profit_units = ?, graded_at = ? WHERE id = ?",
        (status, profit, dt.datetime.now(dt.timezone.utc).isoformat(), pick_id),
    )
    conn.commit()
    print(f"Graded pick #{pick_id} as {status.upper()} (profit: {profit:+.2f}u)")


# ---------------------------------------------------------------------------
# Analytics & Dashboard Generation
# ---------------------------------------------------------------------------

def build_stats(conn: sqlite3.Connection) -> Dict[str, Any]:
    picks = [dict(r) for r in conn.execute("""
        SELECT p.*, a.title AS article_title, a.url AS article_url
        FROM picks p
        LEFT JOIN articles a ON p.article_id = a.id
        ORDER BY p.game_date DESC, p.id DESC
    """).fetchall()]
    graded = [p for p in picks if p["status"] in ("win", "loss", "push")]
    wins = sum(1 for p in graded if p["status"] == "win")
    losses = sum(1 for p in graded if p["status"] == "loss")
    pushes = sum(1 for p in graded if p["status"] == "push")
    pending = sum(1 for p in picks if p["status"] == "pending")
    decided = wins + losses
    total_units = round(sum(float(p["profit_units"] or 0.0) for p in graded), 2)
    roi = round((total_units / decided) * 100, 1) if decided > 0 else 0.0

    def group_stats(key_fn):
        buckets: Dict[str, Dict[str, Any]] = {}
        for p in picks:
            k = key_fn(p)
            b = buckets.setdefault(
                k,
                {"label": k, "wins": 0, "losses": 0, "pushes": 0, "pending": 0, "units": 0.0},
            )
            st = p["status"]
            if st == "win":
                b["wins"] += 1
            elif st == "loss":
                b["losses"] += 1
            elif st == "push":
                b["pushes"] += 1
            else:
                b["pending"] += 1
            b["units"] += float(p["profit_units"] or 0.0)
        result = []
        for b in buckets.values():
            dec = b["wins"] + b["losses"]
            b["win_pct"] = round((b["wins"] / dec) * 100, 1) if dec > 0 else None
            b["units"] = round(b["units"], 2)
            b["roi"] = round((b["units"] / dec) * 100, 1) if dec > 0 else None
            b["decided"] = dec
            result.append(b)
        result.sort(key=lambda x: (-(x["win_pct"] if x["win_pct"] is not None else -1), -x["decided"], x["label"]))
        return result

    by_author = group_stats(lambda p: p["author"])
    by_bet_type = group_stats(lambda p: p["bet_type"])
    by_author_type_raw = group_stats(lambda p: f"{p['author']}|||{p['bet_type']}")
    author_matrix = []
    for item in by_author_type_raw:
        author, bet_type = item["label"].split("|||")
        author_matrix.append({**item, "author": author, "bet_type": bet_type})

    return {
        "generated_at": dt.datetime.now().strftime("%Y-%m-%d %H:%M"),
        "summary": {
            "total": len(picks),
            "wins": wins,
            "losses": losses,
            "pushes": pushes,
            "pending": pending,
            "win_pct": round((wins / decided) * 100, 1) if decided > 0 else None,
            "units": total_units,
            "roi": roi,
        },
        "by_author": by_author,
        "by_bet_type": by_bet_type,
        "author_matrix": author_matrix,
        "picks": picks,
    }


def generate_dashboard(conn: sqlite3.Connection, output_path: Path) -> Path:
    data = build_stats(conn)
    data_json = json.dumps(data, ensure_ascii=False)

    template = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
<title>ESPN NBA Picks Tracker</title>
<link rel="preconnect" href="https://fonts.googleapis.com" />
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Mono:wght@400;500&family=Instrument+Sans:wght@400;500;600&family=Newsreader:ital,opsz,wght@0,6..72,400;0,6..72,500;1,6..72,400&display=swap" rel="stylesheet" />
<style>
  :root {{
    --bg: #F7F6F2;
    --surface: #FFFFFF;
    --tint: #EFECE6;
    --rule: #DCD8CF;
    --ink: #181816;
    --muted: #626059;
    --accent: #C2522B;
    --win: #1F5E43;
    --win-bg: #E7F0EC;
    --loss: #9A2D28;
    --loss-bg: #F6E9E8;
    --pending: #7E6530;
    --pending-bg: #F4EFE2;
    --push: #57554E;
    --push-bg: #ECEAE4;
    --font-serif: "Newsreader", Georgia, "Times New Roman", serif;
    --font-sans: "Instrument Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    --font-mono: "IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
  * {{ box-sizing: border-box; }}
  html {{ background: var(--bg); color: var(--ink); }}
  body {{
    margin: 0;
    font-family: var(--font-sans);
    background: var(--bg);
    color: var(--ink);
    line-height: 1.5;
    -webkit-font-smoothing: antialiased;
  }}
  .wrap {{ max-width: 1120px; margin: 0 auto; padding: 48px 28px 128px; }}

  /* Masthead */
  header {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    gap: 16px;
    padding-bottom: 24px;
    border-bottom: 1.5px solid var(--ink);
  }}
  h1 {{
    margin: 0;
    font-family: var(--font-serif);
    font-size: clamp(2rem, 3.6vw, 2.75rem);
    font-weight: 400;
    letter-spacing: -0.025em;
    line-height: 1.08;
  }}
  .subtitle {{
    color: var(--muted);
    font-size: 0.92rem;
    margin-top: 6px;
    font-weight: 400;
  }}
  .updated {{
    font-family: var(--font-mono);
    color: var(--muted);
    font-size: 0.78rem;
    letter-spacing: 0.02em;
    font-variant-numeric: tabular-nums;
  }}

  /* Rule-bounded KPI strip */
  .kpi-grid {{
    display: grid;
    grid-template-columns: repeat(4, 1fr);
    border-bottom: 1px solid var(--rule);
    margin-bottom: 44px;
  }}
  .kpi {{
    padding: 24px 24px 24px 0;
    border-right: 1px solid var(--rule);
  }}
  .kpi:not(:first-child) {{ padding-left: 24px; }}
  .kpi:last-child {{ border-right: none; padding-right: 0; }}
  .kpi-label {{
    font-family: var(--font-mono);
    color: var(--muted);
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
  }}
  .kpi-val {{
    font-family: var(--font-serif);
    font-size: 2.15rem;
    font-weight: 400;
    letter-spacing: -0.02em;
    line-height: 1.15;
    margin-top: 8px;
    font-variant-numeric: tabular-nums;
  }}
  .kpi-sub {{
    font-family: var(--font-mono);
    color: var(--muted);
    font-size: 0.76rem;
    margin-top: 4px;
    font-variant-numeric: tabular-nums;
  }}

  /* Sections */
  section.block {{
    padding-bottom: 44px;
    margin-bottom: 44px;
    border-bottom: 1px solid var(--rule);
  }}
  section.block:last-child {{ border-bottom: none; margin-bottom: 0; }}
  .section-head {{
    display: flex;
    flex-wrap: wrap;
    align-items: baseline;
    justify-content: space-between;
    gap: 16px;
    margin-bottom: 20px;
  }}
  h2 {{
    margin: 0;
    font-family: var(--font-serif);
    font-size: 1.45rem;
    font-weight: 400;
    letter-spacing: -0.015em;
  }}

  /* Underline toggle tabs */
  .toggle-group {{
    display: inline-flex;
    gap: 20px;
    border-bottom: 1px solid var(--rule);
  }}
  .toggle-btn {{
    background: transparent;
    color: var(--muted);
    border: none;
    border-bottom: 2px solid transparent;
    padding: 0 0 8px;
    margin-bottom: -1px;
    font-family: var(--font-sans);
    font-size: 0.85rem;
    font-weight: 500;
    cursor: pointer;
    transition: color 0.15s ease, border-color 0.15s ease;
  }}
  .toggle-btn:hover {{ color: var(--ink); }}
  .toggle-btn.active {{
    color: var(--ink);
    border-bottom-color: var(--accent);
  }}

  /* Breadcrumbs */
  .crumbs {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 8px;
    margin-bottom: 24px;
    font-family: var(--font-mono);
    font-size: 0.76rem;
    color: var(--muted);
  }}
  .crumb-btn {{
    background: transparent;
    color: var(--ink);
    border: none;
    border-bottom: 1px solid var(--rule);
    padding: 0 0 1px;
    font-family: var(--font-mono);
    font-size: 0.76rem;
    cursor: pointer;
  }}
  .crumb-btn:hover {{ border-bottom-color: var(--accent); color: var(--accent); }}
  .crumb-current {{ color: var(--accent); font-weight: 500; }}

  /* Donut Explorer */
  .donut-layout {{
    display: grid;
    grid-template-columns: 320px 1fr;
    gap: 48px;
    align-items: start;
  }}
  .donut-box {{
    display: flex;
    flex-direction: column;
    align-items: center;
  }}
  svg.donut {{ width: 300px; height: 300px; overflow: visible; }}
  .slice {{
    cursor: pointer;
    transition: transform 0.18s ease, opacity 0.18s ease;
    transform-origin: 150px 150px;
  }}
  .slice:hover {{ transform: scale(1.03); opacity: 0.92; }}
  .ring-hint {{
    color: var(--muted);
    font-size: 0.78rem;
    text-align: center;
    margin-top: 10px;
    max-width: 280px;
  }}
  .outcome-wrap {{
    width: 100%;
    max-width: 300px;
    margin-top: 20px;
    padding-top: 14px;
    border-top: 1px solid var(--rule);
  }}
  .outcome-title {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    font-family: var(--font-mono);
    font-size: 0.68rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
    margin-bottom: 8px;
  }}
  .outcome-bar {{
    display: flex;
    height: 8px;
    width: 100%;
    background: var(--tint);
    overflow: hidden;
    gap: 2px;
  }}
  .outcome-seg {{ height: 100%; transition: width 0.25s ease; }}
  .outcome-legend {{
    display: flex;
    flex-wrap: wrap;
    gap: 12px;
    margin-top: 8px;
    font-family: var(--font-mono);
    font-size: 0.72rem;
    color: var(--ink);
    font-variant-numeric: tabular-nums;
  }}
  .outcome-chip {{ display: inline-flex; align-items: center; gap: 5px; }}
  .outcome-dot {{ width: 7px; height: 7px; border-radius: 50%; display: inline-block; }}
  .step-tag {{
    font-family: var(--font-mono);
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--accent);
    margin-right: 10px;
  }}

  /* Ruled legend rows */
  .detail-cards {{ display: flex; flex-direction: column; }}
  .legend-item {{
    display: grid;
    grid-template-columns: 10px 1fr auto;
    align-items: center;
    gap: 16px;
    padding: 16px 8px;
    border-top: 1px solid var(--rule);
    cursor: pointer;
    transition: background 0.15s ease;
  }}
  .legend-item:last-child {{ border-bottom: 1px solid var(--rule); }}
  .legend-item:hover {{ background: var(--tint); }}
  .swatch {{ width: 10px; height: 10px; border-radius: 50%; }}
  .legend-title {{ font-weight: 500; font-size: 0.95rem; color: var(--ink); }}
  .legend-sub {{
    font-family: var(--font-mono);
    color: var(--muted);
    font-size: 0.75rem;
    margin-top: 2px;
    font-variant-numeric: tabular-nums;
  }}
  .legend-right {{ text-align: right; font-family: var(--font-mono); font-variant-numeric: tabular-nums; }}
  .legend-pct {{ font-size: 0.9rem; font-weight: 500; }}
  .legend-units {{ font-size: 0.74rem; color: var(--muted); margin-top: 2px; }}

  /* Two-column hairline bars */
  .grid-2 {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 48px;
  }}
  .bar-row {{
    display: grid;
    grid-template-columns: 170px 1fr 110px;
    align-items: center;
    gap: 14px;
    padding: 12px 0;
    border-top: 1px solid var(--rule);
    font-size: 0.88rem;
  }}
  .bar-row:last-child {{ border-bottom: 1px solid var(--rule); }}
  .bar-label {{ white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--ink); }}
  .bar-track {{
    background: var(--tint);
    height: 3px;
    overflow: hidden;
  }}
  .bar-fill {{ height: 100%; background: var(--ink); transition: width 0.3s ease; }}
  .bar-fill.good {{ background: var(--win); }}
  .bar-fill.bad {{ background: var(--loss); }}
  .bar-fill.pending {{ background: var(--rule); }}
  .bar-stat {{
    text-align: right;
    font-family: var(--font-mono);
    color: var(--muted);
    font-variant-numeric: tabular-nums;
    font-size: 0.76rem;
  }}

  /* Matrix table */
  table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 0.88rem;
  }}
  th, td {{
    text-align: left;
    padding: 12px 12px 12px 0;
    border-bottom: 1px solid var(--rule);
    vertical-align: top;
  }}
  th {{
    font-family: var(--font-mono);
    color: var(--muted);
    font-weight: 400;
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    border-bottom: 1px solid var(--ink);
  }}
  td.num, th.num {{
    text-align: right;
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
    padding-right: 0;
  }}
  th.sortable {{
    cursor: pointer;
    user-select: none;
    white-space: nowrap;
    transition: color 0.15s ease;
  }}
  th.sortable:hover {{ color: var(--ink); }}
  th.sortable.active {{ color: var(--ink); }}
  .sort-ind {{
    display: inline-block;
    margin-left: 4px;
    font-size: 0.68rem;
    color: var(--accent);
    min-width: 10px;
  }}

  /* Filters */
  .filters {{
    display: flex;
    flex-wrap: wrap;
    gap: 16px;
    margin-bottom: 20px;
    align-items: center;
  }}
  select, input {{
    background: transparent;
    color: var(--ink);
    border: none;
    border-bottom: 1px solid var(--rule);
    border-radius: 0;
    padding: 8px 2px;
    font-family: var(--font-sans);
    font-size: 0.86rem;
    min-width: 140px;
  }}
  input {{ min-width: 220px; }}
  select:focus, input:focus {{ outline: none; border-bottom-color: var(--accent); }}

  /* Minimal Accordions */
  .accordion-list {{ display: flex; flex-direction: column; border-top: 1px solid var(--rule); }}
  details.article-acc {{
    border-bottom: 1px solid var(--rule);
    transition: background 0.15s ease;
  }}
  details.article-acc[open] {{ background: transparent; }}
  summary.article-cover {{
    list-style: none;
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 16px 8px;
    cursor: pointer;
    user-select: none;
  }}
  summary.article-cover::-webkit-details-marker {{ display: none; }}
  summary.article-cover:hover {{ background: var(--tint); }}
  .acc-left {{ display: flex; flex-direction: column; gap: 3px; min-width: 220px; flex: 1; }}
  .acc-date-row {{
    display: flex;
    align-items: center;
    gap: 10px;
    flex-wrap: wrap;
    font-size: 0.92rem;
    font-weight: 500;
  }}
  .acc-date {{
    font-family: var(--font-mono);
    font-size: 0.78rem;
    color: var(--muted);
    font-variant-numeric: tabular-nums;
  }}
  .acc-sign {{
    font-family: var(--font-mono);
    font-size: 0.9rem;
    color: var(--muted);
    width: 12px;
    display: inline-block;
    text-align: center;
  }}
  .acc-sign::before {{ content: "+"; }}
  details.article-acc[open] .acc-sign::before {{ content: "−"; color: var(--accent); }}
  .acc-title {{ color: var(--muted); font-size: 0.82rem; padding-left: 22px; }}
  .acc-right {{ display: flex; align-items: center; gap: 18px; flex-wrap: wrap; }}
  .acc-pct {{
    font-family: var(--font-mono);
    font-size: 0.78rem;
    font-weight: 500;
    padding: 3px 8px;
    font-variant-numeric: tabular-nums;
  }}
  .acc-pct.good {{ background: var(--win-bg); color: var(--win); }}
  .acc-pct.mid {{ background: var(--tint); color: var(--ink); }}
  .acc-pct.bad {{ background: var(--loss-bg); color: var(--loss); }}
  .acc-pct.pending {{ background: var(--pending-bg); color: var(--pending); }}
  .acc-link {{
    font-family: var(--font-mono);
    font-size: 0.74rem;
    color: var(--accent);
    text-decoration: none;
    border-bottom: 1px solid transparent;
    white-space: nowrap;
  }}
  .acc-link:hover {{ border-bottom-color: var(--accent); }}
  .acc-body {{
    padding: 0 12px 18px 30px;
    display: flex;
    flex-direction: column;
  }}
  .pick-card {{
    padding: 12px 0;
    border-top: 1px solid var(--rule);
  }}
  .pick-card-top {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
    flex-wrap: wrap;
    font-size: 0.92rem;
  }}
  .pick-card-meta {{
    font-family: var(--font-mono);
    color: var(--muted);
    font-size: 0.74rem;
    margin-top: 4px;
    font-variant-numeric: tabular-nums;
  }}
  .pick-card-note {{
    color: var(--muted);
    font-size: 0.84rem;
    margin-top: 6px;
    max-width: 72ch;
  }}

  .badge {{
    display: inline-block;
    padding: 2px 7px;
    font-family: var(--font-mono);
    font-size: 0.68rem;
    font-weight: 500;
    text-transform: uppercase;
    letter-spacing: 0.06em;
  }}
  .badge.win {{ background: var(--win-bg); color: var(--win); }}
  .badge.loss {{ background: var(--loss-bg); color: var(--loss); }}
  .badge.push {{ background: var(--push-bg); color: var(--push); }}
  .badge.pending {{ background: var(--pending-bg); color: var(--pending); }}
  .empty {{ color: var(--muted); font-size: 0.88rem; padding: 16px 0; }}

  @media (max-width: 860px) {{
    .kpi-grid {{ grid-template-columns: repeat(2, 1fr); }}
    .kpi:nth-child(2) {{ border-right: none; padding-right: 0; }}
    .kpi:nth-child(3) {{ padding-left: 0; border-top: 1px solid var(--rule); }}
    .kpi:nth-child(4) {{ border-top: 1px solid var(--rule); }}
    .donut-layout, .grid-2 {{ grid-template-columns: 1fr; gap: 32px; }}
    .donut-box {{ margin: 0 auto; }}
  }}
  /* Page switching */
  .page {{ display: none; }}
  .page.active {{ display: block; }}

  /* Backtest Controls */
  .bt-controls {{
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 24px 28px;
    padding: 24px 0 20px;
    border-bottom: 1px solid var(--rule);
    margin-bottom: 12px;
  }}
  .bt-mode-toggle {{
    display: inline-flex;
    gap: 12px;
    margin-left: 8px;
    font-family: var(--font-mono);
    font-size: 0.66rem;
    text-transform: uppercase;
    letter-spacing: 0.06em;
  }}
  .bt-mini-btn {{
    background: transparent;
    border: none;
    border-bottom: 1px solid transparent;
    padding: 0;
    color: var(--muted);
    cursor: pointer;
    font: inherit;
  }}
  .bt-mini-btn.active {{ color: var(--accent); border-bottom-color: var(--accent); }}
  .bt-mini-btn:hover {{ color: var(--ink); }}

  /* Nested Author -> Bet Type Selector */
  .selector-box {{
    margin-bottom: 32px;
    padding-bottom: 8px;
  }}
  .selector-head {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: baseline;
    gap: 12px;
    margin-bottom: 10px;
  }}
  .selector-title {{
    font-family: var(--font-mono);
    font-size: 0.72rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
  }}
  .selector-presets {{
    display: inline-flex;
    gap: 16px;
    font-family: var(--font-mono);
    font-size: 0.72rem;
  }}
  .preset-btn {{
    background: transparent;
    border: none;
    border-bottom: 1px solid var(--rule);
    padding: 0 0 1px;
    color: var(--ink);
    cursor: pointer;
    font: inherit;
  }}
  .preset-btn:hover {{ color: var(--accent); border-bottom-color: var(--accent); }}
  .author-tree {{
    border-top: 1px solid var(--rule);
  }}
  details.author-node {{
    border-bottom: 1px solid var(--rule);
  }}
  details.author-node[open] {{
    background: transparent;
  }}
  summary.author-row {{
    list-style: none;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 13px 8px;
    cursor: pointer;
    user-select: none;
  }}
  summary.author-row::-webkit-details-marker {{ display: none; }}
  summary.author-row:hover {{ background: var(--tint); }}
  .node-left {{
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }}
  .node-check {{
    width: 15px;
    height: 15px;
    accent-color: var(--accent);
    cursor: pointer;
    flex-shrink: 0;
  }}
  .node-name {{
    font-weight: 500;
    font-size: 0.94rem;
    color: var(--ink);
  }}
  .node-count {{
    font-family: var(--font-mono);
    font-size: 0.72rem;
    color: var(--muted);
  }}
  .node-right {{
    display: flex;
    align-items: center;
    gap: 14px;
    font-family: var(--font-mono);
    font-size: 0.78rem;
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
  }}
  .node-children {{
    padding: 2px 12px 12px 38px;
    display: flex;
    flex-direction: column;
  }}
  .type-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 8px 6px;
    border-top: 1px solid var(--tint);
    font-size: 0.86rem;
    cursor: pointer;
  }}
  .type-row:hover {{ background: var(--bg); }}
  .type-left {{
    display: flex;
    align-items: center;
    gap: 9px;
  }}
  .type-rate {{
    font-family: var(--font-mono);
    font-size: 0.75rem;
    font-variant-numeric: tabular-nums;
    color: var(--muted);
  }}
  .rate-good {{ color: var(--win); font-weight: 500; }}
  .rate-bad {{ color: var(--loss); font-weight: 500; }}
  .table-more {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 12px 4px 2px;
    font-family: var(--font-mono);
    font-size: 0.74rem;
    color: var(--muted);
  }}
  .table-more:empty {{ display: none; }}
  .sim-author-list {{
    border-top: 1px solid var(--rule);
  }}
  .sim-summary-strip {{
    display: flex;
    flex-wrap: wrap;
    gap: 18px 28px;
    padding: 10px 14px 12px;
    border-top: 1px solid var(--tint);
    border-bottom: 1px solid var(--tint);
    background: var(--bg);
    font-family: var(--font-mono);
    font-size: 0.75rem;
    color: var(--muted);
  }}
  .sim-summary-strip strong {{
    color: var(--ink);
    font-weight: 500;
  }}
  .sim-summary-strip strong.pos {{ color: var(--win); }}
  .sim-summary-strip strong.neg {{ color: var(--loss); }}
  .sim-chev {{
    color: var(--muted);
    font-size: 0.78rem;
    transition: transform 0.16s ease;
    display: inline-block;
  }}
  details.sim-node[open] .sim-chev {{ transform: rotate(90deg); }}
  .sim-body {{ padding: 0 0 10px; }}
  .sim-body table {{ font-size: 0.84rem; }}
  .sim-body th, .sim-body td {{ padding: 9px 10px; }}
  .bt-field {{ display: flex; flex-direction: column; gap: 6px; }}
  .bt-field label {{
    font-family: var(--font-mono);
    font-size: 0.68rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
  }}
  .bt-field input[type="number"],
  .bt-field select {{
    width: 100%;
    min-width: 0;
    font-family: var(--font-mono);
    font-size: 0.92rem;
    padding: 8px 2px;
    border: none;
    border-bottom: 1px solid var(--rule);
    background: transparent;
    color: var(--ink);
  }}
  .bt-field input[type="number"]:focus,
  .bt-field select:focus {{ outline: none; border-bottom-color: var(--accent); }}
  .bt-slider-row {{ display: flex; align-items: center; gap: 10px; margin-top: 2px; }}
  .bt-slider-row input[type="range"] {{
    flex: 1;
    min-width: 0;
    accent-color: var(--accent);
    height: 2px;
    cursor: pointer;
    border: none;
    padding: 0;
  }}
  .bt-val-pill {{
    font-family: var(--font-mono);
    font-size: 0.8rem;
    color: var(--ink);
    min-width: 52px;
    text-align: right;
    font-variant-numeric: tabular-nums;
  }}
  .bt-hint {{
    font-size: 0.74rem;
    color: var(--muted);
    margin-top: 2px;
  }}

  /* Equity Curve */
  .chart-card {{
    position: relative;
    padding: 20px 0 8px;
  }}
  svg.equity {{
    width: 100%;
    height: 240px;
    display: block;
    overflow: visible;
  }}
  .eq-tooltip {{
    position: absolute;
    pointer-events: none;
    background: var(--ink);
    color: var(--bg);
    padding: 8px 11px;
    font-family: var(--font-mono);
    font-size: 0.72rem;
    line-height: 1.45;
    opacity: 0;
    transition: opacity 0.12s ease;
    z-index: 20;
    max-width: 260px;
    white-space: nowrap;
  }}
  .eq-dot {{ cursor: pointer; transition: r 0.12s ease; }}

  /* Quick bet calculator strip */
  .calc-strip {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 18px;
    padding: 16px 0;
    border-bottom: 1px solid var(--rule);
    margin-bottom: 24px;
    font-size: 0.86rem;
  }}
  .calc-label {{
    font-family: var(--font-mono);
    font-size: 0.7rem;
    text-transform: uppercase;
    letter-spacing: 0.08em;
    color: var(--muted);
  }}
  .calc-result {{
    font-family: var(--font-mono);
    font-size: 0.84rem;
    font-variant-numeric: tabular-nums;
    color: var(--ink);
  }}
  .pos {{ color: var(--win); }}
  .neg {{ color: var(--loss); }}

  /* iOS 27-style Floating Liquid Glass Bottom Pill Navigation */
  .pill-nav-shell {{
    position: fixed;
    left: 50%;
    bottom: max(20px, env(safe-area-inset-bottom, 20px));
    transform: translateX(-50%);
    z-index: 100;
    pointer-events: none;
  }}
  .pill-nav {{
    pointer-events: auto;
    position: relative;
    display: inline-grid;
    grid-template-columns: repeat(3, 1fr);
    align-items: center;
    padding: 5px;
    border-radius: 999px;
    background: rgba(247, 246, 242, 0.76);
    -webkit-backdrop-filter: blur(24px) saturate(180%);
    backdrop-filter: blur(24px) saturate(180%);
    border: 1px solid rgba(255, 255, 255, 0.72);
    box-shadow:
      0 10px 30px rgba(24, 24, 22, 0.12),
      0 1px 2px rgba(24, 24, 22, 0.08),
      inset 0 1px 0 rgba(255, 255, 255, 0.9);
  }}
  .pill-slider {{
    position: absolute;
    top: 5px;
    left: 5px;
    width: calc(33.333% - 3.33px);
    height: calc(100% - 10px);
    border-radius: 999px;
    background: var(--ink);
    box-shadow: 0 3px 10px rgba(24, 24, 22, 0.22);
    transition: transform 0.28s cubic-bezier(0.22, 1, 0.36, 1);
    z-index: 0;
  }}
  .pill-nav[data-tab="today"] .pill-slider {{
    transform: translateX(100%);
  }}
  .pill-nav[data-tab="backtest"] .pill-slider {{
    transform: translateX(200%);
  }}
  .hdr-right {{
    display: flex;
    flex-direction: column;
    align-items: flex-end;
    gap: 6px;
  }}
  .hdr-actions {{
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
    justify-content: flex-end;
  }}
  .upd-btn {{
    appearance: none;
    background: transparent;
    border: 1px solid var(--rule);
    border-radius: 999px;
    color: var(--ink);
    font-family: var(--font-mono);
    font-size: 0.7rem;
    padding: 4px 10px;
    cursor: pointer;
    text-decoration: none;
    white-space: nowrap;
    transition: border-color 0.15s ease, color 0.15s ease;
  }}
  .upd-btn:hover {{ border-color: var(--ink); color: var(--accent); }}
  @media (max-width: 640px) {{
    .hdr-right {{ align-items: flex-start; }}
    .hdr-actions {{ justify-content: flex-start; }}
  }}
  .today-meta-bar {{
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 12px 0;
    margin-bottom: 20px;
    border-top: 1px solid var(--rule);
    border-bottom: 1px solid var(--rule);
    font-family: var(--font-mono);
    font-size: 0.76rem;
    color: var(--muted);
  }}
  .today-list {{
    border-top: 1px solid var(--rule);
  }}
  .today-item {{
    padding: 16px 4px;
    border-bottom: 1px solid var(--rule);
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 20px;
  }}
  .today-main {{ min-width: 0; flex: 1; }}
  .today-pick {{
    font-family: var(--font-display);
    font-size: 1.18rem;
    font-weight: 500;
    color: var(--ink);
    line-height: 1.25;
  }}
  .today-sub {{
    margin-top: 4px;
    font-family: var(--font-mono);
    font-size: 0.74rem;
    color: var(--muted);
  }}
  .today-rationale {{
    margin-top: 7px;
    font-size: 0.86rem;
    color: var(--muted);
    max-width: 68ch;
    line-height: 1.45;
  }}
  .today-nums {{
    text-align: right;
    font-family: var(--font-mono);
    font-variant-numeric: tabular-nums;
    white-space: nowrap;
    flex-shrink: 0;
  }}
  .today-stake {{
    font-size: 1.05rem;
    font-weight: 500;
    color: var(--ink);
  }}
  .today-win {{
    margin-top: 2px;
    font-size: 0.76rem;
    color: var(--win);
  }}
  .today-link {{
    display: inline-block;
    margin-top: 6px;
    font-family: var(--font-mono);
    font-size: 0.72rem;
    color: var(--ink);
    text-decoration: none;
    border-bottom: 1px solid var(--rule);
  }}
  .today-link:hover {{ color: var(--accent); border-bottom-color: var(--accent); }}
  .today-excluded {{ margin-top: 24px; }}
  .reason-tag {{
    font-family: var(--font-mono);
    font-size: 0.7rem;
    color: var(--muted);
    text-transform: uppercase;
    letter-spacing: 0.05em;
  }}
  .bet-act {{
    margin-top: 8px;
    display: flex;
    align-items: center;
    justify-content: flex-end;
    gap: 8px;
  }}
  .bet-stake-in {{
    width: 68px;
    padding: 4px 2px;
    border: none;
    border-bottom: 1px solid var(--rule);
    background: transparent;
    color: var(--ink);
    font-family: var(--font-mono);
    font-size: 0.8rem;
    text-align: right;
  }}
  .bet-stake-in:focus {{ outline: none; border-bottom-color: var(--accent); }}
  .log-bet-btn {{
    appearance: none;
    border: 1px solid var(--ink);
    background: var(--ink);
    color: var(--bg);
    font-family: var(--font-sans);
    font-size: 0.78rem;
    font-weight: 500;
    padding: 7px 16px;
    border-radius: 999px;
    cursor: pointer;
    letter-spacing: -0.01em;
    transition: background 0.15s ease, border-color 0.15s ease, transform 0.1s ease;
  }}
  .log-bet-btn:hover {{ background: var(--accent); border-color: var(--accent); }}
  .modal-backdrop {{
    position: fixed;
    inset: 0;
    z-index: 200;
    background: rgba(24, 24, 22, 0.42);
    -webkit-backdrop-filter: blur(6px);
    backdrop-filter: blur(6px);
    display: none;
    align-items: center;
    justify-content: center;
    padding: 20px;
  }}
  .modal-backdrop.open {{ display: flex; }}
  .modal-card {{
    width: 100%;
    max-width: 480px;
    background: var(--bg);
    border: 1px solid rgba(24, 24, 22, 0.14);
    border-radius: 26px;
    padding: 26px 26px 24px;
    box-shadow: 0 24px 64px rgba(24, 24, 22, 0.2);
    max-height: 92vh;
    overflow-y: auto;
  }}
  .modal-head {{
    display: flex;
    justify-content: space-between;
    align-items: flex-start;
    gap: 12px;
    padding-bottom: 14px;
    border-bottom: 1px solid var(--rule);
  }}
  .modal-title {{
    font-family: var(--font-display);
    font-size: 1.32rem;
    font-weight: 500;
    line-height: 1.2;
    color: var(--ink);
  }}
  .modal-sub {{
    margin-top: 4px;
    font-family: var(--font-mono);
    font-size: 0.74rem;
    color: var(--muted);
  }}
  .modal-close {{
    appearance: none;
    background: transparent;
    border: none;
    color: var(--muted);
    font-size: 1.4rem;
    line-height: 1;
    cursor: pointer;
    padding: 0 4px;
  }}
  .modal-close:hover {{ color: var(--ink); }}
  .modal-stats {{
    display: grid;
    grid-template-columns: repeat(3, 1fr);
    gap: 12px;
    padding: 16px 0;
    border-bottom: 1px solid var(--rule);
  }}
  .m-stat-label {{
    font-family: var(--font-mono);
    font-size: 0.64rem;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
  }}
  .m-stat-val {{
    margin-top: 3px;
    font-family: var(--font-mono);
    font-size: 1.05rem;
    font-weight: 500;
    font-variant-numeric: tabular-nums;
    color: var(--ink);
  }}
  .m-stat-sub {{
    margin-top: 2px;
    font-family: var(--font-mono);
    font-size: 0.7rem;
    color: var(--muted);
  }}
  .modal-stake-box {{
    padding: 16px 0;
    border-bottom: 1px solid var(--rule);
  }}
  .modal-stake-top {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    margin-bottom: 10px;
  }}
  .modal-chips {{
    display: flex;
    flex-wrap: wrap;
    gap: 8px;
    margin-top: 10px;
  }}
  .m-chip {{
    appearance: none;
    background: transparent;
    border: 1px solid var(--rule);
    border-radius: 999px;
    color: var(--muted);
    font-family: var(--font-mono);
    font-size: 0.74rem;
    padding: 5px 13px;
    cursor: pointer;
    transition: border-color 0.15s ease, color 0.15s ease, background 0.15s ease;
  }}
  .m-chip:hover, .m-chip.active {{
    border-color: var(--ink);
    color: var(--ink);
  }}
  .modal-payout {{
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 10px 18px;
    padding: 14px 0 18px;
    font-family: var(--font-mono);
    font-size: 0.78rem;
  }}
  .modal-payout div {{
    display: flex;
    justify-content: space-between;
    color: var(--muted);
  }}
  .modal-payout strong {{ color: var(--ink); font-weight: 500; }}
  .modal-payout strong.pos {{ color: var(--win); }}
  .modal-actions {{
    display: flex;
    justify-content: flex-end;
    gap: 10px;
  }}
  .modal-pill {{
    position: relative;
    display: grid;
    grid-template-columns: 1fr 1fr;
    padding: 4px;
    border-radius: 999px;
    background: var(--tint);
    border: 1px solid var(--rule);
    margin-bottom: 14px;
  }}
  .modal-pill-slider {{
    position: absolute;
    top: 4px;
    left: 4px;
    width: calc(50% - 4px);
    height: calc(100% - 8px);
    border-radius: 999px;
    background: var(--ink);
    box-shadow: 0 2px 8px rgba(24, 24, 22, 0.18);
    transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
    z-index: 0;
  }}
  .market-pill {{
    position: relative;
    display: inline-grid;
    grid-template-columns: 1fr 1fr;
    padding: 4px;
    border-radius: 999px;
    background: var(--tint);
    border: 1px solid var(--rule);
    margin: 2px 0 12px;
  }}
  .market-pill-slider {{
    position: absolute;
    top: 4px;
    left: 4px;
    width: calc(50% - 4px);
    height: calc(100% - 8px);
    border-radius: 999px;
    background: var(--ink);
    box-shadow: 0 2px 8px rgba(24, 24, 22, 0.16);
    transition: transform 0.24s cubic-bezier(0.22, 1, 0.36, 1);
    z-index: 0;
  }}
  .market-pill[data-market="kalshi"] .market-pill-slider {{
    transform: translateX(100%);
  }}
  .market-pill-btn {{
    position: relative;
    z-index: 1;
    appearance: none;
    border: none;
    background: transparent;
    color: var(--muted);
    font-family: var(--font-sans);
    font-size: 0.78rem;
    font-weight: 500;
    padding: 6px 14px;
    border-radius: 999px;
    cursor: pointer;
    white-space: nowrap;
    transition: color 0.18s ease;
  }}
  .market-pill-btn.active {{ color: var(--bg); }}
  .kalshi-tag {{
    display: inline-block;
    margin-top: 6px;
    font-family: var(--font-mono);
    font-size: 0.71rem;
    padding: 3px 9px;
    border-radius: 999px;
    border: 1px solid var(--win);
    color: var(--win);
  }}
  .kalshi-tag.unsupported {{
    border-color: var(--rule);
    color: var(--muted);
  }}
  .kalshi-modal-box {{
    display: none;
    padding: 12px 0 14px;
    border-bottom: 1px solid var(--rule);
  }}
  .kalshi-modal-box.open {{ display: block; }}
  .kalshi-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    margin-top: 8px;
  }}
  .modal-pill[data-mode="flat_pct"] .modal-pill-slider {{
    transform: translateX(100%);
  }}
  .modal-pill-btn {{
    position: relative;
    z-index: 1;
    appearance: none;
    border: none;
    background: transparent;
    color: var(--muted);
    font-family: var(--font-sans);
    font-size: 0.82rem;
    font-weight: 500;
    padding: 8px 14px;
    border-radius: 999px;
    cursor: pointer;
    transition: color 0.18s ease;
  }}
  .modal-pill-btn.active {{ color: var(--bg); }}
  .btn-cancel {{
    appearance: none;
    background: transparent;
    border: 1px solid var(--rule);
    border-radius: 999px;
    color: var(--ink);
    font-family: var(--font-sans);
    font-size: 0.82rem;
    font-weight: 500;
    padding: 10px 20px;
    cursor: pointer;
  }}
  .btn-cancel:hover {{ border-color: var(--ink); }}
  .btn-confirm {{
    appearance: none;
    background: var(--ink);
    border: 1px solid var(--ink);
    border-radius: 999px;
    color: var(--bg);
    font-family: var(--font-sans);
    font-size: 0.82rem;
    font-weight: 500;
    padding: 10px 24px;
    cursor: pointer;
    transition: background 0.15s ease, border-color 0.15s ease;
  }}
  .btn-confirm:hover {{ background: var(--accent); border-color: var(--accent); }}
  @media (max-width: 500px) {{
    .modal-stats {{ grid-template-columns: 1fr; gap: 10px; }}
    .modal-payout {{ grid-template-columns: 1fr; }}
  }}
  .logged-pill {{
    font-family: var(--font-mono);
    font-size: 0.72rem;
    color: var(--win);
    border: 1px solid var(--win);
    border-radius: 999px;
    padding: 5px 12px;
  }}
  .settle-btns {{
    display: inline-flex;
    gap: 4px;
    align-items: center;
  }}
  .s-btn {{
    appearance: none;
    background: transparent;
    border: 1px solid var(--rule);
    border-radius: 999px;
    color: var(--muted);
    font-family: var(--font-mono);
    font-size: 0.68rem;
    padding: 3px 8px;
    cursor: pointer;
  }}
  .s-btn:hover {{ color: var(--ink); border-color: var(--ink); }}
  .s-btn.w:hover, .s-btn.w.active {{ color: var(--win); border-color: var(--win); }}
  .s-btn.l:hover, .s-btn.l.active {{ color: var(--loss); border-color: var(--loss); }}
  .s-btn.p:hover, .s-btn.p.active {{ color: var(--pending); border-color: var(--pending); }}
  @media (max-width: 560px) {{
    .bet-act {{ justify-content: flex-start; }}
    .today-item {{ flex-direction: column; gap: 10px; }}
    .today-nums {{ text-align: left; }}
  }}
  .pill-btn {{
    position: relative;
    z-index: 1;
    appearance: none;
    border: none;
    background: transparent;
    color: var(--muted);
    font-family: var(--font-sans);
    font-size: 0.84rem;
    font-weight: 500;
    letter-spacing: -0.01em;
    padding: 10px 24px;
    border-radius: 999px;
    cursor: pointer;
    transition: color 0.2s ease;
    white-space: nowrap;
  }}
  .pill-btn:hover {{ color: var(--ink); }}
  .pill-btn.active {{ color: var(--bg); }}

  @media (max-width: 860px) {{
    .bt-controls {{ grid-template-columns: repeat(2, 1fr); }}
  }}
  @media (max-width: 640px) {{
    .wrap {{ padding: 22px 16px calc(116px + env(safe-area-inset-bottom, 0px)); }}
    header {{ flex-direction: column; align-items: flex-start; gap: 6px; margin-bottom: 22px; }}
    h1 {{ font-size: 1.85rem; }}
    .subtitle {{ font-size: 0.88rem; }}
    .kpi-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px 12px; }}
    .kpi-val {{ font-size: 1.45rem; }}
    .grid-2 {{ grid-template-columns: 1fr; gap: 28px; }}
    .nested-layout {{ grid-template-columns: 1fr; gap: 20px; }}
    .donut-box {{ width: 100%; max-width: 300px; margin: 0 auto; }}
    .bar-row {{ grid-template-columns: 112px 1fr 84px; gap: 8px; font-size: 0.8rem; }}
    .filters {{ grid-template-columns: 1fr; gap: 10px; }}
    .bt-controls {{ grid-template-columns: 1fr; gap: 16px; }}
    .calc-strip {{ flex-wrap: wrap; gap: 8px 12px; font-size: 0.82rem; }}
    .selector-head {{ flex-direction: column; align-items: flex-start; gap: 10px; }}
    .author-row {{ padding: 12px 4px; gap: 8px; }}
    .node-left {{ flex-wrap: wrap; gap: 4px 8px; }}
    .node-right {{ gap: 8px; font-size: 0.74rem; }}
    .node-children {{ padding: 2px 6px 10px 24px; }}
    .type-row {{ padding: 9px 4px; font-size: 0.82rem; }}
    .sim-summary-strip {{ gap: 10px 18px; padding: 10px 10px; font-size: 0.72rem; }}
    .today-meta-bar {{ flex-direction: column; align-items: flex-start; gap: 10px; }}
    .today-item {{ flex-direction: column; gap: 12px; padding: 16px 2px; }}
    .today-nums {{ width: 100%; display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 6px 12px; text-align: left; }}
    .bet-act {{ margin-top: 2px; justify-content: flex-start; }}
    .pill-nav-shell {{ bottom: max(14px, env(safe-area-inset-bottom, 14px)); width: calc(100% - 28px); max-width: 340px; }}
    .pill-nav {{ width: 100%; }}
    .pill-btn {{ padding: 10px 12px; font-size: 0.82rem; text-align: center; }}
    .modal-backdrop {{ align-items: flex-end; padding: 0; }}
    .modal-card {{ max-width: none; border-radius: 26px 26px 0 0; border-bottom: none; border-left: none; border-right: none; padding: 22px 20px calc(24px + env(safe-area-inset-bottom, 0px)); max-height: 88vh; }}
    .modal-stats {{ grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }}
    .m-stat-val {{ font-size: 0.96rem; }}
    .modal-actions {{ display: grid; grid-template-columns: 1fr 1.4fr; gap: 10px; }}
    div[style*="overflow-x:auto"] {{ -webkit-overflow-scrolling: touch; }}
    th, td {{ padding: 9px 8px; font-size: 0.78rem; white-space: nowrap; }}
    #btLedgerAuthors th, #btLedgerAuthors td, #myBetsTable th, #myBetsTable td {{ white-space: nowrap; }}
  }}
</style>
</head>
<body>
<div class="wrap">
  <div id="pageOverview" class="page active">
  <header>
    <div>
      <h1>ESPN NBA Picks</h1>
      <div class="subtitle" id="mastheadSub">Author accuracy and bet-type ledger</div>
    </div>
    <div class="hdr-right">
      <div class="updated" id="updatedAt"></div>
      <div class="hdr-actions">
        <button type="button" class="upd-btn" onclick="forceRefreshPage()">↻ Refresh</button>
        <a class="upd-btn" href="https://github.com/markie-maker/nba-picks-tracker/actions/workflows/nba_tracker.yml" target="_blank" rel="noopener">Run Cloud Update ↗</a>
      </div>
    </div>
  </header>

  <section class="kpi-grid" id="kpis"></section>

  <section class="block">
    <div class="section-head">
      <h2>Distribution &amp; Drill-Down</h2>
      <div class="toggle-group">
        <button class="toggle-btn active" id="modeAuthor" onclick="setMode('author')">By Author</button>
        <button class="toggle-btn" id="modeType" onclick="setMode('type')">By Bet Type</button>
      </div>
    </div>
    <div class="crumbs" id="crumbs"></div>
    <div class="donut-layout">
      <div class="donut-box">
        <svg class="donut" id="nestedDonut" viewBox="0 0 300 300"></svg>
        <div class="ring-hint" id="ringHint"></div>
        <div class="outcome-wrap" id="outcomeBar"></div>
      </div>
      <div class="detail-cards" id="detailPanel"></div>
    </div>
  </section>

  <section class="block">
    <div class="grid-2">
      <div>
        <div class="section-head"><h2>By Author</h2></div>
        <div id="authorChart"></div>
      </div>
      <div>
        <div class="section-head"><h2>By Bet Type</h2></div>
        <div id="typeChart"></div>
      </div>
    </div>
  </section>

  <section class="block">
    <div class="section-head"><h2>Author × Bet Type</h2></div>
    <div style="overflow-x:auto;">
      <table id="matrixTable">
        <thead>
          <tr>
            <th class="sortable" data-sort="author">Author<span class="sort-ind"></span></th>
            <th class="sortable" data-sort="bet_type">Bet Type<span class="sort-ind"></span></th>
            <th class="num sortable" data-sort="wins">W–L–P<span class="sort-ind"></span></th>
            <th class="num sortable" data-sort="pending">Pending<span class="sort-ind"></span></th>
            <th class="num sortable active" data-sort="win_pct">Win %<span class="sort-ind">↓</span></th>
            <th class="num sortable" data-sort="units">Units<span class="sort-ind"></span></th>
          </tr>
        </thead>
        <tbody></tbody>
      </table>
    </div>
    <div class="table-more" id="matrixMore"></div>
  </section>

  <section class="block">
    <div class="section-head"><h2>Daily Articles</h2></div>
    <div class="filters">
      <select id="fAuthor"><option value="">All Authors</option></select>
      <select id="fType"><option value="">All Bet Types</option></select>
      <select id="fStatus">
        <option value="">All Statuses</option>
        <option value="pending">Pending</option>
        <option value="win">Win</option>
        <option value="loss">Loss</option>
        <option value="push">Push</option>
      </select>
      <input id="fSearch" type="text" placeholder="Filter by player, team, or note" />
    </div>
    <div id="picksAccordions" class="accordion-list"></div>
  </section>
  </div>

  <!-- Today's Bets Filtered by Backtest Criteria -->
  <div id="pageToday" class="page">
    <header>
      <div>
        <h1>Today's Bets</h1>
        <div class="subtitle" id="todaySubtitle">Pending picks matching your Backtest criteria</div>
      </div>
      <div class="hdr-right">
        <div class="updated" id="todayUpdatedAt"></div>
        <div class="hdr-actions">
          <button type="button" class="upd-btn" onclick="forceRefreshPage()">↻ Refresh</button>
          <a class="upd-btn" href="https://github.com/markie-maker/nba-picks-tracker/actions/workflows/nba_tracker.yml" target="_blank" rel="noopener">Run Cloud Update ↗</a>
        </div>
      </div>
    </header>

    <div class="today-meta-bar">
      <span style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
        <label for="acctStartBal" style="color:var(--muted);">Account Starting Balance ($)</label>
        <input id="acctStartBal" type="number" min="1" step="50" value="1000" class="bet-stake-in" style="width:82px;text-align:left;font-size:0.86rem;" />
        <button type="button" class="preset-btn" id="acctResetBtn">Reset account</button>
      </span>
      <button type="button" class="preset-btn" onclick="switchTab('backtest')">Edit criteria in Backtest →</button>
    </div>

    <section class="kpi-grid" id="acctKpis"></section>

    <section class="block">
      <div class="section-head">
        <h2>Matching Picks</h2>
        <div class="updated" id="todayMatchCount"></div>
      </div>
      <div class="market-pill" id="marketPill" data-market="sportsbook" role="group" aria-label="Market mode">
        <div class="market-pill-slider"></div>
        <button type="button" class="market-pill-btn active" id="mktSportsbook" onclick="setMarketMode('sportsbook')">Sportsbook</button>
        <button type="button" class="market-pill-btn" id="mktKalshi" onclick="setMarketMode('kalshi')">Kalshi (Webull)</button>
      </div>
      <div class="updated" id="todayCriteriaSummary" style="margin-bottom:10px;"></div>
      <div id="todayMatchingList" class="today-list"></div>
    </section>

    <section class="block today-excluded" id="todayExcludedWrap"></section>

    <section class="block">
      <div class="section-head">
        <h2>Your Account Curve</h2>
        <div class="updated" id="myCurveNote"></div>
      </div>
      <div class="chart-card">
        <svg class="equity" id="myEquitySvg" viewBox="0 0 900 240" preserveAspectRatio="none"></svg>
        <div class="eq-tooltip" id="myTooltip"></div>
      </div>
    </section>

    <section class="block">
      <div class="section-head">
        <h2>Your Logged Bets</h2>
        <div class="updated" id="myBetsCount"></div>
      </div>
      <div class="updated" style="margin:-4px 0 10px;">Auto-settles from official NBA box scores 30m after the last game ends (no manual W/L changes)</div>
      <div style="overflow-x:auto;">
        <table id="myBetsTable">
          <thead>
            <tr>
              <th>Date</th>
              <th>Pick</th>
              <th>Author</th>
              <th class="num">Odds</th>
              <th class="num">Stake ($)</th>
              <th>Status</th>
              <th class="num">P&amp;L ($)</th>
              <th></th>
            </tr>
          </thead>
          <tbody></tbody>
        </table>
      </div>
      <div class="table-more" id="myBetsMore"></div>
    </section>
  </div>

  <!-- Separate Backtest Mode Page -->
  <div id="pageBacktest" class="page">
    <header>
      <div>
        <h1>Backtest Mode</h1>
        <div class="subtitle">Pick who and which bets to simulate with your own bankroll</div>
      </div>
      <div class="updated" id="btUpdatedAt"></div>
    </header>

    <div class="market-pill" id="btMarketPill" data-market="sportsbook" role="group" aria-label="Backtest market mode" style="margin-bottom:16px;">
      <div class="market-pill-slider"></div>
      <button type="button" class="market-pill-btn active" id="btMktSportsbook" onclick="setMarketMode('sportsbook')">Sportsbook</button>
      <button type="button" class="market-pill-btn" id="btMktKalshi" onclick="setMarketMode('kalshi')">Kalshi (Webull)</button>
    </div>

    <section class="bt-controls">
      <div class="bt-field">
        <label for="btBankroll">Starting Bankroll ($)</label>
        <input id="btBankroll" type="number" min="10" step="50" value="1000" />
      </div>
      <div class="bt-field">
        <label for="btStake">
          <span id="btStakeLabel">Bet Size ($)</span>
          <span class="bt-mode-toggle">
            <button type="button" class="bt-mini-btn active" id="szDollar" onclick="setSizeMode('flat_dollar')">$</button>
            <button type="button" class="bt-mini-btn" id="szPct" onclick="setSizeMode('flat_pct')">% Bal</button>
          </span>
        </label>
        <input id="btStake" type="number" min="1" step="5" value="50" />
      </div>
      <div class="bt-field">
        <label for="btMaxOdds">Odds Filter</label>
        <select id="btMaxOdds">
          <option value="-9999">All Odds</option>
          <option value="-150">-150 or better</option>
          <option value="-130">-130 or better</option>
          <option value="-115">-115 or better</option>
          <option value="100">Plus Money (+100+)</option>
        </select>
      </div>
    </section>

    <div class="calc-strip">
      <span class="calc-label">Payout Check</span>
      <label style="font-size:0.84rem;color:var(--muted);">Bet $
        <input id="quickStake" type="number" min="1" step="5" value="50" style="width:74px;min-width:0;padding:4px 2px;font-family:var(--font-mono);" />
      </label>
      <label style="font-size:0.84rem;color:var(--muted);">at odds
        <input id="quickOdds" type="number" step="5" value="-115" style="width:74px;min-width:0;padding:4px 2px;font-family:var(--font-mono);" />
      </label>
      <span class="calc-result" id="quickOut"></span>
    </div>

    <section class="selector-box">
      <div class="selector-head">
        <span class="selector-title">Who to bet from (click an author to pick bet types)</span>
        <span class="selector-presets">
          <button type="button" class="preset-btn" onclick="applyPreset('all')">Select all</button>
          <button type="button" class="preset-btn" onclick="applyPreset('profitable')">55%+ only</button>
          <button type="button" class="preset-btn" onclick="applyPreset('none')">Clear</button>
        </span>
      </div>
      <div class="author-tree" id="authorTree"></div>
    </section>

    <section class="kpi-grid" id="btKpis"></section>

    <section class="block">
      <div class="section-head">
        <h2>Bankroll Curve</h2>
        <div class="updated" id="btCurveNote"></div>
      </div>
      <div class="chart-card">
        <svg class="equity" id="btEquitySvg" viewBox="0 0 900 240" preserveAspectRatio="none"></svg>
        <div class="eq-tooltip" id="btTooltip"></div>
      </div>
    </section>

    <section class="block">
      <div class="section-head">
        <h2>Simulated Bets</h2>
        <div class="updated" id="btLedgerCount"></div>
      </div>
      <div class="sim-author-list" id="btLedgerAuthors"></div>
      <div class="table-more" id="btLedgerMore"></div>
    </section>
  </div>
</div>

<!-- Place Bet Decision Modal -->
<div class="modal-backdrop" id="betModal" role="dialog" aria-modal="true" aria-labelledby="bmTitle">
  <div class="modal-card">
    <div class="modal-head">
      <div>
        <div class="modal-title" id="bmTitle"></div>
        <div class="modal-sub" id="bmSub"></div>
      </div>
      <button type="button" class="modal-close" id="bmClose" aria-label="Close">×</button>
    </div>
    <div class="today-rationale" id="bmRationale" style="margin-top:12px;"></div>
    <div class="modal-stats" id="bmStats"></div>
    <div class="kalshi-modal-box" id="bmKalshiBox">
      <div class="m-stat-label">Webull / Kalshi Milestone Tier</div>
      <div class="kalshi-row">
        <div class="modal-chips" id="bmKalshiTiers" style="margin-top:0;"></div>
        <label style="font-family:var(--font-mono);font-size:0.74rem;color:var(--muted);display:flex;align-items:center;gap:6px;">
          Price (¢)
          <input id="bmKalshiCents" type="number" min="1" max="99" step="1" value="53" class="bet-stake-in" style="width:52px;" />
        </label>
      </div>
    </div>
    <div class="modal-stake-box">
      <div class="modal-pill" id="bmPill" data-mode="flat_dollar">
        <div class="modal-pill-slider"></div>
        <button type="button" class="modal-pill-btn active" id="bmModeDollar">$ Amount</button>
        <button type="button" class="modal-pill-btn" id="bmModePct">% Amount</button>
      </div>
      <div class="m-stat-label" id="bmStakeLabel" style="margin-bottom:4px;">Stake ($)</div>
      <input id="bmStakeInput" type="number" min="0.5" step="1" value="50" class="bet-stake-in" style="width:100%;text-align:left;font-size:1.15rem;padding:6px 2px;" />
      <div class="modal-chips" id="bmChips"></div>
    </div>
    <div class="modal-payout" id="bmPayout"></div>
    <div class="modal-actions">
      <button type="button" class="btn-cancel" id="bmCancel">Cancel</button>
      <button type="button" class="btn-confirm" id="bmConfirm">Confirm Bet</button>
    </div>
  </div>
</div>

<!-- iOS 27-style Floating Glass Bottom Pill Navigation -->
<div class="pill-nav-shell">
  <nav class="pill-nav" id="pillNav" data-tab="overview" aria-label="Primary">
    <div class="pill-slider"></div>
    <button class="pill-btn active" id="navOverview" onclick="switchTab('overview')">Overview</button>
    <button class="pill-btn" id="navToday" onclick="switchTab('today')">Today</button>
    <button class="pill-btn" id="navBacktest" onclick="switchTab('backtest')">Backtest</button>
  </nav>
</div>

<script>
const DATA = {data_json};
const PALETTE = ["#181816", "#C2522B", "#4A6670", "#7E6530", "#1F5E43", "#8C5E58", "#57554E", "#2F4858"];
const STATUS_COLORS = {{ win: "#1F5E43", loss: "#9A2D28", push: "#8C8A82", pending: "#C4A462" }};

function fmtPct(v) {{ return v === null || v === undefined ? "—" : v.toFixed(1) + "%"; }}
function fmtUnits(v) {{ return (v >= 0 ? "+" : "") + Number(v || 0).toFixed(2) + "u"; }}
function fmtOdds(v) {{
  if (v === null || v === undefined) return "—";
  return v > 0 ? "+" + v : String(v);
}}

document.getElementById("updatedAt").textContent = "UPDATED " + DATA.generated_at;
if (DATA.picks.length) {{
  const dates = DATA.picks.map(p => p.game_date).sort();
  const rangeLabel = dates[0] === dates[dates.length - 1] ? dates[0] : (dates[0] + " to " + dates[dates.length - 1]);
  document.getElementById("mastheadSub").textContent = "Author accuracy and bet-type ledger · " + rangeLabel;
}}

const s = DATA.summary;
const kpiItems = [
  {{ label: "Overall Win %", val: fmtPct(s.win_pct), sub: s.wins + "–" + s.losses + "–" + s.pushes + " decided" }},
  {{ label: "Total Units", val: s.wins + s.losses > 0 ? fmtUnits(s.units) : "—", sub: s.wins + s.losses > 0 ? "ROI " + s.roi.toFixed(1) + "%" : "Awaiting results" }},
  {{ label: "Pending", val: String(s.pending), sub: s.total + " total logged" }},
  {{ label: "Authors", val: String(DATA.by_author.length), sub: DATA.by_bet_type.length + " bet categories" }},
];
document.getElementById("kpis").innerHTML = kpiItems.map(k =>
  `<div class="kpi"><div class="kpi-label">${{k.label}}</div><div class="kpi-val">${{k.val}}</div><div class="kpi-sub">${{k.sub}}</div></div>`
).join("");

// ---- Interactive Nested Drill-Down Donut ----
let navMode = "author";
let level1 = null;
let level2 = null;

function setMode(mode) {{
  navMode = mode;
  level1 = null;
  level2 = null;
  document.getElementById("modeAuthor").classList.toggle("active", mode === "author");
  document.getElementById("modeType").classList.toggle("active", mode === "type");
  renderNested();
}}

function goRoot() {{ level1 = null; level2 = null; renderNested(); }}
function goLevel1(val) {{ level1 = val; level2 = null; renderNested(); }}
function goLevel2(val) {{ level2 = val; renderNested(); }}

function summarize(picks) {{
  let wins = 0, losses = 0, pushes = 0, pending = 0, units = 0;
  picks.forEach(p => {{
    if (p.status === "win") wins++;
    else if (p.status === "loss") losses++;
    else if (p.status === "push") pushes++;
    else pending++;
    units += Number(p.profit_units || 0);
  }});
  const decided = wins + losses;
  return {{
    total: picks.length,
    wins, losses, pushes, pending, decided,
    win_pct: decided > 0 ? (wins / decided) * 100 : null,
    units,
    picks,
  }};
}}

function groupBy(picks, keyFn) {{
  const map = new Map();
  picks.forEach(p => {{
    const k = keyFn(p);
    if (!map.has(k)) map.set(k, []);
    map.get(k).push(p);
  }});
  return Array.from(map.entries()).map(([label, arr]) => ({{ label, ...summarize(arr) }}));
}}

function polarToCartesian(cx, cy, r, angleDeg) {{
  const rad = (angleDeg - 90) * Math.PI / 180.0;
  return {{ x: cx + r * Math.cos(rad), y: cy + r * Math.sin(rad) }};
}}

function donutSlicePath(cx, cy, rOuter, rInner, startAngle, endAngle) {{
  if (endAngle - startAngle >= 359.999) endAngle = startAngle + 359.999;
  const p1 = polarToCartesian(cx, cy, rOuter, startAngle);
  const p2 = polarToCartesian(cx, cy, rOuter, endAngle);
  const p3 = polarToCartesian(cx, cy, rInner, endAngle);
  const p4 = polarToCartesian(cx, cy, rInner, startAngle);
  const largeArc = (endAngle - startAngle) > 180 ? 1 : 0;
  return [
    `M ${{p1.x.toFixed(2)}} ${{p1.y.toFixed(2)}}`,
    `A ${{rOuter}} ${{rOuter}} 0 ${{largeArc}} 1 ${{p2.x.toFixed(2)}} ${{p2.y.toFixed(2)}}`,
    `L ${{p3.x.toFixed(2)}} ${{p3.y.toFixed(2)}}`,
    `A ${{rInner}} ${{rInner}} 0 ${{largeArc}} 0 ${{p4.x.toFixed(2)}} ${{p4.y.toFixed(2)}}`,
    "Z",
  ].join(" ");
}}

function renderOutcomeBar(scopedPicks, scopeLabel) {{
  const el = document.getElementById("outcomeBar");
  const st = summarize(scopedPicks);
  const tot = st.total || 1;
  const parts = [
    {{ key: "win", label: "Win", count: st.wins, color: STATUS_COLORS.win }},
    {{ key: "loss", label: "Loss", count: st.losses, color: STATUS_COLORS.loss }},
    {{ key: "push", label: "Push", count: st.pushes, color: STATUS_COLORS.push }},
    {{ key: "pending", label: "Pending", count: st.pending, color: STATUS_COLORS.pending }},
  ].filter(x => x.count > 0);
  const segs = parts.map(x => `<div class="outcome-seg" style="width:${{((x.count / tot) * 100).toFixed(2)}}%;background:${{x.color}}" title="${{x.label}}: ${{x.count}}"></div>`).join("");
  const legend = parts.map(x => `<span class="outcome-chip"><span class="outcome-dot" style="background:${{x.color}}"></span>${{x.count}} ${{x.label}} (${{((x.count / tot) * 100).toFixed(0)}}%)</span>`).join("");
  const rightText = st.decided > 0 ? `${{st.win_pct.toFixed(1)}}% W` : "Pending";
  el.innerHTML = `
    <div class="outcome-title"><span>Outcomes · ${{scopeLabel.slice(0, 18)}}</span><span>${{rightText}}</span></div>
    <div class="outcome-bar">${{segs}}</div>
    <div class="outcome-legend">${{legend}}</div>
  `;
}}

function renderNested() {{
  const svg = document.getElementById("nestedDonut");
  const crumbsEl = document.getElementById("crumbs");
  const panelEl = document.getElementById("detailPanel");
  const hintEl = document.getElementById("ringHint");

  const primaryLabel = navMode === "author" ? "All Authors" : "All Bet Types";
  const primarySingular = navMode === "author" ? "author" : "bet type";
  const secondarySingular = navMode === "author" ? "bet type" : "author";
  const primaryFn = navMode === "author" ? (p => p.author) : (p => p.bet_type);
  const secondaryFn = navMode === "author" ? (p => p.bet_type) : (p => p.author);

  let stepText = "Step 1 of 3";
  if (level1 !== null && level2 === null) stepText = "Step 2 of 3";
  if (level2 !== null) stepText = "Step 3 of 3";

  let crumbsHtml = `<span class="step-tag">${{stepText}}</span><button class="crumb-btn" onclick="goRoot()">${{primaryLabel}}</button>`;
  if (level1 !== null) {{
    crumbsHtml += ` <span>/</span> <button class="crumb-btn" onclick="goLevel1(${{JSON.stringify(level1).replace(/"/g, '&quot;')}})">${{level1}}</button>`;
  }}
  if (level2 !== null) {{
    crumbsHtml += ` <span>/</span> <span class="crumb-current">${{level2}}</span>`;
  }}
  crumbsEl.innerHTML = crumbsHtml;

  let slices = [];
  let centerTitle = "";
  let centerBig = "";
  let centerSub = "";
  let showPickCards = false;
  let scopedPicks = DATA.picks;
  let outcomeScope = primaryLabel;

  if (level1 === null) {{
    slices = groupBy(DATA.picks, primaryFn).map((g, idx) => ({{
      ...g,
      color: PALETTE[idx % PALETTE.length],
      onClick: () => goLevel1(g.label),
    }}));
    const st = summarize(DATA.picks);
    centerTitle = primaryLabel;
    centerBig = `${{st.total}} picks`;
    centerSub = st.decided > 0 ? `${{st.win_pct.toFixed(1)}}% W · ${{st.wins}}–${{st.losses}}` : `${{st.pending}} pending`;
    hintEl.textContent = `Click any slice or row to inspect each ${{primarySingular}}'s breakdown.`;
    outcomeScope = "All picks";
  }} else if (level2 === null) {{
    scopedPicks = DATA.picks.filter(p => primaryFn(p) === level1);
    slices = groupBy(scopedPicks, secondaryFn).map((g, idx) => ({{
      ...g,
      color: PALETTE[(idx + 1) % PALETTE.length],
      onClick: () => goLevel2(g.label),
    }}));
    const st = summarize(scopedPicks);
    centerTitle = level1;
    centerBig = st.decided > 0 ? `${{st.win_pct.toFixed(1)}}%` : `${{st.total}} picks`;
    centerSub = st.decided > 0 ? `${{st.wins}}–${{st.losses}} · ${{fmtUnits(st.units)}}` : `${{st.pending}} pending`;
    hintEl.textContent = `Showing ${{level1}} by ${{secondarySingular}}. Click one to open daily articles.`;
    outcomeScope = level1;
  }} else {{
    scopedPicks = DATA.picks.filter(p => primaryFn(p) === level1 && secondaryFn(p) === level2);
    slices = ["win", "loss", "push", "pending"]
      .map(st => ({{ label: st.toUpperCase(), ...summarize(scopedPicks.filter(p => p.status === st)), color: STATUS_COLORS[st], onClick: null }}))
      .filter(x => x.total > 0);
    const st = summarize(scopedPicks);
    centerTitle = level2;
    centerBig = st.decided > 0 ? `${{st.win_pct.toFixed(1)}}%` : `${{st.total}} picks`;
    centerSub = `${{st.wins}}W · ${{st.losses}}L · ${{st.pending}}P`;
    hintEl.textContent = `${{level1}} · ${{level2}}. Expand any day on the right.`;
    outcomeScope = level2;
    showPickCards = true;
  }}

  const totalVal = slices.reduce((acc, s) => acc + s.total, 0) || 1;
  let angle = 0;
  let svgHtml = "";

  slices.forEach((sl, idx) => {{
    const sweep = (sl.total / totalVal) * 360;
    const d = donutSlicePath(150, 150, 134, 88, angle, angle + sweep);
    svgHtml += `<path class="slice" data-idx="${{idx}}" d="${{d}}" fill="${{sl.color}}" stroke="#F7F6F2" stroke-width="3"></path>`;
    angle += sweep;
  }});

  svgHtml += `
    <text id="cTitle" x="150" y="133" text-anchor="middle" fill="#626059" font-family="IBM Plex Mono, monospace" font-size="10" letter-spacing="0.06em">${{centerTitle.slice(0, 20).toUpperCase()}}</text>
    <text id="cBig" x="150" y="162" text-anchor="middle" fill="#181816" font-family="Newsreader, Georgia, serif" font-size="26">${{centerBig}}</text>
    <text id="cSub" x="150" y="183" text-anchor="middle" fill="#626059" font-family="IBM Plex Mono, monospace" font-size="10.5">${{centerSub}}</text>
  `;
  svg.innerHTML = svgHtml;

  renderOutcomeBar(scopedPicks, outcomeScope);

  svg.querySelectorAll(".slice").forEach(path => {{
    const idx = Number(path.getAttribute("data-idx"));
    const sl = slices[idx];
    path.addEventListener("mouseenter", () => {{
      const share = ((sl.total / totalVal) * 100).toFixed(0);
      document.getElementById("cTitle").textContent = `${{sl.label.slice(0, 16).toUpperCase()}} (${{share}}%)`;
      document.getElementById("cBig").textContent = sl.decided > 0 ? `${{sl.win_pct.toFixed(1)}}%` : `${{sl.total}} picks`;
      document.getElementById("cSub").textContent = `${{sl.wins}}W · ${{sl.losses}}L · ${{sl.pending}}P`;
    }});
    path.addEventListener("mouseleave", () => {{
      document.getElementById("cTitle").textContent = centerTitle.slice(0, 20).toUpperCase();
      document.getElementById("cBig").textContent = centerBig;
      document.getElementById("cSub").textContent = centerSub;
    }});
    if (sl.onClick) path.addEventListener("click", sl.onClick);
  }});

  if (showPickCards) {{
    panelEl.innerHTML = `<div class="accordion-list">${{renderArticleAccordions(scopedPicks, true)}}</div>`;
  }} else {{
    panelEl.innerHTML = slices.map(sl => {{
      const pctShare = ((sl.total / totalVal) * 100).toFixed(1);
      const clickAttr = level1 === null
        ? `onclick="goLevel1(${{JSON.stringify(sl.label).replace(/"/g, '&quot;')}})"`
        : `onclick="goLevel2(${{JSON.stringify(sl.label).replace(/"/g, '&quot;')}})"`;
      const pctColor = sl.win_pct === null ? "var(--pending)" : (sl.win_pct >= 55 ? "var(--win)" : (sl.win_pct < 48 ? "var(--loss)" : "var(--ink)"));
      return `
        <div class="legend-item" ${{clickAttr}}>
          <div class="swatch" style="background:${{sl.color}}"></div>
          <div>
            <div class="legend-title">${{sl.label}}</div>
            <div class="legend-sub">${{sl.total}} pick${{sl.total === 1 ? "" : "s"}} · ${{pctShare}}% share · ${{sl.wins}}W–${{sl.losses}}L · ${{sl.pending}}P</div>
          </div>
          <div class="legend-right">
            <div class="legend-pct" style="color:${{pctColor}}">${{sl.win_pct === null ? "Pending" : sl.win_pct.toFixed(1) + "%"}}</div>
            <div class="legend-units">${{sl.decided > 0 ? fmtUnits(sl.units) : "—"}}</div>
          </div>
        </div>
      `;
    }}).join("");
  }}
}}

// ---- Hairline bar charts ----
function renderBars(elId, rows) {{
  const el = document.getElementById(elId);
  if (!rows.length) {{
    el.innerHTML = `<div class="empty">No picks logged.</div>`;
    return;
  }}
  el.innerHTML = rows.map(r => {{
    const pct = r.win_pct === null ? 0 : r.win_pct;
    const cls = r.win_pct === null ? "pending" : (r.win_pct >= 55 ? "good" : (r.win_pct < 48 ? "bad" : ""));
    const width = r.win_pct === null ? 100 : Math.max(3, pct);
    const statText = r.decided > 0
      ? `${{r.win_pct.toFixed(1)}}% (${{r.wins}}–${{r.losses}})`
      : `${{r.pending}} pending`;
    return `
      <div class="bar-row">
        <div class="bar-label" title="${{r.label}}">${{r.label}}</div>
        <div class="bar-track"><div class="bar-fill ${{cls}}" style="width:${{width}}%"></div></div>
        <div class="bar-stat">${{statText}}</div>
      </div>`;
  }}).join("");
}}
renderBars("authorChart", DATA.by_author);
renderBars("typeChart", DATA.by_bet_type);

let matrixSortKey = "win_pct";
let matrixSortDir = "desc";
let matrixShowAll = false;

function renderMatrix() {{
  const tbody = document.querySelector("#matrixTable tbody");
  const rows = [...DATA.author_matrix];
  const dir = matrixSortDir === "asc" ? 1 : -1;

  rows.sort((a, b) => {{
    if (matrixSortKey === "author" || matrixSortKey === "bet_type") {{
      const cmp = a[matrixSortKey].localeCompare(b[matrixSortKey]);
      if (cmp !== 0) return cmp * dir;
      return a.author.localeCompare(b.author) || a.bet_type.localeCompare(b.bet_type);
    }}
    const av = a[matrixSortKey];
    const bv = b[matrixSortKey];
    const aNull = (av === null || av === undefined || (matrixSortKey === "units" && a.decided === 0));
    const bNull = (bv === null || bv === undefined || (matrixSortKey === "units" && b.decided === 0));
    if (aNull && bNull) return a.author.localeCompare(b.author);
    if (aNull) return 1;
    if (bNull) return -1;
    if (av !== bv) return (av - bv) * dir;
    if (matrixSortKey === "wins" && a.losses !== b.losses) return (a.losses - b.losses) * -dir;
    return (b.decided - a.decided) || a.author.localeCompare(b.author);
  }});

  document.querySelectorAll("#matrixTable th.sortable").forEach(th => {{
    const key = th.getAttribute("data-sort");
    const isActive = key === matrixSortKey;
    th.classList.toggle("active", isActive);
    th.querySelector(".sort-ind").textContent = isActive ? (matrixSortDir === "asc" ? "↑" : "↓") : "";
  }});

  const visibleRows = matrixShowAll ? rows : rows.slice(0, 10);
  tbody.innerHTML = visibleRows.length
    ? visibleRows.map(r => `
        <tr>
          <td>${{r.author}}</td>
          <td>${{r.bet_type}}</td>
          <td class="num">${{r.wins}}–${{r.losses}}–${{r.pushes}}</td>
          <td class="num">${{r.pending}}</td>
          <td class="num">${{fmtPct(r.win_pct)}}</td>
          <td class="num">${{r.decided > 0 ? fmtUnits(r.units) : "—"}}</td>
        </tr>`).join("")
    : `<tr><td colspan="6" class="empty">No records yet.</td></tr>`;

  const moreEl = document.getElementById("matrixMore");
  if (rows.length > 10) {{
    moreEl.innerHTML = `
      <span>Showing ${{visibleRows.length}} of ${{rows.length}} rows</span>
      <button type="button" class="preset-btn" id="matrixMoreBtn">${{matrixShowAll ? "Show top 10" : `Show all ${{rows.length}}`}}</button>
    `;
    document.getElementById("matrixMoreBtn").addEventListener("click", () => {{
      matrixShowAll = !matrixShowAll;
      renderMatrix();
    }});
  }} else {{
    moreEl.innerHTML = "";
  }}
}}

document.querySelectorAll("#matrixTable th.sortable").forEach(th => {{
  th.addEventListener("click", () => {{
    const key = th.getAttribute("data-sort");
    if (matrixSortKey === key) {{
      matrixSortDir = matrixSortDir === "asc" ? "desc" : "asc";
    }} else {{
      matrixSortKey = key;
      matrixSortDir = (key === "author" || key === "bet_type") ? "asc" : "desc";
    }}
    renderMatrix();
  }});
}});

renderMatrix();

const fAuthor = document.getElementById("fAuthor");
const fType = document.getElementById("fType");
const fStatus = document.getElementById("fStatus");
const fSearch = document.getElementById("fSearch");

DATA.by_author.forEach(a => fAuthor.insertAdjacentHTML("beforeend", `<option value="${{a.label}}">${{a.label}}</option>`));
DATA.by_bet_type.forEach(t => fType.insertAdjacentHTML("beforeend", `<option value="${{t.label}}">${{t.label}}</option>`));

function renderArticleAccordions(picks, openFirst = false) {{
  if (!picks.length) {{
    return `<div class="empty">No matching picks.</div>`;
  }}
  const groups = new Map();
  picks.forEach(p => {{
    const key = `${{p.game_date}}|||${{p.author}}|||${{p.article_url || ""}}`;
    if (!groups.has(key)) {{
      groups.set(key, {{
        game_date: p.game_date,
        author: p.author,
        article_title: p.article_title || "ESPN Fantasy Basketball & Betting Picks",
        article_url: p.article_url || "",
        picks: [],
      }});
    }}
    groups.get(key).picks.push(p);
  }});
  const sorted = Array.from(groups.values()).sort((a, b) => b.game_date.localeCompare(a.game_date));
  return sorted.map((g, idx) => {{
    const st = summarize(g.picks);
    const pctClass = st.win_pct === null ? "pending" : (st.win_pct >= 55 ? "good" : (st.win_pct >= 40 ? "mid" : "bad"));
    const pctText = st.win_pct === null
      ? `PENDING · ${{st.pending}}`
      : `${{st.win_pct.toFixed(1)}}% · ${{st.wins}}–${{st.losses}}${{st.pushes ? "–" + st.pushes : ""}} · ${{fmtUnits(st.units)}}`;
    const linkHtml = g.article_url
      ? `<a class="acc-link" href="${{g.article_url}}" target="_blank" rel="noopener" onclick="event.stopPropagation()">Source ↗</a>`
      : "";
    const openAttr = (openFirst && idx === 0) ? " open" : "";
    const pickRows = g.picks.map(p => `
      <div class="pick-card">
        <div class="pick-card-top">
          <span>${{p.raw_text}}</span>
          <span class="badge ${{p.status}}">${{p.status}}</span>
        </div>
        <div class="pick-card-meta">
          ${{p.bet_type}} · Odds ${{fmtOdds(p.odds)}}
          ${{p.actual_value !== null && p.actual_value !== undefined ? ` · Actual ${{p.actual_value}}` : ""}}
          ${{p.status !== "pending" ? ` · ${{fmtUnits(p.profit_units)}}` : ""}}
        </div>
        ${{p.rationale ? `<div class="pick-card-note">${{p.rationale}}</div>` : ""}}
      </div>
    `).join("");

    return `
      <details class="article-acc"${{openAttr}}>
        <summary class="article-cover">
          <div class="acc-left">
            <div class="acc-date-row">
              <span class="acc-sign"></span>
              <span class="acc-date">${{g.game_date}}</span>
              <span>${{g.author}}</span>
            </div>
            <div class="acc-title">${{g.article_title}}</div>
          </div>
          <div class="acc-right">
            <span class="acc-pct ${{pctClass}}">${{pctText}}</span>
            ${{linkHtml}}
          </div>
        </summary>
        <div class="acc-body">
          ${{pickRows}}
        </div>
      </details>
    `;
  }}).join("");
}}

function renderPicks() {{
  const aVal = fAuthor.value;
  const tVal = fType.value;
  const sVal = fStatus.value;
  const qVal = fSearch.value.trim().toLowerCase();
  const filtered = DATA.picks.filter(p => {{
    if (aVal && p.author !== aVal) return false;
    if (tVal && p.bet_type !== tVal) return false;
    if (sVal && p.status !== sVal) return false;
    if (qVal && !(p.raw_text + " " + p.author + " " + p.bet_type + " " + (p.article_title || "") + " " + (p.rationale || "")).toLowerCase().includes(qVal)) return false;
    return true;
  }});
  document.getElementById("picksAccordions").innerHTML = renderArticleAccordions(filtered, false);
}}

[fAuthor, fType, fStatus].forEach(el => el.addEventListener("change", renderPicks));
fSearch.addEventListener("input", renderPicks);

renderNested();
renderPicks();

// ---- Floating Pill Navigation ----
function forceRefreshPage() {{
  const hash = window.location.hash || "#overview";
  const base = window.location.href.split("#")[0].split("?")[0];
  window.location.href = `${{base}}?t=${{Date.now()}}${{hash}}`;
}}

function switchTab(tab) {{
  const active = (tab === "today" || tab === "backtest") ? tab : "overview";
  document.getElementById("pageOverview").classList.toggle("active", active === "overview");
  document.getElementById("pageToday").classList.toggle("active", active === "today");
  document.getElementById("pageBacktest").classList.toggle("active", active === "backtest");
  document.getElementById("pillNav").setAttribute("data-tab", active);
  document.getElementById("navOverview").classList.toggle("active", active === "overview");
  document.getElementById("navToday").classList.toggle("active", active === "today");
  document.getElementById("navBacktest").classList.toggle("active", active === "backtest");
  if (history.replaceState) {{
    history.replaceState(null, "", "#" + active);
  }}
  if (active === "backtest" || active === "today") {{
    runBacktest();
    renderTodayBets();
  }}
  window.scrollTo({{ top: 0, behavior: "smooth" }});
}}

// ---- Backtest Mode & Nested Author/Bet-Type Selector ----
document.getElementById("btUpdatedAt").textContent = "UPDATED " + DATA.generated_at;

function fmtMoney(v) {{
  const abs = Math.abs(v).toLocaleString("en-US", {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }});
  return (v < 0 ? "-$" : "$") + abs;
}}
function fmtSignedMoney(v) {{
  const abs = Math.abs(v).toLocaleString("en-US", {{ minimumFractionDigits: 2, maximumFractionDigits: 2 }});
  return (v >= 0 ? "+$" : "-$") + abs;
}}
function oddsProfit(stake, odds) {{
  const o = (odds === null || odds === undefined || odds === 0) ? -110 : Number(odds);
  return o > 0 ? stake * (o / 100.0) : stake * (100.0 / Math.abs(o));
}}

// Quick payout calculator
function updateQuickCalc() {{
  const st = Math.max(0, Number(document.getElementById("quickStake").value) || 0);
  const od = Number(document.getElementById("quickOdds").value) || -110;
  const prof = oddsProfit(st, od);
  const ret = st + prof;
  const imp = od > 0 ? (100 / (od + 100)) * 100 : (Math.abs(od) / (Math.abs(od) + 100)) * 100;
  document.getElementById("quickOut").innerHTML =
    `Win <strong class="pos">${{fmtMoney(prof)}}</strong> · Payout ${{fmtMoney(ret)}} · Implied ${{imp.toFixed(1)}}%`;
}}
document.getElementById("quickStake").addEventListener("input", updateQuickCalc);
document.getElementById("quickOdds").addEventListener("input", updateQuickCalc);
updateQuickCalc();

// Build Author -> Bet Type tree data from graded picks
const gradedAll = DATA.picks.filter(p => p.status === "win" || p.status === "loss" || p.status === "push");
const authorTreeData = (() => {{
  const map = new Map();
  gradedAll.forEach(p => {{
    if (!map.has(p.author)) map.set(p.author, new Map());
    const tMap = map.get(p.author);
    if (!tMap.has(p.bet_type)) tMap.set(p.bet_type, []);
    tMap.get(p.bet_type).push(p);
  }});
  const authors = [];
  for (const [author, tMap] of map.entries()) {{
    const types = [];
    let aW = 0, aL = 0;
    for (const [bet_type, arr] of tMap.entries()) {{
      const w = arr.filter(x => x.status === "win").length;
      const l = arr.filter(x => x.status === "loss").length;
      const dec = w + l;
      aW += w; aL += l;
      types.push({{ bet_type, wins: w, losses: l, decided: dec, win_pct: dec > 0 ? (w / dec) * 100 : null }});
    }}
    types.sort((a, b) => (b.win_pct ?? -1) - (a.win_pct ?? -1) || b.decided - a.decided);
    const aDec = aW + aL;
    authors.push({{ author, wins: aW, losses: aL, decided: aDec, win_pct: aDec > 0 ? (aW / aDec) * 100 : null, types }});
  }}
  authors.sort((a, b) => (b.win_pct ?? -1) - (a.win_pct ?? -1));
  return authors;
}})();

// Selected set of "author|||bet_type"
const selectedPairs = new Set();
authorTreeData.forEach(a => a.types.forEach(t => selectedPairs.add(`${{a.author}}|||${{t.bet_type}}`)));
const openAuthors = new Set();

function rateClass(pct) {{
  if (pct === null) return "";
  if (pct >= 55) return "rate-good";
  if (pct < 48) return "rate-bad";
  return "";
}}

function renderAuthorTree() {{
  const container = document.getElementById("authorTree");
  container.innerHTML = authorTreeData.map(a => {{
    const checkedCount = a.types.filter(t => selectedPairs.has(`${{a.author}}|||${{t.bet_type}}`)).length;
    const allChecked = checkedCount === a.types.length;
    const isOpen = openAuthors.has(a.author) ? " open" : "";
    const aKey = encodeURIComponent(a.author);
    const pctText = a.win_pct !== null ? `${{a.win_pct.toFixed(1)}}%` : "—";

    const childrenHtml = a.types.map(t => {{
      const pair = `${{a.author}}|||${{t.bet_type}}`;
      const isChecked = selectedPairs.has(pair) ? " checked" : "";
      const tKey = encodeURIComponent(t.bet_type);
      const tPct = t.win_pct !== null ? `${{t.win_pct.toFixed(1)}}%` : "—";
      return `
        <label class="type-row" onclick="event.stopPropagation()">
          <span class="type-left">
            <input type="checkbox" class="node-check" data-author="${{aKey}}" data-type="${{tKey}}"${{isChecked}} onchange="toggleType(this)" />
            <span>${{t.bet_type}}</span>
          </span>
          <span class="type-rate">${{t.wins}}–${{t.losses}} · <span class="${{rateClass(t.win_pct)}}">${{tPct}}</span></span>
        </label>`;
    }}).join("");

    return `
      <details class="author-node" data-author-node="${{aKey}}"${{isOpen}}>
        <summary class="author-row">
          <span class="node-left">
            <span class="acc-sign"></span>
            <input type="checkbox" class="node-check author-check" data-author="${{aKey}}"${{allChecked ? " checked" : ""}} onclick="event.stopPropagation()" onchange="toggleAuthor(this)" />
            <span class="node-name">${{a.author}}</span>
            <span class="node-count">${{checkedCount}}/${{a.types.length}} types</span>
          </span>
          <span class="node-right">
            <span style="color:var(--muted)">${{a.wins}}–${{a.losses}}</span>
            <span class="${{rateClass(a.win_pct)}}">${{pctText}}</span>
          </span>
        </summary>
        <div class="node-children">${{childrenHtml}}</div>
      </details>`;
  }}).join("");

  // Set indeterminate state on partially checked authors & track open/closed
  authorTreeData.forEach(a => {{
    const aKey = encodeURIComponent(a.author);
    const cb = container.querySelector(`.author-check[data-author="${{aKey}}"]`);
    const checkedCount = a.types.filter(t => selectedPairs.has(`${{a.author}}|||${{t.bet_type}}`)).length;
    if (cb) cb.indeterminate = checkedCount > 0 && checkedCount < a.types.length;
    const det = container.querySelector(`details.author-node[data-author-node="${{aKey}}"]`);
    if (det) {{
      det.addEventListener("toggle", () => {{
        if (det.open) openAuthors.add(a.author);
        else openAuthors.delete(a.author);
      }});
    }}
  }});
}}

function toggleAuthor(el) {{
  const author = decodeURIComponent(el.getAttribute("data-author"));
  const node = authorTreeData.find(a => a.author === author);
  if (!node) return;
  node.types.forEach(t => {{
    const pair = `${{author}}|||${{t.bet_type}}`;
    if (el.checked) selectedPairs.add(pair);
    else selectedPairs.delete(pair);
  }});
  renderAuthorTree();
  runBacktest();
}}

function toggleType(el) {{
  const author = decodeURIComponent(el.getAttribute("data-author"));
  const betType = decodeURIComponent(el.getAttribute("data-type"));
  const pair = `${{author}}|||${{betType}}`;
  if (el.checked) selectedPairs.add(pair);
  else selectedPairs.delete(pair);
  renderAuthorTree();
  runBacktest();
}}

function applyPreset(preset) {{
  selectedPairs.clear();
  if (preset === "all") {{
    authorTreeData.forEach(a => a.types.forEach(t => selectedPairs.add(`${{a.author}}|||${{t.bet_type}}`)));
  }} else if (preset === "profitable") {{
    authorTreeData.forEach(a => a.types.forEach(t => {{
      if (t.win_pct !== null && t.win_pct >= 55) selectedPairs.add(`${{a.author}}|||${{t.bet_type}}`);
    }}));
  }}
  renderAuthorTree();
  runBacktest();
}}

let sizeMode = "flat_dollar";
function setSizeMode(mode) {{
  sizeMode = mode;
  document.getElementById("szDollar").classList.toggle("active", mode === "flat_dollar");
  document.getElementById("szPct").classList.toggle("active", mode === "flat_pct");
  const inp = document.getElementById("btStake");
  const lbl = document.getElementById("btStakeLabel");
  if (mode === "flat_dollar") {{
    lbl.textContent = "Bet Size ($)";
    inp.step = 5; inp.value = 50;
  }} else {{
    lbl.textContent = "Bet Size (% Bal)";
    inp.step = 0.5; inp.value = 5;
  }}
  runBacktest();
}}

["btBankroll", "btStake", "btMaxOdds"].forEach(id => {{
  document.getElementById(id).addEventListener("input", runBacktest);
  document.getElementById(id).addEventListener("change", runBacktest);
}});

function renderEquityChart(points, startBal, svgId = "btEquitySvg", tipId = "btTooltip", emptyMsg = "Select at least one author and bet type above.") {{
  const svg = document.getElementById(svgId);
  const tip = document.getElementById(tipId);
  if (points.length <= 1) {{
    svg.innerHTML = `<text x="450" y="120" text-anchor="middle" fill="#626059" font-family="IBM Plex Mono, monospace" font-size="12">${{emptyMsg}}</text>`;
    return;
  }}
  const W = 900, H = 240, padL = 62, padR = 20, padT = 18, padB = 30;
  const vals = points.map(p => p.balance);
  let minV = Math.min(startBal, ...vals);
  let maxV = Math.max(startBal, ...vals);
  if (maxV === minV) {{ minV -= 50; maxV += 50; }}
  const range = maxV - minV;
  minV -= range * 0.1;
  maxV += range * 0.1;

  const xOf = i => padL + (i / (points.length - 1)) * (W - padL - padR);
  const yOf = v => padT + (1 - (v - minV) / (maxV - minV)) * (H - padT - padB);

  const startY = yOf(startBal);
  const lastBal = points[points.length - 1].balance;
  const lineColor = lastBal >= startBal ? "#1F5E43" : "#9A2D28";

  const pathD = points.map((p, i) => `${{i === 0 ? "M" : "L"}} ${{xOf(i).toFixed(1)}} ${{yOf(p.balance).toFixed(1)}}`).join(" ");
  const areaD = `${{pathD}} L ${{xOf(points.length - 1).toFixed(1)}} ${{startY.toFixed(1)}} L ${{xOf(0).toFixed(1)}} ${{startY.toFixed(1)}} Z`;

  const gridHtml = [minV, startBal, maxV].map(v => {{
    const y = yOf(v);
    const isBase = v === startBal;
    return `
      <line x1="${{padL}}" x2="${{W - padR}}" y1="${{y.toFixed(1)}}" y2="${{y.toFixed(1)}}"
            stroke="${{isBase ? "#C2522B" : "#DCD8CF"}}" stroke-width="${{isBase ? "1.2" : "1"}}"
            ${{isBase ? 'stroke-dasharray="4 4"' : ''}} />
      <text x="${{padL - 8}}" y="${{(y + 3.5).toFixed(1)}}" text-anchor="end" fill="#626059"
            font-family="IBM Plex Mono, monospace" font-size="10">${{fmtMoney(v).replace(".00", "")}}</text>
    `;
  }}).join("");

  const dotsHtml = points.slice(1).map((p, idx) => {{
    const i = idx + 1;
    const c = p.profit >= 0 ? "#1F5E43" : "#9A2D28";
    return `<circle class="eq-dot" data-i="${{i}}" cx="${{xOf(i).toFixed(1)}}" cy="${{yOf(p.balance).toFixed(1)}}" r="3.5" fill="${{c}}" stroke="#F7F6F2" stroke-width="1.5" />`;
  }}).join("");

  svg.innerHTML = `
    ${{gridHtml}}
    <path d="${{areaD}}" fill="${{lineColor}}" opacity="0.08"></path>
    <path d="${{pathD}}" fill="none" stroke="${{lineColor}}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"></path>
    ${{dotsHtml}}
    <text x="${{padL}}" y="${{H - 8}}" fill="#626059" font-family="IBM Plex Mono, monospace" font-size="10">${{points[1].date}}</text>
    <text x="${{W - padR}}" y="${{H - 8}}" text-anchor="end" fill="#626059" font-family="IBM Plex Mono, monospace" font-size="10">${{points[points.length - 1].date}}</text>
  `;

  svg.querySelectorAll(".eq-dot").forEach(dot => {{
    dot.addEventListener("mouseenter", () => {{
      const p = points[Number(dot.getAttribute("data-i"))];
      dot.setAttribute("r", "5.5");
      tip.innerHTML = `<strong>${{p.date}} · ${{p.author}}</strong><br>${{p.pick}}<br>Odds ${{fmtOdds(p.odds)}} · Risk ${{fmtMoney(p.risk)}}<br>${{p.status.toUpperCase()}} ${{fmtSignedMoney(p.profit)}} · Bal ${{fmtMoney(p.balance)}}`;
      tip.style.opacity = "1";
      const rect = svg.getBoundingClientRect();
      const px = (Number(dot.getAttribute("cx")) / W) * rect.width;
      const py = (Number(dot.getAttribute("cy")) / H) * rect.height;
      tip.style.left = Math.min(rect.width - 220, Math.max(8, px - 80)) + "px";
      tip.style.top = Math.max(0, py - 74) + "px";
    }});
    dot.addEventListener("mouseleave", () => {{
      dot.setAttribute("r", "3.5");
      tip.style.opacity = "0";
    }});
  }});
}}

const MARKET_MODE_KEY = "espn_nba_market_mode_v1";
let marketMode = "sportsbook";
try {{
  const savedMkt = localStorage.getItem(MARKET_MODE_KEY);
  if (savedMkt === "kalshi" || savedMkt === "sportsbook") marketMode = savedMkt;
}} catch (e) {{}}

function setMarketMode(mode) {{
  marketMode = mode === "kalshi" ? "kalshi" : "sportsbook";
  try {{ localStorage.setItem(MARKET_MODE_KEY, marketMode); }} catch (e) {{}}
  const btPill = document.getElementById("btMarketPill");
  if (btPill) btPill.setAttribute("data-market", marketMode);
  const btSb = document.getElementById("btMktSportsbook");
  const btKa = document.getElementById("btMktKalshi");
  if (btSb) btSb.classList.toggle("active", marketMode === "sportsbook");
  if (btKa) btKa.classList.toggle("active", marketMode === "kalshi");
  runBacktest();
}}

function oddsToCents(odds) {{
  const o = (odds === null || odds === undefined || odds === 0) ? -110 : Number(odds);
  const prob = o > 0 ? 100 / (o + 100) : Math.abs(o) / (Math.abs(o) + 100);
  return Math.max(1, Math.min(99, Math.round(prob * 100)));
}}

function centsToOdds(cents) {{
  const c = Math.max(1, Math.min(99, Math.round(Number(cents) || 53)));
  if (c >= 50) return -Math.round((c / (100 - c)) * 100);
  return Math.round(((100 - c) / c) * 100);
}}

function parsePickLine(p) {{
  if (p.line !== null && p.line !== undefined && !Number.isNaN(Number(p.line))) return Number(p.line);
  const m = (p.raw_text || "").match(/(\\d+(?:\\.5)?)\\+?\\s*(?:points?|pts|rebounds?|rebs?|assists?|asts?|3-pointers?|3s|threes)/i);
  return m ? Number(m[1]) : null;
}}

function mapToKalshi(p) {{
  const bt = p.bet_type || "";
  const line = parsePickLine(p);
  const cents = oddsToCents(p.odds);
  const entity = p.entity_name || (p.raw_text || "").split(/\\s+OVER|\\s+UNDER|\\s+\\d+\\+/i)[0];
  let step = null, unit = "", minTier = 1;
  if (bt === "Player Prop - Points") {{ step = 5; unit = "pts"; minTier = 5; }}
  else if (bt === "Player Prop - Rebounds") {{ step = 2; unit = "reb"; minTier = 4; }}
  else if (bt === "Player Prop - Assists") {{ step = 2; unit = "ast"; minTier = 2; }}
  else if (bt === "Player Prop - 3-Pointers") {{ step = 1; unit = "3pm"; minTier = 1; }}
  else if (bt === "Player Prop - PRA") {{ step = 5; unit = "pts+reb+ast"; minTier = 10; }}
  else if (bt === "Spread") {{
    return {{ supported: false, reason: "Use Game Winner YES/NO on Kalshi", cents, tiers: [] }};
  }} else {{
    return {{ supported: false, reason: "P+R / P+A — not a standard Kalshi tab", cents, tiers: [] }};
  }}
  if (line === null) {{
    return {{ supported: false, reason: "No numeric line found", cents, tiers: [] }};
  }}
  const low = Math.max(minTier, Math.floor(line / step) * step);
  const high = Math.max(minTier, Math.ceil(line / step) * step);
  const tiers = low === high ? [`${{low}}+ ${{unit}}`] : [`${{low}}+ ${{unit}}`, `${{high}}+ ${{unit}}`];
  const recommended = tiers[0];
  return {{ supported: true, entity, unit, step, cents, tiers, recommended, line }};
}}

function runBacktest() {{
  const startBal = Math.max(10, Number(document.getElementById("btBankroll").value) || 1000);
  const stakeParam = Math.max(0.1, Number(document.getElementById("btStake").value) || 50);
  const minOdds = Number(document.getElementById("btMaxOdds").value);

  const btPill = document.getElementById("btMarketPill");
  if (btPill) btPill.setAttribute("data-market", marketMode);
  const btSb = document.getElementById("btMktSportsbook");
  const btKa = document.getElementById("btMktKalshi");
  if (btSb) btSb.classList.toggle("active", marketMode === "sportsbook");
  if (btKa) btKa.classList.toggle("active", marketMode === "kalshi");

  const filtered = gradedAll
    .filter(p => {{
      if (!selectedPairs.has(`${{p.author}}|||${{p.bet_type}}`)) return false;
      if (marketMode === "kalshi" && !mapToKalshi(p).supported) return false;
      const od = (p.odds === null || p.odds === undefined) ? -110 : Number(p.odds);
      if (minOdds > -9000 && od < minOdds) return false;
      return true;
    }})
    .sort((a, b) => a.game_date.localeCompare(b.game_date) || a.id - b.id);

  const wins = filtered.filter(p => p.status === "win").length;
  const losses = filtered.filter(p => p.status === "loss").length;
  const decided = wins + losses;
  const winPct = decided > 0 ? (wins / decided) * 100 : null;

  let balance = startBal;
  let totalRisked = 0;
  let oddsSum = 0;
  const points = [{{ date: "Start", balance: startBal }}];
  const ledgerRows = [];

  filtered.forEach(p => {{
    const od = (p.odds === null || p.odds === undefined) ? -110 : Number(p.odds);
    oddsSum += od;
    let risk = sizeMode === "flat_dollar"
      ? Math.min(balance, stakeParam)
      : balance * (stakeParam / 100.0);
    risk = Math.max(0, Math.round(risk * 100) / 100);

    let profit = 0;
    if (p.status === "win") profit = oddsProfit(risk, od);
    else if (p.status === "loss") profit = -risk;
    profit = Math.round(profit * 100) / 100;

    balance = Math.round((balance + profit) * 100) / 100;
    totalRisked += risk;
    points.push({{ date: p.game_date, author: p.author, pick: p.raw_text, odds: od, risk, status: p.status, profit, balance }});
    ledgerRows.push({{ ...p, odds: od, risk, profit, balance }});
  }});

  const net = balance - startBal;
  const roi = totalRisked > 0 ? (net / totalRisked) * 100 : 0;
  const avgOdds = filtered.length ? Math.round(oddsSum / filtered.length) : null;
  const netCls = net >= 0 ? "pos" : "neg";

  document.getElementById("btKpis").innerHTML = [
    {{ label: "Ending Bankroll", val: `<span class="${{netCls}}">${{fmtMoney(balance)}}</span>`, sub: `From ${{fmtMoney(startBal)}}` }},
    {{ label: "Net Profit", val: `<span class="${{netCls}}">${{fmtSignedMoney(net)}}</span>`, sub: `${{fmtMoney(totalRisked)}} risked` }},
    {{ label: "ROI", val: `<span class="${{netCls}}">${{roi >= 0 ? "+" : ""}}${{roi.toFixed(1)}}%</span>`, sub: avgOdds !== null ? `Avg odds ${{fmtOdds(avgOdds)}}` : "—" }},
    {{ label: "Win Rate", val: winPct !== null ? `${{winPct.toFixed(1)}}%` : "—", sub: `${{wins}}–${{losses}} (${{filtered.length}} bets)` }},
  ].map(k =>
    `<div class="kpi"><div class="kpi-label">${{k.label}}</div><div class="kpi-val">${{k.val}}</div><div class="kpi-sub">${{k.sub}}</div></div>`
  ).join("");

  document.getElementById("btCurveNote").textContent = marketMode === "kalshi"
    ? `${{filtered.length}} Kalshi-eligible simulated bets`
    : `${{filtered.length}} simulated bets`;
  document.getElementById("btLedgerCount").textContent = marketMode === "kalshi"
    ? `${{ledgerRows.length}} Kalshi bets`
    : `${{ledgerRows.length}} bets`;
  renderEquityChart(points, startBal);
  renderSimAuthorCards(ledgerRows);
}}

const simOpenAuthors = new Set();
const simShowAllBetsByAuthor = new Set();
let simShowAllAuthors = false;

function renderSimAuthorCards(ledgerRows) {{
  const container = document.getElementById("btLedgerAuthors");
  const moreEl = document.getElementById("btLedgerMore");
  if (!ledgerRows.length) {{
    container.innerHTML = `<div class="empty">No bets selected. Check an author or bet type above.</div>`;
    moreEl.innerHTML = "";
    return;
  }}

  const groups = new Map();
  ledgerRows.forEach(r => {{
    if (!groups.has(r.author)) {{
      groups.set(r.author, {{ author: r.author, bets: [], wins: 0, losses: 0, pushes: 0, risked: 0, profit: 0 }});
    }}
    const g = groups.get(r.author);
    g.bets.push(r);
    if (r.status === "win") g.wins++;
    else if (r.status === "loss") g.losses++;
    else if (r.status === "push") g.pushes++;
    g.risked += r.risk;
    g.profit += r.profit;
  }});

  const sortedAuthors = Array.from(groups.values()).sort((a, b) => b.profit - a.profit || a.author.localeCompare(b.author));
  const visibleAuthors = simShowAllAuthors ? sortedAuthors : sortedAuthors.slice(0, 10);

  container.innerHTML = visibleAuthors.map(g => {{
    const decided = g.wins + g.losses;
    const winPct = decided > 0 ? ((g.wins / decided) * 100).toFixed(1) + "%" : "—";
    const roi = g.risked > 0 ? ((g.profit / g.risked) * 100) : 0;
    const pCls = g.profit >= 0 ? "pos" : "neg";
    const isOpen = simOpenAuthors.has(g.author);
    const showAllBets = simShowAllBetsByAuthor.has(g.author);
    const visibleBets = showAllBets ? g.bets : g.bets.slice(0, 10);
    const safeId = g.author.replace(/[^a-zA-Z0-9]/g, "_");

    return `
      <details class="author-node sim-node" data-author="${{g.author}}" ${{isOpen ? "open" : ""}}>
        <summary class="author-row">
          <div class="node-left">
            <span class="sim-chev">▸</span>
            <span class="node-name">${{g.author}}</span>
            <span class="node-count">${{g.bets.length}} bets · ${{g.wins}}–${{g.losses}}${{g.pushes ? `–${{g.pushes}}` : ""}}</span>
          </div>
          <div class="node-right">
            <span class="type-rate">${{winPct}}</span>
            <span class="${{pCls}}" style="font-weight:500;">${{fmtSignedMoney(g.profit)}}</span>
          </div>
        </summary>
        <div class="sim-body">
          <div class="sim-summary-strip">
            <span>Total P&amp;L: <strong class="${{pCls}}">${{fmtSignedMoney(g.profit)}}</strong></span>
            <span>Risked: <strong>${{fmtMoney(g.risked)}}</strong></span>
            <span>ROI: <strong class="${{pCls}}">${{roi >= 0 ? "+" : ""}}${{roi.toFixed(1)}}%</strong></span>
            <span>Win Rate: <strong>${{winPct}}</strong></span>
          </div>
          <div style="overflow-x:auto;">
            <table>
              <thead>
                <tr>
                  <th>Date</th>
                  <th>Pick</th>
                  <th>Type</th>
                  <th class="num">Odds</th>
                  <th class="num">Risk ($)</th>
                  <th>Result</th>
                  <th class="num">Profit ($)</th>
                </tr>
              </thead>
              <tbody>
                ${{visibleBets.map(r => `
                  <tr>
                    <td class="num" style="text-align:left;padding-right:12px;">${{r.game_date}}</td>
                    <td>${{r.raw_text}}${{marketMode === "kalshi" ? (() => {{ const km = mapToKalshi(r); return km.supported ? ` <span class="node-count">[${{km.recommended}}]</span>` : ""; }})() : ""}}</td>
                    <td>${{r.bet_type}}</td>
                    <td class="num">${{marketMode === "kalshi" ? `${{oddsToCents(r.odds)}}¢` : fmtOdds(r.odds)}}</td>
                    <td class="num">${{fmtMoney(r.risk)}}</td>
                    <td><span class="badge ${{r.status}}">${{r.status}}</span></td>
                    <td class="num ${{r.profit >= 0 ? "pos" : "neg"}}">${{fmtSignedMoney(r.profit)}}</td>
                  </tr>`).join("")}}
              </tbody>
            </table>
          </div>
          ${{g.bets.length > 10 ? `
            <div class="table-more" style="padding:10px 14px 4px;">
              <span>Showing ${{visibleBets.length}} of ${{g.bets.length}} bets</span>
              <button type="button" class="preset-btn sim-more-bets" data-author="${{g.author}}" id="simMore_${{safeId}}">${{showAllBets ? "Show 10" : `Show all ${{g.bets.length}}`}}</button>
            </div>` : ""}}
        </div>
      </details>
    `;
  }}).join("");

  container.querySelectorAll("details.sim-node").forEach(det => {{
    det.addEventListener("toggle", () => {{
      const auth = det.getAttribute("data-author");
      if (det.open) simOpenAuthors.add(auth);
      else simOpenAuthors.delete(auth);
    }});
  }});

  container.querySelectorAll(".sim-more-bets").forEach(btn => {{
    btn.addEventListener("click", (e) => {{
      e.preventDefault();
      e.stopPropagation();
      const auth = btn.getAttribute("data-author");
      if (simShowAllBetsByAuthor.has(auth)) simShowAllBetsByAuthor.delete(auth);
      else simShowAllBetsByAuthor.add(auth);
      renderSimAuthorCards(ledgerRows);
    }});
  }});

  if (sortedAuthors.length > 10) {{
    moreEl.innerHTML = `
      <span>Showing ${{visibleAuthors.length}} of ${{sortedAuthors.length}} authors</span>
      <button type="button" class="preset-btn" id="simMoreAuthorsBtn">${{simShowAllAuthors ? "Show top 10" : `Show all ${{sortedAuthors.length}}`}}</button>
    `;
    document.getElementById("simMoreAuthorsBtn").addEventListener("click", () => {{
      simShowAllAuthors = !simShowAllAuthors;
      renderSimAuthorCards(ledgerRows);
    }});
  }} else {{
    moreEl.innerHTML = "";
  }}
}}

const MY_BETS_KEY = "espn_nba_my_bets_v1";
let myBetsShowAll = false;
let myAccount = loadMyAccount();

function defaultMyAccount() {{
  return {{
    startingBalance: Math.max(10, Number(document.getElementById("btBankroll").value) || 1000),
    bets: []
  }};
}}

function loadMyAccount() {{
  try {{
    const raw = localStorage.getItem(MY_BETS_KEY);
    if (raw) {{
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed.startingBalance === "number" && Array.isArray(parsed.bets)) {{
        return parsed;
      }}
    }}
  }} catch (e) {{}}
  return defaultMyAccount();
}}

function saveMyAccount() {{
  try {{
    localStorage.setItem(MY_BETS_KEY, JSON.stringify(myAccount));
  }} catch (e) {{}}
}}

function pickKey(p) {{
  return `${{p.game_date}}|||${{p.author}}|||${{p.raw_text}}`;
}}

function syncMyBetsWithData() {{
  let changed = false;
  const byId = new Map(DATA.picks.map(p => [p.id, p]));
  const byKey = new Map(DATA.picks.map(p => [pickKey(p), p]));
  myAccount.bets.forEach(b => {{
    const match = byId.get(b.pickId) || byKey.get(b.key);
    if (match && (match.status === "win" || match.status === "loss" || match.status === "push") && b.status !== match.status) {{
      b.status = match.status;
      b.rationale = match.rationale || b.rationale || "";
      b.settledAt = new Date().toISOString();
      changed = true;
    }}
  }});
  if (changed) saveMyAccount();
}}

function logMyBet(pickId, stakeOverride, oddsOverride = null, labelOverride = null) {{
  const p = DATA.picks.find(x => x.id === pickId);
  if (!p) return;
  const key = pickKey(p);
  if (myAccount.bets.some(b => b.key === key)) return;
  const od = oddsOverride !== null ? Number(oddsOverride) : ((p.odds === null || p.odds === undefined) ? -110 : Number(p.odds));
  const stake = Math.max(0.5, Math.round((Number(stakeOverride) || 50) * 100) / 100);
  myAccount.bets.push({{
    key,
    pickId: p.id,
    game_date: p.game_date,
    author: p.author,
    bet_type: p.bet_type,
    raw_text: labelOverride || p.raw_text,
    odds: od,
    stake,
    status: (p.status === "win" || p.status === "loss" || p.status === "push") ? p.status : "pending",
    placedAt: new Date().toISOString(),
    settledAt: null
  }});
  saveMyAccount();
  renderTodayBets();
}}

function removeMyBet(key) {{
  myAccount.bets = myAccount.bets.filter(b => b.key !== key);
  saveMyAccount();
  renderTodayBets();
}}

function renderMyAccount() {{
  syncMyBetsWithData();
  const balInput = document.getElementById("acctStartBal");
  if (document.activeElement !== balInput) {{
    balInput.value = myAccount.startingBalance;
  }}

  const startBal = myAccount.startingBalance;
  let wins = 0, losses = 0, pushes = 0, pendingCount = 0;
  let atRisk = 0, realizedProfit = 0;
  const settled = [];

  myAccount.bets.forEach(b => {{
    if (b.status === "win") {{
      wins++;
      const prof = Math.round(oddsProfit(b.stake, b.odds) * 100) / 100;
      realizedProfit += prof;
      settled.push({{ ...b, profit: prof }});
    }} else if (b.status === "loss") {{
      losses++;
      const prof = -Math.round(b.stake * 100) / 100;
      realizedProfit += prof;
      settled.push({{ ...b, profit: prof }});
    }} else if (b.status === "push") {{
      pushes++;
      settled.push({{ ...b, profit: 0 }});
    }} else {{
      pendingCount++;
      atRisk += b.stake;
    }}
  }});

  realizedProfit = Math.round(realizedProfit * 100) / 100;
  atRisk = Math.round(atRisk * 100) / 100;
  const equity = Math.round((startBal + realizedProfit) * 100) / 100;
  const available = Math.round((equity - atRisk) * 100) / 100;
  const decided = wins + losses;
  const winPct = decided > 0 ? ((wins / decided) * 100).toFixed(1) + "%" : "—";
  const eqCls = realizedProfit >= 0 ? "pos" : "neg";

  document.getElementById("acctKpis").innerHTML = [
    {{ label: "Available Cash", val: fmtMoney(available), sub: `After ${{fmtMoney(atRisk)}} at risk` }},
    {{ label: "Account Balance", val: `<span class="${{eqCls}}">${{fmtMoney(equity)}}</span>`, sub: `Net ${{fmtSignedMoney(realizedProfit)}}` }},
    {{ label: "At Risk", val: fmtMoney(atRisk), sub: `${{pendingCount}} open bet${{pendingCount === 1 ? "" : "s"}}` }},
    {{ label: "My Win Rate", val: winPct, sub: `${{wins}}–${{losses}}${{pushes ? `–${{pushes}}` : ""}} settled` }},
  ].map(k =>
    `<div class="kpi"><div class="kpi-label">${{k.label}}</div><div class="kpi-val">${{k.val}}</div><div class="kpi-sub">${{k.sub}}</div></div>`
  ).join("");

  // Build Account Equity Curve from settled bets in chronological order
  settled.sort((a, b) => (a.settledAt || a.placedAt).localeCompare(b.settledAt || b.placedAt));
  let running = startBal;
  const pts = [{{ date: "Start", balance: startBal }}];
  settled.forEach(s => {{
    running = Math.round((running + s.profit) * 100) / 100;
    pts.push({{ date: s.game_date, author: s.author, pick: s.raw_text, odds: s.odds, risk: s.stake, status: s.status, profit: s.profit, balance: running }});
  }});
  document.getElementById("myCurveNote").textContent = `${{settled.length}} settled bet${{settled.length === 1 ? "" : "s"}}`;
  renderEquityChart(pts, startBal, "myEquitySvg", "myTooltip", "Log and settle a bet to track your account curve.");

  // Logged bets table (10 max unless expanded)
  const ordered = [...myAccount.bets].sort((a, b) => (b.placedAt || "").localeCompare(a.placedAt || ""));
  const visible = myBetsShowAll ? ordered : ordered.slice(0, 10);
  document.getElementById("myBetsCount").textContent = `${{ordered.length}} bet${{ordered.length === 1 ? "" : "s"}}`;

  const tbody = document.querySelector("#myBetsTable tbody");
  if (!ordered.length) {{
    tbody.innerHTML = `<tr><td colspan="8" class="empty">No logged bets yet. Click <strong>Log Bet</strong> on any matching pick above.</td></tr>`;
  }} else {{
    tbody.innerHTML = visible.map(b => {{
      const prof = b.status === "win" ? Math.round(oddsProfit(b.stake, b.odds) * 100) / 100
        : (b.status === "loss" ? -b.stake : (b.status === "push" ? 0 : null));
      const pTxt = prof === null ? "—" : `<span class="${{prof >= 0 ? "pos" : "neg"}}">${{fmtSignedMoney(prof)}}</span>`;
      const escKey = b.key.replace(/'/g, "\\'");
      return `
        <tr>
          <td class="num" style="text-align:left;padding-right:10px;">${{b.game_date}}</td>
          <td>${{b.raw_text}}</td>
          <td>${{b.author}}</td>
          <td class="num">${{fmtOdds(b.odds)}}</td>
          <td class="num">${{fmtMoney(b.stake)}}</td>
          <td><span class="badge ${{b.status}}">${{(b.status === "push" && (b.rationale || "").includes("[Voided:")) ? "void" : b.status}}</span></td>
          <td class="num">${{pTxt}}</td>
          <td class="num">
            ${{b.status === "pending" ? `<button type="button" class="s-btn" title="Remove pending bet" onclick="removeMyBet('${{escKey}}')">×</button>` : ""}}
          </td>
        </tr>`;
    }}).join("");
  }}

  const moreEl = document.getElementById("myBetsMore");
  if (ordered.length > 10) {{
    moreEl.innerHTML = `
      <span>Showing ${{visible.length}} of ${{ordered.length}} logged bets</span>
      <button type="button" class="preset-btn" id="myBetsMoreBtn">${{myBetsShowAll ? "Show 10" : `Show all ${{ordered.length}}`}}</button>
    `;
    document.getElementById("myBetsMoreBtn").addEventListener("click", () => {{
      myBetsShowAll = !myBetsShowAll;
      renderMyAccount();
    }});
  }} else {{
    moreEl.innerHTML = "";
  }}
}}

document.getElementById("acctStartBal").addEventListener("input", () => {{
  const v = Number(document.getElementById("acctStartBal").value);
  if (v >= 1) {{
    myAccount.startingBalance = Math.round(v * 100) / 100;
    saveMyAccount();
    renderMyAccount();
  }}
}});

document.getElementById("acctResetBtn").addEventListener("click", () => {{
  myAccount = defaultMyAccount();
  saveMyAccount();
  renderTodayBets();
}});

function renderTodayBets() {{
  const todayEl = document.getElementById("todayUpdatedAt");
  if (todayEl) todayEl.textContent = "UPDATED " + DATA.generated_at;

  renderMyAccount();

  const startBal = Math.max(10, Number(document.getElementById("btBankroll").value) || 1000);
  const stakeParam = Math.max(0.1, Number(document.getElementById("btStake").value) || 50);
  const minOdds = Number(document.getElementById("btMaxOdds").value);
  const stakeUnit = sizeMode === "flat_dollar" ? fmtMoney(stakeParam) : `${{stakeParam}}% of ${{fmtMoney(startBal)}}`;
  const oddsLabel = minOdds > -9000 ? `${{fmtOdds(minOdds)}} or better` : "All odds";

  const mktPill = document.getElementById("marketPill");
  if (mktPill) mktPill.setAttribute("data-market", marketMode);
  const mktSb = document.getElementById("mktSportsbook");
  const mktKa = document.getElementById("mktKalshi");
  if (mktSb) mktSb.classList.toggle("active", marketMode === "sportsbook");
  if (mktKa) mktKa.classList.toggle("active", marketMode === "kalshi");

  document.getElementById("todayCriteriaSummary").textContent = marketMode === "kalshi"
    ? `Kalshi (Webull) mode · Points &amp; PRA by 5+, Rebounds &amp; Assists by 2+, 3PM by 1+ · Price in ¢`
    : `Filtered by Backtest: ${{selectedPairs.size}} author/type selections · Suggested stake ${{stakeUnit}} · Odds ${{oddsLabel}}`;

  const pending = DATA.picks
    .filter(p => p.status === "pending")
    .sort((a, b) => b.game_date.localeCompare(a.game_date) || a.id - b.id);

  const latestDate = pending.length ? pending[0].game_date : null;
  const todaysPending = latestDate ? pending.filter(p => p.game_date === latestDate) : [];
  document.getElementById("todaySubtitle").textContent = latestDate
    ? `Pending picks for ${{latestDate}} matching your Backtest criteria`
    : "No pending picks scheduled yet";

  const stakePerBet = sizeMode === "flat_dollar"
    ? Math.min(startBal, stakeParam)
    : startBal * (stakeParam / 100.0);
  const cleanStake = Math.round(stakePerBet * 100) / 100;

  const matching = [];
  const excluded = [];
  todaysPending.forEach(p => {{
    const od = (p.odds === null || p.odds === undefined) ? -110 : Number(p.odds);
    const pairOk = selectedPairs.has(`${{p.author}}|||${{p.bet_type}}`);
    const oddsOk = !(minOdds > -9000 && od < minOdds);
    const km = mapToKalshi(p);
    const kalshiOk = (marketMode !== "kalshi") || km.supported;
    if (pairOk && oddsOk && kalshiOk) {{
      const potentialWin = Math.round(oddsProfit(cleanStake, od) * 100) / 100;
      matching.push({{ ...p, odds: od, stake: cleanStake, potentialWin }});
    }} else {{
      const reasons = [];
      if (!pairOk) reasons.push("Author / bet type unchecked");
      if (!oddsOk) reasons.push(`Odds below ${{fmtOdds(minOdds)}}`);
      if (!kalshiOk) reasons.push(km.reason);
      excluded.push({{ ...p, odds: od, reason: reasons.join(" · ") }});
    }}
  }});

  document.getElementById("todayMatchCount").textContent = `${{matching.length}} of ${{todaysPending.length}} picks`;

  const listEl = document.getElementById("todayMatchingList");
  if (!todaysPending.length) {{
    listEl.innerHTML = `<div class="empty">No pending bets for today.</div>`;
  }} else if (!matching.length) {{
    listEl.innerHTML = `<div class="empty">None of today's ${{todaysPending.length}} pending bets match your current Backtest filters. Open <strong>Backtest</strong> to include more authors, bet types, or odds.</div>`;
  }} else {{
    listEl.innerHTML = matching.map(r => {{
      const k = pickKey(r);
      const existing = myAccount.bets.find(b => b.key === k);
      const escKey = k.replace(/'/g, "\\'");
      return `
        <div class="today-item">
          <div class="today-main">
            <div class="today-pick">${{r.raw_text}}</div>
            <div class="today-sub">${{r.author}} · ${{r.bet_type}} · ${{marketMode === "kalshi" ? `Est. ${{oddsToCents(r.odds)}}¢` : `Odds ${{fmtOdds(r.odds)}}`}}</div>
            ${{marketMode === "kalshi" ? (() => {{
              const km = mapToKalshi(r);
              return km.supported
                ? `<div class="kalshi-tag">Kalshi: ${{km.tiers.join(" or ")}} · ~${{km.cents}}¢</div>`
                : `<div class="kalshi-tag unsupported">${{km.reason}}</div>`;
            }})() : ""}}
            ${{r.rationale ? `<div class="today-rationale">${{r.rationale}}</div>` : ""}}
            ${{r.article_url ? `<a class="today-link" href="${{r.article_url}}" target="_blank" rel="noopener">Open ESPN article ↗</a>` : ""}}
          </div>
          <div class="today-nums">
            <div class="today-stake">Suggested ${{fmtMoney(r.stake)}}</div>
            <div class="today-win">${{marketMode === "kalshi"
              ? `${{Math.max(1, Math.floor(r.stake / (oddsToCents(r.odds) / 100)))}} contracts`
              : `To win ${{fmtSignedMoney(r.potentialWin)}}`}}</div>
            <div class="bet-act">
              ${{existing
                ? `<span class="logged-pill">Logged · ${{fmtMoney(existing.stake)}}</span><button type="button" class="s-btn" onclick="removeMyBet('${{escKey}}')">Remove</button>`
                : `<button type="button" class="log-bet-btn" onclick="openBetModal(${{r.id}})">Place Bet</button>`}}
            </div>
          </div>
        </div>
      `;
    }}).join("");
  }}

  const exWrap = document.getElementById("todayExcludedWrap");
  if (excluded.length) {{
    exWrap.innerHTML = `
      <details class="author-node sim-node">
        <summary class="author-row">
          <div class="node-left">
            <span class="sim-chev">▸</span>
            <span class="node-name">Excluded by your criteria</span>
            <span class="node-count">${{excluded.length}} pending</span>
          </div>
          <div class="node-right">
            <span class="type-rate">Filtered out</span>
          </div>
        </summary>
        <div class="today-list" style="border-top:1px solid var(--tint);">
          ${{excluded.map(r => `
            <div class="today-item" style="opacity:0.75;">
              <div class="today-main">
                <div class="today-pick" style="font-size:1.02rem;">${{r.raw_text}}</div>
                <div class="today-sub">${{r.author}} · ${{r.bet_type}} · Odds ${{fmtOdds(r.odds)}}</div>
              </div>
              <div class="today-nums">
                <div class="reason-tag">${{r.reason}}</div>
              </div>
            </div>
          `).join("")}}
        </div>
      </details>
    `;
  }} else {{
    exWrap.innerHTML = "";
  }}
}}

let activeModalPickId = null;
let modalStakeMode = "flat_dollar";
let activeKalshiTier = null;

function getAcctAvailable() {{
  let atRisk = 0, realized = 0;
  myAccount.bets.forEach(b => {{
    if (b.status === "win") realized += Math.round(oddsProfit(b.stake, b.odds) * 100) / 100;
    else if (b.status === "loss") realized -= Math.round(b.stake * 100) / 100;
    else if (b.status === "pending") atRisk += b.stake;
  }});
  return Math.max(0, Math.round((myAccount.startingBalance + realized - atRisk) * 100) / 100);
}}

function statChipHtml(label, row) {{
  if (!row || !row.decided) {{
    return `<div><div class="m-stat-label">${{label}}</div><div class="m-stat-val">—</div><div class="m-stat-sub">No graded bets yet</div></div>`;
  }}
  const pct = row.win_pct !== null && row.win_pct !== undefined ? row.win_pct : (row.wins / row.decided) * 100;
  const cls = pct >= 55 ? "rate-good" : (pct < 45 ? "rate-bad" : "");
  return `
    <div>
      <div class="m-stat-label">${{label}}</div>
      <div class="m-stat-val ${{cls}}">${{pct.toFixed(1)}}%</div>
      <div class="m-stat-sub">${{row.wins}}–${{row.losses}}${{row.pushes ? `–${{row.pushes}}` : ""}} · ${{fmtUnits(row.units)}}</div>
    </div>`;
}}

function renderModalChips() {{
  const chipsEl = document.getElementById("bmChips");
  const cur = Number(document.getElementById("bmStakeInput").value);
  const vals = modalStakeMode === "flat_pct" ? [2, 5, 10, 25] : [25, 50, 100, 250];
  chipsEl.innerHTML = vals.map(v => {{
    const lbl = modalStakeMode === "flat_pct" ? `${{v}}%` : `$${{v}}`;
    return `<button type="button" class="m-chip ${{cur === v ? "active" : ""}}" data-val="${{v}}">${{lbl}}</button>`;
  }}).join("");
  chipsEl.querySelectorAll(".m-chip").forEach(btn => {{
    btn.addEventListener("click", () => {{
      document.getElementById("bmStakeInput").value = btn.getAttribute("data-val");
      updateModalPayout();
    }});
  }});
}}

function updateModalPayout() {{
  const p = DATA.picks.find(x => x.id === activeModalPickId);
  if (!p) return;
  const od = (p.odds === null || p.odds === undefined) ? -110 : Number(p.odds);
  const avail = getAcctAvailable();
  const rawVal = Math.max(0.1, Number(document.getElementById("bmStakeInput").value) || 0);
  const stake = modalStakeMode === "flat_pct"
    ? Math.round((avail * (rawVal / 100.0)) * 100) / 100
    : Math.round(rawVal * 100) / 100;
  const isKalshiActive = marketMode === "kalshi" && document.getElementById("bmKalshiBox").classList.contains("open");
  const cents = isKalshiActive ? Math.max(1, Math.min(99, Math.round(Number(document.getElementById("bmKalshiCents").value) || 53))) : oddsToCents(od);
  const effOdds = isKalshiActive ? centsToOdds(cents) : od;
  const contracts = isKalshiActive ? Math.floor(stake / (cents / 100)) : 0;
  const actualRisk = isKalshiActive ? Math.round(contracts * (cents / 100) * 100) / 100 : stake;
  const winAmt = isKalshiActive ? Math.round((contracts - actualRisk) * 100) / 100 : Math.round(oddsProfit(stake, effOdds) * 100) / 100;
  const payout = isKalshiActive ? contracts : Math.round((stake + winAmt) * 100) / 100;
  const implied = isKalshiActive ? cents : (od > 0 ? (100 / (od + 100)) * 100 : (Math.abs(od) / (Math.abs(od) + 100)) * 100);
  const after = Math.round((avail - actualRisk) * 100) / 100;
  const afterCls = after < 0 ? "color:var(--loss);" : "";

  document.getElementById("bmPill").setAttribute("data-mode", modalStakeMode);
  document.getElementById("bmStakeLabel").textContent = modalStakeMode === "flat_pct"
    ? `Percent of Available Cash (${{fmtMoney(avail)}})`
    : `Stake ($) · Available ${{fmtMoney(avail)}}`;
  document.getElementById("bmModeDollar").classList.toggle("active", modalStakeMode === "flat_dollar");
  document.getElementById("bmModePct").classList.toggle("active", modalStakeMode === "flat_pct");
  renderModalChips();

  document.getElementById("bmPayout").innerHTML = isKalshiActive ? `
    <div><span>Contracts</span><strong>${{contracts}} × ${{cents}}¢</strong></div>
    <div><span>To Win</span><strong class="pos">${{fmtSignedMoney(winAmt)}}</strong></div>
    <div><span>Max Payout</span><strong>${{fmtMoney(payout)}}</strong></div>
    <div><span>Cash After</span><strong style="${{afterCls}}">${{fmtMoney(after)}}</strong></div>
  ` : `
    <div><span>To Win</span><strong class="pos">${{fmtSignedMoney(winAmt)}}</strong></div>
    <div><span>Total Payout</span><strong>${{fmtMoney(payout)}}</strong></div>
    <div><span>Cash After</span><strong style="${{afterCls}}">${{fmtMoney(after)}}</strong></div>
    <div><span>Implied %</span><strong>${{implied.toFixed(1)}}%</strong></div>
  `;
}}

function openBetModal(pickId) {{
  const p = DATA.picks.find(x => x.id === pickId);
  if (!p) return;
  activeModalPickId = pickId;
  const od = (p.odds === null || p.odds === undefined) ? -110 : Number(p.odds);

  modalStakeMode = sizeMode === "flat_pct" ? "flat_pct" : "flat_dollar";
  const defaultVal = Number(document.getElementById("btStake").value) || (modalStakeMode === "flat_pct" ? 5 : 50);
  document.getElementById("bmStakeInput").value = defaultVal;

  document.getElementById("bmTitle").textContent = p.raw_text;
  document.getElementById("bmSub").textContent = `${{p.author}} · ${{p.bet_type}} · Odds ${{fmtOdds(od)}} · ${{p.game_date}}`;
  document.getElementById("bmRationale").textContent = p.rationale || "";
  document.getElementById("bmRationale").style.display = p.rationale ? "block" : "none";

  const authRow = DATA.by_author.find(a => a.label === p.author);
  const typeRow = DATA.by_bet_type.find(t => t.label === p.bet_type);
  const comboRow = DATA.author_matrix.find(m => m.author === p.author && m.bet_type === p.bet_type);

  document.getElementById("bmStats").innerHTML =
    statChipHtml(`${{p.author}}`, authRow) +
    statChipHtml(`${{p.bet_type.replace("Player Prop - ", "")}}`, typeRow) +
    statChipHtml("This Combo", comboRow);

  const kBox = document.getElementById("bmKalshiBox");
  const km = mapToKalshi(p);
  if (marketMode === "kalshi" && km.supported) {{
    kBox.classList.add("open");
    activeKalshiTier = km.recommended;
    document.getElementById("bmKalshiCents").value = km.cents;
    document.getElementById("bmKalshiTiers").innerHTML = km.tiers.map(t =>
      `<button type="button" class="m-chip ${{t === activeKalshiTier ? "active" : ""}}" data-tier="${{t}}">${{t}}</button>`
    ).join("");
    document.querySelectorAll("#bmKalshiTiers .m-chip").forEach(btn => {{
      btn.addEventListener("click", () => {{
        activeKalshiTier = btn.getAttribute("data-tier");
        document.querySelectorAll("#bmKalshiTiers .m-chip").forEach(b => b.classList.toggle("active", b === btn));
        updateModalPayout();
      }});
    }});
  }} else {{
    kBox.classList.remove("open");
    activeKalshiTier = null;
  }}

  updateModalPayout();
  document.getElementById("betModal").classList.add("open");
}}

function closeBetModal() {{
  document.getElementById("betModal").classList.remove("open");
  activeModalPickId = null;
}}

document.getElementById("bmClose").addEventListener("click", closeBetModal);
document.getElementById("bmCancel").addEventListener("click", closeBetModal);
document.getElementById("betModal").addEventListener("click", (e) => {{
  if (e.target.id === "betModal") closeBetModal();
}});
document.addEventListener("keydown", (e) => {{
  if (e.key === "Escape") closeBetModal();
}});
document.getElementById("bmModeDollar").addEventListener("click", () => {{
  if (modalStakeMode === "flat_dollar") return;
  const avail = getAcctAvailable();
  const pct = Number(document.getElementById("bmStakeInput").value) || 5;
  modalStakeMode = "flat_dollar";
  document.getElementById("bmStakeInput").value = Math.max(1, Math.round(avail * (pct / 100.0)));
  updateModalPayout();
}});
document.getElementById("bmModePct").addEventListener("click", () => {{
  if (modalStakeMode === "flat_pct") return;
  const avail = getAcctAvailable();
  const dollars = Number(document.getElementById("bmStakeInput").value) || 50;
  modalStakeMode = "flat_pct";
  document.getElementById("bmStakeInput").value = avail > 0 ? Math.max(0.5, Math.round((dollars / avail) * 1000) / 10) : 5;
  updateModalPayout();
}});
document.getElementById("bmStakeInput").addEventListener("input", updateModalPayout);
document.getElementById("bmKalshiCents").addEventListener("input", updateModalPayout);
document.getElementById("bmConfirm").addEventListener("click", () => {{
  if (activeModalPickId === null) return;
  const p = DATA.picks.find(x => x.id === activeModalPickId);
  const avail = getAcctAvailable();
  const rawVal = Math.max(0.1, Number(document.getElementById("bmStakeInput").value) || 0);
  const baseStake = modalStakeMode === "flat_pct"
    ? Math.round((avail * (rawVal / 100.0)) * 100) / 100
    : Math.round(rawVal * 100) / 100;
  const isKalshiActive = marketMode === "kalshi" && document.getElementById("bmKalshiBox").classList.contains("open");
  const pid = activeModalPickId;
  if (isKalshiActive && p) {{
    const cents = Math.max(1, Math.min(99, Math.round(Number(document.getElementById("bmKalshiCents").value) || 53)));
    const contracts = Math.max(1, Math.floor(baseStake / (cents / 100)));
    const exactRisk = Math.round(contracts * (cents / 100) * 100) / 100;
    const label = `${{p.entity_name || p.raw_text}} ${{activeKalshiTier || ""}} (${{contracts}}×${{cents}}¢ Kalshi)`.trim();
    closeBetModal();
    logMyBet(pid, exactRisk, centsToOdds(cents), label);
  }} else {{
    closeBetModal();
    logMyBet(pid, baseStake);
  }}
}});

const _origRunBacktest = runBacktest;
runBacktest = function() {{
  _origRunBacktest();
  renderTodayBets();
}};

renderAuthorTree();
runBacktest();
if (window.location.hash === "#backtest") {{
  switchTab("backtest");
}} else if (window.location.hash === "#today") {{
  switchTab("today");
}}
</script>
</body>
</html>
"""
    output_path.write_text(template, encoding="utf-8")
    return output_path


# ---------------------------------------------------------------------------
# Scheduling & Main Entrypoint
# ---------------------------------------------------------------------------

def run_once(
    db_path: Path,
    dashboard_path: Path,
    article_url: str,
    ignore_window: bool = False,
    wait_until_window: bool = False,
    minutes_before: int = 30,
) -> None:
    conn = init_db(db_path)
    today_local = dt.datetime.now().strftime("%Y%m%d")
    today_iso = dt.datetime.now().strftime("%Y-%m-%d")

    first_game_utc: Optional[dt.datetime] = None
    target_check_utc: Optional[dt.datetime] = None

    if not ignore_window:
        events = get_nba_games(today_local)
        if not events:
            print(f"[{today_iso}] No NBA games scheduled today. Skipping fetch.")
            graded = settle_pending_picks(conn)
            generate_dashboard(conn, dashboard_path)
            conn.execute(
                "INSERT INTO runs (run_date, executed_at, picks_added, picks_graded, notes) VALUES (?, ?, 0, ?, ?)",
                (today_iso, dt.datetime.now(dt.timezone.utc).isoformat(), graded, "No NBA games today"),
            )
            conn.commit()
            return

        first_game_utc = get_first_game_time_utc(events)
        if first_game_utc:
            target_check_utc = first_game_utc - dt.timedelta(minutes=minutes_before)
            now_utc = dt.datetime.now(dt.timezone.utc)
            if wait_until_window and now_utc < target_check_utc:
                wait_secs = (target_check_utc - now_utc).total_seconds()
                print(
                    f"[{today_iso}] First game UTC: {first_game_utc.isoformat()}. "
                    f"Sleeping {int(wait_secs)}s until {target_check_utc.isoformat()} "
                    f"({minutes_before} min before tipoff)..."
                )
                time.sleep(max(0, wait_secs))

    target_url = discover_daily_article_url(article_url)
    print(f"[{today_iso}] Fetching {target_url} ...")
    page_html = fetch_article_html(target_url)
    parsed = parse_espn_article(page_html, default_date=today_iso)
    added = save_article_data(conn, target_url, parsed)
    graded = settle_pending_picks(conn)
    dash = generate_dashboard(conn, dashboard_path)

    conn.execute(
        """
        INSERT INTO runs (run_date, first_game_utc, target_check_utc, executed_at, picks_added, picks_graded, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            today_iso,
            first_game_utc.isoformat() if first_game_utc else None,
            target_check_utc.isoformat() if target_check_utc else None,
            dt.datetime.now(dt.timezone.utc).isoformat(),
            added,
            graded,
            f"Author: {parsed['author']} | Parsed {len(parsed['picks'])} picks",
        ),
    )
    conn.commit()
    print(
        f"[{today_iso}] Author: {parsed['author']} | Added {added} new picks | "
        f"Graded {graded} past picks | Dashboard: {dash}"
    )


def run_postgame_settle(
    db_path: Path,
    dashboard_path: Path,
    minutes_after: int = 30,
    wait_until_window: bool = False,
    game_date_yyyymmdd: Optional[str] = None,
) -> int:
    """Wait until minutes_after the last NBA game finishes, then settle picks & rebuild dashboard."""
    conn = init_db(db_path)
    target_yyyymmdd = game_date_yyyymmdd or dt.datetime.now().strftime("%Y%m%d")
    target_iso = f"{target_yyyymmdd[:4]}-{target_yyyymmdd[4:6]}-{target_yyyymmdd[6:8]}"
    events = get_nba_games(target_yyyymmdd)

    if not events:
        print(f"[{target_iso}] Post-game check: no NBA games scheduled.")
        return 0

    last_tip_utc = get_last_game_time_utc(events)
    if wait_until_window and last_tip_utc:
        est_done_utc = last_tip_utc + dt.timedelta(hours=2, minutes=30 + minutes_after)
        now_utc = dt.datetime.now(dt.timezone.utc)
        if now_utc < est_done_utc:
            wait_secs = (est_done_utc - now_utc).total_seconds()
            print(
                f"[{target_iso}] Last game tipoff UTC: {last_tip_utc.isoformat()}. "
                f"Sleeping {int(wait_secs)}s until ~{est_done_utc.isoformat()} "
                f"({minutes_after} min after final)..."
            )
            time.sleep(max(0, wait_secs))

        # Poll briefly if the last game is still live / in overtime
        for _ in range(6):
            events = get_nba_games(target_yyyymmdd)
            if all_games_final(events):
                break
            print(f"[{target_iso}] Last game still in progress. Checking again in 10 min...")
            time.sleep(600)

    graded = settle_pending_picks(conn)
    dash = generate_dashboard(conn, dashboard_path)
    conn.execute(
        "INSERT INTO runs (run_date, executed_at, picks_added, picks_graded, notes) VALUES (?, ?, 0, ?, ?)",
        (target_iso, dt.datetime.now(dt.timezone.utc).isoformat(), graded, "Post-game auto-settle"),
    )
    conn.commit()
    print(f"[{target_iso}] Post-game settle complete: graded {graded} picks | Dashboard: {dash}")
    return graded


def run_daily_loop(
    db_path: Path,
    dashboard_path: Path,
    article_url: str,
    minutes_before: int = 30,
    minutes_after: int = 30,
) -> None:
    """Continuous 2x-daily scheduler: 30m before first NBA game + 30m after last NBA game."""
    print(
        f"Starting 2x-daily NBA tracker loop "
        f"({minutes_before}m before first tipoff, {minutes_after}m after last final)..."
    )
    while True:
        today_local = dt.datetime.now()
        today_yyyymmdd = today_local.strftime("%Y%m%d")
        today_iso = today_local.strftime("%Y-%m-%d")
        try:
            events = get_nba_games(today_yyyymmdd)
            if events:
                run_once(
                    db_path=db_path,
                    dashboard_path=dashboard_path,
                    article_url=article_url,
                    ignore_window=False,
                    wait_until_window=True,
                    minutes_before=minutes_before,
                )
                run_postgame_settle(
                    db_path=db_path,
                    dashboard_path=dashboard_path,
                    minutes_after=minutes_after,
                    wait_until_window=True,
                    game_date_yyyymmdd=today_yyyymmdd,
                )
            else:
                print(f"[{today_iso}] No NBA games today. Skipping fetch & post-game settle.")
        except Exception as exc:
            print(f"[{today_iso}] Error in daily loop: {exc}")

        # Sleep until 06:00 local time the next morning
        now = dt.datetime.now()
        next_day = (now + dt.timedelta(days=1)).replace(hour=6, minute=0, second=0, microsecond=0)
        sleep_secs = max(60, (next_day - now).total_seconds())
        print(f"[{today_iso}] Sleeping {int(sleep_secs // 60)}m until {next_day.isoformat()}...")
        time.sleep(sleep_secs)


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Daily ESPN NBA Fantasy & Betting Picks Tracker"
    )
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="SQLite DB path")
    parser.add_argument("--dashboard", type=Path, default=DEFAULT_DASHBOARD, help="Output HTML dashboard path")
    parser.add_argument("--url", default=DEFAULT_ARTICLE_URL, help="ESPN article URL")
    parser.add_argument("--minutes-before", type=int, default=30, help="Minutes before first NBA game to check")
    parser.add_argument("--minutes-after", type=int, default=30, help="Minutes after last NBA game to settle results")
    parser.add_argument("--daily", action="store_true", help="Run continuously 2x/day (pre-game picks + post-game results)")
    parser.add_argument("--wait", action="store_true", help="Sleep until 30 min before today's first NBA game")
    parser.add_argument("--now", action="store_true", help="Fetch immediately without checking game schedule")
    parser.add_argument("--settle-only", action="store_true", help="Only settle pending picks & rebuild dashboard")
    parser.add_argument("--postgame-wait", action="store_true", help="Sleep until 30 min after last game, then settle")
    parser.add_argument("--dashboard-only", action="store_true", help="Only rebuild dashboard.html from SQLite")
    parser.add_argument("--grade", nargs=2, metavar=("PICK_ID", "STATUS"), help="Manually grade a pick: win|loss|push")
    args = parser.parse_args()

    conn = init_db(args.db)
    if args.grade:
        pick_id_str, status = args.grade
        status = status.lower()
        if status not in ("win", "loss", "push", "pending"):
            raise SystemExit("Status must be win, loss, push, or pending")
        manual_grade(conn, int(pick_id_str), status)
        generate_dashboard(conn, args.dashboard)
        return

    if args.dashboard_only:
        out = generate_dashboard(conn, args.dashboard)
        print(f"Dashboard rebuilt: {out}")
        return

    if args.daily:
        run_daily_loop(
            db_path=args.db,
            dashboard_path=args.dashboard,
            article_url=args.url,
            minutes_before=args.minutes_before,
            minutes_after=args.minutes_after,
        )
        return

    if args.postgame_wait:
        run_postgame_settle(
            db_path=args.db,
            dashboard_path=args.dashboard,
            minutes_after=args.minutes_after,
            wait_until_window=True,
        )
        return

    if args.settle_only:
        graded = settle_pending_picks(conn)
        out = generate_dashboard(conn, args.dashboard)
        print(f"Settled {graded} picks. Dashboard rebuilt: {out}")
        return

    run_once(
        db_path=args.db,
        dashboard_path=args.dashboard,
        article_url=args.url,
        ignore_window=args.now,
        wait_until_window=args.wait,
        minutes_before=args.minutes_before,
    )


if __name__ == "__main__":
    main()
