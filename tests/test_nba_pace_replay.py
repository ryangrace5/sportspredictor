from datetime import date
import unittest

from nba_pace_replay import evaluate_holdout, paper_return


class NbaPaceReplayTests(unittest.TestCase):
    def game(self, day, actual, **overrides):
        return {
            "date": day,
            "actual": actual,
            "baseline": 210,
            "pace": 220,
            "market": 204,
            "quote_side": "OVER",
            "quote_book": "Archived book",
            "quote_line": 206,
            "quote_price": -125,
            **overrides,
        }

    def test_holdout_outcomes_cannot_change_selected_weight(self):
        games = [
            self.game("2026-11-25", 215),
            self.game("2026-11-26", 210),
            self.game("2026-11-27", 210),
        ]
        report = evaluate_holdout(games, date(2026, 11, 26))
        self.assertEqual(report["pace_weight"], 0.5)
        self.assertEqual(report["holdout_games"], 2)
        self.assertEqual(report["models"]["baseline"]["holdout_mae"], 0)
        self.assertEqual(report["models"]["blend"]["holdout_mae"], 5)
        self.assertEqual(report["models"]["market"]["holdout_mae"], 6)
        self.assertIsNone(report["models"]["market"]["paper_roi_pct"])

    def test_paper_return_uses_book_line_and_recorded_price(self):
        self.assertEqual(paper_return(self.game("2026-11-26", 207), 210), 0.8)
        self.assertEqual(paper_return(self.game("2026-11-26", 205), 210), -1)
        self.assertEqual(paper_return(self.game("2026-11-26", 206), 210), 0)

    def test_paper_return_skips_missing_or_mismatched_offers(self):
        game = self.game("2026-11-26", 207)
        self.assertIsNone(paper_return(game, 200))
        self.assertIsNone(paper_return(game, 207.9))
        self.assertIsNone(paper_return({**game, "quote_line": 212}, 210))
        self.assertIsNone(paper_return({**game, "quote_price": ""}, 210))
