"""Network selection. Each case needs a fresh process because the choice is made at import."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MAIN_KEY, TEST_KEY = "a" * 64, "b" * 64
ADDRESS = "0x" + "c" * 40


def run(code, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("HL_", "HYPERLIQUID_", "VECTOR_", "ADDRESS"))}
    with tempfile.TemporaryDirectory() as empty:
        prelude = ("from pathlib import Path\nimport src.hl_keys as k\n"
                   f"k._repo_root = lambda: Path({empty!r})\n")
        if code.startswith("RAW"):
            prelude, code = "", code[3:]
        return subprocess.run([sys.executable, "-c", prelude + code], cwd=ROOT, env={**base, **env},
                              capture_output=True, text=True)


class NetworkTest(unittest.TestCase):
    def test_default_is_disabled_and_unknown_is_refused(self):
        code = "from src.network import API_URL; print(API_URL)"
        self.assertTrue(run("RAW" + code).stdout.startswith("disabled://"))
        self.assertEqual(run("RAW" + code, VECTOR_NETWORK="mainnet").stdout.strip(), "https://api.hyperliquid.xyz")
        self.assertNotEqual(run("k.get_hl_private_key()", HL_PRIVATE_KEY=MAIN_KEY).returncode, 0)
        self.assertNotEqual(run("RAW" + code, VECTOR_NETWORK="tesnet").returncode, 0)

    def test_every_client_uses_the_testnet_address(self):
        code = ("RAWimport run_testnet\nfrom src import market_data as m\nfrom src.trade import derivatives_hl as d\n"
                "from src.broker import hl_broker as h\nfrom src import monitor_manual_stops as s\n"
                "from src.trade import hl_history as i\n"
                "print(m.HYPERLIQUID_INFO_URL, d.HYPERLIQUID_INFO_URL, h.API_URL, s.BASE_URL, i.API_URL, "
                "m.META_CACHE_PATH_DEFAULT)")
        for env in ({}, {"VECTOR_NETWORK": "mainnet"}):  # run_testnet wins over the environment
            out = run(code, **env)
            self.assertEqual(out.returncode, 0, out.stderr)
            words = out.stdout.split()
            self.assertTrue(all("hyperliquid-testnet.xyz" in w for w in words[:5]), words)
            self.assertIn("testnet", words[5])

    def test_no_mainnet_address_left_outside_network_module(self):
        for path in [*(ROOT / "src").rglob("*.py"), ROOT / "run_testnet.py"]:
            if path.name != "network.py":
                self.assertNotIn("api.hyperliquid.xyz", path.read_text(encoding="utf-8-sig"), path)

    def test_run_testnet_refuses_if_mainnet_was_already_loaded(self):
        self.assertNotEqual(run("RAWimport src.network\nimport run_testnet").returncode, 0)

    def test_testnet_never_falls_back_to_mainnet_credentials(self):
        for call in ("k.get_hl_private_key()", "k.get_hl_address()"):
            out = run(call, VECTOR_NETWORK="testnet", HL_PRIVATE_KEY=MAIN_KEY, HL_ADDRESS=ADDRESS)
            self.assertIn("Missing HL_TESTNET_", out.stderr)
        code = f"assert k.get_hl_private_key() == ('0x{TEST_KEY}', 'HL_TESTNET_PRIVATE_KEY')"
        out = run(code, VECTOR_NETWORK="testnet", HL_PRIVATE_KEY=MAIN_KEY, HL_TESTNET_PRIVATE_KEY=TEST_KEY)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_testnet_key_from_systemd_credential(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "HL_TESTNET_PRIVATE_KEY").write_text(TEST_KEY + "\n")
            out = run(f"assert k.get_hl_private_key()[0] == '0x{TEST_KEY}'", VECTOR_NETWORK="testnet",
                      CREDENTIALS_DIRECTORY=folder)
            self.assertEqual(out.returncode, 0, out.stderr)

    def test_mainnet_ignores_testnet_credentials(self):
        out = run("k.get_hl_private_key()", VECTOR_NETWORK="mainnet", HL_TESTNET_PRIVATE_KEY=TEST_KEY)
        self.assertIn("Missing HL_PRIVATE_KEY", out.stderr)

    def test_paper_runner_refuses_testnet(self):
        self.assertNotEqual(run("RAWimport src.live_runner_dev", VECTOR_NETWORK="testnet").returncode, 0)

    def test_mainnet_flags_are_off(self):
        out = run("RAWfrom src.trade.config_live import LiveConfig as C\nprint(C().SAFE_MODE, C().ENABLE_LIVE)")
        self.assertEqual(out.stdout.split(), ["True", "False"])

    def test_mainnet_broker_disabled_before_key_lookup(self):
        r = run("RAWfrom src.broker.hl_broker import HyperliquidBroker; HyperliquidBroker()",
                VECTOR_NETWORK="mainnet")
        self.assertIn("authenticated mainnet broker disabled", r.stderr)

    def test_testnet_missing_budget_blocks_before_broker(self):
        r = run("RAWimport run_testnet as t; import sys; sys.argv=['test','run']; t.main()")
        self.assertIn("VECTOR_TESTNET_DAILY_LOSS_LIMIT", r.stderr)

    def test_daily_budget_cannot_cross_networks(self):
        code = 'RAWfrom src.trade.risk import configured_limit; print(configured_limit(True))'
        self.assertNotEqual(run(code, VECTOR_MAINNET_DAILY_LOSS_LIMIT="0.01").returncode, 0)
        self.assertEqual(run(code, VECTOR_TESTNET_DAILY_LOSS_LIMIT="0.01").stdout.strip(), "0.01")

    def test_explicit_reuse_is_rejected(self):
        env = dict(VECTOR_NETWORK="testnet", HL_PRIVATE_KEY=MAIN_KEY, HL_TESTNET_PRIVATE_KEY=MAIN_KEY,
                   HL_ADDRESS=ADDRESS, HL_TESTNET_ADDRESS=ADDRESS)
        for code in ["k.get_hl_private_key()", "k.get_hl_address()"]:
            self.assertIn("Do not reuse", run(code, **env).stderr)

    def test_smoke_flow_and_resume(self):
        code = '''RAWimport sys, json; sys.path.insert(0, "tests")
import run_testnet as r, test_live_trader as t
from unittest.mock import patch
case = t.LiveTraderTest(); case.setUp()
def sleep(n): case.x.now += n
with patch.object(r.time, "sleep", sleep), patch.object(r.time, "monotonic", lambda: case.x.now):
    r.smoke(case.trader(), 20, 5)
    assert case.x.szi == 0 and len(case.stops()) == 1
    first = case.trader()
    first.enter(t.PLAN, 20, None)          # killed here
    r.smoke(case.trader(), 20, 5)
    assert case.x.szi == 0 and len(case.entries()) == 2 and len(case.stops()) == 2
    case.x.behaviour = ["reject"]
    try: r.smoke(case.trader(), 20, 5)
    except SystemExit: print("refused")
case.doCleanups()'''
        out = run(code)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.count("SMOKE_DONE"), 2)
        self.assertIn("RESUME", out.stdout)
        self.assertTrue(out.stdout.rstrip().endswith("refused"))


if __name__ == "__main__":
    unittest.main()
