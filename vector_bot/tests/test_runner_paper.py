import json
import os
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src import live_runner_dev as runner
from src.trade.plan_types import TradePlan


@contextmanager
def chdir(path):  # contextlib.chdir needs Python 3.11
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


class VectorPaperTest(unittest.TestCase):
    def test_short_closes_inside_same_candle(self):
        ts = int(time.time()) * 1000
        ticks = [[{"t": ts, "c": p}] for p in (100, 99, 90, 91)]
        plan = TradePlan("BTC", "BREAKOUT", "SHORT", 100, 102, 90, 250, [])
        with TemporaryDirectory() as tmp, chdir(tmp), patch("sys.argv", ["vector"]), \
                patch.object(runner.time, "sleep"), \
                patch.object(runner, "_compute_plan", return_value=(plan, 100, "BTC")) as compute, \
                patch.object(runner, "get_ohlc", side_effect=ticks + [KeyboardInterrupt()]):
            with self.assertRaises(KeyboardInterrupt):
                runner.main()
            compute.assert_called_once_with(runner.LiveConfig(), ts)
            rows = [json.loads(line) for line in Path("logs/trade_journal.jsonl").read_text().splitlines()]
            self.assertEqual([r["event"] for r in rows], ["CANDLE", "PLAN", "ENTRY", "EXIT"])
            self.assertEqual(rows[2]["notional_usd"], 100)
            self.assertAlmostEqual(rows[3]["net_usd"], 10 - 190*0.00045)
            self.assertIsNone(json.loads(Path(runner.STATE_PATH).read_text())["position"])
