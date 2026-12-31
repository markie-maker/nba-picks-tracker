import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tracker import (
    canonicalize_author_name,
    init_db,
    migrate_author_names,
    run_hourly_update,
)


class AuthorNormalizationTests(unittest.TestCase):
    def test_known_spelling_and_encoding_variants_are_canonicalized(self):
        for author in ("André Snellings", "Andre Snellings", "Andr\ufffd Snellings"):
            with self.subTest(author=author):
                self.assertEqual(canonicalize_author_name(author), "André Snellings")

    def test_migration_merges_duplicate_picks_and_keeps_settled_result(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            conn = init_db(Path(temp_dir) / "picks.db")
            values = (
                "2026-12-21",
                "Player Prop - Points",
                "LeBron James",
                "OVER",
                17.5,
                -104,
                "LeBron James OVER 17.5 points (-104)",
                "pending",
                0.0,
                "2026-12-21T00:00:00+00:00",
            )
            for author, status in (
                ("André Snellings", "pending"),
                ("Andre Snellings", "win"),
                ("Andr\ufffd Snellings", "pending"),
            ):
                conn.execute(
                    """
                    INSERT INTO picks (
                        game_date, author, bet_type, entity_name, selection, line,
                        odds, raw_text, status, profit_units, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (values[0], author, *values[1:7], status, values[8], values[9]),
                )

            migrate_author_names(conn)

            rows = conn.execute(
                "SELECT author, status FROM picks"
            ).fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["author"], "André Snellings")
            self.assertEqual(rows[0]["status"], "win")
            conn.close()


class HourlyUpdateTests(unittest.TestCase):
    def test_skips_update_when_there_are_no_games(self):
        with patch("tracker.get_nba_games", return_value=[]), patch(
            "tracker.run_once"
        ) as run_once:
            run_hourly_update(Path("picks.db"), Path("dashboard.html"), "article")

        run_once.assert_not_called()

    def test_fetches_and_settles_when_games_are_scheduled(self):
        db_path = Path("picks.db")
        dashboard_path = Path("dashboard.html")
        with patch("tracker.get_nba_games", return_value=[{}]), patch(
            "tracker.run_once"
        ) as run_once:
            run_hourly_update(db_path, dashboard_path, "article")

        run_once.assert_called_once_with(
            db_path=db_path,
            dashboard_path=dashboard_path,
            article_url="article",
            ignore_window=True,
        )

    def test_checks_yesterday_slate_after_eastern_midnight(self):
        with patch("tracker.get_nba_games", side_effect=[[], [{}]]), patch(
            "tracker.run_once"
        ) as run_once:
            run_hourly_update(Path("picks.db"), Path("dashboard.html"), "article")

        self.assertEqual(run_once.call_count, 1)


if __name__ == "__main__":
    unittest.main()
