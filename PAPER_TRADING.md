# BTC paper trading

Price Action runs from the repository root with `PA_ENABLE_LIVE=0 python -m src.price_action_bot`.
Vector runs from `vector_bot/` with `python -m run_live_runner_dev`. This runner is paper-only.

| Runner | State relative to working directory | Event history | Fee settings |
| --- | --- | --- | --- |
| Price Action | logs/price_paper_state.json | logs/price_trades.jsonl | funding_gate.FEE_RATE_OPEN and FEE_RATE_CLOSE in config.yaml |
| Vector | logs/state_dev.json | logs/trade_journal.jsonl | PAPER_FEE_OPEN and PAPER_FEE_CLOSE environment variables |

Each runner tracks one position independently. An entry uses the breakout mark for Price Action
or the plan entry for Vector. Each new valid poll checks the existing stop and target, even
during warmup. The exit fills at the first observed price across the threshold, including gaps.
Vector will not re-enter in the same candle after an exit. Price Action retains its cooldown.
Open positions and counters survive restarts. Recent Price Action samples are cached separately.

The JSONL events ENTRY and EXIT share a trade_id. Size equals entry notional divided by entry
price. Gross USD is size times the signed price move. Entry and exit fees each default to
0.00045 of the respective USD value. EXIT net_usd deducts both fees. Health logs report closed
gross and realized net, fees paid including any open entry, and estimated open net including
a hypothetical exit fee. Add realized net and estimated open net for combined net P&L.

The simulator does not model funding transfers, spread, order book depth, partial fills,
liquidation or price movements between observations. Logs and state stay local.

Vector signals use the last closed 15m candle and are skipped if it closed more than 2 minutes ago.
Results from before this change used the forming candle and are not comparable. Before the first run,
close or note any open paper position, then move `logs/state_dev.json` and `logs/trade_journal.jsonl`
aside. Paper runs do not apply the daily loss limit, because they have no account equity.
