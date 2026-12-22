# src/live_runner.py
from __future__ import annotations

import json
import time
from pathlib import Path

from src.network import IS_TESTNET, NETWORK
from src.trade.config_live import LiveConfig
from src.market_data import SIGNAL_MAX_AGE_MS, closed_15m, get_ohlc, resolve_coin_for_hyperliquid
from src.trade.live_trader import BAR_MS, LiveTrader
from src.trade.alerts import alert
from src.trade.runner_lock import acquire
from src.trade.watchdog import heartbeat

from src.broker.paper_broker import PaperBroker
from src.broker.hl_broker import HyperliquidBroker

from src.trade.aux_derivatives import enrich
from src.trade.derivatives_hl import fetch_meta_and_ctx, extract_derivatives_for_coin
from src.trade.permission_layer import permission_layer
from src.trade.execution_engine import build_plan

from src.trade.indicators import atr_wilder
from src.trade.regime import compute_atr_ratio_regime
from src.trade.bias_adapter import get_htf_bias
from src.trade.triggers import rejection_candle, breakout_trigger, touched_level, range_high_low


def _compute_plan(cfg: LiveConfig, bar: int):
    """Plan from the candle that closed when `bar` opened."""
    candles_15m = closed_15m(get_ohlc(cfg.symbol, "15m", limit=321, validate_coin=True), bar)
    last_candle_15m = candles_15m[-1]
    last_close_15m = float(last_candle_15m["c"])
    atr_15m = atr_wilder(candles_15m, length=14)

    reg = compute_atr_ratio_regime(candles_15m)
    regime = reg["regime"]
    ratio = reg.get("ratio")

    candles_4h = get_ohlc(cfg.symbol, "4h", limit=260, validate_coin=True)
    htf_hi, htf_lo = range_high_low(candles_4h, lookback=64)

    bias, bias_dbg = get_htf_bias(cfg.symbol, tf="4h", limit=220, kijun_len=cfg.KIJUN_LEN_4H)

    kijun_level = None
    kijun_slope = None
    htf_close = None
    if isinstance(bias_dbg, dict):
        try: kijun_level = float(bias_dbg.get("kijun_now"))
        except Exception: kijun_level = None
        try: kijun_slope = float(bias_dbg.get("kijun_slope"))
        except Exception: kijun_slope = None
        try: htf_close = float(bias_dbg.get("close"))
        except Exception: htf_close = None

    # Option B (safe defaults)
    allow_flat = getattr(cfg, "ALLOW_FLAT_KIJUN_BIAS", False)
    min_ratio_flat = getattr(cfg, "MIN_RATIO_FOR_FLAT_BIAS", 0.85)
    if allow_flat and bias == "NEUTRAL":
        if (kijun_slope == 0.0) and (kijun_level is not None) and (htf_close is not None):
            if (regime != "COMPRESSION") and (ratio is not None) and (float(ratio) >= float(min_ratio_flat)):
                if htf_close > kijun_level:
                    bias = "BULL"
                elif htf_close < kijun_level:
                    bias = "BEAR"

    meta_and_ctx = fetch_meta_and_ctx()
    coin = resolve_coin_for_hyperliquid(cfg.symbol)
    deriv = extract_derivatives_for_coin(meta_and_ctx, coin)
    enrich(coin, deriv)
    perm = permission_layer(deriv, regime)

    direction = "LONG" if bias == "BULL" else ("SHORT" if bias == "BEAR" else "NONE")

    tol = 0.25 * atr_15m
    levels = []
    if kijun_level is not None:
        levels.append(("kijun", kijun_level))
    if direction == "LONG":
        levels.append(("htf_lo", htf_lo))
    elif direction == "SHORT":
        levels.append(("htf_hi", htf_hi))

    touch_ok = False
    touched_name = None
    for name, lvl in levels:
        if touched_level(last_close_15m, float(lvl), tol):
            touch_ok = True
            touched_name = name
            break

    reject_ok = False
    if direction in ("LONG", "SHORT"):
        reject_ok = rejection_candle(last_candle_15m, direction=direction, wick_ratio=0.55)

    br = breakout_trigger(candles_15m, lookback=64)
    breakout_triggered = (br == "UP" and bias == "BULL") or (br == "DOWN" and bias == "BEAR")
    cvd_ok = True

    print(f"DBG | close15={last_close_15m:.2f} atr15={atr_15m:.4f} regime={regime} ratio={ratio} bias={bias} dir={direction}")
    print(f"DBG | perm_reasons={perm.get('reasons')}")
    print(f"DBG | kijun={kijun_level} slope={kijun_slope} htf_close={htf_close}")
    print(f"DBG | htf_hi={htf_hi:.2f} htf_lo={htf_lo:.2f} tol={tol:.2f}")
    print(f"DBG | levels={[(n, round(float(v),2)) for n,v in levels]} touched={touched_name} touch_ok={touch_ok} reject_ok={reject_ok}")
    print(f"DBG | breakout={br} breakout_ok={breakout_triggered}")

    if regime in ("RANGE", "TRANSITION"):
        if not (touch_ok and reject_ok):
            print("HOLD | Reactional trigger not satisfied (touch+rejection)")
            return None, last_close_15m, coin

    plan = build_plan(
        cfg=cfg,
        perm=perm,
        bias=bias,
        last_close_15m=last_close_15m,
        atr_15m=atr_15m,
        breakout_triggered=breakout_triggered,
        cvd_ok=cvd_ok,
    )

    if plan is None:
        print("HOLD | No plan (permission/bias/mode failed)")
        return None, last_close_15m, coin

    return plan, last_close_15m, coin


LOGS = Path(__file__).resolve().parents[1] / "logs"


def _refuse_old_state(path):
    """The previous version kept its position in logs/state.json."""
    if path.exists():
        try:
            in_position = json.loads(path.read_text(encoding="utf-8")).get("in_position")
        except (OSError, ValueError, AttributeError):
            in_position = "unreadable"
        if in_position is not False:
            raise SystemExit(f"STOP | {path} may describe an open position; check the exchange, then remove it")


def _flat_poll(cfg, last_bar):
    """(bar, plan) for a candle not seen yet, else None."""
    if last_bar is not None and int(time.time() * 1000) // BAR_MS * BAR_MS <= last_bar:
        return None
    ts = int(get_ohlc(cfg.symbol, "15m", limit=2, validate_coin=True)[-1]["t"])
    if last_bar is not None and ts <= last_bar:
        return None
    print(f"NEW 15m candle detected | ts={ts}")
    if int(time.time() * 1000) - ts > SIGNAL_MAX_AGE_MS:
        print("SIGNAL_SKIPPED | candle closed too long ago; waiting for the next one")
        return ts, None
    return ts, _compute_plan(cfg, ts)[0]


def run_paper(cfg):
    """Print plans only. Never reads or writes live state; use live_runner_dev for paper P&L."""
    last_bar = None
    while True:
        try:
            found = _flat_poll(cfg, last_bar)
            if found:
                last_bar, plan = found
                if plan is not None:
                    PaperBroker().execute(plan, cfg)
        except Exception as exc:
            print(f"POLL_RETRY error={type(exc).__name__}: {exc}", flush=True)
            time.sleep(4)
        time.sleep(1)


def open_trader(cfg):
    """(trader, lock) for the current network. The lock must be held until the process ends."""
    from src.network import require_network
    from src.trade.risk import valid_limit
    require_network()
    if not IS_TESTNET:
        raise SystemExit("STOP | live trading disabled")
    if not valid_limit(cfg.DAILY_LOSS_LIMIT):
        raise SystemExit("STOP | explicit daily loss limit required")
    broker = HyperliquidBroker()
    coin = resolve_coin_for_hyperliquid(cfg.symbol)
    lock = acquire(broker.address, f"testnet-{coin}" if IS_TESTNET else coin)
    root = LOGS / ("testnet" if IS_TESTNET else "live")
    return LiveTrader(broker, coin, str(root / broker.address.lower() / coin / "state.json"), cfg), lock


def run_live(cfg, on_start=None):
    trader, lock = open_trader(cfg)
    try:
        if on_start:
            on_start(trader)
        while True:
            heartbeat()  # a frozen loop is restarted by systemd
            try:
                if trader.busy:
                    trader.step()  # needs no candles
                else:
                    found = _flat_poll(cfg, trader.state.last_bar)
                    if found and found[1] is None:
                        trader.mark_bar(found[0])
                    elif found:
                        notional = min(max(float(found[1].notional_usd), cfg.MIN_NOTIONAL_USD),
                                       cfg.MAX_NOTIONAL_USD)
                        trader.enter(found[1], notional, found[0])
            except Exception as exc:
                report = alert if trader.busy else print
                report(f"POLL_RETRY phase={trader.state.phase} error={type(exc).__name__}")
                if not trader.busy:
                    time.sleep(4)
            time.sleep(1)
    finally:
        lock.close()


def main():
    cfg = LiveConfig()
    print("LIVE_RUNNER: started | network=%s SAFE_MODE=%s ENABLE_LIVE=%s" % (NETWORK, cfg.SAFE_MODE, cfg.ENABLE_LIVE))
    if cfg.SAFE_MODE or not cfg.ENABLE_LIVE:
        run_paper(cfg)
    else:
        try:
            from dataclasses import replace
            from src.trade.risk import configured_limit
            run_live(replace(cfg, DAILY_LOSS_LIMIT=configured_limit(IS_TESTNET)))
        except SystemExit as exc:
            alert(str(exc))
            raise


if __name__ == "__main__":
    main()
