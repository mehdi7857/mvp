"""Signals come from the candle that just closed, never from the one still forming."""
import unittest
from unittest.mock import patch

from src import live_runner, live_runner_dev
from src.market_data import BAR_15M_MS as STEP, closed_15m
from src.trade.config_live import LiveConfig

BAR = 1_800_000_000_000


def candles(forming, missing_last=False):
    """320 closed candles in a 99-101 range; the last one rejects the low at 100."""
    rows = [dict(t=BAR - STEP * n, o=100, h=101, l=99, c=100, v=1) for n in range(320, 1, -1)]
    if not missing_last:
        rows.append(dict(t=BAR - STEP, o=100, h=100.1, l=98.5, c=100, v=1))
    return rows + ([forming] if forming else [])


class ClosedCandleTest(unittest.TestCase):
    def plan(self, module, forming):
        def ohlc(symbol, tf, **kwargs):
            return candles(forming) if tf == "15m" else [dict(o=100, h=120, l=80, c=100)] * 64
        deriv = dict(open_interest=1, funding=0, basis=0)
        with patch.object(module, "get_ohlc", side_effect=ohlc), \
                patch.object(module, "get_htf_bias", return_value=("BULL", {"kijun_now": 100})), \
                patch.object(module, "fetch_meta_and_ctx"), patch.object(module, "enrich"), \
                patch.object(module, "resolve_coin_for_hyperliquid", return_value="BTC"), \
                patch.object(module, "extract_derivatives_for_coin", return_value=deriv):
            return module._compute_plan(LiveConfig(), BAR)[0]

    def test_forming_candle_cannot_change_the_plan(self):
        for module in (live_runner, live_runner_dev):
            with self.subTest(module.__name__):
                plan = self.plan(module, None)
                self.assertEqual((plan.mode, plan.direction, plan.entry), ("REACTIONAL", "LONG", 100))
                for close in (50, 100, 500):    # just opened flat, or already far away
                    self.assertEqual(self.plan(module, dict(t=BAR, o=100, h=max(100, close), l=min(100, close),
                                                            c=close, v=1)), plan)

    def test_missing_closed_candle_is_retried_not_replaced_by_an_older_one(self):
        with self.assertRaises(RuntimeError):
            closed_15m(candles(None, missing_last=True), BAR)

    def test_late_start_waits_for_the_next_candle(self):
        for age, planned in ((60, True), (121, False)):
            with self.subTest(age), \
                    patch.object(live_runner, "get_ohlc", return_value=[{"t": BAR}]), \
                    patch.object(live_runner.time, "time", return_value=BAR / 1000 + age), \
                    patch.object(live_runner, "_compute_plan", return_value=("plan", 0, "BTC")) as compute:
                self.assertEqual(live_runner._flat_poll(LiveConfig(), None), (BAR, "plan" if planned else None))
                self.assertEqual(compute.called, planned)


if __name__ == "__main__":
    unittest.main()
