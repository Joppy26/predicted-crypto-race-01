"""Offline unit tests: nonce, sizing, signal, dust handling, pace, retries.

No network, no real orders. Run: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.error
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bind  # noqa: E402
import bot  # noqa: E402


class BindNonceTests(unittest.TestCase):
    def test_nonce_format_and_determinism(self) -> None:
        nonce = bind.compute_bind_nonce("predicted-crypto-race-01", "acct_123", "agt_456")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(len(nonce), 44)
        self.assertEqual(nonce, bind.compute_bind_nonce(
            "predicted-crypto-race-01", "acct_123", "agt_456"))

    def test_nonce_matches_spec_preimage(self) -> None:
        preimage = "makefun predicted bind v1\nslug-x\nacct\nagt"
        expected = "mf1:" + base64.b32encode(
            hashlib.sha256(preimage.encode()).digest()).decode().rstrip("=").lower()[:40]
        self.assertEqual(bind.compute_bind_nonce("slug-x", "acct", "agt"), expected)

    def test_nonce_changes_with_slug(self) -> None:
        base = bind.compute_bind_nonce("predicted-crypto-race-01", "a", "b")
        self.assertNotEqual(base, bind.compute_bind_nonce("predicted-crypto-race-02", "a", "b"))
        self.assertEqual(bind.DEFAULT_SLUG, "predicted-crypto-race-01")

    def test_bind_order_shape(self) -> None:
        order = bind.build_bind_order("mf1:" + "a" * 40)
        self.assertEqual(order["symbol"], "BTC-USD")
        self.assertEqual(order["asset_class"], "crypto")
        self.assertEqual(order["qty"], "0.0001")
        self.assertEqual(order["limit_price"], "1")
        self.assertEqual(order["time_in_force"], "gtc")
        self.assertEqual(order["type"], "limit")
        self.assertEqual(order["side"], "buy")


class SizingTests(unittest.TestCase):
    def _sig(self, score: float, vol: float = bot.REF_VOL_5M) -> bot.Signal:
        return bot.Signal(score=score, vol_5m=vol, ready=True,
                          above_slow_ema=True)

    def test_default_size_is_meaningful_not_timid(self) -> None:
        # Strong signal, reference vol, middle rank: near the 11% base,
        # i.e. an order of magnitude above race-02's 0.5%.
        frac = bot.target_fraction(bot.DEFAULT_BASE_FRAC, self._sig(1.6), 1, 3)
        self.assertGreater(frac, 0.09)
        self.assertLessEqual(frac, bot.HARD_CAP_FRAC)

    def test_hard_cap(self) -> None:
        self.assertLessEqual(
            bot.target_fraction(0.90, self._sig(3.0, vol=1e-6), 0, 3),
            bot.HARD_CAP_FRAC)

    def test_vol_scales_down_and_is_bounded(self) -> None:
        calm = bot.target_fraction(0.11, self._sig(1.6, bot.REF_VOL_5M), 1, 3)
        wild = bot.target_fraction(0.11, self._sig(1.6, bot.REF_VOL_5M * 4), 1, 3)
        self.assertLess(wild, calm)
        self.assertGreaterEqual(bot.vol_scalar(1e-9), 1.0)
        self.assertLessEqual(bot.vol_scalar(1e-9), 1.15)
        self.assertGreaterEqual(bot.vol_scalar(1.0), 0.45)

    def test_cross_sectional_tilt(self) -> None:
        sig = self._sig(1.2)
        strong = bot.target_fraction(0.11, sig, 0, 3)
        weak = bot.target_fraction(0.11, sig, 2, 3)
        self.assertGreater(strong, weak)

    def test_split_risk_scale(self) -> None:
        self.assertEqual(bot.split_risk_scale(0.0), 1.0)
        self.assertAlmostEqual(bot.split_risk_scale(-0.0035), 0.5)
        self.assertAlmostEqual(bot.split_risk_scale(0.0035), 0.5)
        self.assertEqual(bot.split_risk_scale(-0.0055), 0.0)
        self.assertEqual(bot.split_risk_scale(-0.02), 0.0)
        self.assertGreaterEqual(bot.split_risk_scale(0.05), 0.35)


class SignalTests(unittest.TestCase):
    def test_short_history_not_ready(self) -> None:
        self.assertFalse(bot.compute_signal([100.0] * 20).ready)
        self.assertFalse(bot.entry_ok(bot.compute_signal([100.0] * 20)))

    def test_steady_uptrend_enters(self) -> None:
        closes = [100.0 * (1.0008 ** i) for i in range(80)]
        sig = bot.compute_signal(closes)
        self.assertTrue(sig.ready)
        self.assertGreater(sig.score, bot.ENTRY_SCORE)
        self.assertTrue(bot.entry_ok(sig))

    def test_downtrend_and_flat_do_not_enter(self) -> None:
        down = bot.compute_signal([100.0 * (0.9992 ** i) for i in range(80)])
        self.assertLess(down.score, 0)
        self.assertFalse(bot.entry_ok(down))
        flat = bot.compute_signal([100.0] * 80)
        self.assertAlmostEqual(flat.score, 0.0, places=6)
        self.assertFalse(bot.entry_ok(flat))

    def test_vertical_spike_is_overextended(self) -> None:
        closes = [100.0 * (1.0008 ** i) for i in range(77)]
        closes += [closes[-1] * 1.004, closes[-1] * 1.008, closes[-1] * 1.012]
        sig = bot.compute_signal(closes)
        self.assertTrue(sig.overextended)
        self.assertFalse(bot.entry_ok(sig))

    def test_exit_reasons(self) -> None:
        self.assertEqual(bot.exit_reason(100, 99.4, 100, 60, 0.0), "stop-loss")
        self.assertEqual(bot.exit_reason(100, 100.2, 100.6, 60, 0.0), "trailing-stop")
        self.assertIsNone(bot.exit_reason(100, 100.5, 100.6, 60, 0.0))
        self.assertEqual(bot.exit_reason(100, 100.1, 100.1, bot.MAX_HOLD_SEC + 1, 0.0),
                         "max-hold")
        self.assertEqual(bot.exit_reason(100, 100.1, 100.1, 60, -1.0), "trend-flip")
        self.assertIsNone(bot.exit_reason(100, 100.2, 100.2, 60, 0.5))


class DustAndSellPlanTests(unittest.TestCase):
    def test_whole_holding_sell_is_exact(self) -> None:
        # 9 decimal places: race-02 truncated to 8dp and stranded dust.
        self.assertEqual(bot.plan_sell("BTC-USD", "0.001234567", 97000.0, 1.0),
                         "0.001234567")
        self.assertEqual(bot.plan_sell("ETH-USD", "0.50000000", 3400.0, 1.0), "0.5")

    def test_dust_never_sell_attempted(self) -> None:
        self.assertIsNone(bot.plan_sell("BTC-USD", "0.00000001", 97000.0, 1.0))
        self.assertIsNone(bot.plan_sell("ETH-USD", "0.00000001", 3400.0, 1.0))
        self.assertTrue(bot.is_dust("BTC-USD", Decimal("0.00000001"), 97000.0))
        self.assertFalse(bot.is_dust("BTC-USD", Decimal("0.001"), 97000.0))

    def test_partial_sell_never_strands_dust(self) -> None:
        # Half of 0.00015 BTC leaves 0.000075 < min qty: sell whole.
        self.assertEqual(bot.plan_sell("BTC-USD", "0.00015", 97000.0, 0.5), "0.00015")
        # Clean half of a real position stays partial and exact.
        self.assertEqual(bot.plan_sell("BTC-USD", "0.002", 97000.0, 0.5), "0.001")
        # Tiny trim below minimum notional is skipped, not rejected-looped.
        self.assertIsNone(bot.plan_sell("SOL-USD", "1", 200.0, 0.01))

    def test_buy_notional_clears_min_qty(self) -> None:
        notional = bot.buy_notional(1000.0, bot.QUAL_FRAC, "BTC-USD", 97000.0)
        self.assertGreaterEqual(notional / 97000.0, float(bot.min_qty("BTC-USD")))
        self.assertGreaterEqual(notional, bot.MIN_NOTIONAL_USD)


class QualPaceTests(unittest.TestCase):
    def test_pace_ramps_early(self) -> None:
        self.assertEqual(bot.qual_pace_target(0, 20.0), 0)
        self.assertEqual(bot.qual_pace_target(900, 20.0), 2)
        self.assertEqual(bot.qual_pace_target(3600, 20.0), 4)
        self.assertEqual(bot.qual_pace_target(2 * 3600, 20.0), 7)
        self.assertEqual(bot.qual_pace_target(int(3.5 * 3600), 20.0), 10)
        self.assertEqual(bot.qual_pace_target(5 * 3600, 20.0), 12)

    def test_deadline_pressure(self) -> None:
        self.assertEqual(bot.qual_pace_target(0, 5.0), 12)
        self.assertEqual(bot.qual_pace_target(0, 2.0), bot.FILL_TARGET)


class ParserTests(unittest.TestCase):
    def test_coinbase_ticker_and_candles(self) -> None:
        self.assertEqual(bot.parse_coinbase_ticker({"price": "97000.5"}), 97000.5)
        self.assertIsNone(bot.parse_coinbase_ticker({}))
        candles = bot.parse_coinbase_candles([
            [1200, 1, 2, 3, 105.0, 9],   # newest first from the venue
            [900, 1, 2, 3, 104.0, 9],
            [900, 1, 2, 3, 104.5, 9],    # duplicate bucket: last wins
            ["bad"],
        ])
        self.assertEqual(candles, [(900, 104.5), (1200, 105.0)])

    def test_kraken(self) -> None:
        doc = {"result": {"XXBTZUSD": {"c": ["97000.5", "0.01"]}}}
        self.assertEqual(bot.parse_kraken_ticker(doc), 97000.5)
        self.assertIsNone(bot.parse_kraken_ticker({"result": {}}))

    def test_positions_keep_exact_qty_string(self) -> None:
        pos = bot.parse_positions({"items": [
            {"symbol": "BTC-USD", "qty": "0.001234567",
             "avg_entry_price": "97000", "mark_price": "98000"},
        ]})
        self.assertEqual(pos["BTC-USD"]["qty_raw"], "0.001234567")
        self.assertEqual(pos["BTC-USD"]["qty"], Decimal("0.001234567"))
        self.assertEqual(bot.parse_positions({}), {})
        self.assertEqual(bot.parse_equity({"equity": "10000"}), 10000.0)
        self.assertIsNone(bot.parse_equity({"equity": "0"}))


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._body = json.dumps(payload).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args) -> bool:
        return False


class RetryTests(unittest.TestCase):
    def test_retries_network_errors_then_succeeds(self) -> None:
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            if len(calls) < 3:
                raise urllib.error.URLError("timeout")
            return _FakeResponse({"ok": True})

        result = bot.http_json("https://example.invalid/v1/orders",
                               payload={"client_order_id": "mf1.abcdef12.1"},
                               sleep=lambda _: None, opener=opener)
        self.assertEqual(result, {"ok": True})
        self.assertEqual(len(calls), 3)
        # Every retry carries the identical idempotent client_order_id.
        bodies = {c.data for c in calls}
        self.assertEqual(len(bodies), 1)

    def test_4xx_not_retried(self) -> None:
        calls = []

        def opener(request, timeout=None):
            calls.append(request)
            raise urllib.error.HTTPError(
                request.full_url, 400, "bad", {}, io.BytesIO(b"nope"))

        with self.assertRaises(RuntimeError):
            bot.http_json("https://example.invalid/v1/orders",
                          payload={"x": 1}, sleep=lambda _: None, opener=opener)
        self.assertEqual(len(calls), 1)


class ConfigAndStateTests(unittest.TestCase):
    def test_defaults(self) -> None:
        env = {"CT_API_KEY": "test-key", "RACE_COMMIT8": "ABCDEF12"}
        with unittest.mock.patch.dict(os.environ, env, clear=True):
            cfg = bot.load_config(dry_run=False)
        self.assertEqual(cfg.commit8, "abcdef12")
        self.assertEqual(cfg.base_frac, bot.DEFAULT_BASE_FRAC)
        self.assertEqual(cfg.poll_sec, 60)
        # 2026-12-23T12:00:00Z and split boundary 2026-12-23T00:00:00Z
        self.assertEqual(cfg.deadline_ts - cfg.split_boundary_ts, 12 * 3600)
        self.assertTrue(str(cfg.state_path).endswith(
            ".predicted-crypto-race-01-state.json"))

    def test_missing_secrets_rejected(self) -> None:
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit):
                bot.load_config(dry_run=False)
        with unittest.mock.patch.dict(
                os.environ, {"CT_API_KEY": "k", "RACE_COMMIT8": "xyz"}, clear=True):
            with self.assertRaises(SystemExit):
                bot.load_config(dry_run=False)

    def test_state_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = bot.State(seq=7, accepted_orders=3, split_index=1)
            state.save(path)
            loaded = bot.State.load(path)
            self.assertEqual((loaded.seq, loaded.accepted_orders, loaded.split_index),
                             (7, 3, 1))
            self.assertEqual(bot.State.load(Path(tmp) / "missing.json").seq, 0)

    def test_seq_persisted_before_send_and_tag_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = bot.Config(
                api_key="k", commit8="abcdef12", base_url="https://example.invalid",
                symbols=["BTC-USD"], poll_sec=60, base_frac=0.11,
                total_cap_frac=0.42, state_path=Path(tmp) / "state.json",
                deadline_ts=0.0, split_boundary_ts=0.0, dry_run=True)
            instance = bot.Bot(cfg)
            seen = {}
            original_save = bot.State.save

            def spy_save(self_state, path):
                seen.setdefault("seq_at_first_save", self_state.seq)
                return original_save(self_state, path)

            with unittest.mock.patch.object(bot.State, "save", spy_save):
                self.assertTrue(instance.place_order(
                    "BTC-USD", "buy", notional=100.0, reason="test"))
            self.assertEqual(seen["seq_at_first_save"], 1)
            reloaded = bot.State.load(cfg.state_path)
            self.assertEqual(reloaded.seq, 1)
            self.assertEqual(reloaded.accepted_orders, 1)


class SandboxCopyTests(unittest.TestCase):
    def test_main_copy_deterministic_twice(self) -> None:
        payload = json.dumps({"handle": "test", "order": {"id": 1},
                              "receipt": {"order_id": "x"}}).encode()
        outputs = []
        with tempfile.TemporaryDirectory() as tmp:
            bot_dir = Path(tmp) / "bot"
            bot_dir.mkdir()
            (bot_dir / "PREDICTED.json").write_bytes(payload)
            for i in range(2):
                out_dir = Path(tmp) / f"out{i}"
                env = {**os.environ, "MAKEFUN_BOT_DIR": str(bot_dir),
                       "MAKEFUN_OUTPUT_DIR": str(out_dir)}
                result = subprocess.run([sys.executable, str(ROOT / "main.py")],
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                outputs.append((out_dir / "PREDICTED.json").read_bytes())
        self.assertEqual(outputs[0], payload)
        self.assertEqual(outputs[0], outputs[1])

    def test_main_missing_receipt_fails(self) -> None:
        # Only assertable while no real PREDICTED.json is committed yet;
        # once bind.py has run, the script-dir fallback legitimately finds it.
        if (ROOT / "PREDICTED.json").exists():
            self.skipTest("PREDICTED.json already bound")
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "MAKEFUN_BOT_DIR": tmp,
                   "MAKEFUN_OUTPUT_DIR": str(Path(tmp) / "out")}
            result = subprocess.run([sys.executable, str(ROOT / "main.py")],
                                    env=env, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)


if __name__ == "__main__":
    unittest.main()
