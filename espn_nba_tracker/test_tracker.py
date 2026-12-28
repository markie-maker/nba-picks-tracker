import datetime as dt
import tempfile
import unittest
from pathlib import Path

from tracker import (
    canonicalize_author_name,
    init_db,
    is_hourly_settle_check,
    is_pregame_window,
    migrate_author_names,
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


class ScheduleWindowTests(unittest.TestCase):
    def test_pregame_window_accounts_for_quarter_hour_cron_granularity(self):
        first_game = dt.datetime(2026, 12, 29, 1, 0, tzinfo=dt.timezone.utc)
        self.assertTrue(
            is_pregame_window(
                dt.datetime(2026, 12, 29, 0, 15, tzinfo=dt.timezone.utc),
                first_game,
            )
        )
        self.assertFalse(
            is_pregame_window(
                dt.datetime(2026, 12, 29, 0, 46, tzinfo=dt.timezone.utc),
                first_game,
            )
        )

    def test_hourly_settle_runs_after_tipoff_at_hour_boundary(self):
        first_game = dt.datetime(2026, 12, 29, 1, 0, tzinfo=dt.timezone.utc)
        self.assertTrue(
            is_hourly_settle_check(
                dt.datetime(2026, 12, 29, 2, 5, tzinfo=dt.timezone.utc),
                first_game,
            )
        )
        self.assertFalse(
            is_hourly_settle_check(
                dt.datetime(2026, 12, 29, 0, 59, tzinfo=dt.timezone.utc),
                first_game,
            )
        )
        self.assertFalse(
            is_hourly_settle_check(
                dt.datetime(2026, 12, 29, 2, 15, tzinfo=dt.timezone.utc),
                first_game,
            )
        )


if __name__ == "__main__":
    unittest.main()
