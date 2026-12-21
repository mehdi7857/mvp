# src/live_runner.py
from __future__ import annotations

import argparse
import os
import time

from src.trade.config_live import LiveConfig
from src.market_data import SIGNAL_MAX_AGE_MS, closed_15m, get_ohlc, resolve_coin_for_hyperliquid
from src.trade.journal import append_event
from src.broker.simulator import PaperLedger
import math

from src.network import IS_TESTNET

from src.trade.aux_derivatives import enrich
from src.trade.derivatives_hl import fetch_meta_and_ctx, extract_derivatives_for_coin
from src.trade.permission_layer import permission_layer
from src.trade.execution_engine import build_plan

from src.trade.indicators import atr_wilder
from src.trade.regime import compute_atr_ratio_regime
from src.trade.bias_adapter import get_htf_bias
from src.trade.triggers import rejection_candle, breakout_trigger, touched_level, range_high_low

if IS_TESTNET:
    raise SystemExit("STOP | paper results use mainnet prices; unset VECTOR_NETWORK")

STATE_PATH = os.path.join("logs", "state_dev.json")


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


def main():
    parser = argparse.ArgumentParser(description="Live runner dev (safe)")
    parser.add_argument("--state-path", default=STATE_PATH, help="State file path for dev runner")
    args = parser.parse_args()
    state_path = args.state_path
    cfg = LiveConfig()
    cfg = cfg.__class__(**{**cfg.__dict__, "SAFE_MODE": True, "ENABLE_LIVE": False})
    print(f"LIVE_RUNNER_DEV: started | SAFE_MODE=True ENABLE_LIVE=False | state={state_path}")

    paper = PaperLedger(state_path, "logs/trade_journal.jsonl", "vector", cfg.symbol,
                        os.getenv("PAPER_FEE_OPEN", "0.00045"),
                        os.getenv("PAPER_FEE_CLOSE", "0.00045"))
    last_ts = paper.data["last_bar"]
    next_health = 0.0
    while True:
        try:
            candles_15m = get_ohlc(cfg.symbol, "15m", limit=2, validate_coin=True)
            ts = int(candles_15m[-1]["t"])
            last_close = float(candles_15m[-1]["c"])
        except (RuntimeError, ValueError, IndexError, KeyError, TypeError) as exc:
            print(f"{time.time():.0f} HEALTH bot=vector status=DEGRADED live=False error={type(exc).__name__}", flush=True)
            time.sleep(10)
            continue

        age = int(time.time()) - ts // 1000
        valid = -60 <= age < 900 and math.isfinite(last_close) and last_close > 0
        if valid and paper.position:
            if paper.update(last_close, bar=ts):
                last_ts = ts
        now = time.monotonic()
        if now >= next_health:
            next_health = now + 60
            status = "OK" if valid else "DEGRADED"
            summary = paper.summary(last_close) if valid else "stale_or_invalid_quote"
            print(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} HEALTH bot=vector "
                  f"status={status} live=False symbol={cfg.symbol} candle_age_s={age} "
                  f"close={last_close} {summary}", flush=True)

        if valid and ts != last_ts and not paper.position:
            if int(time.time() * 1000) - ts > SIGNAL_MAX_AGE_MS:
                last_ts = ts
                print("SIGNAL_SKIPPED | candle closed too long ago; waiting for the next one", flush=True)
                continue
            append_event({"event": "CANDLE", "symbol": cfg.symbol, "candle_ts": ts, "signal": "closed_15m"})
            try:
                plan, _, _ = _compute_plan(cfg, ts)
            except (RuntimeError, ValueError, OSError, IndexError, KeyError) as exc:
                print(f"PLAN_RETRY error={type(exc).__name__}", flush=True)
                time.sleep(10)
                continue
            last_ts = ts
            if plan is not None:
                notional = min(cfg.MAX_NOTIONAL_USD, max(cfg.MIN_NOTIONAL_USD, plan.notional_usd))
                append_event({"event": "PLAN", "symbol": cfg.symbol, "direction": plan.direction,
                              "entry": plan.entry, "sl": plan.sl, "tp": plan.tp,
                              "notional_usd": notional})
                paper.enter(plan.direction, plan.entry, notional, plan.sl, plan.tp, bar=ts)
        time.sleep(1)


if __name__ == "__main__":
    main()
