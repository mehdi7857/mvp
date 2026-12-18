import unittest
from unittest.mock import patch

import requests

from src.trade import aux_derivatives as aux
from src.trade.permission_layer import permission_layer


class ContextTest(unittest.TestCase):
    def setUp(self):
        self.deriv = dict(open_interest=20, hl_mark_usd=50, funding=0.01, basis=0.03)
        self.row = dict(ts="900000", buyVolume=6, sellVolume=2, longShortRatio="1.5")
        self.cap = dict(last_updated_at=1850, usd_market_cap=100000)

    def fake_get(self, url, **params):
        if url == aux.GECKO:
            return {"bitcoin": self.cap}
        if url.endswith("long-short") and self.row is None:
            raise requests.Timeout()
        rows = [self.row] if self.row else [dict(ts=900000, buyVolume=6, sellVolume=2)]
        return dict(code="00000", data=[dict(ts=1800000), *rows])

    def run_enrich(self):
        with patch.object(aux, "_get", self.fake_get), patch.object(aux.time, "time", return_value=1900):
            aux.enrich("BTC", self.deriv)
        return permission_layer(self.deriv, "RANGE")

    def test_closed_interval_and_units(self):
        self.assertEqual(self.run_enrich()["reasons"], [])
        self.assertEqual(self.deriv["long_short_ratio"], 1.5)
        self.assertEqual(self.deriv["taker_buy_sell"], 3)
        self.assertEqual(self.deriv["oi_over_mcap"], 0.01)

    def test_isolated_timeout(self):
        self.row = None
        result = self.run_enrich()
        self.assertTrue(result["trade_allowed"])
        self.assertEqual(result["reasons"], ["PERM_WARN:MISSING_SOFT_DERIV:long_short_ratio"])

    def test_stale_data(self):
        self.row["ts"] = 0
        self.cap["last_updated_at"] = 1
        self.assertIn("long_short_ratio,taker_buy_sell,oi_over_mcap", self.run_enrich()["reasons"][0])

    def test_invalid_inputs(self):
        self.row.update(sellVolume=0, longShortRatio="NaN")
        self.cap["usd_market_cap"] = 0
        self.assertIn("long_short_ratio,taker_buy_sell,oi_over_mcap", self.run_enrich()["reasons"][0])
