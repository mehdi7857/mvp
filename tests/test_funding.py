import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from src.executor import DryRunExecutor
from src.main import fetch_latest_snapshot, funding_state_path
from src.models import PositionState, Snapshot
from src.state import load_position, save_position_or_raise
from src.strategy import FundingPremiumStrategy


class FundingTests(unittest.TestCase):
    def snapshot(self, rate, premium):
        api = Mock()
        api.funding_history.return_value = [
            {"time": 1000, "fundingRate": str(rate), "premium": str(premium)}
        ]
        return fetch_latest_snapshot(api, "BTC", 24)[0]

    def test_rate_sign_is_independent_of_premium(self):
        for rate in (0.0000089835, -0.0000089835, 0.0):
            for premium in (-0.0004281323, 0.0, 0.0004281323):
                with self.subTest(rate=rate, premium=premium):
                    self.assertEqual(self.snapshot(rate, premium).fundingRate, rate)

    def test_invalid_funding_is_ignored(self):
        self.assertIsNone(self.snapshot(float("nan"), 0.001))

    def test_mismatch_does_not_open_long(self):
        strategy = FundingPremiumStrategy(0.00026, 0.000005, 0.0002, 0.000005, True)
        snap = self.snapshot(0.0000089835, -0.0004281323)
        self.assertEqual(strategy.decide_open(snap).action, "HOLD")
        self.assertEqual(strategy.should_close(snap, "LONG_PERP").action, "CLOSE")

    def test_paper_does_not_inherit_or_overwrite_live_position(self):
        with TemporaryDirectory() as tmp:
            live = os.path.join(tmp, funding_state_path(True))
            paper = os.path.join(tmp, funding_state_path(False))
            old = PositionState("BTC", "LONG_PERP", True, 123)
            save_position_or_raise(old, path=live)
            self.assertIsNone(load_position(path=paper))
            executor = DryRunExecutor(state_path=paper)
            executor.open_position(Snapshot("BTC", 0.001, 0.001, 456), "SHORT_PERP")
            self.assertEqual(load_position(path=paper).side, "SHORT_PERP")
            self.assertEqual(load_position(path=live), old)
