"""All testnet tests in one run: python -m testnet_suite

Opens four small trades with TEST money, one after another, and prints a PASS/FAIL table.
Needs the HL_TESTNET_* variables; testnet.ps1 and testnet.sh set them without saving the key.
"""
import os
import platform
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

os.environ["VECTOR_NETWORK"] = "testnet"  # before any src import

from src import network  # noqa: E402
from src.broker.hl_broker import HyperliquidBroker  # noqa: E402
from src.trade.live_trader import TAG  # noqa: E402

COIN = "BTC"
ROOT = Path(__file__).resolve().parent
results = []


class Bot:
    """One `run_testnet` process whose output can be waited for."""

    def __init__(self, *args):
        print(f"\n$ run_testnet {' '.join(args)}", flush=True)
        self.lines, self.queue = [], queue.Queue()
        self.process = subprocess.Popen([sys.executable, "-u", "-m", "run_testnet", *args], cwd=ROOT, text=True,
                                        encoding="utf-8", errors="replace",
                                        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
                                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.queue.put(line.rstrip())
        self.queue.put(None)

    def until(self, text, seconds):
        """True once a line has the text; text None waits for the process to end."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                line = self.queue.get(timeout=1)
            except queue.Empty:
                continue
            if line is None:
                self.process.wait(10)
                return text is None
            self.lines.append(line)
            print("   ", line, flush=True)
            if text and text in line:
                return True
        return False

    def finish(self, seconds=420):
        if not self.until(None, seconds):
            self.process.kill()
            raise AssertionError("the bot did not finish in time")
        return self.process.returncode

    def said(self, text):
        return any(text in line for line in self.lines)


def expect(condition, message):
    if not condition:
        raise AssertionError(message)


def patiently(read, attempts=5):
    for left in reversed(range(attempts)):
        try:
            return read()
        except Exception:
            if not left:
                raise
            time.sleep(2)


class Suite:
    def __init__(self):
        self.broker = patiently(HyperliquidBroker)

    def position(self):
        return patiently(lambda: self.broker.position(COIN))

    def stops(self):
        return patiently(lambda: [o for o in self.broker.trigger_orders(COIN) if (o["cloid"] or "").startswith(TAG)])

    def buys(self):
        since = int(time.time() * 1000) - 3_600_000
        return len({f["oid"] for f in patiently(lambda: self.broker._fills(COIN, since)) if f["side"] == "B"})

    def flat(self):
        expect(self.position() == 0, "a position is still open")
        expect(not self.stops(), "a stop is still on the exchange")

    def opened(self, *args):
        bot = Bot("smoke", *args)
        expect(bot.until("stop verified", 150), "no trade with a verified stop")
        expect(self.position() > 0, "the exchange shows no position")
        stops = self.stops()
        expect(len(stops) == 1, f"expected one stop, found {len(stops)}")
        return bot, stops[0]

    def closed(self, bot):
        code = bot.finish()
        expect(code == 0 and bot.said("SMOKE_DONE"), f"the bot ended with code {code}")
        self.flat()

    # ---- tests
    def unit_tests(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HL_", "HYPERLIQUID_", "VECTOR_"))}
        run = subprocess.run([sys.executable, "-m", "unittest", "discover", "-s", "tests"], cwd=ROOT, env=env,
                             capture_output=True, text=True, encoding="utf-8", errors="replace")
        print("\n".join(run.stderr.splitlines()[-25:] if run.returncode else run.stderr.splitlines()[-3:]))
        expect(run.returncode == 0, "unit tests failed")

    def read_only_check(self):
        expect(Bot("check").finish(60) == 0, "check failed")
        self.flat()

    def normal_trade(self):
        bot, _ = self.opened("--hold", "10")
        self.closed(bot)

    def crash_and_restart(self):
        bot, stop = self.opened("--hold", "120")
        buys = self.buys()
        bot.process.kill()
        bot.process.wait(10)
        print("    bot killed while the trade is open", flush=True)
        time.sleep(5)
        expect(self.position() > 0, "the position disappeared")
        expect([s["oid"] for s in self.stops()] == [stop["oid"]], "the stop did not survive the crash")
        again = Bot("smoke", "--hold", "5")
        self.closed(again)
        expect(again.said("RESUME"), "the restarted bot did not recognise its trade")
        expect(self.buys() == buys, "the restarted bot bought again")

    def second_bot_and_lost_stop(self):
        bot, stop = self.opened("--hold", "90")
        second = Bot("smoke")
        expect(second.finish(60) != 0 and second.said("another live runner"), "a second bot was allowed to start")
        patiently(lambda: self.broker.cancel(COIN, stop["oid"], int(time.time() * 1000) + 10_000))
        print("    stop cancelled from outside", flush=True)
        for _ in range(30):
            time.sleep(1)
            new = self.stops()
            if new and new[0]["oid"] != stop["oid"]:
                break
        else:
            raise AssertionError("the cancelled stop was not replaced within 30 seconds")
        print(f"    new stop {new[0]['oid']}", flush=True)
        self.closed(bot)

    def network_loss(self):
        bot, stop = self.opened("--outage", "40", "--hold", "5")
        expect(bot.until("OUTAGE_START", 5) or bot.said("OUTAGE_START"), "the outage did not start")
        time.sleep(20)
        expect([s["oid"] for s in self.stops()] == [stop["oid"]], "the stop was not on the exchange during the outage")
        print("    stop still on the exchange while the bot is offline", flush=True)
        self.closed(bot)

    def tidy(self):
        """After a failure, let the bot close whatever it still has open."""
        if self.position() or self.stops():
            print("\nCleaning up the open test trade")
            Bot("smoke", "--hold", "0").finish()


def main():
    if sys.version_info < (3, 9):
        raise SystemExit("STOP | Python 3.9 or newer is needed")
    if not network.IS_TESTNET:
        raise SystemExit("STOP | testnet only")
    print(f"{network.API_URL} | {platform.platform()} | Python {platform.python_version()}")
    suite = Suite()
    for name, test in (("unit tests", suite.unit_tests), ("read-only check", suite.read_only_check),
                       ("normal trade", suite.normal_trade), ("crash and restart", suite.crash_and_restart),
                       ("second bot, lost stop", suite.second_bot_and_lost_stop),
                       ("network loss", suite.network_loss)):
        print(f"\n===== {name} =====", flush=True)
        try:
            test()
            results.append((name, "PASS", ""))
        except Exception as exc:
            results.append((name, "FAIL", f"{type(exc).__name__}: {exc}"))
            try:
                suite.tidy()
            except Exception as again:
                print(f"clean-up failed: {again}")
            if name in ("unit tests", "read-only check"):
                break  # no trades on a broken installation
    print("\n================ RESULT ================")
    for name, status, detail in results:
        print(f"{status}  {name}  {detail}".rstrip())
    try:
        suite.flat()
        print("Account: flat, no stop left")
    except Exception as exc:
        results.append(("account", "FAIL", str(exc)))
        print(f"FAIL  account  {exc}. Close it on app.hyperliquid-testnet.xyz")
    ok = len(results) == 6 and all(r[1] == "PASS" for r in results)
    print("ALL PASSED" if ok else "NOT ALL PASSED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
