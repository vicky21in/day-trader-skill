import datetime
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr

from _load import load, ROOT

mcx = load("trader-mcx", "mcx")

D = datetime.date
EXAMPLE_CFG = os.path.join(ROOT, "trader-mcx", "config.example.json")

# Synthetic 5-minute GOLD bars for Friday 2026-12-11 (made up, not market data):
# the 09:00-09:15 range is 130959-131020, the 09:15 bar closes 131243.
BARS = [
    ("09:00", 131000, 131020, 130980, 131010),
    ("09:05", 131010, 131015, 130959, 130970),
    ("09:10", 130970, 131005, 130965, 131000),
    ("09:15", 131000, 131250, 130995, 131243),
    ("09:20", 131243, 131300, 131200, 131280),
    ("09:25", 131280, 131290, 131100, 131120),
]


def write_bars(folder, rows=BARS, day="2026-12-11"):
    path = os.path.join(folder, "bars.csv")
    with open(path, "w") as fh:
        fh.write("time,open,high,low,close,volume\n")
        for t, o, h, l, c in rows:
            fh.write("%s %s,%s,%s,%s,%s,100\n" % (day, t, o, h, l, c))
    return path


def cfg(**over):
    c = mcx.load_config(EXAMPLE_CFG)
    c.update(over)
    c["_holidays"] = {}
    return c


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = mcx.main(list(argv))
    return code, out.getvalue(), err.getvalue()


class Calendar(unittest.TestCase):
    def test_close_follows_us_daylight_saving(self):
        self.assertEqual(mcx.session_for(D(2026, 12, 11), {})[1], 23 * 60 + 55)   # US winter
        self.assertEqual(mcx.session_for(D(2026, 7, 10), {})[1], 23 * 60 + 30)    # US summer
        # 2027: US summer time runs March 14 to November 7
        self.assertEqual(mcx.session_for(D(2027, 3, 12), {})[1], 23 * 60 + 55)
        self.assertEqual(mcx.session_for(D(2027, 3, 15), {})[1], 23 * 60 + 30)
        self.assertEqual(mcx.session_for(D(2027, 11, 8), {})[1], 23 * 60 + 55)

    def test_weekend_and_holidays(self):
        self.assertIsNone(mcx.session_for(D(2026, 12, 12), {})[0])
        hol = {"2026-12-14": "closed", "2026-12-15": "evening"}
        self.assertIsNone(mcx.session_for(D(2026, 12, 14), hol)[0])
        self.assertEqual(mcx.session_for(D(2026, 12, 15), hol)[0], 17 * 60)

    def test_next_session_before_the_open_is_today(self):
        code, out, _ = run("session", "--now", "2026-12-14 00:20", "--json", "--config", EXAMPLE_CFG,
                           "--holidays", os.path.join(ROOT, "none.json"))
        self.assertEqual(json.loads(out)["next_session"], "2026-12-14 09:00 IST (today)")
        code, out, _ = run("session", "--now", "2026-12-14 23:58", "--json", "--config", EXAMPLE_CFG,
                           "--holidays", os.path.join(ROOT, "none.json"))
        self.assertEqual(json.loads(out)["next_session"], "2026-12-15 09:00 IST")

    def test_close_relative_times(self):
        self.assertEqual(mcx.resolve_time("close-30", 23 * 60 + 55), 23 * 60 + 25)
        self.assertEqual(mcx.resolve_time("22:00", 23 * 60 + 55), 22 * 60)

    def test_holiday_file_rejects_unknown_kinds(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "h.json")
            with open(p, "w") as fh:
                json.dump({"holidays": {"2027-01-26": "half"}}, fh)
            with self.assertRaises(mcx.MCXError):
                mcx.load_holidays(p)
            with open(p, "w") as fh:
                json.dump({"holidays": {"YYYY-MM-DD": "closed", "2027-01-26": "closed"}}, fh)
            self.assertEqual(mcx.load_holidays(p), {"2027-01-26": "closed"})

    def test_the_shipped_holiday_example_holds_no_real_dates(self):
        self.assertEqual(mcx.load_holidays(os.path.join(ROOT, "trader-mcx", "mcx_holidays.example.json")), {})

    def test_ist_parsing(self):
        t = mcx.parse_now("2026-12-11 09:20")
        self.assertEqual((t.hour, t.minute, t.utcoffset()), (9, 20, datetime.timedelta(hours=5, minutes=30)))
        t = mcx.parse_now("2026-12-11T03:50:00Z")
        self.assertEqual((t.hour, t.minute), (9, 20))
        t = mcx.parse_now("2026-12-11T09:20:00+0530")
        self.assertEqual((t.hour, t.minute), (9, 20))


class Contracts(unittest.TestCase):
    def test_symbols_and_expiry(self):
        self.assertEqual(mcx.tradingsymbol(D(2027, 2, 5)), "GOLD27FEBFUT")
        self.assertEqual(mcx.parse_symbol("GOLD27FEBFUT"), ("GOLD", 2027, 2))
        self.assertEqual(mcx.parse_symbol("GOLDM27JANFUT"), ("GOLDM", 2027, 1))
        self.assertIsNone(mcx.parse_symbol("GOLDPETAL27JANFUT"))
        self.assertIsNone(mcx.parse_symbol("SILVER27MARFUT"))
        # 2027-06-05 is a Saturday: the business day before
        self.assertEqual(mcx.expiry_for(2027, 6, {}), D(2027, 6, 4))
        self.assertEqual(mcx.expiry_for(2027, 2, {"2027-02-05": "closed"}), D(2027, 2, 4))
        self.assertEqual(mcx.expiry_for(2027, 2, {}, {"GOLD27FEBFUT": "2027-02-03"}), D(2027, 2, 3))

    def test_front_month_and_roll(self):
        pick, cs = mcx.pick_contract(D(2026, 12, 11), {}, None, 7)
        self.assertEqual([c["tradingsymbol"] for c in cs], ["GOLD27FEBFUT", "GOLD27APRFUT", "GOLD27JUNFUT"])
        self.assertEqual(pick["tradingsymbol"], "GOLD27FEBFUT")
        pick, _ = mcx.pick_contract(D(2027, 1, 30), {}, None, 7)
        self.assertEqual(pick["tradingsymbol"], "GOLD27APRFUT")

    def test_kite_instrument_list_offline(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "instruments_MCX.csv"), "w") as fh:
                fh.write("instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,"
                         "tick_size,lot_size,instrument_type,segment,exchange\n"
                         "111,1,GOLD27FEBFUT,GOLD,0,2027-02-05,0,1,1,FUT,MCX-FUT,MCX\n"
                         "222,2,GOLD27APRFUT,GOLD,0,2027-04-05,0,1,1,FUT,MCX-FUT,MCX\n"
                         "333,3,GOLDM27JANFUT,GOLDM,0,2027-01-05,0,1,1,FUT,MCX-FUT,MCX\n")
            code, out, _ = run("contract", "--offline", d, "--now", "2026-12-11 09:20", "--json",
                               "--config", EXAMPLE_CFG)
            self.assertEqual(code, 0)
            res = json.loads(out)
            self.assertEqual(res["trade"], "GOLD27FEBFUT")
            self.assertEqual(len(res["contracts"]), 2)


class Money(unittest.TestCase):
    def test_indian_grouping(self):
        self.assertEqual(mcx.inr(13124300), "Rs 1,31,24,300")
        self.assertEqual(mcx.inr(2300.33), "Rs 2,300.33")
        self.assertEqual(mcx.inr(999), "Rs 999")

    def test_ticks(self):
        self.assertEqual(mcx.to_tick(130989.5, 1, "down"), 130989)
        self.assertEqual(mcx.to_tick(130989.5, 1, "up"), 130990)
        self.assertTrue(mcx.on_tick(131243.0, 1))
        self.assertFalse(mcx.on_tick(131243.5, 1))

    def test_round_trip_costs(self):
        c = mcx.round_trip_costs(131243, 130989, 1, "BUY", mcx.DEFAULTS["costs"])
        # CTT on the sell side alone is 0.01% of Rs 1,30,98,900 = Rs 1,309.89
        self.assertGreater(c, 1309.89)
        self.assertAlmostEqual(c, 2300.33, places=2)
        # brokerage is Rs 20 an order whatever the lots, so 2 lots cost less than twice 1 lot
        self.assertAlmostEqual(mcx.round_trip_costs(131243, 130989, 2, "BUY", mcx.DEFAULTS["costs"]),
                               4553.46, places=2)


class EntryAndPlan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bars = mcx.load_bars(write_bars(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_breakout_triggers_on_the_first_close_above(self):
        r = mcx.opening_range_entry(self.bars, D(2026, 12, 11), mcx.parse_now("2026-12-11 10:00"), cfg())
        self.assertEqual(r["status"], "triggered")
        self.assertEqual((r["or_low"], r["or_high"], r["entry"], r["entry_time"]), (130959, 131020, 131243, "09:20"))

    def test_bar_still_forming_is_not_a_trigger(self):
        r = mcx.opening_range_entry(self.bars, D(2026, 12, 11), mcx.parse_now("2026-12-11 09:18"), cfg())
        self.assertEqual(r["status"], "waiting")
        r = mcx.opening_range_entry(self.bars, D(2026, 12, 11), mcx.parse_now("2026-12-11 09:10"), cfg())
        self.assertEqual(r["status"], "forming")
        r = mcx.opening_range_entry(self.bars, D(2026, 12, 11), mcx.parse_now("2026-12-11 08:50"), cfg())
        self.assertEqual(r["status"], "not-open")

    def test_short_needs_a_close_below(self):
        r = mcx.opening_range_entry(self.bars, D(2026, 12, 11), mcx.parse_now("2026-12-11 10:00"), cfg(), side="SELL")
        self.assertEqual(r["status"], "waiting")

    def test_plan_or_mid_2r(self):
        rng = {"or_high": 131020, "or_low": 130959}
        p = mcx.make_plan(131243, "BUY", "or-mid", "2R", cfg(), rng, "GOLD27FEBFUT", D(2026, 12, 11))
        self.assertEqual((p["stop"], p["target"], p["risk_points"], p["risk_per_lot_inr"]),
                         (130989, 131751, 254, 25400))

    def test_plan_refusals(self):
        with self.assertRaises(mcx.MCXError):
            mcx.make_plan(131000, "BUY", "price:131100", "2R", cfg())
        with self.assertRaises(mcx.MCXError):
            mcx.make_plan(131000, "BUY", "pts:5", "2R", cfg())          # too tight
        with self.assertRaises(mcx.MCXError):
            mcx.make_plan(131000, "BUY", "pts:100", "price:130900", cfg())

    def test_short_plan_rounds_the_stop_up(self):
        p = mcx.make_plan(131000, "SELL", "price:131100.4", "1R", cfg())
        self.assertEqual((p["stop"], p["target"]), (131101, 130899))


class SizeAndRisk(unittest.TestCase):
    def plan(self):
        return mcx.make_plan(131243, "BUY", "or-mid", "2R", cfg(), {"or_high": 131020, "or_low": 130959},
                             "GOLD27FEBFUT", D(2026, 12, 11))

    def doc(self, c, lots=None):
        p = self.plan()
        s = mcx.size_lots(p, c)
        return {"kind": "entry", "plan": p, "sizing": s, "orders": mcx.kite_orders(p, lots or max(s["lots"], 1), c)}

    def test_one_lot_fits_thirty_thousand(self):
        s = mcx.size_lots(self.plan(), cfg())
        self.assertEqual(s["lots"], 1)
        self.assertAlmostEqual(s["max_loss_inr"], 27700.33, places=2)

    def test_refuses_when_one_lot_is_too_much(self):
        s = mcx.size_lots(self.plan(), cfg(max_loss_per_trade_inr=20000))
        self.assertEqual(s["lots"], 0)
        self.assertIn("max loss", s["decided_by"])

    def test_margin_limits_lots(self):
        s = mcx.size_lots(self.plan(), cfg(max_lots=5, max_loss_per_trade_inr=200000,
                                           margin_per_lot_inr=1000000, capital_inr=2500000))
        self.assertEqual(s["lots"], 2)
        self.assertIn("margin", s["decided_by"])

    def test_kite_orders_shape(self):
        o = mcx.kite_orders(self.plan(), 1, cfg())
        self.assertEqual([x["leg"] for x in o], ["entry", "stop", "target"])
        self.assertEqual((o[1]["order_type"], o[1]["trigger_price"], o[1]["price"]), ("SL", 130989, 130969))
        for x in o:
            params = mcx.kite_params(x)
            self.assertNotIn("leg", params)
            self.assertEqual((params["exchange"], params["variety"], params["quantity"]), ("MCX", "regular", 1))

    def check(self, doc, c=None, when="2026-12-11 10:00", state=None):
        c = c or cfg()
        return mcx.check_trade(doc, c, mcx.parse_now(when), {}, state or {"trades": []})

    def test_pass(self):
        v, blocks, warns = self.check(self.doc(cfg()))
        self.assertEqual(v, "PASS", blocks)

    def test_blocks(self):
        c = cfg()
        self.assertIn("window", self.check(self.doc(c), when="2026-12-11 09:10")[1][0])
        self.assertIn("window", self.check(self.doc(c), when="2026-12-11 23:00")[1][0])
        self.assertIn("closed", self.check(self.doc(c), when="2026-12-12 10:00")[1][0])
        self.assertTrue(any("loss" in b for b in self.check(self.doc(c), c=cfg(max_loss_per_trade_inr=20000))[1]))
        self.assertTrue(any("max_lots" in b for b in self.check(self.doc(c, lots=2))[1]))
        self.assertTrue(any("reward:risk" in b for b in self.check(self.doc(c), c=cfg(min_reward_risk=3))[1]))

    def test_roll_window_blocks_entries(self):
        doc = self.doc(cfg())
        v, blocks, _ = self.check(doc, when="2027-02-01 10:00")
        self.assertTrue(any("roll window" in b for b in blocks))

    def test_daily_limits_count_logged_entries(self):
        state = {"trades": [{"date": "2026-12-11", "kind": "entry", "status": "paper", "max_loss_inr": 40000}]}
        blocks = self.check(self.doc(cfg()), state=state)[1]
        self.assertTrue(any("daily loss" in b for b in blocks))
        state = {"trades": [{"date": "2026-12-11", "kind": "entry", "status": "placed", "max_loss_inr": 1}] * 2}
        blocks = self.check(self.doc(cfg()), state=state)[1]
        self.assertTrue(any("trades" in b for b in blocks))

    def test_short_needs_allow_short(self):
        p = mcx.make_plan(131000, "SELL", "pts:200", "2R", cfg(), symbol="GOLD27FEBFUT")
        doc = {"kind": "entry", "plan": p, "orders": mcx.kite_orders(p, 1, cfg())}
        self.assertTrue(any("short" in b for b in self.check(doc)[1]))
        self.assertEqual(self.check(doc, c=cfg(allow_short=True))[0], "PASS")

    def test_off_tick_price_blocks(self):
        doc = self.doc(cfg())
        doc["orders"][0]["price"] = 131243.5
        self.assertIn("tick", self.check(doc)[1][0])

    def test_exit_is_never_blocked_by_a_day_limit_or_the_clock(self):
        doc = {"kind": "exit", "orders": [{"leg": "exit", "variety": "regular", "exchange": "MCX",
                                           "tradingsymbol": "GOLD27FEBFUT", "transaction_type": "SELL",
                                           "quantity": 1, "product": "MIS", "order_type": "MARKET",
                                           "validity": "DAY"}]}
        state = {"trades": [{"date": "2026-12-11", "kind": "entry", "status": "paper", "max_loss_inr": 999999}] * 9}
        self.assertEqual(self.check(doc, when="2026-12-11 23:59", state=state)[0], "PASS")


class Yes(unittest.TestCase):
    def doc(self):
        p = mcx.make_plan(131243, "BUY", "pts:254", "2R", cfg(), symbol="GOLD27FEBFUT")
        return {"orders": mcx.kite_orders(p, 1, cfg())}

    def test_only_an_explicit_yes(self):
        d = self.doc()
        self.assertTrue(mcx.parse_yes("yes", d)[0])
        self.assertTrue(mcx.parse_yes("Yes, 1 lot at 131243", d)[0])
        for bad in ("ok", "sure", "yes?", "yes to all", "yes but wait", "", "yes 2 lots"):
            self.assertFalse(mcx.parse_yes(bad, d)[0], bad)


class EndToEnd(unittest.TestCase):
    def test_the_whole_paper_trade(self):
        with tempfile.TemporaryDirectory() as d:
            bars = write_bars(d)
            j = lambda n: os.path.join(d, n)
            common = ["--config", EXAMPLE_CFG, "--holidays", j("none.json")]
            now = ["--now", "2026-12-11 10:00"]
            self.assertEqual(run("entry", "--bars", bars, "--write", j("entry.json"), *(common + now))[0], 0)
            self.assertEqual(run("plan", "--from", j("entry.json"), "--write", j("plan.json"), *(common + now))[0], 0)
            self.assertEqual(run("size", "--plan", j("plan.json"), "--write", j("orders.json"), *(common + now))[0], 0)
            files = ["--orders", j("orders.json"), "--risk", j("risk.json"), "--state", j("broker.json")]
            code, out, _ = run("ticket", *(files + common + now))
            self.assertIn("NOT READY", out)
            code, out, _ = run("approve", "--reply", "yes", *(files + common + now))
            self.assertEqual(code, 2)   # no risk PASS yet
            self.assertEqual(run("check", *(files + common + now))[0], 0)
            code, out, _ = run("ticket", *(files + common + now))
            self.assertIn("READY", out)
            self.assertIn("PAPER", out)
            self.assertIn('"tradingsymbol": "GOLD27FEBFUT"', out)
            self.assertEqual(run("approve", "--reply", "ok", *(files + common + now))[0], 1)
            self.assertEqual(run("approve", "--reply", "yes", *(files + common + now))[0], 0)
            # paper config refuses a live record
            self.assertEqual(run("result", "--status", "placed", *(files + common + now))[0], 2)
            self.assertEqual(run("result", "--status", "paper", *(files + common + now))[0], 0)
            with open(j("broker.json")) as fh:
                trades = json.load(fh)["trades"]
            self.assertEqual(trades[0]["status"], "paper")
            self.assertAlmostEqual(trades[0]["max_loss_inr"], 27700.33, places=2)
            # a second identical trade would take the day to 55,400: still under 60,000
            self.assertEqual(run("check", "--no-write", *(files + common + ["--now", "2026-12-11 10:30"]))[0], 0)


class GoldMini(unittest.TestCase):
    """GOLDM: 100 g lot, quoted per 10 g, so a Rs 1 move is Rs 10 a lot; monthly contracts."""

    def plan(self, c=None):
        return mcx.make_plan(131243, "BUY", "or-mid", "2R", c or cfg(), {"or_high": 131020, "or_low": 130959},
                             "GOLDM27JANFUT", D(2026, 12, 11))

    def test_spec(self):
        s = mcx.spec_for("GOLDM27JANFUT")
        self.assertEqual((s["name"], s["multiplier"], s["tick"], s["lot"]), ("GOLDM", 10, 1.0, "100 g"))
        self.assertIs(mcx.spec_for("gold"), mcx.SPECS["GOLD"])
        with self.assertRaises(mcx.MCXError):
            mcx.spec_for("SILVER")

    def test_monthly_contracts(self):
        pick, cs = mcx.pick_contract(D(2026, 12, 11), {}, None, 7, "GOLDM")
        self.assertEqual([c["tradingsymbol"] for c in cs], ["GOLDM27JANFUT", "GOLDM27FEBFUT", "GOLDM27MARFUT"])
        self.assertEqual(pick["expiry"], "2027-01-05")
        # inside the roll window the next month is the one to trade
        pick, _ = mcx.pick_contract(D(2026, 12, 31), {}, None, 7, "GOLDM")
        self.assertEqual(pick["tradingsymbol"], "GOLDM27FEBFUT")

    def test_a_tenth_of_the_risk(self):
        p = self.plan()
        self.assertEqual((p["instrument"], p["stop"], p["target"], p["risk_per_lot_inr"]), ("GOLDM", 130989, 131751, 2540))
        costs = mcx.round_trip_costs(131243, 130989, 1, "BUY", mcx.DEFAULTS["costs"], 10)
        self.assertLess(costs, 300)

    def test_sizes_where_gold_refuses(self):
        c = cfg(max_loss_per_trade_inr=20000, max_lots=10, capital_inr=2000000, margin_per_lot_inr={"GOLDM": 160000})
        gold = mcx.size_lots(mcx.make_plan(131243, "BUY", "pts:254", "2R", c, symbol="GOLD27FEBFUT"), c)
        self.assertEqual(gold["lots"], 0)
        s = mcx.size_lots(self.plan(c), c)
        self.assertEqual(s["lots"], 7)          # 20,000 / (2,540 + charges) = 7.2
        self.assertIn("max loss", s["decided_by"])
        self.assertEqual(s["margin_per_lot_inr"], 160000)
        self.assertLessEqual(s["max_loss_inr"], 20000)

    def test_orders_ticket_and_check(self):
        c = cfg(max_lots=3)
        p = self.plan(c)
        doc = {"kind": "entry", "plan": p, "sizing": mcx.size_lots(p, c), "orders": mcx.kite_orders(p, 3, c)}
        self.assertEqual(doc["orders"][0]["tradingsymbol"], "GOLDM27JANFUT")
        self.assertIn("(300 g)", mcx.plain_ticket(doc)[0])
        v, blocks, _ = mcx.check_trade(doc, c, mcx.parse_now("2026-12-11 10:00"), {}, {"trades": []})
        self.assertEqual(v, "PASS", blocks)
        # the loss check uses Rs 10 a point, not GOLD's Rs 100
        self.assertLess(doc["_max_loss_inr"], 9000)
        v, blocks, _ = mcx.check_trade(doc, c, mcx.parse_now("2026-12-30 10:00"), {}, {"trades": []})
        self.assertTrue(any("roll window" in b and "GOLDM" in b for b in blocks))

    def test_end_to_end_with_the_flag(self):
        with tempfile.TemporaryDirectory() as d:
            bars = write_bars(d)
            j = lambda n: os.path.join(d, n)
            common = ["--config", EXAMPLE_CFG, "--holidays", j("none.json"), "--now", "2026-12-11 10:00",
                      "--instrument", "GOLDM"]
            self.assertEqual(run("entry", "--bars", bars, "--write", j("entry.json"), *common)[0], 0)
            with open(j("entry.json")) as fh:
                self.assertEqual(json.load(fh)["tradingsymbol"], "GOLDM27JANFUT")
            self.assertEqual(run("plan", "--from", j("entry.json"), "--write", j("plan.json"), *common)[0], 0)
            code, out, _ = run("size", "--plan", j("plan.json"), "--write", j("orders.json"), *common)
            self.assertEqual(code, 0, out)
            self.assertIn("Rs 2,540", out)
            code, out, _ = run("contract", *common)
            self.assertIn("GOLDM27JANFUT", out)
            self.assertIn("Lot 100 g", out)


class Shipped(unittest.TestCase):
    def test_example_config_is_safe(self):
        with open(EXAMPLE_CFG) as fh:
            c = json.load(fh)["mcx"]
        self.assertIs(c["paper"], True)
        self.assertIs(c["require_stop"], True)
        self.assertIs(c["allow_short"], False)
        self.assertEqual(c["max_lots"], 1)


if __name__ == "__main__":
    unittest.main()
