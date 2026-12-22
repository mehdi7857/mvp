# Testnet

`run_testnet.py` always uses `api.hyperliquid-testnet.xyz`. Mainnet flags in `config_live.py` stay off.
Testnet has its own credentials, state folder (`logs/testnet/`) and lock.

## Setup (on the server)
1. Use a wallet made only for testing and fund it with testnet USDC.
2. Use a separate process environment, with no production credentials. Set
   `HL_TESTNET_ADDRESS`, `HL_TESTNET_PRIVATE_KEY` and an explicit
   `VECTOR_TESTNET_DAILY_LOSS_LIMIT` fraction, e.g. `0.01` for one percent.
   Do not share a signing key or funded address with mainnet. No .env file is
   consulted by the testnet credential getters. Do not paste secrets into commands or logs.
   The limit is mandatory even for check. The authenticated mainnet broker and legacy
   direct trade helper are disabled in this draft. An unset network has no usable URL.
   For an explicitly chosen public mainnet paper feed use `VECTOR_NETWORK=mainnet`.
   The separate `VECTOR_MAINNET_DAILY_LOSS_LIMIT` cannot enable trading.
3. In the bot's venv: `python -m unittest discover -s tests` (includes the Windows lock test when run on Windows).

**All tests in one run** (four small trades, about 6 minutes, PASS/FAIL table at the end):
- Linux or macOS: `bash testnet.sh 0xACCOUNT_ADDRESS all`
- Windows: `powershell -ExecutionPolicy Bypass -File testnet.ps1 0xACCOUNT_ADDRESS`

**First check on macOS or Linux:** `bash testnet.sh 0xACCOUNT_ADDRESS` installs, asks for the API wallet key
(hidden, not saved), runs `check`, and offers `smoke`.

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

## Keep it running on Ubuntu, also after a crash or reboot
`sudo bash testnet_service.sh install 0xACCOUNT_ADDRESS`, then `status`, `log`, `stop`, `start` or `remove`.
The service starts with the server, restarts after a crash or a 5-minute freeze, and picks up an open trade.
The key is encrypted for this machine with `systemd-creds` (older systemd: a file only root can read). Use only
a testnet API wallet key. Run the same `install` command again to update; trades, logs and the key are kept.

The daily loss limit uses the configured fraction of reconstructed starting equity
at 00:00 UTC. Every entry including smoke must fit it. The limit counts closed profit and fees of the
whole account. It does not count funding, does not close an open trade, and a price gap can exceed it.

Keep the log of each step for review. Testnet prices and liquidity differ from mainnet, so step 7 tests
order handling, not profitability. The Bitget and CoinGecko context figures always describe the real market.
