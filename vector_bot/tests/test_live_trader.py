"""Live lifecycle against a fake exchange. No network, keys or orders."""
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import requests

from src import live_runner
from src.broker import hl_broker
from src.trade import alerts, live_trader, runner_lock
from src.trade.config_live import LiveConfig
from src.trade.live_trader import LiveTrader
from src.trade.plan_types import TradePlan
from src.trade.risk import entry_refusal
from src.trade.state_store import (ENTRY_PENDING, EXIT_PENDING, FLAT, OPEN, PositionState,
                                   load_state, save_state)

T0 = 1_800_000_000.0
PLAN = TradePlan("BTC", "BREAKOUT", "LONG", 100, 95, 110, 100, [])


class Exchange:
    """Raw SDK surface. What queries show can lag behind what really executed."""
    def __init__(self):
        self.now, self.px, self.szi = T0, 100.0, 0.0
        self.orders, self.fills, self.sent = {}, [], []
        self.visible_at, self.down, self.behaviour, self.fill_px = 0, set(), [], 100.5
        self.expires, self.cancels, self.equity = None, [], 10_000.0
        self.mode, self.spot = "default", []

    # Exchange side
    def set_expires_after(self, ms): self.expires = ms

    def _slippage_price(self, coin, is_buy, slippage, px):
        return float(f"{px * (1 + slippage if is_buy else 1 - slippage):.5g}")

    def _fill(self, rec, size):
        if rec["reduce_only"]:
            closable = max(0.0, -self.szi if rec["buy"] else self.szi)
            size = min(size, closable)
        self.szi += size if rec["buy"] else -size
        rec["status"] = "filled" if size == rec["sz"] else "canceled"
        if size:
            self.fills.append({"oid": rec["oid"], "sz": str(size), "coin": "BTC", "px": str(self.fill_px),
                               "tid": len(self.fills), "time": int(self.now * 1000),
                               "closedPnl": "0", "fee": "0"})

    def order(self, coin, buy, sz, px, kind, reduce_only=False, cloid=None):
        rec = dict(oid=len(self.sent), buy=buy, sz=sz, px=px, reduce_only=reduce_only,
                   status="open", stop="trigger" in kind, kind=kind, cloid=cloid.to_raw())
        self.sent.append(rec)
        how = 1 if rec["stop"] else (self.behaviour.pop(0) if self.behaviour else 1)
        if how == "reject" or (rec["stop"] and "stop" in self.down):
            return {"status": "ok", "response": {"data": {"statuses": [{"error": "no"}]}}}
        if how == "lost":
            raise TimeoutError
        self.orders[cloid.to_raw()] = rec
        if how == "late":                       # fills, but nothing shows it for 20 s
            self._fill(rec, sz)
            self.visible_at = self.now + 20
            raise TimeoutError
        if not rec["stop"]:
            self._fill(rec, sz * how)
        return {"status": "ok", "response": {"data": {"statuses": [{"resting": {}}]}}}

    def cancel(self, coin, oid):
        self.cancels.append(oid)
        self.sent[oid]["status"] = "canceled"

    # Info side
    def _check(self, name):
        if name in self.down:
            raise ConnectionError(name)

    def user_state(self, address):
        self._check("position")
        szi = self.szi if self.now >= self.visible_at else 0
        return {"assetPositions": [{"position": {"coin": "BTC", "szi": str(szi)}}] if szi else [],
                "marginSummary": {"accountValue": str(self.equity)}}

    def query_user_abstraction_state(self, address): return self.mode

    def spot_user_state(self, address): return {"balances": self.spot}

    def l2_snapshot(self, coin):
        self._check("book")
        return {"time": self.now * 1000, "levels": [[{"px": self.px}], [{"px": self.px}]]}

    def _info(self, r):
        return dict(coin="BTC", oid=r["oid"], origSz=str(r["sz"]), sz=str(r["sz"]), side="B" if r["buy"] else "A",
                    reduceOnly=r["reduce_only"], isTrigger=r["stop"],
                    triggerPx=str(r["kind"]["trigger"]["triggerPx"] if r["stop"] else 0.0))

    def _reply(self, rec):
        self._check("status")
        if rec is None or self.now < self.visible_at:
            return {"status": "unknownOid"}
        return {"status": "order", "order": {"order": {**self._info(rec), "cloid": rec["cloid"]},
                                             "status": rec["status"]}}

    def query_order_by_cloid(self, address, cloid): return self._reply(self.orders.get(cloid.to_raw()))

    def query_order_by_oid(self, address, oid): return self._reply(self.sent[oid])

    def frontend_open_orders(self, address):
        self._check("open_orders")
        return [self._info(r) for r in self.orders.values() if r["status"] == "open"]

    def user_fills_by_time(self, address, start):
        self._check("fills")
        rows = self.fills if self.now >= self.visible_at else []
        return [f for f in rows if f["time"] >= start][:2000]


class LiveTraderTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = str(self.dir / "state.json")
        self.x = Exchange()
        p = patch.object(hl_broker.time, "time", side_effect=lambda: self.x.now)
        p.start()
        self.addCleanup(p.stop)

    def trader(self, coin="BTC"):
        b = object.__new__(hl_broker.HyperliquidBroker)
        b.ex = b.info = self.x
        b.address = "0xabc"
        b._meta_ctx_for_coin = lambda c: (2, {})
        return LiveTrader(b, coin, self.path, LiveConfig(ENTRY_SLIPPAGE=0.0, DAILY_LOSS_LIMIT=0.01), clock=lambda: self.x.now)

    def steps(self, t, n=1):
        for _ in range(n):
            self.x.now += 1
            try:
                t.step()
            except Exception:
                pass            # the runner logs and polls again

    def opened(self):
        t = self.trader()
        t.enter(PLAN, 100, 1)
        self.steps(t)
        self.assertEqual(t.state.phase, OPEN)
        return t

    def entries(self): return [o for o in self.x.sent if not o["reduce_only"]]

    def stops(self): return [o for o in self.x.sent if o["stop"]]

    def test_shrink_replaces_oversize_only_after_verification(self):
        t = self.opened()
        old, = self.stops()
        self.x.now += 35
        self.x.szi = 0.3
        t.step()
        self.assertAlmostEqual(t.state.size, 0.3)
        self.assertFalse(t.stop_verified)
        self.assertEqual(old["status"], "open")
        self.assertEqual([o["sz"] for o in self.stops()], [1, 0.3])
        t.step()
        self.assertTrue(t.stop_verified)
        self.assertNotEqual(old["status"], "open")
        self.x.szi = 1.0
        t.step()
        self.assertAlmostEqual(t.state.excess, 0.7)
        self.assertAlmostEqual(self.stops()[-1]["sz"], 0.3)

    def test_exit_retries_do_not_extend_partial_entry_after_restart(self):
        self.x.behaviour = [0.3]
        t = self.opened()
        deadline = t.state.entry_deadline_ms
        self.x.px = 94
        self.x.behaviour = ["lost"] * 10
        self.steps(t, 52)
        self.assertGreater(t.state.exit_deadline_ms, deadline)
        self.assertEqual(t.state.entry_deadline_ms, deadline)
        self.assertTrue(t.state.entry_final)
        self.x.szi = 1
        t = self.trader()
        t.step()
        self.assertAlmostEqual(t.state.size, 0.3)
        self.assertAlmostEqual(t.state.excess, 0.7)
        self.assertTrue(all(o["sz"] <= 0.3 for o in self.x.sent if o["reduce_only"]))

    def test_foreign_position_after_confirmed_exit_of_partial_entry(self):
        self.x.behaviour = [0.3]
        t = self.opened()
        self.steps(t, 52)
        self.x.px = 94
        t.step()
        self.assertAlmostEqual(self.x.szi, 0)
        self.x.szi = 0.7
        t = self.trader()
        self.steps(t, 50)
        self.assertEqual(t.state.phase, FLAT)
        self.assertAlmostEqual(self.x.szi, 0.7)
        exits = [o["sz"] for o in self.x.sent if o["reduce_only"] and not o["stop"]]
        self.assertEqual(exits, [0.3])

    def test_expired_entry_cannot_grow_on_first_poll_after_downtime(self):
        self.x.behaviour = [0.3]
        self.opened()
        self.x.now += 52
        self.x.szi = 1.0
        t = self.trader()
        t.step()
        self.assertTrue(t.state.entry_final)
        self.assertAlmostEqual(t.state.size, 0.3)
        self.assertAlmostEqual(t.state.excess, 0.7)

    def test_legacy_exit_migration_freezes_claim(self):
        t = self.opened()
        self.x.behaviour = ["lost"]
        self.x.px = 94
        self.steps(t)
        path = Path(self.path)
        raw = json.loads(path.read_text())
        raw.pop("entry_deadline_ms")
        raw["order_deadline_ms"] = raw.pop("exit_deadline_ms")
        raw["entry_final"] = False
        path.write_text(json.dumps(raw))
        loaded = load_state(self.path)
        self.assertTrue(loaded.entry_final)
        self.assertEqual(loaded.exit_deadline_ms, raw["order_deadline_ms"])

    def test_live_requires_explicit_daily_budget(self):
        self.assertIsNone(LiveConfig().DAILY_LOSS_LIMIT)
        for limit in [None, 0, -1, 1, True, float('nan'), float('inf')]:
            self.assertIsNotNone(entry_refusal(1000, 0, 1, limit))
        self.assertIsNotNone(entry_refusal(1000, float('nan'), 1, .01))

    def test_full_cycle_with_resting_stop(self):
        t = self.opened()
        stop, = self.stops()
        self.assertEqual((stop["kind"]["trigger"]["triggerPx"], stop["sz"], stop["reduce_only"]), (95, 1, True))
        self.x.px = 94
        self.steps(t, 7)
        self.assertEqual((t.state.phase, self.x.szi, stop["status"]), (FLAT, 0, "canceled"))
        self.assertEqual(t.state.last_bar, int(T0 * 1000) // 900_000 * 900_000)

    def test_late_fill_is_recovered_without_second_entry(self):
        self.x.behaviour = ["late"]
        t = self.trader()
        t.enter(PLAN, 100, 1)
        self.steps(t, 15)
        self.assertEqual(t.state.phase, ENTRY_PENDING)
        self.steps(t, 10)
        self.assertEqual((t.state.phase, len(self.entries()), len(self.stops())), (OPEN, 1, 1))

    def test_lost_entry_is_flat_only_after_it_can_no_longer_execute(self):
        self.x.behaviour = ["lost"]
        t = self.trader()
        t.enter(PLAN, 100, 1)
        self.steps(t, 39)
        self.assertEqual(t.state.phase, ENTRY_PENDING)
        self.steps(t, 3)
        self.assertEqual(t.state.phase, FLAT)

    def test_crash_right_after_fill_is_recovered(self):
        with patch.object(LiveTrader, "step"):  # process dies right after sending
            self.trader().enter(PLAN, 100, 1)
        t = self.trader()
        self.steps(t)
        self.assertEqual((t.state.phase, t.state.sl_px, len(self.stops())), (OPEN, 95, 1))

    def test_no_order_if_intent_cannot_be_saved(self):
        t = self.trader()
        with patch.object(live_trader, "save_state", side_effect=OSError), self.assertRaises(OSError):
            t.enter(PLAN, 100, 1)
        self.assertEqual((self.x.sent, t.state.phase), ([], FLAT))

    def test_full_disk_after_entry_still_protects_and_closes(self):
        t = self.trader()
        with patch.object(LiveTrader, "step"):
            t.enter(PLAN, 100, 1)
        with patch.object(live_trader, "save_state", side_effect=OSError):
            self.steps(t)
            self.assertEqual(len(self.stops()), 1)
            self.x.px = 94
            self.steps(t, 7)
        self.assertEqual(self.x.szi, 0)

    def test_api_down_never_means_flat(self):
        self.x.down = {"position", "status", "book"}
        with self.assertRaises(ConnectionError):
            self.trader()
        self.x.down = set()
        t = self.trader()
        with patch.object(LiveTrader, "step"):
            t.enter(PLAN, 100, 1)
        self.x.down = {"position", "status", "book"}
        self.steps(t, 500)
        self.assertEqual((t.state.phase, len(self.entries())), (ENTRY_PENDING, 1))
        self.x.down = set()
        self.steps(t)
        self.assertEqual((t.state.phase, len(self.stops())), (OPEN, 1))

    def test_partial_exit_resizes_stop_while_retry_is_pending(self):
        t = self.opened()
        old, = self.stops()
        self.x.px, self.x.behaviour = 94, [0.4, "lost"]
        self.steps(t)
        t.step()
        self.assertAlmostEqual(t.state.size, 0.6)
        self.assertAlmostEqual(self.stops()[-1]["sz"], 0.6)
        self.assertEqual(old["status"], "open")
        t.step()
        self.assertTrue(t.stop_verified)
        self.assertNotEqual(old["status"], "open")

    def test_partial_exit_finishes_after_restart_without_candles(self):
        t = self.opened()
        self.x.px, self.x.behaviour = 94, [0.4, 0]
        self.steps(t)
        self.assertEqual(t.state.phase, EXIT_PENDING)
        self.x.px = 100
        t = self.trader()
        with patch.object(live_runner, "get_ohlc", side_effect=RuntimeError):
            self.steps(t, 60)
        self.assertEqual((t.state.phase, self.x.szi), (FLAT, 0))

    def test_partial_entry_uses_real_size(self):
        self.x.behaviour = [0.5]
        self.assertEqual((self.opened().state.size, self.stops()[0]["sz"]), (0.5, 0.5))

    def test_rejected_stop_closes_the_position(self):
        self.x.down = {"stop"}
        t = self.trader()
        t.enter(PLAN, 100, 1)
        self.steps(t, 7)
        self.assertEqual((t.state.phase, self.x.szi), (FLAT, 0))

    def test_cancelled_stop_is_replaced(self):
        t = self.opened()
        self.stops()[0]["status"] = "canceled"
        self.steps(t, 2)
        self.assertEqual((len(self.stops()), self.stops()[1]["status"], t.state.phase), (2, "open", OPEN))

    def test_exchange_stop_fired_while_offline(self):
        t = self.opened()
        self.x._fill(self.stops()[0], 1)
        self.x.now += 60
        t = self.trader()
        self.steps(t, 6)
        self.assertEqual((t.state.phase, len(self.entries())), (FLAT, 1))

    def test_only_own_size_is_closed(self):
        t = self.opened()
        self.x.szi += 2                        # added by hand
        self.x.px = 111
        self.steps(t, 7)
        self.assertEqual((t.state.phase, self.x.szi), (FLAT, 2))

    # ---- daily loss limit
    def lose(self, usd, fee=0.0, at=T0, tid=-1):
        self.x.fills.append(dict(oid=-1, sz="1", px="1", coin="ETH", tid=tid, time=int(at * 1000),
                                 closedPnl=str(-usd), fee=str(fee)))

    def test_daily_limit_blocks_until_next_utc_day(self):
        midnight = T0 // 86400 * 86400
        self.x.equity = 990.0
        self.lose(500, at=midnight - 1)         # yesterday does not count
        self.lose(9, fee=1, tid=-2)             # 10 of 1000: the whole 1 %
        t = self.trader()
        t.enter(PLAN, 100, 1)
        self.assertEqual((t.state.phase, t.state.last_bar, self.x.sent), (FLAT, 1, []))
        t = self.trader()                       # a restart does not reset it
        t.enter(PLAN, 100, 2)
        self.assertEqual(self.x.sent, [])
        self.x.now = midnight + 86400
        t.enter(PLAN, 100, 3)
        self.assertEqual(t.state.phase, OPEN)

    def test_trade_must_fit_the_rest_of_the_daily_limit(self):
        for lost, sent in ((4.8, 2), (5.0, 0)):  # stop costs 5.09 of a 10 USD limit
            with self.subTest(lost):
                self.x = Exchange()
                Path(self.path).unlink(missing_ok=True)
                self.x.equity = 1000 - lost
                self.lose(lost)
                self.trader().enter(PLAN, 100, 1)
                self.assertEqual(len(self.x.sent), sent)

    def test_limit_is_a_share_of_the_equity_at_the_start_of_the_day(self):
        self.assertIsNone(entry_refusal(990.05, -9.95, 0.04, 0.01))         # 1 % of 1000, not of 990
        self.assertIn("reached", entry_refusal(990.0, -10.0, 0.0, 0.01))
        self.assertIsNotNone(entry_refusal(1010.0, 10.0, 10.01, 0.01))      # profit adds no budget

    def test_unified_account_uses_the_spot_usdc_balance(self):
        self.x.equity, self.x.mode = 0.0, "unifiedAccount"
        self.x.spot = [{"coin": "HYPE", "total": "5000"}, {"coin": "USDC", "total": "999.0"}]
        t = self.trader()
        self.assertEqual(t.broker.equity(), 999.0)
        t.enter(PLAN, 100, 1)
        self.assertEqual(t.state.phase, OPEN)

    def test_unknown_account_mode_blocks_entry(self):
        self.x.mode = "portfolioMargin"
        with self.assertRaises(RuntimeError):
            self.trader().enter(PLAN, 100, 1)
        self.assertEqual(self.x.sent, [])

    def test_limit_fails_closed(self):
        self.x.equity = 0.0
        self.trader().enter(PLAN, 100, 1)
        self.x.down = {"fills"}
        with self.assertRaises(ConnectionError):
            self.trader().enter(PLAN, 100, 1)
        self.assertEqual(self.x.sent, [])

    # ---- third review
    def partial_then_full(self):
        """The entry really filled 1.0, but the first answers show 0.3."""
        t = self.pending()
        rec = self.x.sent[0]
        rec["status"], self.x.szi = "canceled", 0.3
        self.x.fills[0]["sz"] = "0.3"
        self.steps(t)
        self.assertEqual((t.state.size, self.stops()[0]["sz"]), (0.3, 0.3))
        rec["status"], self.x.szi = "filled", 1.0
        self.x.fills[0]["sz"] = "1.0"
        return t

    def test_late_part_of_entry_fill_is_ours_and_protected(self):
        t = self.partial_then_full()
        self.steps(t)
        self.assertEqual((t.state.size, t.state.excess, self.stops()[-1]["sz"]), (1.0, 0.0, 1.0))
        self.steps(t, 2)
        self.assertEqual([s["status"] for s in self.stops()], ["canceled", "open"])
        self.x.px = 94
        self.steps(t, 7)
        self.assertEqual((t.state.phase, self.x.szi), (FLAT, 0))

    def test_late_fill_during_exit_is_closed_too(self):
        t = self.partial_then_full()
        self.x.px = 94
        t._begin_exit("TEST")
        self.steps(t, 7)
        self.assertEqual((t.state.phase, self.x.szi), (FLAT, 0))

    def test_late_fill_after_restart_is_ours(self):
        self.partial_then_full()
        t = self.trader()
        self.steps(t)
        self.assertEqual((t.state.size, t.state.excess), (1.0, 0.0))

    def test_size_above_request_or_after_the_window_is_foreign(self):
        t = self.partial_then_full()
        self.x.szi = 1.5
        self.steps(t)
        self.assertEqual((t.state.size, t.state.excess), (1.0, 0.5))
        self.x = Exchange()
        Path(self.path).unlink()
        self.x.behaviour = [0.5]
        t = self.opened()
        self.steps(t, 45)
        self.x.szi = 0.8
        self.steps(t)
        self.assertEqual((t.state.size, round(t.state.excess, 6)), (0.5, 0.3))

    def test_old_stop_survives_until_replacement_is_verified(self):
        t = self.opened()
        self.steps(t)
        self.stops()[0]["sz"] = 0.5             # needs replacing

        def timeout(*a, **k):                   # accepted or not? nobody knows
            self.x.sent.append(dict(oid=len(self.x.sent), stop=True, reduce_only=True, buy=False, sz=1,
                                    status="lost", kind=a[4], cloid=k["cloid"].to_raw()))
            raise TimeoutError
        with patch.object(self.x, "order", side_effect=timeout):
            self.steps(t, 30)
        self.assertEqual((self.stops()[0]["status"], self.x.cancels), ("open", []))
        self.steps(t, 15)
        self.assertEqual([s["status"] for s in self.stops()], ["canceled", "lost", "open"])
        self.assertEqual(t.state.phase, OPEN)

    def test_old_stop_survives_rejected_replacement(self):
        t = self.opened()
        self.stops()[0]["sz"] = 0.5
        self.x.down, self.x.behaviour = {"stop"}, [0]
        self.steps(t)
        self.assertEqual((t.state.phase, self.stops()[0]["status"]), (EXIT_PENDING, "open"))

    def test_unknown_exit_is_retried_within_a_fixed_time(self):
        for excess, limit in ((0, 14), (2, 42)):
            with self.subTest(excess=excess):
                self.x = Exchange()
                Path(self.path).unlink(missing_ok=True)
                t = self.opened()
                self.x.szi += excess
                self.steps(t)
                self.x.px, self.x.behaviour = 94, ["lost"]
                self.steps(t)
                exits = lambda: [o for o in self.x.sent if o["reduce_only"] and not o["stop"]]
                self.steps(t, 5)
                self.assertEqual((len(exits()), self.stops()[0]["status"]), (1, "open"))
                self.steps(t, limit - 5)
                self.assertEqual((len(exits()), self.x.szi), (2, excess))
                self.steps(t, 5)
                self.assertEqual((t.state.phase, self.x.szi), (FLAT, excess))

    def test_unknown_exit_that_partly_filled_closes_only_the_rest(self):
        t = self.opened()
        self.x.px, self.x.behaviour = 94, [0.4]
        with patch.object(self.x, "query_order_by_cloid", side_effect=ConnectionError):
            self.steps(t, 14)
        exits = [o["sz"] for o in self.x.sent if o["reduce_only"] and not o["stop"]]
        self.assertEqual(exits, [1.0, 0.6])
        self.steps(t, 7)
        self.assertEqual((t.state.phase, self.x.szi), (FLAT, 0))

    # ---- second review
    def pending(self):
        t = self.trader()
        with patch.object(LiveTrader, "step"):
            t.enter(PLAN, 100, 1)
        return t

    def test_unknown_order_with_visible_position(self):
        t = self.pending()
        with patch.object(self.x, "query_order_by_cloid", return_value={"status": "unknownOid"}):
            self.steps(t)
            self.assertEqual((t.state.phase, len(self.stops())), (OPEN, 1))

    def test_order_status_down_after_entry_fill(self):
        t = self.pending()
        self.x.down = {"status", "open_orders"}
        self.steps(t)
        self.assertEqual((t.state.phase, len(self.stops())), (OPEN, 1))
        self.x.px = 94                          # the local check still works too
        self.steps(t)
        self.assertEqual(self.x.szi, 0)

    def test_position_down_after_entry_fill(self):
        t = self.pending()
        self.x.down = {"position"}
        self.steps(t)
        self.assertEqual((t.state.phase, len(self.stops())), (OPEN, 1))

    def test_refused_entry_never_adopts_a_foreign_position(self):
        t = self.pending()
        self.x.sent[0]["status"], self.x.fills = "iocCancelRejected", []
        with self.assertRaises(SystemExit):
            t.step()
        self.assertEqual((t.state.phase, self.stops()), (FLAT, []))

    def test_unknown_order_with_a_fill_is_not_flat(self):
        t = self.pending()
        self.x.szi = 0                          # position query lags or trade already ended
        with patch.object(self.x, "query_order_by_cloid", return_value={"status": "unknownOid"}):
            self.steps(t, 100)
        self.assertEqual(t.state.phase, ENTRY_PENDING)

    def test_disk_failure_then_restart_with_existing_stop(self):
        t = self.pending()
        with patch.object(live_trader, "save_state", side_effect=OSError):
            self.steps(t)
        self.assertEqual(load_state(self.path).phase, ENTRY_PENDING)
        t = self.trader()                       # stop id was never saved
        self.steps(t, 3)
        self.assertEqual((t.state.phase, len(self.stops())), (OPEN, 1))
        self.assertEqual(t.state.stop_cloid, self.stops()[0]["cloid"])

    def test_failed_save_is_retried(self):
        t = self.pending()
        with patch.object(live_trader, "save_state", side_effect=OSError):
            self.steps(t)
        self.steps(t)
        self.assertEqual(load_state(self.path).stop_cloid, self.stops()[0]["cloid"])

    def test_restart_with_orphan_protective_stop(self):
        t = self.opened()
        self.x.szi = 0                          # trade ended, state lost, stop left behind
        Path(self.path).unlink()
        t = self.trader()
        with self.assertRaises(RuntimeError):
            t.enter(PLAN, 100, 2)
        self.assertEqual((self.stops()[0]["status"], len(self.entries())), ("canceled", 1))
        t.enter(PLAN, 100, 2)
        self.assertEqual(len(self.entries()), 2)

    def test_foreign_stop_blocks_entry_and_is_not_cancelled(self):
        self.opened()
        self.x.szi = 0
        self.stops()[0]["cloid"] = None
        Path(self.path).unlink()
        with self.assertRaises(RuntimeError):
            self.trader().enter(PLAN, 100, 2)
        self.assertEqual((self.x.cancels, len(self.entries())), ([], 1))

    def test_unknown_stop_still_resting_on_exchange(self):
        t = self.opened()
        real = self.x.query_order_by_cloid
        with patch.object(self.x, "query_order_by_cloid", return_value={"status": "unknownOid"}):
            self.steps(t, 60)
        self.assertEqual((t.state.phase, len(self.stops())), (OPEN, 1))
        self.x.px = 94
        with patch.object(self.x, "query_order_by_cloid", side_effect=lambda a, c: (
                {"status": "unknownOid"} if c.to_raw() == self.stops()[0]["cloid"] else real(a, c))):
            self.steps(t, 8)
        self.assertEqual((t.state.phase, self.stops()[0]["status"]), (FLAT, "canceled"))

    def test_stop_status_api_permanent_failure(self):
        t = self.opened()
        self.x.down = {"status"}
        self.steps(t, 115)
        self.assertEqual((t.state.phase, self.x.szi), (OPEN, 1))
        self.steps(t, 10)
        self.assertEqual((t.state.phase, self.x.szi), (EXIT_PENDING, 0))

    def test_wrong_stop_is_replaced(self):
        for field, value in (("sz", 0.5), ("reduce_only", False), ("buy", True)):
            with self.subTest(field):
                self.x = Exchange()
                Path(self.path).unlink(missing_ok=True)
                t = self.opened()
                self.stops()[0][field] = value
                self.steps(t, 3)
                self.assertEqual([s["status"] for s in self.stops()], ["canceled", "open"])

    def test_exit_fill_but_exchange_position_remains(self):
        t = self.opened()
        self.x.px = 94
        self.steps(t)
        self.x.szi = 0.3                        # exchange disagrees with the reported fill
        self.steps(t, 20)
        self.assertEqual((t.state.phase, self.stops()[0]["status"]), (EXIT_PENDING, "open"))
        self.steps(t, 40)
        self.assertEqual((t.state.phase, self.x.szi), (FLAT, 0))

    def test_lagging_zero_position_does_not_end_the_exit(self):
        t = self.opened()
        self.x.px, self.x.behaviour = 94, [0]
        with patch.object(self.x, "user_state", return_value={"assetPositions": []}):
            self.steps(t, 10)
        self.assertEqual((t.state.phase, self.stops()[0]["status"]), (EXIT_PENDING, "open"))

    def test_not_flat_while_a_second_stop_of_ours_rests(self):
        t = self.opened()
        t.broker.send_stop("BTC", False, 1, 95, 0.01, live_trader.new_cloid(), 0)
        self.stops()[0]["status"] = "canceled"
        self.x.px = 111
        t._begin_exit("TEST")
        with patch.object(self.x, "cancel"):    # cancel does not take effect
            self.steps(t, 10)
        self.assertEqual(t.state.phase, EXIT_PENDING)
        self.steps(t, 3)
        self.assertEqual((t.state.phase, self.stops()[1]["status"]), (FLAT, "canceled"))

    def test_partial_fill_history_pagination(self):
        old = [{"oid": -1, "sz": "1", "px": "1", "coin": "BTC", "tid": -1 - n, "time": int(T0 * 1000) - 5000 + n,
                "closedPnl": "0", "fee": "0"}
               for n in range(4500)]
        self.x.fills, self.x.behaviour = old, [0.5]
        with patch.object(self.x, "_fill", side_effect=self.x._fill):
            t = self.pending()
        self.steps(t)
        self.assertEqual(t.state.size, 0.5)
        self.assertEqual(t.broker.outcome("BTC", t.state.entry_cloid, int(T0 * 1000), False), (0.5, False))

    def test_position_size_never_exceeds_max_notional(self):
        b = self.trader().broker
        b._meta_ctx_for_coin = lambda c: (5, {})
        for px in (87653.5, 100_001, 64_123.7):
            size = b.size_for("BTC", 100, px * 1.01)
            self.assertLessEqual(size * px * 1.01, 100)
            self.assertGreater(size * px, 97)

    def test_actual_entry_price_after_slippage(self):
        self.assertEqual(self.opened().state.entry_px, 100.5)

    def test_short_with_equal_stop_and_target_is_invalid(self):
        s = self.opened().state
        s.side, s.sl_px, s.tp_px = "SHORT", 100, 100
        with self.assertRaises(ValueError):
            s.validate()

    def test_alert_reaches_telegram_once_without_leaking_token(self):
        env = {"TELEGRAM_BOT_TOKEN": "SECRET", "TELEGRAM_CHAT_ID": "1"}
        out = io.StringIO()
        with patch.dict(os.environ, env), redirect_stdout(out), patch.dict(alerts._last, clear=True), \
                patch.object(alerts.requests, "post", side_effect=requests.ConnectionError("SECRET")) as post:
            alerts.alert("x")
            alerts.alert("x")
        post.assert_called_once()
        self.assertNotIn("SECRET", out.getvalue())

    def test_startup_refusals(self):
        self.x.szi = 1
        with self.assertRaises(SystemExit):
            self.trader()                      # position nobody recorded
        self.x.szi = 0
        self.opened()
        with self.assertRaises(SystemExit):
            self.trader(coin="ETH")
        self.x.szi = -1
        with self.assertRaises(SystemExit):
            self.trader()

    def test_account_identity(self):
        b = object.__new__(hl_broker.HyperliquidBroker)
        b.wallet = SimpleNamespace(address="0xAgent")
        b.info = SimpleNamespace(user_role=lambda a: {"role": "agent", "data": {"user": "0xMaster"}})
        self.assertEqual(b._trading_account("0xmaster"), "0xMaster")
        with self.assertRaises(SystemExit):
            b._trading_account("0xAgent")
        b.info = SimpleNamespace(user_role=lambda a: {"role": "missing"})
        with self.assertRaises(SystemExit):
            b._trading_account("0xAgent")

    def test_second_runner_is_refused(self):
        code = ("import sys; from pathlib import Path; from src.trade.runner_lock import acquire; "
                "h = acquire('0xabc', 'BTC', Path(sys.argv[1]))")
        run = lambda: subprocess.run([sys.executable, "-c", code, str(self.dir)], capture_output=True).returncode
        held = runner_lock.acquire("0xABC", "BTC", self.dir)
        self.assertNotEqual(run(), 0)
        held.close()
        self.assertEqual(run(), 0)

    def test_invalid_state_is_refused(self):
        self.opened()
        good = json.loads(Path(self.path).read_text())
        for bad in ({"size": True}, {"sl_px": 0}, {"sl_px": 120}, {"phase": "false"}, {"size": float("nan")},
                    {"extra": 1}):
            Path(self.path).write_text(json.dumps({**good, **bad}))
            with self.subTest(bad), self.assertRaises(RuntimeError):
                load_state(self.path)
        Path(self.path).write_text('{"pha')
        with self.assertRaises(RuntimeError):
            load_state(self.path)

    def test_same_candle_not_replayed_after_restart(self):
        bar = int(T0 * 1000) // 900_000 * 900_000
        self.trader().mark_bar(bar)
        with patch.object(live_runner, "get_ohlc") as candles, \
                patch.object(live_runner.time, "time", return_value=T0):
            self.assertIsNone(live_runner._flat_poll(LiveConfig(), self.trader().state.last_bar))
        candles.assert_not_called()

    def test_paper_mode_leaves_live_state_alone(self):
        save_state(PositionState(last_bar=5), self.path)
        before = Path(self.path).read_bytes()
        with patch.object(live_runner, "LOGS", self.dir), \
                patch.object(live_runner, "HyperliquidBroker") as live, \
                patch.object(live_runner, "_flat_poll", return_value=(1, PLAN)), \
                patch.object(live_runner.time, "sleep", side_effect=KeyboardInterrupt), \
                self.assertRaises(KeyboardInterrupt):
            live_runner.main()
        live.assert_not_called()
        self.assertEqual(Path(self.path).read_bytes(), before)

    def test_old_format_open_position_blocks_start(self):
        old = self.dir / "old.json"
        old.write_text('{"in_position": true}')
        with self.assertRaises(SystemExit):
            live_runner._refuse_old_state(old)
        old.write_text('{"in_position": false}')
        live_runner._refuse_old_state(old)

    def test_prices_are_valid_ticks(self):
        self.x.px = 87653.5
        b = self.trader().broker
        self.x.behaviour = ["reject"]
        b.send_ioc("BTC", False, 1, 87653.5, 0.001, True, live_trader.new_cloid(), 0)
        self.assertEqual(self.x.sent[0]["px"], 87566)


if __name__ == "__main__":
    unittest.main()
