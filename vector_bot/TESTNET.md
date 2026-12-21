# Testnet

`run_testnet.py` always uses `api.hyperliquid-testnet.xyz`. Mainnet flags in `config_live.py` stay off.
Testnet has its own credentials, state folder (`logs/testnet/`) and lock.

## Setup (on the server)
1. Use a wallet made only for testing and fund it with testnet USDC.
2. Add to `vector_bot/.env` (ignored by git). Never paste the key in a chat, issue or commit.
   ```
   HL_TESTNET_ADDRESS=0x...       # the account that holds the funds
   HL_TESTNET_PRIVATE_KEY=...     # that account's key, or its API wallet's key
   ```
   There is no fallback to `HL_ADDRESS` or `HL_PRIVATE_KEY`.
3. In the bot's venv: `python -m unittest discover -s tests` (includes the Windows lock test when run on Windows).

## Run, from `vector_bot/`
| Step | Command | Expect |
| --- | --- | --- |
| 1 | `python -m run_testnet check` | the right account and position `0.0`; sends nothing |
| 2 | `python -m run_testnet smoke` | `ENTRY_FILLED`, `stop verified`, `CLOSED`, `SMOKE_DONE` |
| 3 | `python -m run_testnet smoke --hold 120`, kill the process while it holds, run `smoke` again | `RESUME`, same stop kept, then `CLOSED` |
| 4 | during a `--hold 120`, start a second `smoke` | the second one stops with `another live runner` |
| 5 | during a `--hold 120`, cancel the stop on the testnet site | a new stop appears within seconds |
| 6 | during a `--hold 120`, disconnect the network for a minute | the stop stays on the exchange; the bot recovers |
| 7 | `python -m run_testnet run` | the real strategy loop for several days |

Every entry, `smoke` included, must fit the daily loss limit: 1% of the account's equity at 00:00 UTC
(`DAILY_LOSS_LIMIT`). The trade's estimated loss at its stop, with fees, counts before it is opened.
`smoke` therefore needs about 70 USD of testnet equity. The limit counts closed profit and fees of the
whole account. It does not count funding, does not close an open trade, and a price gap can exceed it.

Keep the log of each step for review. Testnet prices and liquidity differ from mainnet, so step 7 tests
order handling, not profitability. The Bitget and CoinGecko context figures always describe the real market.
