import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT

cx = load("trader-comex", "comex")

D = datetime.date
DT = datetime.datetime
EXAMPLE_CFG = os.path.join(ROOT, "trader-comex", "config.example.json")

# Synthetic 5-minute GC bars for Friday 2026-12-11, New York time (made up, not market data):
# the 08:20-08:35 range is 4198.2-4206.0, the 08:35 bar closes 4209.3.
BARS = [
    ("08:20", 4200.0, 4204.5, 4198.2, 4203.1),
    ("08:25", 4203.1, 4206.0, 4201.0, 4202.4),
    ("08:30", 4202.4, 4205.2, 4199.5, 4204.8),
    ("08:35", 4204.8, 4209.9, 4204.0, 4209.3),
    ("08:40", 4209.3, 4211.0, 4207.1, 4208.0),
]


def write_bars(folder):
    path = os.path.join(folder, "bars.csv")
    with open(path, "w") as fh:
        fh.write("time,open,high,low,close,volume\n")
        for t, o, h, l, c in BARS:
            fh.write("2026-12-11 %s,%s,%s,%s,%s,500\n" % (t, o, h, l, c))
    return path


def cfg(**over):
    c = cx.load_config(EXAMPLE_CFG)
    c.update(over)
    return c


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cx.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class Time(unittest.TestCase):
    def test_new_york_time_without_tz_files(self):
        self.assertEqual(cx.parse_now("2026-12-11T13:40:00Z"), DT(2026, 12, 11, 8, 40))      # EST, -5
        self.assertEqual(cx.parse_now("2026-07-10T12:20:00Z"), DT(2026, 7, 10, 8, 20))       # EDT, -4
        self.assertEqual(cx.parse_now("2026-12-11 19:10+05:30"), DT(2026, 12, 11, 8, 40))
        self.assertEqual(cx.parse_now("2026-12-11 08:40"), DT(2026, 12, 11, 8, 40))

    def test_globex_hours(self):
        self.assertTrue(cx.globex_status(DT(2026, 12, 11, 8, 40), {})[0])
        self.assertFalse(cx.globex_status(DT(2026, 12, 10, 17, 30), {})[0])    # the daily halt
        self.assertTrue(cx.globex_status(DT(2026, 12, 10, 18, 0), {})[0])
        self.assertFalse(cx.globex_status(DT(2026, 12, 11, 17, 0), {})[0])     # Friday close
        self.assertFalse(cx.globex_status(DT(2026, 12, 12, 12, 0), {})[0])     # Saturday
        self.assertFalse(cx.globex_status(DT(2026, 12, 13, 17, 59), {})[0])    # Sunday before the open
        self.assertTrue(cx.globex_status(DT(2026, 12, 13, 18, 0), {})[0])

    def test_holidays(self):
        hol = {"2027-01-18": "13:30", "2027-04-02": "closed"}
        self.assertTrue(cx.globex_status(DT(2027, 1, 18, 13, 0), hol)[0])
        self.assertFalse(cx.globex_status(DT(2027, 1, 18, 14, 0), hol)[0])
        self.assertTrue(cx.globex_status(DT(2027, 1, 18, 18, 30), hol)[0])     # the next session opens as usual
        self.assertFalse(cx.globex_status(DT(2027, 4, 2, 10, 0), hol)[0])
        w = cx.day_window(D(2027, 1, 18), cfg(), hol)
        self.assertEqual((cx.fmt_min(w["flat_by"]), cx.fmt_min(w["entries_until"])), ("13:00", "12:30"))
        self.assertIsNone(cx.day_window(D(2027, 4, 2), cfg(), hol))

    def test_holiday_file(self):
        self.assertEqual(cx.load_holidays(os.path.join(ROOT, "trader-comex", "cme_holidays.example.json")), {})
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "h.json")
            with open(p, "w") as fh:
                json.dump({"holidays": {"2027-01-18": "half day"}}, fh)
            with self.assertRaises(cx.ComexError):
                cx.load_holidays(p)


class Contracts(unittest.TestCase):
    def test_dates(self):
        fnd, ltd = cx.contract_dates(2027, 2, {})
        self.assertEqual((fnd, ltd), (D(2027, 1, 29), D(2027, 2, 24)))    # Jan 31 2027 is a Sunday
        fnd, _ = cx.contract_dates(2027, 2, {"2027-01-29": "closed"})
        self.assertEqual(fnd, D(2027, 1, 28))
        fnd, _ = cx.contract_dates(2027, 1, {})
        self.assertEqual(fnd, D(2026, 12, 31))

    def test_symbols(self):
        self.assertEqual(cx.local_symbol("GC", 2027, 2), "GCG7")
        self.assertEqual(cx.local_symbol("MGC", 2027, 4), "MGCJ7")
        self.assertEqual(cx.parse_local("GCG7", D(2026, 12, 11)), ("GC", 2027, 2))
        self.assertEqual(cx.parse_local("MGCZ6", D(2026, 12, 11)), ("MGC", 2026, 12))
        self.assertEqual(cx.parse_local("GCG27", D(2026, 12, 11)), ("GC", 2027, 2))
        self.assertIsNone(cx.parse_local("SIH7", D(2026, 12, 11)))
        self.assertIs(cx.spec_for("MGCG7"), cx.SPECS["MGC"])
        with self.assertRaises(cx.ComexError):
            cx.spec_for("SI")

    def test_front_month_and_roll(self):
        pick, cs = cx.pick_contract(D(2026, 12, 11), {}, "GC", 5)
        self.assertEqual([c["local_symbol"] for c in cs], ["GCG7", "GCJ7", "GCM7"])
        self.assertIs(pick, cs[0])
        pick, _ = cx.pick_contract(D(2027, 1, 25), {}, "GC", 5)
        self.assertEqual(pick["local_symbol"], "GCJ7")
        pick, _ = cx.pick_contract(D(2026, 12, 11), {}, "MGC", 5)
        self.assertEqual(pick["local_symbol"], "MGCG7")


class EntryPlanSize(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bars = cx.load_bars(write_bars(self.tmp.name))
        self.gcg7 = cx.contract_info("GC", 2027, 2, {}, D(2026, 12, 11))

    def tearDown(self):
        self.tmp.cleanup()

    def test_breakout(self):
        r = cx.opening_range_entry(self.bars, D(2026, 12, 11), DT(2026, 12, 11, 8, 45), cfg(), {})
        self.assertEqual(r["status"], "triggered")
        self.assertEqual((r["or_low"], r["or_high"], r["entry"], r["entry_time"]), (4198.2, 4206.0, 4209.3, "08:40"))
        r = cx.opening_range_entry(self.bars, D(2026, 12, 11), DT(2026, 12, 11, 8, 38), cfg(), {})
        self.assertEqual(r["status"], "waiting")
        r = cx.opening_range_entry(self.bars, D(2026, 12, 11), DT(2026, 12, 11, 8, 30), cfg(), {})
        self.assertEqual(r["status"], "forming")

    def test_yahoo_json(self):
        import calendar
        ts = [calendar.timegm(DT(2026, 12, 11, 13, 20 + 5 * i).timetuple()) for i in range(3)]
        data = {"chart": {"result": [{"timestamp": ts, "indicators": {"quote": [{
            "open": [1, 2, None], "high": [1, 2, 3], "low": [1, 2, 3], "close": [1, 2, 3], "volume": [5, 6, 7]}]}}]}}
        bars = cx.yahoo_bars(data)
        self.assertEqual([b[0] for b in bars], [DT(2026, 12, 11, 8, 20), DT(2026, 12, 11, 8, 25)])

    def plan(self, spec="GC", **kw):
        c = self.gcg7 if spec == "GC" else cx.contract_info("MGC", 2027, 2, {}, D(2026, 12, 11))
        return cx.make_plan(4209.3, "BUY", "or-mid", "2R", cx.SPECS[spec], {"or_high": 4206.0, "or_low": 4198.2},
                            c, D(2026, 12, 11))

    def test_plan_on_the_tick(self):
        p = self.plan()
        self.assertEqual((p["stop"], p["target"], p["risk_per_oz"], p["risk_per_contract_usd"]),
                         (4202.1, 4223.7, 7.2, 720.0))
        self.assertEqual(self.plan("MGC")["risk_per_contract_usd"], 72.0)

    def test_plan_refusals(self):
        gc = cx.SPECS["GC"]
        for stop, target in (("price:4210", "2R"), ("pts:0.3", "2R"), ("pts:5", "price:4200")):
            with self.assertRaises(cx.ComexError):
                cx.make_plan(4209.3, "BUY", stop, target, gc, contract=self.gcg7)
        p = cx.make_plan(4209.3, "SELL", "price:4215.04", "1R", gc, contract=self.gcg7)
        self.assertEqual((p["stop"], p["target"]), (4215.1, 4203.5))

    def test_size(self):
        c = cfg(instrument="GC", account_usd=60000, max_loss_per_trade_usd=1500, max_contracts=5,
                margin_per_contract_usd={"GC": 25000})
        s = cx.size_contracts(self.plan(), c)
        self.assertEqual((s["contracts"], s["loss_per_contract_usd"]), (2, 725.0))
        self.assertIn("max loss", s["decided_by"])
        self.assertEqual(s["max_loss_usd"], 1450.0)
        s = cx.size_contracts(self.plan(), cfg(max_loss_per_trade_usd=500))
        self.assertEqual(s["contracts"], 0)
        s = cx.size_contracts(self.plan("MGC"), cfg())            # example config: $150 max, 1 contract
        self.assertEqual((s["contracts"], s["max_loss_usd"]), (1, 74.4))

    def test_bracket_shape(self):
        b = cx.ibkr_bracket(self.plan(), 1, cfg(ibkr_account="DU1234567"), conid=123)
        e, st, tg = b["orders"]
        self.assertEqual((e["orderType"], e["side"], e["price"]), ("LMT", "BUY", 4209.3))
        self.assertEqual((st["orderType"], st["side"], st["price"], st["parentId"]), ("STP", "SELL", 4202.1, e["cOID"]))
        self.assertEqual((tg["orderType"], tg["price"], tg["parentId"]), ("LMT", 4223.7, e["cOID"]))
        self.assertEqual(b["contract"]["localSymbol"], "GCG7")
        self.assertEqual(b["contract"]["lastTradeDateOrContractMonth"], "202702")
        self.assertNotIn("leg", cx.ibkr_params(e))


class Risk(unittest.TestCase):
    def doc(self, n=1, c=None, side="BUY"):
        c = c or cfg(instrument="GC", max_loss_per_trade_usd=1500, max_daily_loss_usd=3000, account_usd=60000)
        con = cx.contract_info("GC", 2027, 2, {}, D(2026, 12, 11))
        if side == "BUY":
            p = cx.make_plan(4209.3, "BUY", "pts:7.2", "2R", cx.SPECS["GC"], contract=con, day=D(2026, 12, 11))
        else:
            p = cx.make_plan(4209.3, "SELL", "pts:7.2", "2R", cx.SPECS["GC"], contract=con, day=D(2026, 12, 11))
        b = cx.ibkr_bracket(p, n, c)
        return {"kind": "entry", "plan": p, "contract": b["contract"], "orders": b["orders"]}, c

    def check(self, doc, c, when="2026-12-11 08:45", state=None, hol=None):
        return cx.check_trade(doc, c, cx.parse_now(when), hol or {}, state or {"trades": []})

    def test_pass(self):
        d, c = self.doc()
        v, blocks, warns = self.check(d, c)
        self.assertEqual(v, "PASS", blocks)
        self.assertEqual(d["_max_loss_usd"], 725.0)
        self.assertTrue(any("conid" in w for w in warns))

    def test_blocks(self):
        d, c = self.doc()
        self.assertIn("before 08:35", self.check(d, c, when="2026-12-11 08:30")[1][0])
        self.assertIn("after 13:30", self.check(d, c, when="2026-12-11 14:00")[1][0])
        self.assertIn("halt", self.check(d, c, when="2026-12-10 17:30")[1][0])
        self.assertIn("Saturday", self.check(d, c, when="2026-12-12 10:00")[1][0])
        self.assertTrue(any("max loss" in b for b in self.check(d, dict(c, max_loss_per_trade_usd=700))[1]))
        self.assertTrue(any("reward:risk" in b for b in self.check(d, dict(c, min_reward_risk=3))[1]))
        d2, _ = self.doc(n=2)
        self.assertTrue(any("max_contracts" in b for b in self.check(d2, c)[1]))
        self.assertTrue(any("margin" in b for b in self.check(d, dict(c, account_usd=20000))[1]))

    def test_roll_window_and_expired(self):
        d, c = self.doc()
        self.assertTrue(any("first notice" in b for b in self.check(d, c, when="2027-01-25 09:00")[1]))
        self.assertTrue(any("stopped trading" in b for b in self.check(d, c, when="2027-03-01 09:00")[1]))

    def test_daily_limits(self):
        d, c = self.doc()
        st = {"trades": [{"date": "2026-12-11", "kind": "entry", "status": "paper", "max_loss_usd": 2500}]}
        self.assertTrue(any("daily loss" in b for b in self.check(d, c, state=st)[1]))
        st = {"trades": [{"date": "2026-12-11", "kind": "entry", "status": "placed", "max_loss_usd": 1}] * 2}
        self.assertTrue(any("trades:" in b for b in self.check(d, c, state=st)[1]))

    def test_paper_needs_a_paper_account(self):
        d, c = self.doc()
        self.assertTrue(any("DU" in b for b in self.check(d, dict(c, ibkr_account="U7654321"))[1]))
        self.assertEqual(self.check(d, dict(c, ibkr_account="DU7654321"))[0], "PASS")
        self.assertEqual(self.check(d, dict(c, ibkr_account="U7654321", paper=False))[0], "PASS")

    def test_short_and_format(self):
        d, c = self.doc(side="SELL")
        self.assertTrue(any("short" in b for b in self.check(d, c)[1]))
        self.assertEqual(self.check(d, dict(c, allow_short=True))[0], "PASS")
        d, c = self.doc()
        d["orders"][1]["price"] = 4202.15
        self.assertIn("tick", self.check(d, c)[1][0])
        d, c = self.doc()
        d["orders"][2]["parentId"] = "other"
        self.assertTrue(any("children" in b for b in self.check(d, c)[1]))

    def test_exit_passes_outside_the_window(self):
        d = {"kind": "exit", "contract": {"symbol": "GC", "localSymbol": "GCG7"},
             "orders": [{"leg": "exit", "side": "SELL", "quantity": 1, "orderType": "MKT"}]}
        st = {"trades": [{"date": "2026-12-11", "kind": "entry", "status": "paper", "max_loss_usd": 99999}] * 5}
        self.assertEqual(self.check(d, cfg(), when="2026-12-11 17:30", state=st)[0], "PASS")


class Yes(unittest.TestCase):
    def test_explicit_yes_only(self):
        con = cx.contract_info("GC", 2027, 2, {}, D(2026, 12, 11))
        p = cx.make_plan(4209.3, "BUY", "pts:7.2", "2R", cx.SPECS["GC"], contract=con)
        doc = {"orders": cx.ibkr_bracket(p, 1, cfg())["orders"]}
        self.assertTrue(cx.parse_yes("yes", doc)[0])
        self.assertTrue(cx.parse_yes("yes 1 at 4209.3", doc)[0])
        for bad in ("ok", "yes?", "yes to all", "yes but wait", "yes 3 contracts", ""):
            self.assertFalse(cx.parse_yes(bad, doc)[0], bad)


class EndToEnd(unittest.TestCase):
    def test_the_paper_trade(self):
        with tempfile.TemporaryDirectory() as d:
            j = lambda n: os.path.join(d, n)
            common = ["--config", EXAMPLE_CFG, "--holidays", j("none.json"), "--now", "2026-12-11 08:45"]
            self.assertEqual(run("entry", "--bars", write_bars(d), "--write", j("entry.json"), *common)[0], 0)
            with open(j("entry.json")) as fh:
                self.assertEqual(json.load(fh)["contract"]["local_symbol"], "MGCG7")   # the example config is MGC
            self.assertEqual(run("plan", "--from", j("entry.json"), "--write", j("plan.json"), *common)[0], 0)
            code, out, _ = run("size", "--plan", j("plan.json"), "--instrument", "GC", *common)
            self.assertEqual(code, 2)                                                 # the plan is MGC
            code, out, _ = run("size", "--plan", j("plan.json"), "--write", j("orders.json"), *common)
            self.assertEqual(code, 0, out)
            self.assertIn("$74.40", out)
            files = ["--orders", j("orders.json"), "--risk", j("risk.json"), "--state", j("broker.json")]
            self.assertIn("NOT READY", run("ticket", *(files + common))[1])
            self.assertEqual(run("approve", "--reply", "yes", *(files + common))[0], 2)
            self.assertEqual(run("check", *(files + common))[0], 0)
            code, out, _ = run("ticket", *(files + common))
            self.assertIn("READY", out)
            self.assertIn("MGCG7", out)
            self.assertIn('"parentId"', out)
            self.assertEqual(run("approve", "--reply", "sure", *(files + common))[0], 1)
            self.assertEqual(run("approve", "--reply", "yes", *(files + common))[0], 0)
            self.assertEqual(run("result", "--status", "placed", *(files + common))[0], 2)   # paper mode
            self.assertEqual(run("result", "--status", "paper", *(files + common))[0], 0)
            with open(j("broker.json")) as fh:
                self.assertEqual(json.load(fh)["trades"][0]["max_loss_usd"], 74.4)
            code, out, _ = run("flatten", "--contracts", "1", "--side", "sell", "--plan", j("plan.json"),
                               "--orders", j("exit.json"), *common)
            self.assertEqual(code, 0)
            self.assertEqual(run("check", "--orders", j("exit.json"), "--risk", j("risk.json"),
                                 "--state", j("broker.json"), *common)[0], 0)


class Shipped(unittest.TestCase):
    def test_example_config_is_safe(self):
        with open(EXAMPLE_CFG) as fh:
            c = json.load(fh)["comex"]
        self.assertIs(c["paper"], True)
        self.assertIs(c["require_stop"], True)
        self.assertIs(c["allow_short"], False)
        self.assertEqual(c["max_contracts"], 1)
        self.assertEqual(c["instrument"], "MGC")


if __name__ == "__main__":
    unittest.main()
