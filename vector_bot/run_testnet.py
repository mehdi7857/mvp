"""Hyperliquid TESTNET only. This file can never reach mainnet.

python -m run_testnet check   read-only: account, position, trigger orders, price
python -m run_testnet smoke   one small trade: entry, stop on the exchange, exit, clean-up
python -m run_testnet run     the real strategy loop, with testnet money
"""
import argparse
import os
import time
from unittest.mock import patch
from dataclasses import replace

os.environ["VECTOR_NETWORK"] = "testnet"  # before any src import

import requests  # noqa: E402

from src import live_runner, network  # noqa: E402
from src.trade.config_live import LiveConfig  # noqa: E402
from src.trade.plan_types import TradePlan  # noqa: E402
from src.trade.risk import day_start, configured_limit  # noqa: E402
from src.trade.state_store import OPEN  # noqa: E402

if not network.IS_TESTNET:
    raise SystemExit("STOP | src.network was loaded for mainnet")


def show(trader):
    b, coin = trader.broker, trader.coin
    print(f"account={b.address} phase={trader.state.phase} position={b.position(coin)} mid={b.mid(coin)} "
          f"equity={b.equity()} realized_today={b.realized_pnl(day_start(trader._now())):.4f} "
          f"trigger_orders={[(o['oid'], o['triggerPx'], o['sz'], o['cloid']) for o in b.trigger_orders(coin)]}")


def wait(trader, done, seconds) -> bool:
    end = time.monotonic() + seconds
    while not done():
        if time.monotonic() > end:
            return False
        try:
            trader.step()
        except Exception as exc:
            print(f"RETRY error={type(exc).__name__}: {exc}", flush=True)
        time.sleep(1)
    return True


def smoke(trader, notional, hold, outage=0):
    """Kill it at any point and run it again: it must pick the same trade up and close it."""
    if trader.busy:
        print(f"RESUME | saved trade in phase {trader.state.phase}")
    else:
        mid = trader.broker.mid(trader.coin)
        trader.enter(TradePlan(trader.coin, "SMOKE", "LONG", mid, mid * 0.97, mid * 1.05, notional, []),
                     notional, None)
        if not trader.busy:
            raise SystemExit("SMOKE_FAIL | entry skipped or rejected; the smoke trade needs about 70 USD of testnet equity")
    protected = wait(trader, lambda: not trader.busy or (trader.state.phase == OPEN and trader.stop_verified), 90)
    if trader.state.phase == OPEN:
        show(trader)
        if protected:
            print(f"SMOKE | stop verified on the exchange; closing in {hold}s", flush=True)
            if outage:
                print(f"OUTAGE_START | this process has no network for {outage}s", flush=True)
                with patch.object(requests.Session, "request", side_effect=requests.ConnectionError("simulated outage")):
                    wait(trader, lambda: trader.state.phase != OPEN, outage)
                print("OUTAGE_END", flush=True)
            wait(trader, lambda: trader.state.phase != OPEN, hold)
        if trader.state.phase == OPEN:
            trader._begin_exit("SMOKE_TEST")
    closed = wait(trader, lambda: not trader.busy, 180)
    show(trader)
    if not (protected and closed):
        raise SystemExit("SMOKE_FAIL | see the log; run smoke again to resume and close the trade")
    if trader.broker.position(trader.coin) or trader._our_stops():
        raise SystemExit("SMOKE_FAIL | something is left on the exchange")
    print("SMOKE_DONE | flat, no stop left. PASS only if the log shows ENTRY_FILLED and 'stop verified'")


def main():
    parser = argparse.ArgumentParser(description="Hyperliquid testnet runner")
    parser.add_argument("mode", choices=("check", "smoke", "run"))
    parser.add_argument("--notional", type=float, default=20.0, help="smoke size in testnet USD")
    parser.add_argument("--hold", type=int, default=20, help="seconds to keep the smoke trade open")
    parser.add_argument("--outage", type=int, default=0, help="smoke only: simulate a network loss, in seconds")
    args = parser.parse_args()
    cfg = replace(LiveConfig(), DAILY_LOSS_LIMIT=configured_limit(True), RISK_PCT=0.0025)
    if not cfg.MIN_NOTIONAL_USD <= args.notional <= cfg.MAX_NOTIONAL_USD:
        raise SystemExit(f"STOP | --notional must be {cfg.MIN_NOTIONAL_USD}-{cfg.MAX_NOTIONAL_USD}")
    print(f"TESTNET | {network.API_URL} mode={args.mode}")
    if args.mode == "run":
        return live_runner.run_live(cfg, on_start=lambda trader: (show(trader), print("RUNNING | testnet strategy loop")))
    trader, lock = live_runner.open_trader(cfg)
    try:
        show(trader)
        if args.mode == "smoke":
            smoke(trader, args.notional, args.hold, args.outage)
    finally:
        lock.close()


if __name__ == "__main__":
    main()
