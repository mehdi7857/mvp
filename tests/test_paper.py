import json
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src import price_action_bot as pa
from vector_bot.src.broker.simulator import PaperLedger


class SimulationTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.enterContext(chdir(tmp.name))

    def ledger(self):
        return PaperLedger("state.json", "events.jsonl", "test", "BTC", 0.001, 0.002)

    def test_long_target_after_restart(self):
        book = self.ledger()
        book.enter("LONG", 100, 200, 95, 110)
        self.assertAlmostEqual(book.valuation(105)["net_usd"], 9.38)
        book = self.ledger()
        self.assertIsNone(book.update(105))
        exit = book.update(110)
        self.assertEqual(exit["reason"], "TP")
        self.assertAlmostEqual(exit["net_usd"], 19.36)
        self.assertAlmostEqual(self.ledger().data["fees_usd"], 0.64)
        self.assertIsNone(self.ledger().position)

    def test_short_gap_and_no_duplicate(self):
        book = self.ledger()
        book.enter("SHORT", 100, 100, 105, 90, bar=1)
        self.assertIsNone(book.enter("LONG", 100, 100, 95, 110))
        result = book.update(107, bar=2)
        self.assertEqual(result["reason"], "SL")
        self.assertAlmostEqual(result["net_usd"], -7.314)
        self.assertIsNone(book.update(110))
        self.assertIsNone(self.ledger().enter("SHORT", 100, 100, 105, 90, bar=2))
        self.assertEqual(len(Path("events.jsonl").read_text().splitlines()), 2)

    def test_both_directions_and_totals(self):
        book = self.ledger()
        book.enter("SHORT", 100, 100, 105, 90)
        book.update(90)
        book.enter("LONG", 100, 100, 95, 110)
        book.update(95)
        self.assertEqual((book.data["closed"], book.data["wins"]), (2, 1))
        self.assertAlmostEqual(book.data["realized_net_usd"], 5 - 0.57)

    def test_invalid_bracket(self):
        with self.assertRaises(ValueError):
            self.ledger().enter("LONG", 100, 100, 101, 105)

    def run_prices(self, prices):
        Path("config.yaml").write_text("{}")
        with patch.dict(os.environ, {"PA_ENABLE_LIVE": "0", "PA_LOOKBACK_MIN": "10",
                                     "PA_POLL_SEC": "10"}, clear=True), \
                patch.object(pa, "get_mark_price",
                             side_effect=[(p, {}) for p in prices] + [KeyboardInterrupt()]), \
                patch.object(pa.time, "sleep"), patch.object(pa, "HyperliquidPublic"), \
                patch.object(pa, "HyperliquidTradeClient") as live:
            pa.main()
            live.assert_not_called()

    def test_warmup_survives_short_restart(self):
        self.run_prices([100]*19)
        self.run_prices([99, 100])
        rows = [json.loads(x) for x in Path("logs/price_trades.jsonl").read_text().splitlines()]
        self.assertEqual(rows[0]["side"], "SHORT")
        self.assertEqual(rows[1]["reason"], "SL")
        self.assertLess(rows[1]["net_usd"], 0)

    def test_price_action_restarts_with_open_trade(self):
        self.run_prices([100]*19 + [101])
        self.run_prices([103])
        rows = [json.loads(x) for x in Path("logs/price_trades.jsonl").read_text().splitlines()]
        self.assertEqual([r["event"] for r in rows], ["ENTRY", "EXIT"])
        self.assertEqual(rows[1]["trade_id"], rows[0]["trade_id"])
        self.assertEqual(rows[1]["reason"], "TP")
        self.assertAlmostEqual(rows[1]["net_usd"], 12/101 * (2 - 204*0.00045))
        self.assertFalse(Path(pa.STATE_PATH).exists())
