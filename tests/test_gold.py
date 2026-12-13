"""US gold (GLD and friends) through the stock skills. Prices below are made up."""
import argparse
import json
import os
import unittest

from _load import load, ROOT

scan = load("trader-scanner", "scan")
check = load("trader-risk", "check")

CFG_PATH = os.path.join(ROOT, "trader-budget", "config.example.json")


def args(symbols):
    return argparse.Namespace(symbols=symbols, watchlist=None, universe=None, limit=None)


class GoldPreset(unittest.TestCase):
    def test_at_gold_expands_to_the_etfs(self):
        self.assertEqual(scan.read_symbols(args("@gold")), ["GLD", "IAU", "GLDM", "SGOL"])

    def test_mixes_with_tickers_without_repeats(self):
        self.assertEqual(scan.read_symbols(args("TSLA,@gold,GLD")), ["TSLA", "GLD", "IAU", "GLDM", "SGOL"])

    def test_unknown_list_is_an_error(self):
        with self.assertRaises(scan.ScanError):
            scan.read_symbols(args("@silver"))

    def test_the_universe_still_leaves_etfs_out(self):
        row = {"Symbol": "GLD", "Security Name": "SPDR Gold Trust, SPDR Gold Shares", "ETF": "Y",
               "Test Issue": "N"}
        self.assertEqual(scan.classify(row), "ETF")


class GoldThroughRisk(unittest.TestCase):
    def order(self, qty):
        return {"symbol": "GLD", "side": "buy", "qty": str(qty), "type": "market", "time_in_force": "day",
                "order_class": "bracket", "take_profit_limit_price": "391.80", "stop_loss_stop_price": "385.00",
                "plan": {"entry": 388.40, "stop": 385.00, "target": 391.80}}

    def run_check(self, qty):
        with open(CFG_PATH) as fh:
            c = json.load(fh)
        return check.check([self.order(qty)], c, now=check.parse_now("2026-12-11 10:15"))["results"][0]

    def test_a_gld_bracket_passes_like_a_stock(self):
        r = self.run_check(8)               # 8 x $3.40 = $27.20 at the stop, $3,107.20 of GLD
        self.assertEqual(r["verdict"], "PASS", r["reasons"])
        self.assertAlmostEqual(r["max_loss"], 27.20, places=2)

    def test_a_tight_gld_stop_hits_the_size_caps_before_the_loss_limit(self):
        r = self.run_check(12)              # $40.80 at the stop fits $50, but $4,660.80 is too big an order
        self.assertEqual(r["verdict"], "BLOCK")
        joined = " ".join(r["reasons"])
        self.assertIn("max order", joined)
        self.assertNotIn("max loss", joined)

if __name__ == "__main__":
    unittest.main()
