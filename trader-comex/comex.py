#!/usr/bin/env python3
"""COMEX gold futures with Interactive Brokers, for trader-comex. Standard library only.

One tool for the whole day trade on COMEX gold. It never places an order.

    GC   100 troy oz, quoted in dollars an ounce, tick $0.10 = $10 a contract
    MGC   10 troy oz (Micro Gold),                tick $0.10 = $1 a contract

    python3 comex.py session                         # is Globex open, the day-trade window, flat-by (ET)
    python3 comex.py contract                        # which contract, first notice day, roll
    python3 comex.py bars --date 2026-12-11          # Yahoo 5-minute bars (GC=F) -> CSV
    python3 comex.py entry --bars trader/comex/bars-GC-2026-12-11.csv --write
    python3 comex.py plan --stop or-mid --target 2R --write          # trader/comex/plan.json
    python3 comex.py size --write                    # contracts -> trader/comex/orders.json (IBKR bracket)
    python3 comex.py check                           # PASS / BLOCK -> trader/state/comex_risk.json
    python3 comex.py ticket                          # plain ticket + IBKR JSON, READY or not
    python3 comex.py approve --reply "yes"           # the user's reply, word for word
    python3 comex.py result --status paper           # or placed --order-id ID
    python3 comex.py flatten --contracts 1 --side sell

Times are New York time (ET), daylight saving handled without tz files.
--now "2026-12-11 10:00" pins the clock (ET; add Z or an offset for another zone).
Pick the contract with "instrument" in the config or --instrument MGC.

Settings live in trader/config.json under "comex" (see config.example.json in
this folder). CME holidays and early halts live in trader/cme_holidays.json:
the tool ships no holiday list, because CME publishes it each year.
"""

import argparse
import csv
import datetime
import hashlib
import json
import math
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

MONTH_CODES = {1: "F", 2: "G", 3: "H", 4: "J", 5: "K", 6: "M", 7: "N", 8: "Q", 9: "U", 10: "V", 11: "X", 12: "Z"}
CODE_MONTHS = {v: k for k, v in MONTH_CODES.items()}
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

# The liquid months are Feb, Apr, Jun, Aug, Oct, Dec. CME and IBKR's own
# contract details (first notice day, last trade date) win over these rules.
SPECS = {
    "GC": {"name": "GC", "title": "COMEX Gold", "ounces": 100, "multiplier": 100, "tick": 0.10,
           "active_months": [2, 4, 6, 8, 10, 12], "exchange": "COMEX", "yahoo": "GC=F",
           "settlement": "physical delivery"},
    "MGC": {"name": "MGC", "title": "COMEX Micro Gold", "ounces": 10, "multiplier": 10, "tick": 0.10,
            "active_months": [2, 4, 6, 8, 10, 12], "exchange": "COMEX", "yahoo": "MGC=F",
            "settlement": "physical delivery"},
}
LOCAL_RE = re.compile(r"^(MGC|GC)([FGHJKMNQUVXZ])(\d{1,2})$")

DEFAULTS = {
    "instrument": "GC",
    "account_usd": None,
    "cash_buffer_pct": 10,
    "margin_per_contract_usd": None,   # IBKR's initial margin, from its contract details or order preview
    "margin_pct_estimate": 8,          # used only when margin_per_contract_usd is missing, and said so
    "max_contracts": 1,
    "max_loss_per_trade_usd": 1500,
    "max_daily_loss_usd": 3000,
    "max_trades_per_day": 2,
    "min_reward_risk": 1.0,
    "require_stop": True,
    "or_start": "08:20",               # the COMEX day-session open
    "or_minutes": 15,
    "no_entries_before": "08:35",
    "no_entries_after": "13:30",
    "flat_by": "16:30",                # before the 17:00 daily halt
    "roll_days": 5,                    # no new entries this close to first notice day
    "allow_short": False,
    "paper": True,
    "ibkr_account": None,              # paper accounts start with DU
    "fees_per_side_usd": {"GC": 2.50, "MGC": 1.20},
}

YES_WORDS = ("yes", "y")
BATCH_WORDS = {"all", "both", "everything", "every"}
DOUBT_WORDS = {"but", "if", "maybe", "unless", "wait", "not", "no", "don't", "dont", "hold"}
YAHOO = "https://query2.finance.yahoo.com/v8/finance/chart/"


class ComexError(Exception):
    pass


# ---------------------------------------------------------------- time (New York, no tz files)

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """-4 in US daylight time, -5 otherwise (2:00 a.m. second Sunday of March to first Sunday of November)."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))
    return -4 if start <= utc.replace(tzinfo=None) < end else -5


def utc_to_et(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def parse_now(text):
    """'2026-12-11 10:00' (ET) or ISO with Z / an offset -> naive New York time."""
    if not text:
        return utc_to_et(datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None))
    t = text.strip().replace("T", " ")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?: (\d{1,2}):(\d{2})(?::(\d{2}))?)?\s*(Z|[+-]\d{2}:?\d{2})?$", t)
    if not m:
        raise ComexError("cannot read the time %r: use YYYY-MM-DD HH:MM (New York time)" % text)
    d = datetime.date.fromisoformat(m.group(1))
    local = datetime.datetime(d.year, d.month, d.day, int(m.group(2) or 0), int(m.group(3) or 0), int(m.group(4) or 0))
    off = m.group(5)
    if not off:
        return local
    if off == "Z":
        return utc_to_et(local)
    off = off.replace(":", "")
    sign = 1 if off[0] == "+" else -1
    utc = local - sign * datetime.timedelta(hours=int(off[1:3]), minutes=int(off[3:5]))
    return utc_to_et(utc)


def hhmm(text):
    h, m = str(text).split(":")
    return int(h) * 60 + int(m)


def fmt_min(minutes):
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def load_holidays(path):
    """{"YYYY-MM-DD": "closed" | "HH:MM"} - closed all day, or an early halt at HH:MM ET."""
    if not path or not os.path.exists(path):
        return {}
    data = read_json(path, "the CME holiday list")
    days = data.get("holidays", data) if isinstance(data, dict) else {}
    out = {}
    for k, v in days.items():
        if not re.match(r"^\d{4}-\d{2}-\d{2}$", k):
            continue
        v = str(v).strip()
        if v != "closed" and not re.match(r"^\d{1,2}:\d{2}$", v):
            raise ComexError("holiday %s: use \"closed\" or an early-halt time \"HH:MM\", not %r" % (k, v))
        out[k] = v
    return out


def globex_status(now, holidays):
    """(open?, why). Globex metals: Sunday 18:00 to Friday 17:00 ET, with a 17:00-18:00 halt each day."""
    d, wd, m = now.date(), now.weekday(), now.hour * 60 + now.minute
    h = holidays.get(d.isoformat())
    if h == "closed":
        return False, "CME holiday (trader/cme_holidays.json)"
    if h and m >= hhmm(h) and m < 18 * 60:
        return False, "early halt at %s ET for the holiday" % h
    if wd == 5:
        return False, "Saturday"
    if wd == 6:
        return (m >= 18 * 60), ("Sunday: opens at 18:00 ET" if m < 18 * 60 else "")
    if wd == 4 and m >= 17 * 60:
        return False, "the weekend: Globex reopens Sunday 18:00 ET"
    if 17 * 60 <= m < 18 * 60:
        return False, "the daily halt, 17:00 to 18:00 ET"
    return True, ""


def day_window(day, cfg, holidays):
    """The day-trade window for an ET date: (or_start, entries_from, entries_until, flat_by) in minutes, or None."""
    if day.weekday() >= 5 or holidays.get(day.isoformat()) == "closed":
        return None
    halt = holidays.get(day.isoformat())
    end = hhmm(halt) if halt else 17 * 60
    w = {"or_start": hhmm(cfg["or_start"]), "entries_from": hhmm(cfg["no_entries_before"]),
         "entries_until": hhmm(cfg["no_entries_after"]), "flat_by": hhmm(cfg["flat_by"]), "halt": end}
    w["flat_by"] = min(w["flat_by"], end - 30)
    w["entries_until"] = min(w["entries_until"], w["flat_by"] - 30)
    return w


def holiday_note(holidays, day):
    if str(day.year) not in {k[:4] for k in holidays}:
        return ("no CME holidays listed for %d in trader/cme_holidays.json: only weekends count as closed, "
                "and first notice days ignore holidays. Add the year from CME's holiday calendar." % day.year)
    return ""


# ---------------------------------------------------------------- files and numbers

def read_json(path, what, required=True):
    if not os.path.exists(path):
        if required:
            raise ComexError("%s not found at %s" % (what, path))
        return None
    with open(path, encoding="utf-8") as fh:
        try:
            return json.load(fh)
        except ValueError as e:
            raise ComexError("%s at %s is not valid JSON: %s" % (what, path, e))


def write_json(path, data):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


def load_config(path):
    raw = read_json(path, "the config", required=False) or {}
    sect = raw.get("comex", {}) if isinstance(raw, dict) else {}
    cfg = dict(DEFAULTS)
    cfg["fees_per_side_usd"] = dict(DEFAULTS["fees_per_side_usd"])
    for k, v in sect.items():
        if k == "fees_per_side_usd" and isinstance(v, dict):
            cfg[k].update(v)
        else:
            cfg[k] = v
    return cfg


def usd(v):
    return ("-" if v < 0 else "") + "${:,.2f}".format(abs(v))


def px(v):
    return "%.2f" % v if abs(v * 10 - round(v * 10)) > 1e-6 else "%.1f" % v


def num(v):
    return ("%.2f" % v).rstrip("0").rstrip(".")


def to_tick(price, tick, how):
    q = price / tick
    if how == "down":
        n = math.floor(q + 1e-6)
    elif how == "up":
        n = math.ceil(q - 1e-6)
    else:
        n = math.floor(q + 0.5 + 1e-6)
    return round(n * tick, 2)


def on_tick(price, tick):
    return abs(price / tick - round(price / tick)) < 1e-6


def fees(cfg, spec, contracts):
    """Round-trip commissions and exchange fees, an estimate from the config."""
    f = cfg["fees_per_side_usd"]
    per_side = float(f.get(spec["name"], 0) if isinstance(f, dict) else f)
    return round(per_side * 2 * contracts, 2)


# ---------------------------------------------------------------- contracts

def spec_for(name_or_local):
    key = (name_or_local or "GC").upper()
    if key in SPECS:
        return SPECS[key]
    m = LOCAL_RE.match(key)
    if m:
        return SPECS[m.group(1)]
    raise ComexError("unknown instrument %r: this skill covers GC and MGC" % name_or_local)


def is_business_day(d, holidays):
    return d.weekday() < 5 and holidays.get(d.isoformat()) != "closed"


def last_business_day(year, month, holidays):
    d = (datetime.date(year + (month == 12), month % 12 + 1, 1) - datetime.timedelta(days=1))
    while not is_business_day(d, holidays):
        d -= datetime.timedelta(days=1)
    return d


def contract_dates(year, month, holidays):
    """First notice day: the last business day of the month before. Last trade: the third last business day."""
    py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
    fnd = last_business_day(py, pm, holidays)
    d = last_business_day(year, month, holidays)
    n = 1
    while n < 3:
        d -= datetime.timedelta(days=1)
        if is_business_day(d, holidays):
            n += 1
    return fnd, d


def local_symbol(name, year, month):
    """IBKR's local symbol: GCG7 = GC February 2027."""
    return "%s%s%d" % (name, MONTH_CODES[month], year % 10)


def parse_local(sym, today):
    """'GCG7' -> ('GC', 2027, 2), the decade nearest to today."""
    m = LOCAL_RE.match((sym or "").upper())
    if not m:
        return None
    month = CODE_MONTHS[m.group(2)]
    digits = m.group(3)
    if len(digits) == 2:
        year = 2000 + int(digits)
    else:
        year = today.year - today.year % 10 + int(digits)
        if year < today.year - 1:
            year += 10
    return m.group(1), year, month


def contract_info(name, year, month, holidays, today):
    fnd, ltd = contract_dates(year, month, holidays)
    return {"instrument": name, "local_symbol": local_symbol(name, year, month),
            "contract_month": "%d%02d" % (year, month), "label": "%s %s %d" % (name, MONTHS[month - 1], year),
            "first_notice": fnd.isoformat(), "last_trade": ltd.isoformat(),
            "days_to_first_notice": (fnd - today).days}


def contracts(today, holidays, name="GC", count=3):
    out = []
    y, m = today.year, today.month
    while len(out) < count:
        if m in SPECS[name]["active_months"]:
            c = contract_info(name, y, m, holidays, today)
            if c["days_to_first_notice"] >= 0:
                out.append(c)
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def pick_contract(today, holidays, name, roll_days):
    cs = contracts(today, holidays, name)
    return (cs[1] if cs[0]["days_to_first_notice"] <= roll_days else cs[0]), cs


def info_for_local(sym, holidays, today):
    p = parse_local(sym, today)
    if not p:
        return None
    return contract_info(p[0], p[1], p[2], holidays, today)


# ---------------------------------------------------------------- bars

def load_bars(path):
    """CSV (time ET, open, high, low, close[, volume]) or a Yahoo chart JSON -> [(naive ET, o, h, l, c, v)]."""
    if not os.path.exists(path):
        raise ComexError("bars file not found: %s" % path)
    if path.endswith(".json"):
        return yahoo_bars(read_json(path, "Yahoo chart JSON"))
    out = []
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rdr = csv.DictReader(fh)
        if not rdr.fieldnames:
            raise ComexError("%s is empty" % path)
        cols = {c.strip().lower(): c for c in rdr.fieldnames}
        tcol = next((cols[c] for c in ("datetime", "time", "date", "timestamp") if c in cols), None)
        need = [c for c in ("open", "high", "low", "close") if c not in cols]
        if tcol is None or need:
            raise ComexError("%s needs columns time, open, high, low, close; missing %s" % (path, ", ".join(need or ["time"])))
        for r in rdr:
            if not (r.get(tcol) or "").strip():
                continue
            vol = r.get(cols["volume"]) if "volume" in cols else ""
            out.append((parse_now(r[tcol]), float(r[cols["open"]]), float(r[cols["high"]]),
                        float(r[cols["low"]]), float(r[cols["close"]]), float(vol or 0)))
    out.sort(key=lambda b: b[0])
    return out


def yahoo_bars(data):
    try:
        res = data["chart"]["result"][0]
        q = res["indicators"]["quote"][0]
        ts = res["timestamp"]
    except (KeyError, IndexError, TypeError):
        raise ComexError("not a Yahoo chart response")
    out = []
    for i, t in enumerate(ts):
        o, h, l, c = q["open"][i], q["high"][i], q["low"][i], q["close"][i]
        if None in (o, h, l, c):
            continue
        et = utc_to_et(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=t))
        out.append((et, float(o), float(h), float(l), float(c), float((q.get("volume") or [0] * len(ts))[i] or 0)))
    return out


def bar_minutes(bars):
    gaps = [int((b[0] - a[0]).total_seconds() // 60) for a, b in zip(bars, bars[1:])]
    gaps = [g for g in gaps if g > 0]
    return min(gaps) if gaps else 5


def opening_range_entry(bars, day, now, cfg, holidays, side="BUY", level=None):
    w = day_window(day, cfg, holidays)
    if not w:
        return {"status": "closed", "date": day.isoformat(), "why": "no trading on %s" % day.isoformat()}
    or_start, or_end = w["or_start"], w["or_start"] + int(cfg["or_minutes"])
    todays = [b for b in bars if b[0].date() == day and b[0].hour * 60 + b[0].minute < w["halt"]]
    if not todays:
        return {"status": "no-bars", "date": day.isoformat(), "why": "no bars for %s in the file" % day.isoformat()}
    step = bar_minutes(todays)
    now_min = now.hour * 60 + now.minute if now.date() == day else (24 * 60 if now.date() > day else -1)

    def mins(b):
        return b[0].hour * 60 + b[0].minute

    done = [b for b in todays if mins(b) + step <= now_min]
    base = {"date": day.isoformat(), "interval_min": step, "or_start": fmt_min(or_start),
            "or_end": fmt_min(or_end), "side": side}
    if now_min < or_start and level is None:
        return dict(base, status="not-open", why="the range starts at %s ET" % fmt_min(or_start))
    rng = [b for b in done if or_start <= mins(b) < or_end]
    if level is None and (now_min < or_end or not rng):
        return dict(base, status="forming", why="the opening range ends at %s ET" % fmt_min(or_end))
    if rng:
        base["or_high"] = max(b[2] for b in rng)
        base["or_low"] = min(b[3] for b in rng)
    line = level if level is not None else (base["or_high"] if side == "BUY" else base["or_low"])
    base["trigger_level"] = line
    start = or_end if level is None else max(or_start, w["entries_from"])
    for b in done:
        t = mins(b)
        if t < start:
            continue
        if t + step > w["entries_until"]:
            break
        if (b[4] > line) if side == "BUY" else (b[4] < line):
            return dict(base, status="triggered", entry=b[4], bar_time=fmt_min(t), entry_time=fmt_min(t + step))
    if now_min >= w["entries_until"]:
        return dict(base, status="expired", why="no close past %s before %s ET" % (px(line), fmt_min(w["entries_until"])))
    last = done[-1][4] if done else None
    return dict(base, status="waiting", last_close=last,
                distance=None if last is None else round((line - last) if side == "BUY" else (last - line), 2))


# ---------------------------------------------------------------- plan and size

def make_plan(entry, side, stop_rule, target_rule, spec, rng=None, contract=None, day=None):
    tick, long_ = spec["tick"], side == "BUY"
    rng = rng or {}
    rule = stop_rule.lower()
    if rule == "or-mid":
        if "or_high" not in rng:
            raise ComexError("an or-mid stop needs the opening range (run entry first or give --or-high/--or-low)")
        raw, why = (rng["or_high"] + rng["or_low"]) / 2.0, "opening-range midpoint"
    elif rule in ("or-low", "or-high", "or-far"):
        if "or_high" not in rng:
            raise ComexError("this stop needs the opening range")
        raw, why = (rng["or_low"], "opening-range low") if long_ else (rng["or_high"], "opening-range high")
    elif rule.startswith("price:"):
        raw, why = float(rule[6:]), "your price"
    elif rule.startswith("pts:"):
        d = float(rule[4:])
        raw, why = (entry - d if long_ else entry + d), "$%s an ounce from the entry" % num(d)
    else:
        raise ComexError("unknown stop %r: or-mid, or-low (or-high for a short), price:X or pts:X" % stop_rule)
    stop = to_tick(raw, tick, "down" if long_ else "up")
    if (long_ and stop >= entry) or (not long_ and stop <= entry):
        raise ComexError("the stop %s is on the wrong side of the entry %s" % (px(stop), px(entry)))
    risk = round(abs(entry - stop), 2)
    min_risk = max(5 * tick, entry * 0.0003)
    if risk < min_risk - 1e-9:
        raise ComexError("a $%s stop is too tight for gold (minimum $%s an ounce): normal noise would hit it"
                         % (num(risk), num(math.ceil(min_risk * 10) / 10.0)))
    t = target_rule.lower()
    if t.endswith("r"):
        rr = float(t[:-1])
        if rr <= 0:
            raise ComexError("the target must be more than 0R")
        target, twhy = to_tick(entry + rr * risk if long_ else entry - rr * risk, tick, "nearest"), "%sR" % num(rr)
    elif t.startswith("price:"):
        target, twhy = to_tick(float(t[6:]), tick, "nearest"), "your price"
    else:
        raise ComexError("unknown target %r: 2R, 1R, 1.5R or price:X" % target_rule)
    if (long_ and target <= entry) or (not long_ and target >= entry):
        raise ComexError("the target %s is on the wrong side of the entry %s" % (px(target), px(entry)))
    return {"instrument": spec["name"], "contract": contract, "side": side,
            "date": day.isoformat() if day else None, "entry": entry, "stop": stop,
            "stop_rule": "%s (%s)" % (stop_rule, why), "target": target, "target_rule": twhy,
            "risk_per_oz": risk, "risk_per_contract_usd": round(risk * spec["multiplier"], 2),
            "reward_risk": round(abs(target - entry) / risk, 2),
            "opening_range": {k: rng[k] for k in ("or_high", "or_low", "or_start", "or_end") if k in rng}}


def margin_per_contract(cfg, price, spec):
    m = cfg.get("margin_per_contract_usd")
    if isinstance(m, dict):
        m = m.get(spec["name"])
    if m:
        return float(m), "your margin_per_contract_usd"
    est = price * spec["multiplier"] * float(cfg["margin_pct_estimate"]) / 100.0
    return est, ("an ESTIMATE at %s%% of the contract value; set margin_per_contract_usd from IBKR's "
                 "margin for this contract" % num(cfg["margin_pct_estimate"]))


def size_contracts(plan, cfg):
    spec = SPECS[plan["instrument"]]
    loss_per = plan["risk_per_contract_usd"] + fees(cfg, spec, 1)
    limits = []
    if cfg.get("max_loss_per_trade_usd"):
        limits.append(("max loss per trade %s" % usd(cfg["max_loss_per_trade_usd"]),
                       int(math.floor(cfg["max_loss_per_trade_usd"] / loss_per + 1e-9))))
    mpc, mwhy = margin_per_contract(cfg, plan["entry"], spec)
    if cfg.get("account_usd"):
        usable = cfg["account_usd"] * (1 - cfg["cash_buffer_pct"] / 100.0)
        limits.append(("margin (%s a contract, %s usable after the %s%% buffer)" % (usd(mpc), usd(usable),
                       num(cfg["cash_buffer_pct"])), int(math.floor(usable / mpc + 1e-9))))
    limits.append(("max_contracts %d" % int(cfg["max_contracts"]), int(cfg["max_contracts"])))
    n = max(min(x for _, x in limits), 0)
    out = {"contracts": n, "decided_by": [w for w, x in limits if x == min(x for _, x in limits)][0],
           "loss_per_contract_usd": round(loss_per, 2), "fees_per_contract_usd": fees(cfg, spec, 1),
           "margin_per_contract_usd": round(mpc, 2), "margin_source": mwhy,
           "limits": [{"limit": w, "contracts": x} for w, x in limits]}
    if n >= 1:
        out["max_loss_usd"] = round(plan["risk_per_contract_usd"] * n + fees(cfg, spec, n), 2)
        out["reward_usd"] = round(abs(plan["target"] - plan["entry"]) * spec["multiplier"] * n, 2)
        out["margin_usd"] = round(mpc * n, 2)
        out["notional_usd"] = round(plan["entry"] * spec["multiplier"] * n, 2)
    return out


def ibkr_bracket(plan, n, cfg, conid=None):
    """IBKR Web API orders (POST /iserver/account/{accountId}/orders): a parent and two children.
    IBKR links the children: when the stop or the target fills, it cancels the other."""
    c = plan["contract"]
    side, exit_side = plan["side"], ("SELL" if plan["side"] == "BUY" else "BUY")
    parent_id = "comex-%s-%s" % (c["local_symbol"], plan["date"] or "plan")
    common = {"acctId": cfg.get("ibkr_account"), "conid": conid, "secType": "FUT", "quantity": n, "tif": "DAY"}
    return {
        "contract": {"symbol": plan["instrument"], "exchange": "COMEX", "secType": "FUT",
                     "localSymbol": c["local_symbol"], "lastTradeDateOrContractMonth": c["contract_month"],
                     "multiplier": str(SPECS[plan["instrument"]]["ounces"]), "currency": "USD", "conid": conid},
        "orders": [
            dict(common, leg="entry", cOID=parent_id, orderType="LMT", side=side, price=plan["entry"]),
            dict(common, leg="stop", parentId=parent_id, orderType="STP", side=exit_side, price=plan["stop"]),
            dict(common, leg="target", parentId=parent_id, orderType="LMT", side=exit_side, price=plan["target"]),
        ],
    }


def ibkr_params(o):
    return {k: v for k, v in o.items() if k != "leg"}


def fingerprint(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- risk

def check_trade(doc, cfg, now, holidays, broker_state):
    blocks, warns = [], []
    con = doc.get("contract") or {}
    orders = doc.get("orders") or []
    legs = {o.get("leg"): o for o in orders}
    is_exit = doc.get("kind") == "exit"
    try:
        spec = spec_for(con.get("symbol"))
    except ComexError as e:
        return "BLOCK", ["format: %s" % e], warns
    info = info_for_local(con.get("localSymbol"), holidays, now.date())
    if not info or info["instrument"] != spec["name"]:
        return "BLOCK", ["format: %r is not a %s contract (e.g. %s)" % (con.get("localSymbol"), spec["name"],
                         local_symbol(spec["name"], 2027, 2))], warns
    tick = spec["tick"]
    for o in orders:
        tag = o.get("leg", "order")
        if o.get("side") not in ("BUY", "SELL"):
            blocks.append("format: %s side must be BUY or SELL" % tag)
        q = o.get("quantity")
        if not isinstance(q, int) or isinstance(q, bool) or q < 1:
            blocks.append("format: %s quantity must be whole contracts, 1 or more" % tag)
        if o.get("orderType") not in ("LMT", "STP", "MKT"):
            blocks.append("format: %s orderType %r (LMT, STP or MKT)" % (tag, o.get("orderType")))
        if o.get("orderType") in ("LMT", "STP"):
            if not isinstance(o.get("price"), (int, float)):
                blocks.append("format: %s needs a price" % tag)
            elif not on_tick(o["price"], tick):
                blocks.append("format: %s price %s is not on the $%s tick" % (tag, px(o["price"]), num(tick)))
    if blocks:
        return "BLOCK", blocks, warns
    if not con.get("conid"):
        warns.append("no IBKR conid yet: the connector looks it up from %s %s, or pass --conid"
                     % (con.get("localSymbol"), con.get("lastTradeDateOrContractMonth")))
    acct = cfg.get("ibkr_account") or ""
    if cfg.get("paper") and acct and not str(acct).upper().startswith("DU"):
        blocks.append("account: paper is on, but %s is not an IBKR paper account (those start with DU)" % acct)
    today = now.date()
    if datetime.date.fromisoformat(info["last_trade"]) < today:
        blocks.append("contract: %s stopped trading on %s" % (info["label"], info["last_trade"]))
    open_, why = globex_status(now, holidays)
    if not open_:
        (warns if is_exit else blocks).append("window: Globex is closed now (%s)" % why)
    if is_exit:
        return ("BLOCK" if blocks else "PASS"), blocks, warns

    entry = legs.get("entry")
    if not entry:
        return "BLOCK", ["format: no entry leg"], warns
    side, n, price = entry["side"], entry["quantity"], entry.get("price") or (doc.get("plan") or {}).get("entry")
    if side == "SELL" and not cfg.get("allow_short"):
        blocks.append("short: a SELL entry opens a short; set \"allow_short\": true in the comex config to allow it")
    if any(o["quantity"] != n for o in orders):
        blocks.append("format: every leg must be the same number of contracts")
    if any(o.get("parentId") != entry.get("cOID") for o in orders if o.get("leg") != "entry"):
        blocks.append("format: the stop and the target must be children of the entry (parentId = its cOID)")
    dfn = (datetime.date.fromisoformat(info["first_notice"]) - today).days
    if dfn <= int(cfg["roll_days"]):
        blocks.append("contract: %s first notice day is %s, %d days away, inside your %d-day roll window "
                      "(%s settles by physical delivery; IBKR closes such positions before first notice): "
                      "trade the next contract" % (info["label"], info["first_notice"], dfn, int(cfg["roll_days"]),
                                                   spec["name"]))
    if n > int(cfg["max_contracts"]):
        blocks.append("size: %d contracts is over max_contracts %d" % (n, int(cfg["max_contracts"])))
    stop_leg = legs.get("stop")
    stop = stop_leg.get("price") if stop_leg else None
    if stop is None:
        if cfg.get("require_stop", True):
            blocks.append("stop: no stop leg; require_stop is on")
    elif (side == "BUY" and stop >= price) or (side == "SELL" and stop <= price):
        blocks.append("stop: %s is on the wrong side of the entry %s" % (px(stop), px(price)))
    else:
        loss = abs(price - stop) * spec["multiplier"] * n + fees(cfg, spec, n)
        doc["_max_loss_usd"] = round(loss, 2)
        if cfg.get("max_loss_per_trade_usd") and loss > cfg["max_loss_per_trade_usd"] + 0.005:
            blocks.append("loss: %s at the stop (with fees) is over your max loss per trade %s"
                          % (usd(loss), usd(cfg["max_loss_per_trade_usd"])))
        tgt = (legs.get("target") or {}).get("price")
        if tgt is None:
            warns.append("reward:risk: no target leg")
        else:
            rr = (tgt - price) / (price - stop) if side == "BUY" else (price - tgt) / (stop - price)
            if rr < float(cfg["min_reward_risk"]) - 1e-9:
                blocks.append("reward:risk: %s is under your minimum %s" % (num(rr), num(cfg["min_reward_risk"])))
        day = [e for e in broker_state.get("trades", []) if e.get("date") == today.isoformat()
               and e.get("kind") == "entry" and e.get("status") in ("placed", "paper")]
        used = sum(float(e.get("max_loss_usd") or 0) for e in day)
        if cfg.get("max_daily_loss_usd") and used + loss > cfg["max_daily_loss_usd"] + 0.005:
            blocks.append("daily loss: %s already at risk today + %s = %s, over your %s"
                          % (usd(used), usd(loss), usd(used + loss), usd(cfg["max_daily_loss_usd"])))
        if cfg.get("max_trades_per_day") and len(day) >= int(cfg["max_trades_per_day"]):
            blocks.append("trades: %d entries already today (max_trades_per_day %d)" % (len(day), int(cfg["max_trades_per_day"])))
    w = day_window(today, cfg, holidays)
    m = now.hour * 60 + now.minute
    if w:
        if m < w["entries_from"]:
            blocks.append("window: no new entries before %s ET" % fmt_min(w["entries_from"]))
        elif m >= w["entries_until"]:
            blocks.append("window: no new entries after %s ET" % fmt_min(w["entries_until"]))
    elif open_:
        blocks.append("window: no day-trade window today (weekend session)")
    if cfg.get("account_usd"):
        mpc, mwhy = margin_per_contract(cfg, price, spec)
        usable = cfg["account_usd"] * (1 - cfg["cash_buffer_pct"] / 100.0)
        if mpc * n > usable + 0.005:
            blocks.append("margin: %d contracts need about %s, over the %s usable after your buffer"
                          % (n, usd(mpc * n), usd(usable)))
        if not cfg.get("margin_per_contract_usd"):
            warns.append("margin: %s" % mwhy)
    else:
        warns.append("margin: no account_usd in the config, so the margin check is skipped")
    return ("BLOCK" if blocks else "PASS"), blocks, warns


def parse_yes(reply, doc):
    raw = (reply or "").strip()
    if not raw:
        return False, "the reply is empty"
    if "?" in raw:
        return False, "the reply is a question, not a yes"
    words = re.findall(r"[a-z']+", raw.lower())
    if not words or words[0] not in YES_WORDS:
        return False, "only a reply that starts with \"yes\" counts (not ok, sure, go, do it)"
    if BATCH_WORDS & set(words):
        return False, "a yes covers one ticket at a time"
    if DOUBT_WORDS & set(words[1:]):
        return False, "the reply has a condition or a doubt in it; ask again"
    nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]*(?:\.\d+)?", raw)]
    if nums:
        want = {float(doc["orders"][0]["quantity"])} | {float(o["price"]) for o in doc["orders"]
                                                         if isinstance(o.get("price"), (int, float))}
        if not any(abs(a - b) < 0.005 for a in nums for b in want):
            return False, "the reply says %s, which does not match this ticket" % ", ".join(num(x) for x in nums)
    return True, "explicit yes"


# ---------------------------------------------------------------- commands

def _ctx(a):
    cfg = load_config(a.config)
    if getattr(a, "instrument", None):
        cfg["instrument"] = a.instrument
    cfg["_name"] = spec_for(cfg["instrument"])["name"]
    return cfg, load_holidays(a.holidays), parse_now(a.now)


def cmd_session(a):
    cfg, hol, now = _ctx(a)
    open_, why = globex_status(now, hol)
    w = day_window(now.date(), cfg, hol)
    out = {"now_et": now.strftime("%Y-%m-%d %H:%M"), "globex_open": open_, "why": why}
    if w:
        out.update(opening_range="%s-%s" % (fmt_min(w["or_start"]), fmt_min(w["or_start"] + int(cfg["or_minutes"]))),
                   entries="%s-%s" % (fmt_min(w["entries_from"]), fmt_min(w["entries_until"])),
                   flat_by=fmt_min(w["flat_by"]), halt=fmt_min(w["halt"]))
    note = holiday_note(hol, now.date())
    if a.json:
        out["holidays_note"] = note
        print(json.dumps(out, indent=2))
        return 0
    print("CME Globex gold, %s ET (%s)" % (out["now_et"], now.strftime("%A")))
    print("  Globex   Sunday 18:00 to Friday 17:00 ET, halt 17:00-18:00 daily -> %s now%s"
          % ("OPEN" if open_ else "closed", "" if open_ else " (%s)" % why))
    if w:
        print("  Today    opening range %s, entries %s, flat by %s ET" % (out["opening_range"], out["entries"], out["flat_by"]))
        if w["halt"] < 17 * 60:
            print("  Holiday  early halt at %s ET" % out["halt"])
    else:
        print("  Today    no day-trade window")
    if note:
        print("  ! " + note)
    return 0


def cmd_contract(a):
    cfg, hol, now = _ctx(a)
    pick, cs = pick_contract(now.date(), hol, cfg["_name"], int(cfg["roll_days"]))
    spec = SPECS[cfg["_name"]]
    if a.json:
        print(json.dumps({"today": now.date().isoformat(), "trade": pick, "contracts": cs,
                          "spec": {k: spec[k] for k in ("ounces", "multiplier", "tick", "settlement")}}, indent=2))
        return 0
    print("%s (%s) futures, %s" % (spec["title"], spec["name"], now.date().isoformat()))
    print("  %d oz, quoted in dollars an ounce, tick $%.2f = $%s a contract. Settles by %s."
          % (spec["ounces"], spec["tick"], num(spec["tick"] * spec["multiplier"]), spec["settlement"]))
    for c in cs:
        print("  %-13s %-5s first notice %s (%d days), last trade %s%s" % (
            c["label"], c["local_symbol"], c["first_notice"], c["days_to_first_notice"], c["last_trade"],
            "  <- trade this" if c is pick else ""))
    if pick is not cs[0]:
        print("  The front month is inside your %d-day roll window, so the next contract is the one to trade."
              % int(cfg["roll_days"]))
    print("  Dates follow CME's rule (first notice: the last business day of the month before). "
          "IBKR's contract details have the exchange's own dates.")
    return 0


def cmd_bars(a):
    cfg, hol, now = _ctx(a)
    spec = SPECS[cfg["_name"]]
    day = datetime.date.fromisoformat(a.date) if a.date else now.date()
    if a.offline:
        data = read_json(a.offline, "the Yahoo chart file")
    else:
        url = YAHOO + urllib.parse.quote(spec["yahoo"]) + "?" + urllib.parse.urlencode({"interval": "5m", "range": a.range})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=30) as r:
                data = json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, ValueError) as e:
            raise ComexError("cannot read Yahoo's %s chart: %s. Export the bars to a CSV instead." % (spec["yahoo"], e))
    bars = [b for b in yahoo_bars(data) if b[0].date() == day]
    if not bars:
        raise ComexError("no %s bars for %s" % (spec["yahoo"], day.isoformat()))
    out = a.out or os.path.join("trader", "comex", "bars-%s-%s.csv" % (spec["name"], day.isoformat()))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["time", "open", "high", "low", "close", "volume"])
        for b in bars:
            wr.writerow([b[0].strftime("%Y-%m-%d %H:%M"), b[1], b[2], b[3], b[4], int(b[5])])
    print("Wrote %d 5-minute bars of %s on %s to %s" % (len(bars), spec["yahoo"], day.isoformat(), out))
    print("  %s is Yahoo's continuous front month: near a roll it can be a different contract from yours." % spec["yahoo"])
    return 0


def cmd_entry(a):
    cfg, hol, now = _ctx(a)
    if a.or_start:
        cfg["or_start"] = a.or_start
    if a.or_minutes:
        cfg["or_minutes"] = a.or_minutes
    bars = load_bars(a.bars)
    day = datetime.date.fromisoformat(a.date) if a.date else (
        now.date() if any(b[0].date() == now.date() for b in bars) else bars[-1][0].date())
    if not a.now and day != now.date():
        now = datetime.datetime(day.year, day.month, day.day, 23, 59)
    side = "SELL" if a.side in ("sell", "short") else "BUY"
    res = opening_range_entry(bars, day, now, cfg, hol, side=side, level=a.level)
    pick = pick_contract(day, hol, cfg["_name"], int(cfg["roll_days"]))[0]
    res["contract"] = info_for_local(a.contract, hol, day) if a.contract else pick
    if not res["contract"]:
        raise ComexError("cannot read the contract %r: use IBKR's local symbol, e.g. GCG7" % a.contract)
    res["bars_file"] = a.bars
    if a.write and res["status"] == "triggered":
        write_json(a.write, res)
    if a.json:
        print(json.dumps(res, indent=2))
        return 0
    print("Entry check: %s %s, %s, %d-minute bars" % (res["contract"]["label"], "long" if side == "BUY" else "short",
          day.isoformat(), res.get("interval_min", 0)))
    if "or_high" in res:
        print("  Opening range  %s to %s ET: %s to %s" % (res["or_start"], res["or_end"], px(res["or_low"]), px(res["or_high"])))
    st = res["status"]
    if st == "triggered":
        print("  TRIGGERED      the %s bar closed at %s, past %s (entry at %s ET)"
              % (res["bar_time"], px(res["entry"]), px(res["trigger_level"]), res["entry_time"]))
        if a.write:
            print("  Wrote %s. Next: comex.py plan" % a.write)
    elif st == "waiting":
        print("  Waiting        last close %s, $%s from %s" % (px(res["last_close"] or 0), num(res["distance"] or 0),
              px(res["trigger_level"])))
    else:
        print("  %s  %s" % (st.upper().ljust(13), res.get("why", "")))
    return 0


def cmd_plan(a):
    cfg, hol, now = _ctx(a)
    rng, entry, side, day, contract = {}, a.entry, ("SELL" if a.side in ("sell", "short") else "BUY"), now.date(), None
    if os.path.exists(a.source):
        e = read_json(a.source, "the entry")
        if e.get("status") == "triggered" or entry is not None:
            rng = {k: e[k] for k in ("or_high", "or_low", "or_start", "or_end") if k in e}
            entry = entry if entry is not None else e.get("entry")
            if a.side is None:
                side = e.get("side", side)
            day = datetime.date.fromisoformat(e["date"]) if e.get("date") else day
            contract = e.get("contract")
    if a.or_high is not None and a.or_low is not None:
        rng = {"or_high": a.or_high, "or_low": a.or_low}
    if entry is None:
        raise ComexError("no entry: run comex.py entry --write first, or give --entry PRICE")
    if a.contract:
        contract = info_for_local(a.contract, hol, day)
        if not contract:
            raise ComexError("cannot read the contract %r: use IBKR's local symbol, e.g. GCG7" % a.contract)
    contract = contract or pick_contract(day, hol, cfg["_name"], int(cfg["roll_days"]))[0]
    spec = SPECS[contract["instrument"]]
    entry = to_tick(entry, spec["tick"], "nearest")
    plan = make_plan(entry, side, a.stop, a.target, spec, rng, contract, day)
    w = day_window(day, cfg, hol)
    if w:
        plan["flat_by"] = fmt_min(w["flat_by"])
    if a.write:
        write_json(a.write, plan)
    if a.json:
        print(json.dumps(plan, indent=2))
        return 0
    print("COMEX plan: %s (%s) %s, %s" % (contract["label"], contract["local_symbol"], "long" if side == "BUY" else "short", plan["date"]))
    print("  Entry        %s" % px(entry))
    print("  Stop         %s  %s" % (px(plan["stop"]), plan["stop_rule"]))
    print("  Target       %s  %s" % (px(plan["target"]), plan["target_rule"]))
    print("  Risk         $%s an ounce = %s a contract (%d oz)" % (num(plan["risk_per_oz"]), usd(plan["risk_per_contract_usd"]), spec["ounces"]))
    print("  Reward:risk  %s" % num(plan["reward_risk"]))
    if plan.get("flat_by"):
        print("  Flat by      %s ET, win or lose" % plan["flat_by"])
    if a.write:
        print("  Wrote %s. Next: comex.py size" % a.write)
    print("A stop is a plan, not a guarantee: a fast market can fill past it.")
    return 0


def cmd_size(a):
    cfg, hol, now = _ctx(a)
    plan = read_json(a.plan, "the plan (run comex.py plan --write)")
    if a.instrument and a.instrument != plan["instrument"]:
        raise ComexError("the plan is for %s; run comex.py plan --instrument %s first"
                         % (plan["instrument"], a.instrument))
    if a.account:
        cfg["account_usd"] = a.account
    s = size_contracts(plan, cfg)
    if a.json and not a.write:
        print(json.dumps(s, indent=2))
        return 0 if s["contracts"] >= 1 else 1
    c = plan["contract"]
    print("COMEX sizing: %s %s at %s, stop %s" % (c["label"], "long" if plan["side"] == "BUY" else "short",
          px(plan["entry"]), px(plan["stop"])))
    print("  One contract risks %s at the stop + about %s in fees = %s"
          % (usd(plan["risk_per_contract_usd"]), usd(s["fees_per_contract_usd"]), usd(s["loss_per_contract_usd"])))
    for lim in s["limits"]:
        print("    %-72s -> %d" % (lim["limit"], lim["contracts"]))
    print("  Margin a contract: %s (%s)" % (usd(s["margin_per_contract_usd"]), s["margin_source"]))
    if s["contracts"] < 1:
        smaller = ("MGC, Micro Gold (10 oz, a tenth of the risk: --instrument MGC)" if plan["instrument"] == "GC"
                   else "none: MGC is the smallest gold future this tool covers")
        print("  REFUSED: not even one contract fits (%s). Fix: a closer stop, a larger max loss per trade if you "
              "really mean it, or a smaller contract: %s. It never sizes past a limit." % (s["decided_by"], smaller))
        return 1
    print("  -> %d contract%s, decided by %s" % (s["contracts"], "s" if s["contracts"] > 1 else "", s["decided_by"]))
    print("     Notional %s, margin about %s" % (usd(s["notional_usd"]), usd(s["margin_usd"])))
    print("     Max loss at the stop %s with fees; %s at the target before fees" % (usd(s["max_loss_usd"]), usd(s["reward_usd"])))
    if a.write:
        br = ibkr_bracket(plan, s["contracts"], cfg, a.conid)
        doc = {"kind": "entry", "created_et": now.strftime("%Y-%m-%d %H:%M"), "paper": bool(cfg["paper"]),
               "plan": plan, "sizing": s, "contract": br["contract"], "orders": br["orders"],
               "note": "Nothing is placed. One bracket: IBKR cancels the stop or the target when the other fills."}
        write_json(a.write, doc)
        print("  Wrote %s (an IBKR bracket). Next: comex.py check" % a.write)
    return 0


def _state(path):
    return read_json(path, "the broker log", required=False) or {"trades": [], "approvals": []}


def _verdict(path, fp, today):
    for v in reversed((read_json(path, "the risk log", required=False) or {}).get("verdicts", [])):
        if v.get("fingerprint") == fp and v.get("date") == today:
            return v
    return None


def _fp(doc):
    return fingerprint({"contract": doc.get("contract"), "orders": doc.get("orders")})


def cmd_check(a):
    cfg, hol, now = _ctx(a)
    doc = read_json(a.orders, "the orders (run comex.py size --write)")
    verdict, blocks, warns = check_trade(doc, cfg, now, hol, _state(a.state))
    rec = {"date": now.date().isoformat(), "time_et": now.strftime("%H:%M"), "fingerprint": _fp(doc),
           "verdict": verdict, "blocks": blocks, "warnings": warns, "max_loss_usd": doc.get("_max_loss_usd")}
    if not a.no_write:
        risk = read_json(a.risk, "the risk log", required=False) or {}
        risk["verdicts"] = [v for v in risk.get("verdicts", []) if v.get("date") == rec["date"]] + [rec]
        write_json(a.risk, risk)
    if a.json:
        print(json.dumps(rec, indent=2))
    else:
        print("COMEX risk check, %s ET: %s" % (now.strftime("%Y-%m-%d %H:%M"), verdict))
        for b in blocks:
            print("  BLOCK  " + b)
        for w in warns:
            print("  note   " + w)
        if verdict == "PASS":
            print("  Next: comex.py ticket, then the user's own yes.")
    return 0 if verdict == "PASS" else 1


def plain_ticket(doc):
    con, o = doc["contract"], doc["orders"]
    e, n = o[0], o[0]["quantity"]
    spec = spec_for(con["symbol"])
    words = ["%s %d %s %s contract%s (%d oz), %s" % (
        e["side"].capitalize(), n, con["localSymbol"], spec["title"], "s" if n > 1 else "", n * spec["ounces"],
        "limit %s" % px(e["price"]) if e["orderType"] == "LMT" else "at market")]
    for leg in o[1:]:
        if leg["orderType"] == "STP":
            words.append("with a stop: %s %d at %s" % (leg["side"].lower(), n, px(leg["price"])))
        elif leg.get("leg") == "target":
            words.append("and a target: %s %d, limit %s" % (leg["side"].lower(), n, px(leg["price"])))
    return words


def cmd_ticket(a):
    cfg, hol, now = _ctx(a)
    doc = read_json(a.orders, "the orders")
    today, fp = now.date().isoformat(), _fp(doc)
    v = _verdict(a.risk, fp, today)
    approved = any(x.get("fingerprint") == fp and x.get("date") == today for x in _state(a.state).get("approvals", []))
    if v is None:
        status = "NOT READY: comex.py check has not passed this exact ticket today"
    elif v["verdict"] != "PASS":
        status = "BLOCKED: " + "; ".join(v["blocks"])
    elif approved:
        status = "APPROVED: the user's yes is recorded"
    else:
        status = "READY: risk PASS, waiting for the user's yes"
    mode = "PAPER (an IBKR paper account, DU...)" if cfg["paper"] else "LIVE (IBKR, real money)"
    payload = {"orders": [ibkr_params(o) for o in doc["orders"]]}
    if a.json:
        print(json.dumps({"status": status, "mode": mode, "fingerprint": fp, "ticket": plain_ticket(doc),
                          "contract": doc["contract"], "ibkr_orders": payload}, indent=2))
        return 0
    print("COMEX ticket [%s]" % mode)
    for line in plain_ticket(doc):
        print("  " + line)
    s = doc.get("sizing") or {}
    if s.get("max_loss_usd"):
        print("  Max loss at the stop %s with fees. Margin about %s." % (usd(s["max_loss_usd"]), usd(s["margin_usd"])))
    print("  Status: " + status)
    print("\nContract: " + json.dumps(doc["contract"]))
    print("IBKR Web API, POST /iserver/account/{accountId}/orders (one bracket, one request):")
    print("  " + json.dumps(payload))
    if doc.get("kind") != "exit":
        print("\nIBKR links the stop and the target: when one fills, it cancels the other.")
    if status.startswith("READY"):
        print("Reply \"yes\" to send this one ticket, or \"no\" to skip it.")
    print("Education and tooling, not financial advice.")
    return 0


def cmd_approve(a):
    cfg, hol, now = _ctx(a)
    doc = read_json(a.orders, "the orders")
    today, fp = now.date().isoformat(), _fp(doc)
    v = _verdict(a.risk, fp, today)
    if not v or v["verdict"] != "PASS":
        raise ComexError("this ticket has no risk PASS today; run comex.py check first")
    ok, why = parse_yes(a.reply, doc)
    if not ok:
        print("Not recorded: %s." % why)
        return 1
    st = _state(a.state)
    st.setdefault("approvals", []).append({"date": today, "time_et": now.strftime("%H:%M"), "fingerprint": fp, "reply": a.reply})
    write_json(a.state, st)
    print("Recorded the user's yes for: %s." % "; ".join(plain_ticket(doc)))
    print("Send the bracket through the user's IBKR connector (to the %s account). Claude's Allow once card "
          "asks again, and IBKR asks the user to confirm the order there too." % ("paper" if cfg["paper"] else "LIVE"))
    return 0


def cmd_result(a):
    cfg, hol, now = _ctx(a)
    doc = read_json(a.orders, "the orders")
    today, fp = now.date().isoformat(), _fp(doc)
    st = _state(a.state)
    if not any(x.get("fingerprint") == fp and x.get("date") == today for x in st.get("approvals", [])):
        raise ComexError("no yes recorded today for this ticket; a result can only follow an approval")
    if a.status == "placed" and cfg["paper"]:
        raise ComexError("the config is in paper mode: an order on the IBKR paper account is --status paper")
    kind = doc.get("kind", "entry")
    st.setdefault("trades", []).append({
        "date": today, "time_et": now.strftime("%H:%M"), "fingerprint": fp, "kind": kind,
        "contract": doc["contract"]["localSymbol"], "side": doc["orders"][0]["side"],
        "contracts": doc["orders"][0]["quantity"], "status": a.status, "order_id": a.order_id,
        "max_loss_usd": (doc.get("sizing") or {}).get("max_loss_usd") if kind == "entry" else 0, "note": a.note})
    write_json(a.state, st)
    print("Logged %s: %s. Entries count toward the daily loss limit at their full max loss." % (a.status, "; ".join(plain_ticket(doc))))
    return 0


def cmd_flatten(a):
    cfg, hol, now = _ctx(a)
    contract = None
    if a.contract:
        contract = info_for_local(a.contract, hol, now.date())
    else:
        contract = (read_json(a.plan, "the plan", required=False) or {}).get("contract")
    if not contract:
        raise ComexError("which contract? give --contract, e.g. GCG7")
    spec = SPECS[contract["instrument"]]
    side = "SELL" if a.side == "sell" else "BUY"
    order = {"leg": "exit", "acctId": cfg.get("ibkr_account"), "conid": a.conid, "secType": "FUT",
             "quantity": a.contracts, "tif": "DAY", "side": side, "cOID": "comex-flat-%s" % contract["local_symbol"]}
    if a.price is not None:
        order.update(orderType="LMT", price=to_tick(a.price, spec["tick"], "nearest"))
    else:
        order["orderType"] = "MKT"
    doc = {"kind": "exit", "created_et": now.strftime("%Y-%m-%d %H:%M"), "paper": bool(cfg["paper"]),
           "contract": {"symbol": spec["name"], "exchange": "COMEX", "secType": "FUT", "localSymbol": contract["local_symbol"],
                        "lastTradeDateOrContractMonth": contract["contract_month"], "multiplier": str(spec["ounces"]),
                        "currency": "USD", "conid": a.conid},
           "orders": [order], "note": "Flatten ticket. Cancel the open bracket children for this contract first."}
    write_json(a.orders, doc)
    print("Flatten ticket written to %s: %s %d %s %s." % (a.orders, side.lower(), a.contracts, contract["local_symbol"],
          "at market" if a.price is None else "limit %s" % px(order["price"])))
    print("  First cancel the open stop and target for %s, then: comex.py check, comex.py ticket, and the "
          "user's yes. Getting out is never blocked by a day limit." % contract["local_symbol"])
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="COMEX gold futures (GC, MGC) with IBKR (trader-comex). Never places orders.")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--now", help="pretend it is this New York time, e.g. \"2026-12-11 10:00\"")
        p.add_argument("--config", default="trader/config.json")
        p.add_argument("--holidays", default="trader/cme_holidays.json")
        p.add_argument("--instrument", choices=sorted(SPECS), help="GC (100 oz) or MGC (10 oz); default: the config's")
        p.add_argument("--json", action="store_true")
        return p

    common(sub.add_parser("session", help="is Globex open, the day-trade window"))
    common(sub.add_parser("contract", help="which contract, first notice day, roll"))
    p = common(sub.add_parser("bars", help="Yahoo 5-minute bars (GC=F / MGC=F) -> CSV"))
    p.add_argument("--date")
    p.add_argument("--range", default="5d")
    p.add_argument("--out")
    p.add_argument("--offline", metavar="FILE", help="a saved Yahoo chart JSON")
    p = common(sub.add_parser("entry", help="opening-range breakout on a bars file"))
    p.add_argument("--bars", required=True)
    p.add_argument("--contract", help="IBKR local symbol, e.g. GCG7 (default: the one to trade)")
    p.add_argument("--date")
    p.add_argument("--side", default="buy", choices=["buy", "long", "sell", "short"])
    p.add_argument("--level", type=float)
    p.add_argument("--or-start", help="start of the opening range, ET (default 08:20)")
    p.add_argument("--or-minutes", type=int)
    p.add_argument("--write", nargs="?", const="trader/comex/entry.json")
    p = common(sub.add_parser("plan", help="stop and target"))
    p.add_argument("--from", dest="source", default="trader/comex/entry.json")
    p.add_argument("--entry", type=float)
    p.add_argument("--contract")
    p.add_argument("--side", choices=["buy", "long", "sell", "short"])
    p.add_argument("--or-high", type=float)
    p.add_argument("--or-low", type=float)
    p.add_argument("--stop", default="or-mid", help="or-mid | or-low | price:X | pts:X (dollars an ounce)")
    p.add_argument("--target", default="2R", help="2R | 1R | 1.5R | price:X")
    p.add_argument("--write", nargs="?", const="trader/comex/plan.json")
    p = common(sub.add_parser("size", help="contracts from your max loss, margin and max_contracts"))
    p.add_argument("--plan", default="trader/comex/plan.json")
    p.add_argument("--account", type=float, help="override account_usd")
    p.add_argument("--conid", type=int, help="IBKR's contract id, if you have it")
    p.add_argument("--write", nargs="?", const="trader/comex/orders.json")
    for name, helptext in (("check", "risk check"), ("ticket", "plain ticket + IBKR JSON"),
                           ("approve", "record the user's explicit yes"), ("result", "log what happened")):
        p = common(sub.add_parser(name, help=helptext))
        p.add_argument("--orders", default="trader/comex/orders.json")
        p.add_argument("--risk", default="trader/state/comex_risk.json")
        p.add_argument("--state", default="trader/state/comex_broker.json")
        if name == "check":
            p.add_argument("--no-write", action="store_true")
        if name == "approve":
            p.add_argument("--reply", required=True, help="the user's reply, word for word")
        if name == "result":
            p.add_argument("--status", required=True, choices=["placed", "paper", "denied", "failed"])
            p.add_argument("--order-id")
            p.add_argument("--note")
    p = common(sub.add_parser("flatten", help="the ticket that closes the position"))
    p.add_argument("--contract", help="IBKR local symbol (default: the plan's)")
    p.add_argument("--contracts", type=int, required=True)
    p.add_argument("--side", required=True, choices=["buy", "sell"], help="sell closes a long, buy closes a short")
    p.add_argument("--price", type=float)
    p.add_argument("--conid", type=int)
    p.add_argument("--plan", default="trader/comex/plan.json")
    p.add_argument("--orders", default="trader/comex/orders.json")

    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return globals()["cmd_" + a.cmd](a)
    except ComexError as e:
        print("comex: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
