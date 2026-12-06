"""Offline tests: synthetic market only, no network. Run: python3 -m unittest discover -s tests -v"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import attribution_agent as aa  # noqa: E402


class TestMath(unittest.TestCase):
    def test_idiosyncratic_decomposition(self):
        c = aa.classify(change_24h=-12.0, category_or_sol_24h=-2.0, z=-11.0, risk_flags=[])
        self.assertEqual(c["idiosyncratic_24h_pct"], -10.0)
        self.assertIn("TOKEN-SPECIFIC STRESS", c["verdict"])

    def test_systemic_when_in_line_with_sector(self):
        c = aa.classify(change_24h=-2.1, category_or_sol_24h=-2.0, z=0.1, risk_flags=[])
        self.assertEqual(c["idiosyncratic_24h_pct"], -0.1)
        self.assertIn("SYSTEMIC", c["verdict"])

    def test_unattributable_when_data_missing(self):
        c = aa.classify(change_24h=None, category_or_sol_24h=-2.0, z=None, risk_flags=[])
        self.assertIn("UNATTRIBUTABLE", c["verdict"])

    def test_decoupling_z_flags_breakaway(self):
        m = aa.SyntheticMarket()
        sol = m.daily_prices("solana", 30)
        alpha = m.daily_prices("alpha", 30)
        d = aa.decoupling_zscore(alpha, sol, spread_24h_pct=-10.0)
        self.assertIsNotNone(d["z"])
        self.assertLess(d["z"], -2.0, f"alpha breakaway should flag, got {d}")

    def test_decoupling_z_quiet_for_tracking_token(self):
        m = aa.SyntheticMarket()
        sol = m.daily_prices("solana", 30)
        beta = m.daily_prices("beta", 30)
        d = aa.decoupling_zscore(beta, sol, spread_24h_pct=-0.1)
        self.assertIsNotNone(d["z"])
        self.assertGreater(d["z"], -2.0, f"beta tracks SOL, should not flag, got {d}")

    def test_daily_returns(self):
        r = aa.daily_returns({"2026-01-01": 100.0, "2026-01-02": 110.0, "2026-01-03": 99.0})
        self.assertAlmostEqual(r["2026-01-02"], 0.10)
        self.assertAlmostEqual(r["2026-01-03"], -0.10)


class TestSyntheticAnalysis(unittest.TestCase):
    def test_alpha_flagged_beta_systemic(self):
        report = aa.synthetic_report()
        self.assertIn("SYNTHETIC", report["WARNING"])
        by_symbol = {h["symbol"]: h for h in report["holdings"]}
        self.assertIn("STRESS", by_symbol["ALPHA"]["verdict"])
        self.assertIn("SYSTEMIC", by_symbol["BETA"]["verdict"])
        self.assertEqual(by_symbol["ALPHA"]["idiosyncratic_24h_pct"], -10.0)
        # SOL is its own benchmark: idiosyncratic must be exactly 0, labeled as such
        self.assertEqual(by_symbol["SOL"]["idiosyncratic_24h_pct"], 0.0)
        self.assertIn("self-benchmark", by_symbol["SOL"]["benchmark_label"])
        # every row names its benchmark source — grounding requirement
        for h in report["holdings"]:
            self.assertTrue(h.get("benchmark_source"), h)

    def test_incidents_detect_stress_token(self):
        report = aa.synthetic_report()
        inc = aa.incidents(report)
        symbols = [i["symbol"] for i in inc]
        self.assertIn("ALPHA", symbols)
        self.assertNotIn("BETA", symbols)


class TestWalletPath(unittest.TestCase):
    def test_analyze_wallet_two_phase_fallback(self):
        m = aa.SyntheticMarket()
        fake_holdings = [
            {"mint": "MINT_ALPHA", "symbol": None, "amount": 10_000, "decimals": 6, "native": False},
            {"mint": "MINT_BETA", "symbol": None, "amount": 4_000, "decimals": 6, "native": False},
            {"mint": aa.SOL_MINT, "symbol": "SOL", "amount": 20, "decimals": 9, "native": True},
        ]
        report = aa.analyze_wallet(m, "FAKEWALLET", top=8, holdings_fn=lambda a: fake_holdings)
        self.assertEqual(report["holdings_total_from_rpc"], 3)
        self.assertIn("phase-1", report["phase1_pricing"])
        symbols = {h["symbol"] for h in report["holdings"]}
        self.assertEqual(symbols, {"ALPHA", "BETA", "SOL"})
        # ALPHA selection damage must show up as negative idiosyncratic effect
        self.assertLess(report["portfolio_24h"]["idiosyncratic_selection_effect_pct"], 0)
        for h in report["holdings"]:
            self.assertTrue(h.get("benchmark_source"), h)


class TestLoadDotenv(unittest.TestCase):
    def test_parses_quotes_comments_blanks_and_skips_empty(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".env")
            with open(p, "w") as fh:
                fh.write('# comment\n\nCOINGECKO_API_KEY="cg-test-key"\n'
                         "CG_PRO_API_KEY='pro-test-key'\nSOLANA_RPC_URL=\nNOEQUALS\n")
            for k in ("COINGECKO_API_KEY", "CG_PRO_API_KEY", "SOLANA_RPC_URL"):
                os.environ.pop(k, None)
            loaded = aa.load_dotenv(p)
            self.assertEqual(loaded, p)
            self.assertEqual(os.environ.get("COINGECKO_API_KEY"), "cg-test-key")
            self.assertEqual(os.environ.get("CG_PRO_API_KEY"), "pro-test-key")
            self.assertNotIn("SOLANA_RPC_URL", os.environ)  # empty = unset
            for k in ("COINGECKO_API_KEY", "CG_PRO_API_KEY"):
                os.environ.pop(k, None)

    def test_existing_env_wins_over_dotenv(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, ".env")
            open(p, "w").write("COINGECKO_API_KEY=from-file\n")
            os.environ["COINGECKO_API_KEY"] = "from-env"
            try:
                aa.load_dotenv(p)
                self.assertEqual(os.environ["COINGECKO_API_KEY"], "from-env")
            finally:
                del os.environ["COINGECKO_API_KEY"]

    def test_missing_file_returns_none(self):
        self.assertIsNone(aa.load_dotenv("/nonexistent/definitely-missing.env"))


class TestKeyModes(unittest.TestCase):
    KEYS = ("COINGECKO_API_KEY", "CG_PRO_API_KEY", "CG_DEMO_API_KEY")

    def _with_env(self, env):
        saved = {k: os.environ.get(k) for k in self.KEYS}
        for k in self.KEYS:
            os.environ.pop(k, None)
        os.environ.update(env)
        try:
            return aa.CoinGeckoMarket()._attempts()
        finally:
            for k in self.KEYS:
                os.environ.pop(k, None)
            os.environ.update({k: v for k, v in saved.items() if v is not None})

    def test_analyst_key_tried_as_pro_first_then_demo(self):
        attempts = self._with_env({"COINGECKO_API_KEY": "fake-analyst"})
        self.assertEqual([a[0] for a in attempts], ["pro", "demo"])
        self.assertEqual(attempts[0][1], aa.CG_PRO)
        self.assertIn("x-cg-pro-api-key", attempts[0][2])
        self.assertEqual(attempts[1][1], aa.CG_PUBLIC)
        self.assertIn("x-cg-demo-api-key", attempts[1][2])

    def test_demo_key_only_single_public_attempt(self):
        attempts = self._with_env({"CG_DEMO_API_KEY": "fake-demo"})
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0][0], "demo")
        self.assertEqual(attempts[0][1], aa.CG_PUBLIC)

    def test_no_key_public_attempt(self):
        attempts = self._with_env({})
        self.assertEqual([a[0] for a in attempts], ["public"])
        self.assertEqual(attempts[0][2], {})


class TestLiveServerHelpers(unittest.TestCase):
    def test_render_dashboard_contains_verdicts(self):
        body = aa.render_dashboard(aa.synthetic_report())
        self.assertIn("ALPHA", body)
        self.assertIn("TOKEN-SPECIFIC STRESS", body)
        self.assertIn("SYNTHETIC", body)

    def test_valid_solana_address(self):
        self.assertTrue(aa.valid_solana_address(aa.DEMO_WALLET))
        self.assertTrue(aa.valid_solana_address("EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"))
        self.assertFalse(aa.valid_solana_address("short"))
        self.assertFalse(aa.valid_solana_address("0OIl-not-base58-!!!!!!!!!!!!!!!!!!!!!!"))
        self.assertFalse(aa.valid_solana_address(""))
        self.assertFalse(aa.valid_solana_address(None))


if __name__ == "__main__":
    unittest.main()
