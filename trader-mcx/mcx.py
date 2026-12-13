#!/usr/bin/env python3
"""MCX GOLD futures with Zerodha, for trader-mcx. Standard library only.

One tool for the whole day trade on MCX gold futures, quoted in rupees per
10 g with a Rs 1 tick. It never places an order.

    GOLD   1 kg lot,  a Rs 1 move is Rs 100 a lot, contracts every other month
    GOLDM  100 g lot, a Rs 1 move is Rs 10 a lot,  contracts every month

Pick one with "instrument" in the config or --instrument GOLDM.

    python3 mcx.py session                         # is MCX open now, close time, flat-by (IST)
    python3 mcx.py contract                        # the GOLD contracts, front month, expiry, roll
    python3 mcx.py bars --symbol GOLD27FEBFUT --date 2026-12-11      # Kite historical -> CSV
    python3 mcx.py entry --bars trader/mcx/bars-2026-12-11.csv --write
    python3 mcx.py plan --stop or-mid --target 2R --write             # trader/mcx/plan.json
    python3 mcx.py size --write                    # lots, -> trader/mcx/orders.json (Kite place_order)
    python3 mcx.py check                           # PASS / BLOCK, -> trader/state/mcx_risk.json
    python3 mcx.py ticket                          # the plain ticket + Kite JSON, READY or not
    python3 mcx.py approve --reply "yes"           # records your explicit yes, word for word
    python3 mcx.py result --status placed --order-id 2612110001   # or --status paper
    python3 mcx.py flatten --lots 1 --side buy     # the ticket that gets you out
    python3 mcx.py quote                           # Kite LTP for the plan's contract

Times are India time (IST, UTC+5:30, no daylight saving). --now "2026-12-11 09:20"
pins the clock. The MCX close follows US daylight saving: 23:30 while the US is
on summer time, 23:55 in the US winter.

Settings live in trader/config.json under "mcx" (see config.example.json in
this folder). Exchange holidays live in trader/mcx_holidays.json: the tool
ships no holiday list, because MCX publishes it each year by circular.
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

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"]

# The gold contracts on MCX. A contract's own row in Kite's instrument list
# (expiry, lot_size, tick_size) wins over these defaults when you have it.
SPECS = {
    "GOLD": {
        "name": "GOLD",
        "lot": "1 kg",
        "lot_grams": 1000,
        "quote_unit": "10 g",
        "multiplier": 100,          # rupees of P&L per Rs 1 move, per lot (1 kg / 10 g)
        "tick": 1.0,                # Rs 1 per 10 g = Rs 100 a lot
        "expiry_months": [2, 4, 6, 8, 10, 12],
        "expiry_day": 5,            # the 5th, or the business day before it
        "settlement": "physical delivery",
    },
    "GOLDM": {
        "name": "GOLDM",
        "lot": "100 g",
        "lot_grams": 100,
        "quote_unit": "10 g",
        "multiplier": 10,           # 100 g / 10 g: a Rs 1 move is Rs 10 a lot
        "tick": 1.0,
        "expiry_months": list(range(1, 13)),
        "expiry_day": 5,
        "settlement": "physical delivery",
    },
}
GOLD = SPECS["GOLD"]
SYMBOL_RE = re.compile(r"^(GOLDM|GOLD)(\d{2})(JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)FUT$")


def spec_for(name_or_symbol):
    """'GOLD', 'GOLDM' or a trading symbol -> the contract spec."""
    key = (name_or_symbol or "GOLD").upper()
    if key in SPECS:
        return SPECS[key]
    p = parse_symbol(key)
    if p:
        return SPECS[p[0]]
    raise MCXError("unknown instrument %r: this skill covers %s" % (name_or_symbol, ", ".join(SPECS)))


def weight(lots, spec):
    g = lots * spec["lot_grams"]
    return "%s kg" % num(g / 1000.0) if g >= 1000 else "%d g" % g

DEFAULTS = {
    "instrument": "GOLD",
    "capital_inr": None,
    "cash_buffer_pct": 10,
    "margin_per_lot_inr": None,      # from Zerodha's margin calculator or Kite's order margins
    "margin_pct_estimate": 12,       # used only when margin_per_lot_inr is missing, and said so
    "max_lots": 1,
    "max_loss_per_trade_inr": 5000,
    "max_daily_loss_inr": 15000,
    "max_trades_per_day": 2,
    "min_reward_risk": 1.0,
    "require_stop": True,
    "or_start": "09:00",
    "or_minutes": 15,
    "no_entries_before": "09:15",
    "no_entries_after": "close-60",
    "flat_by": "close-30",
    "roll_days": 7,                  # no new entries this close to expiry (delivery risk)
    "product": "MIS",
    "stop_limit_buffer_ticks": 20,   # an SL order's limit sits this many ticks past its trigger
    "allow_short": False,
    "paper": True,
    "costs": {
        "brokerage_per_order_inr": 20,
        "brokerage_pct": 0.03,
        "ctt_sell_pct": 0.01,
        "exchange_pct": 0.0021,
        "sebi_per_crore_inr": 10,
        "stamp_buy_pct": 0.002,
        "gst_pct": 18,
    },
}

KITE_ROOT = "https://api.kite.trade"
YES_WORDS = ("yes", "y")
BATCH_WORDS = {"all", "both", "everything", "every"}
DOUBT_WORDS = {"but", "if", "maybe", "unless", "wait", "not", "no", "don't", "dont", "hold"}


class MCXError(Exception):
    pass


# ---------------------------------------------------------------- time

def parse_now(text):
    """'2026-12-11 09:20' (IST) or an ISO time with an offset -> aware datetime in IST."""
    if not text:
        return datetime.datetime.now(IST)
    t = text.strip().replace("T", " ")
    m = re.match(r"^(\d{4}-\d{2}-\d{2})(?: (\d{1,2}):(\d{2})(?::(\d{2}))?)?\s*(Z|[+-]\d{2}:?\d{2})?$", t)
    if not m:
        raise MCXError("cannot read the time %r: use YYYY-MM-DD HH:MM (India time)" % text)
    d = datetime.date.fromisoformat(m.group(1))
    hh, mm, ss = int(m.group(2) or 0), int(m.group(3) or 0), int(m.group(4) or 0)
    tz = IST
    off = m.group(5)
    if off == "Z":
        tz = datetime.timezone.utc
    elif off:
        off = off.replace(":", "")
        sign = 1 if off[0] == "+" else -1
        tz = datetime.timezone(sign * datetime.timedelta(hours=int(off[1:3]), minutes=int(off[3:5])))
    return datetime.datetime(d.year, d.month, d.day, hh, mm, ss, tzinfo=tz).astimezone(IST)


def hhmm(text):
    h, m = text.split(":")
    return int(h) * 60 + int(m)


def fmt_min(minutes):
    return "%02d:%02d" % (minutes // 60, minutes % 60)


def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def us_summer_time(day):
    """US daylight saving: second Sunday of March to first Sunday of November."""
    return _nth_sunday(day.year, 3, 2) <= day < _nth_sunday(day.year, 11, 1)


def load_holidays(path):
    """{"YYYY-MM-DD": "closed" | "evening"}; "evening" = morning session shut, opens 17:00."""
    if not path or not os.path.exists(path):
        return {}
    data = read_json(path, "the MCX holiday list")
    days = data.get("holidays", data) if isinstance(data, dict) else {}
    out = {}
    for k, v in days.items():
        if re.match(r"^\d{4}-\d{2}-\d{2}$", k):
            kind = v.get("session", "closed") if isinstance(v, dict) else str(v)
            if kind not in ("closed", "evening"):
                raise MCXError("holiday %s: session must be \"closed\" or \"evening\", not %r" % (k, kind))
            out[k] = kind
    return out


def session_for(day, holidays):
    """(open_min, close_min, note) for an IST date, or (None, None, why closed)."""
    close = 23 * 60 + (30 if us_summer_time(day) else 55)
    if day.weekday() >= 5:
        return None, None, "weekend"
    kind = holidays.get(day.isoformat())
    if kind == "closed":
        return None, None, "MCX holiday (trader/mcx_holidays.json)"
    if kind == "evening":
        return 17 * 60, close, "holiday: evening session only, from 17:00"
    return 9 * 60, close, ""


def resolve_time(spec, close_min):
    """'HH:MM' or 'close-N' -> minutes after midnight."""
    if spec is None:
        return None
    s = str(spec).strip().lower()
    m = re.match(r"^close\s*-\s*(\d+)$", s)
    if m:
        return close_min - int(m.group(1))
    if s == "close":
        return close_min
    return hhmm(s)


def holiday_years_note(holidays, day):
    years = {k[:4] for k in holidays}
    if str(day.year) not in years:
        return ("no MCX holidays listed for %d in trader/mcx_holidays.json: only weekends count as "
                "closed. Add the year's list from the MCX holiday circular." % day.year)
    return ""


# ---------------------------------------------------------------- files

def read_json(path, what, required=True):
    if not os.path.exists(path):
        if required:
            raise MCXError("%s not found at %s" % (what, path))
        return None
    with open(path, encoding="utf-8") as fh:
        try:
            return json.load(fh)
        except ValueError as e:
            raise MCXError("%s at %s is not valid JSON: %s" % (what, path, e))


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
    sect = raw.get("mcx", {}) if isinstance(raw, dict) else {}
    cfg = dict(DEFAULTS)
    cfg["costs"] = dict(DEFAULTS["costs"])
    for k, v in sect.items():
        if k == "costs" and isinstance(v, dict):
            cfg["costs"].update(v)
        else:
            cfg[k] = v
    return cfg


# ---------------------------------------------------------------- money and ticks

def inr(v):
    """Indian digit grouping: 1234567.5 -> Rs 12,34,567.50"""
    neg = v < 0
    v = abs(v)
    whole = int(math.floor(v + 1e-9))
    paise = int(round((v - whole) * 100))
    if paise == 100:
        whole, paise = whole + 1, 0
    s = str(whole)
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        head = re.sub(r"(\d)(?=(\d\d)+$)", r"\1,", head)
        s = head + "," + tail
    out = "Rs " + s + (".%02d" % paise if paise else "")
    return "-" + out if neg else out


def num(v):
    return ("%.2f" % v).rstrip("0").rstrip(".")


def to_tick(price, tick, how):
    q = price / tick
    if how == "down":
        n = math.floor(q + 1e-9)
    elif how == "up":
        n = math.ceil(q - 1e-9)
    else:
        n = math.floor(q + 0.5 + 1e-9)
    return round(n * tick, 2)


def on_tick(price, tick):
    return abs(price / tick - round(price / tick)) < 1e-6


def round_trip_costs(entry, exit_price, lots, side, costs, multiplier=100):
    """Zerodha-style charges for one round trip, an estimate from the config's rates."""
    buy_px, sell_px = (entry, exit_price) if side == "BUY" else (exit_price, entry)
    buy_val, sell_val = buy_px * multiplier * lots, sell_px * multiplier * lots
    turnover = buy_val + sell_val
    brok = sum(min(costs["brokerage_per_order_inr"], v * costs["brokerage_pct"] / 100.0)
               for v in (buy_val, sell_val))
    ctt = sell_val * costs["ctt_sell_pct"] / 100.0
    exch = turnover * costs["exchange_pct"] / 100.0
    sebi = turnover * costs["sebi_per_crore_inr"] / 1e7
    stamp = buy_val * costs["stamp_buy_pct"] / 100.0
    gst = (brok + exch + sebi) * costs["gst_pct"] / 100.0
    return round(brok + ctt + exch + sebi + stamp + gst, 2)


# ---------------------------------------------------------------- contracts

def tradingsymbol(expiry, name="GOLD"):
    return "%s%02d%sFUT" % (name, expiry.year % 100, MONTHS[expiry.month - 1])


def parse_symbol(sym):
    """'GOLDM27JANFUT' -> ('GOLDM', 2027, 1), or None."""
    m = SYMBOL_RE.match((sym or "").upper())
    if not m:
        return None
    return m.group(1), 2000 + int(m.group(2)), MONTHS.index(m.group(3)) + 1


def business_day_on_or_before(day, holidays):
    while day.weekday() >= 5 or holidays.get(day.isoformat()) == "closed":
        day -= datetime.timedelta(days=1)
    return day


def expiry_for(year, month, holidays, overrides=None, name="GOLD"):
    sym = tradingsymbol(datetime.date(year, month, 1), name)
    if overrides and sym in overrides:
        return datetime.date.fromisoformat(overrides[sym])
    return business_day_on_or_before(datetime.date(year, month, SPECS[name]["expiry_day"]), holidays)


def contracts(today, holidays, overrides=None, count=3, name="GOLD"):
    out = []
    y, m = today.year, today.month
    while len(out) < count:
        if m in SPECS[name]["expiry_months"]:
            exp = expiry_for(y, m, holidays, overrides, name)
            if exp >= today:
                out.append({"tradingsymbol": tradingsymbol(exp, name), "expiry": exp.isoformat(),
                            "days_to_expiry": (exp - today).days})
        m += 1
        if m > 12:
            y, m = y + 1, 1
    return out


def contract_expiry(sym, holidays, overrides=None):
    p = parse_symbol(sym)
    if not p:
        return None
    return expiry_for(p[1], p[2], holidays, overrides, p[0])


def pick_contract(today, holidays, overrides, roll_days, name="GOLD"):
    """The front month unless it is inside the roll window, then the next one."""
    cs = contracts(today, holidays, overrides, name=name)
    if cs[0]["days_to_expiry"] <= roll_days:
        return cs[1], cs
    return cs[0], cs


# ---------------------------------------------------------------- bars

def load_bars(path):
    """CSV (time/date, open, high, low, close[, volume]) or Kite historical JSON -> [(dt IST, o,h,l,c,v)]."""
    if not os.path.exists(path):
        raise MCXError("bars file not found: %s" % path)
    if path.endswith(".json"):
        data = read_json(path, "Kite historical candles")
        rows = (data.get("data") or {}).get("candles") if isinstance(data, dict) else data
        if not rows:
            raise MCXError("%s has no candles" % path)
        out = [(parse_now(str(r[0])), float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                float(r[5]) if len(r) > 5 else 0.0) for r in rows]
    else:
        out = []
        with open(path, encoding="utf-8-sig", newline="") as fh:
            rdr = csv.DictReader(fh)
            if not rdr.fieldnames:
                raise MCXError("%s is empty" % path)
            cols = {c.strip().lower(): c for c in rdr.fieldnames}
            tcol = next((cols[c] for c in ("datetime", "time", "date", "timestamp") if c in cols), None)
            need = [c for c in ("open", "high", "low", "close") if c not in cols]
            if tcol is None or need:
                raise MCXError("%s needs columns time (or date), open, high, low, close; missing %s"
                               % (path, ", ".join(need or ["time"])))
            for r in rdr:
                if not (r.get(tcol) or "").strip():
                    continue
                vol = r.get(cols["volume"]) if "volume" in cols else ""
                out.append((parse_now(r[tcol]), float(r[cols["open"]]), float(r[cols["high"]]),
                            float(r[cols["low"]]), float(r[cols["close"]]), float(vol or 0)))
    out.sort(key=lambda b: b[0])
    return out


def bar_minutes(bars):
    gaps = [int((b[0] - a[0]).total_seconds() // 60) for a, b in zip(bars, bars[1:])]
    gaps = [g for g in gaps if g > 0]
    if not gaps:
        return 5
    return min(gaps)


def opening_range_entry(bars, day, now, cfg, side="BUY", level=None):
    """Opening-range breakout (or a close past a level) on completed bars.

    Returns a dict with status: not-open, forming, waiting, triggered, expired."""
    holidays = cfg.get("_holidays", {})
    open_min, close_min, why = session_for(day, holidays)
    if open_min is None:
        return {"status": "closed", "date": day.isoformat(), "why": why}
    or_start = hhmm(cfg["or_start"]) if cfg.get("or_start") else open_min
    or_start = max(or_start, open_min)
    or_end = or_start + int(cfg["or_minutes"])
    last_entry = resolve_time(cfg["no_entries_after"], close_min)
    todays = [b for b in bars if b[0].date() == day]
    if not todays:
        return {"status": "no-bars", "date": day.isoformat(),
                "why": "no bars for %s in the file" % day.isoformat()}
    step = bar_minutes(todays)
    now_min = now.hour * 60 + now.minute if now.date() == day else (24 * 60 if now.date() > day else -1)

    def mins(b):
        return b[0].hour * 60 + b[0].minute

    done = [b for b in todays if mins(b) + step <= now_min]
    base = {"date": day.isoformat(), "interval_min": step, "or_start": fmt_min(or_start),
            "or_end": fmt_min(or_end), "side": side, "close": fmt_min(close_min)}
    if now_min < or_start:
        return dict(base, status="not-open", why="the range starts at %s IST" % fmt_min(or_start))
    rng = [b for b in done if or_start <= mins(b) < or_end]
    if level is None and (now_min < or_end or not rng):
        return dict(base, status="forming", why="the opening range ends at %s IST" % fmt_min(or_end))
    if rng:
        base["or_high"] = max(b[2] for b in rng)
        base["or_low"] = min(b[3] for b in rng)
    line = level if level is not None else (base["or_high"] if side == "BUY" else base["or_low"])
    base["trigger_level"] = line
    start = or_end if level is None else or_start
    for b in done:
        t = mins(b)
        if t < start:
            continue
        if t + step > last_entry:
            break
        crossed = b[4] > line if side == "BUY" else b[4] < line
        if crossed:
            return dict(base, status="triggered", entry=b[4], bar_time=fmt_min(t),
                        entry_time=fmt_min(t + step))
    if now_min >= last_entry:
        return dict(base, status="expired", why="no close past %s before %s IST" % (num(line), fmt_min(last_entry)))
    last = done[-1][4] if done else None
    gap = None if last is None else (line - last if side == "BUY" else last - line)
    return dict(base, status="waiting", last_close=last, distance=gap)


# ---------------------------------------------------------------- plan

def make_plan(entry, side, stop_rule, target_rule, cfg, rng=None, symbol=None, day=None, spec=None):
    spec = spec or spec_for(symbol or cfg.get("instrument"))
    tick = spec["tick"]
    long_ = side == "BUY"
    rng = rng or {}
    rule = stop_rule.lower()
    if rule == "or-mid":
        if "or_high" not in rng:
            raise MCXError("an or-mid stop needs the opening range (run entry first or give --or-high/--or-low)")
        raw, why = (rng["or_high"] + rng["or_low"]) / 2.0, "opening-range midpoint"
    elif rule in ("or-low", "or-high", "or-far"):
        if "or_high" not in rng:
            raise MCXError("this stop needs the opening range")
        raw = rng["or_low"] if long_ else rng["or_high"]
        why = "opening-range low" if long_ else "opening-range high"
    elif rule.startswith("price:"):
        raw, why = float(rule[6:]), "your price"
    elif rule.startswith("pts:"):
        pts = float(rule[4:])
        raw, why = (entry - pts if long_ else entry + pts), "%s points from the entry" % num(pts)
    else:
        raise MCXError("unknown stop %r: or-mid, or-low (or-high for a short), price:X or pts:X" % stop_rule)
    stop = to_tick(raw, tick, "down" if long_ else "up")
    if (long_ and stop >= entry) or (not long_ and stop <= entry):
        raise MCXError("the stop %s is on the wrong side of the entry %s" % (num(stop), num(entry)))
    risk = abs(entry - stop)
    min_risk = max(2 * tick, entry * 0.0002)
    if risk < min_risk:
        raise MCXError("a %s-point stop is too tight for gold (minimum %s points): normal noise would hit it"
                       % (num(risk), num(math.ceil(min_risk))))
    t = target_rule.lower()
    if t.endswith("r"):
        rr = float(t[:-1])
        if rr <= 0:
            raise MCXError("the target must be more than 0R")
        target = to_tick(entry + rr * risk if long_ else entry - rr * risk, tick, "nearest")
        twhy = "%sR" % num(rr)
    elif t.startswith("price:"):
        target, twhy = to_tick(float(t[6:]), tick, "nearest"), "your price"
    else:
        raise MCXError("unknown target %r: 2R, 1R, 1.5R or price:X" % target_rule)
    if (long_ and target <= entry) or (not long_ and target >= entry):
        raise MCXError("the target %s is on the wrong side of the entry %s" % (num(target), num(entry)))
    return {
        "instrument": spec["name"], "tradingsymbol": symbol, "exchange": "MCX", "side": side,
        "date": day.isoformat() if day else None,
        "entry": entry, "stop": stop, "stop_rule": "%s (%s)" % (stop_rule, why),
        "target": target, "target_rule": twhy,
        "risk_points": round(risk, 2), "risk_per_lot_inr": round(risk * spec["multiplier"], 2),
        "reward_risk": round(abs(target - entry) / risk, 2),
        "opening_range": {k: rng[k] for k in ("or_high", "or_low", "or_start", "or_end") if k in rng},
    }


# ---------------------------------------------------------------- sizing

def margin_per_lot(cfg, price, spec=GOLD):
    m = cfg.get("margin_per_lot_inr")
    if isinstance(m, dict):
        m = m.get(spec["name"])
    if m:
        return float(m), "your margin_per_lot_inr"
    est = price * spec["multiplier"] * float(cfg["margin_pct_estimate"]) / 100.0
    return est, ("an ESTIMATE at %s%% of the contract value; set margin_per_lot_inr from Zerodha's margin "
                 "calculator" % num(cfg["margin_pct_estimate"]))


def size_lots(plan, cfg):
    entry, stop, side = plan["entry"], plan["stop"], plan["side"]
    spec = spec_for(plan.get("tradingsymbol") or plan.get("instrument"))
    mult = spec["multiplier"]
    lot_cost = round_trip_costs(entry, stop, 1, side, cfg["costs"], mult)
    loss_per_lot = plan["risk_per_lot_inr"] + lot_cost
    limits = []
    if cfg.get("max_loss_per_trade_inr"):
        limits.append(("max loss per trade %s" % inr(cfg["max_loss_per_trade_inr"]),
                       int(math.floor(cfg["max_loss_per_trade_inr"] / loss_per_lot + 1e-9))))
    mpl, mwhy = margin_per_lot(cfg, entry, spec)
    if cfg.get("capital_inr"):
        usable = cfg["capital_inr"] * (1 - cfg["cash_buffer_pct"] / 100.0)
        limits.append(("margin (%s a lot, %s usable after the %s%% buffer)"
                       % (inr(mpl), inr(usable), num(cfg["cash_buffer_pct"])), int(math.floor(usable / mpl + 1e-9))))
    limits.append(("max_lots %d" % int(cfg["max_lots"]), int(cfg["max_lots"])))
    lots = min(n for _, n in limits)
    decider = [w for w, n in limits if n == lots][0]
    out = {"lots": max(lots, 0), "decided_by": decider, "loss_per_lot_inr": round(loss_per_lot, 2),
           "costs_per_lot_inr": lot_cost, "margin_per_lot_inr": round(mpl, 2), "margin_source": mwhy,
           "limits": [{"limit": w, "lots": n} for w, n in limits]}
    if lots >= 1:
        out["max_loss_inr"] = round(plan["risk_per_lot_inr"] * lots + round_trip_costs(entry, stop, lots, side, cfg["costs"], mult), 2)
        out["reward_inr"] = round(abs(plan["target"] - entry) * mult * lots, 2)
        out["margin_inr"] = round(mpl * lots, 2)
        out["contract_value_inr"] = round(entry * mult * lots, 2)
    return out


def kite_orders(plan, lots, cfg, tag="trader-mcx"):
    """Three Kite Connect place_order requests: the entry, then the stop and the target once it fills."""
    side = plan["side"]
    exit_side = "SELL" if side == "BUY" else "BUY"
    buf = cfg["stop_limit_buffer_ticks"] * spec_for(plan["tradingsymbol"])["tick"]
    stop_limit = plan["stop"] - buf if exit_side == "SELL" else plan["stop"] + buf
    common = {"variety": "regular", "exchange": "MCX", "tradingsymbol": plan["tradingsymbol"],
              "quantity": lots, "product": cfg["product"], "validity": "DAY", "tag": tag[:20]}
    return [
        dict(common, leg="entry", transaction_type=side, order_type="LIMIT", price=plan["entry"]),
        dict(common, leg="stop", transaction_type=exit_side, order_type="SL",
             trigger_price=plan["stop"], price=round(stop_limit, 2)),
        dict(common, leg="target", transaction_type=exit_side, order_type="LIMIT", price=plan["target"]),
    ]


def kite_params(order):
    return {k: v for k, v in order.items() if k != "leg"}


def fingerprint(obj):
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- risk

def check_trade(doc, cfg, now, holidays, broker_state):
    """Every rule for one trade (doc = orders.json). Returns (verdict, blocks, warnings)."""
    blocks, warns = [], []
    orders = doc.get("orders") or []
    plan = doc.get("plan") or {}
    legs = {o.get("leg"): o for o in orders}
    is_exit = doc.get("kind") == "exit"
    for o in orders:
        tick = spec_for(o["tradingsymbol"])["tick"] if parse_symbol(o.get("tradingsymbol")) else 1.0
        tag = o.get("leg", "order")
        if o.get("exchange") != "MCX":
            blocks.append("format: %s exchange must be MCX" % tag)
        if not parse_symbol(o.get("tradingsymbol")):
            blocks.append("format: %s %r is not a GOLD or GOLDM future (e.g. GOLD27FEBFUT)" % (tag, o.get("tradingsymbol")))
        if o.get("transaction_type") not in ("BUY", "SELL"):
            blocks.append("format: %s transaction_type must be BUY or SELL" % tag)
        q = o.get("quantity")
        if not isinstance(q, int) or isinstance(q, bool) or q < 1:
            blocks.append("format: %s quantity must be a whole number of lots, 1 or more" % tag)
        ot = o.get("order_type")
        if ot not in ("LIMIT", "SL", "MARKET"):
            blocks.append("format: %s order_type %r (LIMIT, SL or MARKET)" % (tag, ot))
        if ot in ("LIMIT", "SL") and not isinstance(o.get("price"), (int, float)):
            blocks.append("format: %s needs a price" % tag)
        if ot == "SL" and not isinstance(o.get("trigger_price"), (int, float)):
            blocks.append("format: %s needs a trigger_price" % tag)
        for k in ("price", "trigger_price"):
            if isinstance(o.get(k), (int, float)) and not on_tick(o[k], tick):
                blocks.append("format: %s %s %s is not on the Rs %s tick" % (tag, k, num(o[k]), num(tick)))
        if o.get("product") not in ("MIS", "NRML"):
            blocks.append("format: %s product must be MIS or NRML" % tag)
    if blocks:
        return "BLOCK", blocks, warns

    sym = orders[0]["tradingsymbol"]
    spec = spec_for(sym)
    exp = contract_expiry(sym, holidays, cfg.get("expiry_overrides"))
    today = now.date()
    if exp < today:
        blocks.append("contract: %s expired on %s" % (sym, exp.isoformat()))
    open_min, close_min, why = session_for(today, holidays)
    now_min = now.hour * 60 + now.minute
    if open_min is None or not (open_min <= now_min < close_min):
        msg = "window: MCX is closed now (%s)" % (why or "outside %s to %s IST" % (
            fmt_min(open_min), fmt_min(close_min)))
        (warns if is_exit else blocks).append(msg)
    if is_exit:
        return ("BLOCK" if blocks else "PASS"), blocks, warns

    entry = legs.get("entry")
    if not entry:
        return "BLOCK", ["format: no entry leg"], warns
    side = entry["transaction_type"]
    lots = entry["quantity"]
    if side == "SELL" and not cfg.get("allow_short"):
        blocks.append("short: a SELL entry opens a short; set \"allow_short\": true in the mcx config to allow it")
    if any(o["quantity"] != lots or o["tradingsymbol"] != sym for o in orders):
        blocks.append("format: every leg must be the same contract and the same lots")
    if exp >= today and (exp - today).days <= int(cfg["roll_days"]):
        blocks.append("contract: %s expires %s, %d days away, inside your %d-day roll window "
                      "(%s settles by physical delivery): trade the next contract"
                      % (sym, exp.isoformat(), (exp - today).days, int(cfg["roll_days"]), spec["name"]))
    if lots > int(cfg["max_lots"]):
        blocks.append("size: %d lots is over max_lots %d" % (lots, int(cfg["max_lots"])))
    px = entry.get("price") or plan.get("entry")
    stop_leg = legs.get("stop")
    stop = stop_leg.get("trigger_price") if stop_leg else plan.get("stop")
    if stop is None:
        if cfg.get("require_stop", True):
            blocks.append("stop: no stop; require_stop is on")
    else:
        if (side == "BUY" and stop >= px) or (side == "SELL" and stop <= px):
            blocks.append("stop: %s is on the wrong side of the entry %s" % (num(stop), num(px)))
        else:
            loss = (abs(px - stop) * spec["multiplier"] * lots
                    + round_trip_costs(px, stop, lots, side, cfg["costs"], spec["multiplier"]))
            doc["_max_loss_inr"] = round(loss, 2)
            if cfg.get("max_loss_per_trade_inr") and loss > cfg["max_loss_per_trade_inr"] + 0.005:
                blocks.append("loss: %s at the stop (with costs) is over your max loss per trade %s"
                              % (inr(loss), inr(cfg["max_loss_per_trade_inr"])))
            tgt_leg = legs.get("target")
            tgt = tgt_leg.get("price") if tgt_leg else plan.get("target")
            if tgt is None:
                warns.append("reward:risk: no target leg")
            else:
                rr = (tgt - px) / (px - stop) if side == "BUY" else (px - tgt) / (stop - px)
                if rr < float(cfg["min_reward_risk"]) - 1e-9:
                    blocks.append("reward:risk: %s is under your minimum %s" % (num(rr), num(cfg["min_reward_risk"])))
            day_entries = [e for e in broker_state.get("trades", []) if e.get("date") == today.isoformat()
                           and e.get("kind") == "entry" and e.get("status") in ("placed", "paper")]
            used = sum(float(e.get("max_loss_inr") or 0) for e in day_entries)
            if cfg.get("max_daily_loss_inr") and used + loss > cfg["max_daily_loss_inr"] + 0.005:
                blocks.append("daily loss: %s already at risk today + %s = %s, over your %s"
                              % (inr(used), inr(loss), inr(used + loss), inr(cfg["max_daily_loss_inr"])))
            if cfg.get("max_trades_per_day") and len(day_entries) >= int(cfg["max_trades_per_day"]):
                blocks.append("trades: %d entries already today (max_trades_per_day %d)"
                              % (len(day_entries), int(cfg["max_trades_per_day"])))
    if open_min is not None:
        first = resolve_time(cfg.get("no_entries_before"), close_min)
        last = resolve_time(cfg.get("no_entries_after"), close_min)
        flat = resolve_time(cfg.get("flat_by"), close_min)
        if first is not None and now_min < max(first, open_min) and open_min <= now_min:
            blocks.append("window: no new entries before %s IST" % fmt_min(max(first, open_min)))
        if last is not None and now_min >= last:
            blocks.append("window: no new entries after %s IST" % fmt_min(last))
        if flat is not None and now_min >= flat:
            blocks.append("window: past your flat-by time %s IST" % fmt_min(flat))
    if cfg.get("capital_inr"):
        mpl, mwhy = margin_per_lot(cfg, px, spec)
        usable = cfg["capital_inr"] * (1 - cfg["cash_buffer_pct"] / 100.0)
        if mpl * lots > usable + 0.005:
            blocks.append("margin: %d lots need about %s, over the %s usable after your buffer"
                          % (lots, inr(mpl * lots), inr(usable)))
        if not cfg.get("margin_per_lot_inr"):
            warns.append("margin: %s" % mwhy)
    else:
        warns.append("margin: no capital_inr in the config, so the margin check is skipped")
    if entry.get("product") == "MIS":
        warns.append("product MIS: Zerodha squares off open MIS positions on its own near the close; "
                     "your flat-by time should come first")
    warns.append("the stop and target are separate orders, not linked: when one fills, cancel the other "
                 "at once, or a second fill opens a new position")
    return ("BLOCK" if blocks else "PASS"), blocks, warns


# ---------------------------------------------------------------- yes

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
    entry = doc["orders"][0]
    nums = [float(n.replace(",", "")) for n in re.findall(r"\d[\d,]*(?:\.\d+)?", raw)]
    if nums:
        want = {float(entry["quantity"])} | {float(o[k]) for o in doc["orders"]
                                             for k in ("price", "trigger_price") if isinstance(o.get(k), (int, float))}
        if not any(abs(n - w) < 0.005 for n in nums for w in want):
            return False, "the reply says %s, which does not match this ticket" % ", ".join(num(n) for n in nums)
    return True, "explicit yes"


# ---------------------------------------------------------------- Kite Connect (read-only)

def kite_get(path, params=None, offline=None):
    """GET from Kite Connect with KITE_API_KEY / KITE_ACCESS_TOKEN from the environment."""
    if offline:
        name = re.sub(r"[^A-Za-z0-9.-]+", "_", path.strip("/"))
        for ext in (".json", ".csv"):
            p = os.path.join(offline, name + ext)
            if os.path.exists(p):
                with open(p, encoding="utf-8") as fh:
                    text = fh.read()
                return json.loads(text) if ext == ".json" else text
        raise MCXError("offline: no %s(.json|.csv) in %s" % (name, offline))
    key, tok = os.environ.get("KITE_API_KEY"), os.environ.get("KITE_ACCESS_TOKEN")
    if not key or not tok:
        raise MCXError("set KITE_API_KEY and KITE_ACCESS_TOKEN in the environment (never paste them in the chat), "
                       "or export the bars from Kite to a CSV and use --bars")
    url = KITE_ROOT + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"X-Kite-Version": "3", "Authorization": "token %s:%s" % (key, tok),
                                               "User-Agent": "trader-mcx"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            body = r.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        raise MCXError("Kite answered %d for %s: %s" % (e.code, path, e.read().decode("utf-8", "replace")[:200]))
    except urllib.error.URLError as e:
        raise MCXError("cannot reach Kite: %s" % e.reason)
    return json.loads(body) if body.lstrip().startswith("{") else body


def kite_instrument(sym, offline=None):
    text = kite_get("/instruments/MCX", offline=offline)
    for r in csv.DictReader(text.splitlines()):
        if r.get("tradingsymbol") == sym:
            return r
    raise MCXError("%s is not in Kite's MCX instrument list" % sym)


# ---------------------------------------------------------------- commands

def _ctx(a):
    cfg = load_config(a.config)
    holidays = load_holidays(a.holidays)
    cfg["_holidays"] = holidays
    if getattr(a, "instrument", None):
        cfg["instrument"] = a.instrument
    cfg["_name"] = spec_for(cfg.get("instrument"))["name"]
    now = parse_now(a.now)
    return cfg, holidays, now


def cmd_session(a):
    cfg, holidays, now = _ctx(a)
    day = now.date()
    o, c, why = session_for(day, holidays)
    nm = now.hour * 60 + now.minute
    out = {"now_ist": now.strftime("%Y-%m-%d %H:%M"), "date": day.isoformat()}
    if o is None:
        out.update(open=False, why=why)
    else:
        out.update(open=o <= nm < c, opens=fmt_min(o), closes=fmt_min(c),
                   us_summer_time=us_summer_time(day),
                   entries=[fmt_min(max(resolve_time(cfg["no_entries_before"], c), o)),
                            fmt_min(resolve_time(cfg["no_entries_after"], c))],
                   flat_by=fmt_min(resolve_time(cfg["flat_by"], c)), note=why)
    if o is not None and nm < o:
        out["next_session"] = "%s %s IST (today)" % (day.isoformat(), fmt_min(o))
    else:
        nxt = day
        for _ in range(14):
            nxt += datetime.timedelta(days=1)
            no, _c, _w = session_for(nxt, holidays)
            if no is not None:
                out["next_session"] = "%s %s IST" % (nxt.isoformat(), fmt_min(no))
                break
    note = holiday_years_note(holidays, day)
    if note:
        out["holidays_note"] = note
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print("MCX, %s IST (%s)" % (out["now_ist"], day.strftime("%A")))
    if o is None:
        print("  Closed today: %s" % why)
    else:
        print("  Session   %s to %s IST%s  -> %s now" % (out["opens"], out["closes"],
              " (US summer time: 23:30)" if out["us_summer_time"] else " (US winter: 23:55)",
              "OPEN" if out["open"] else "closed"))
        if why:
            print("  Note      %s" % why)
        print("  Entries   %s to %s IST, flat by %s" % (out["entries"][0], out["entries"][1], out["flat_by"]))
    if "next_session" in out:
        print("  Next      %s" % out["next_session"])
    if note:
        print("  ! %s" % note)
    return 0


def cmd_contract(a):
    cfg, holidays, now = _ctx(a)
    today = now.date()
    if a.kite or a.offline:
        pick, cs = None, []
        text = kite_get("/instruments/MCX", offline=a.offline)
        for r in csv.DictReader(text.splitlines()):
            if r.get("name") == cfg["_name"] and r.get("instrument_type") == "FUT" and r.get("expiry", "") >= today.isoformat():
                exp = datetime.date.fromisoformat(r["expiry"])
                cs.append({"tradingsymbol": r["tradingsymbol"], "expiry": r["expiry"],
                           "days_to_expiry": (exp - today).days, "lot_size": r.get("lot_size"),
                           "tick_size": r.get("tick_size"), "instrument_token": r.get("instrument_token"),
                           "source": "Kite instrument list"})
        cs.sort(key=lambda c: c["expiry"])
        if not cs:
            raise MCXError("no %s futures in Kite's MCX list" % cfg["_name"])
        pick = cs[1] if cs[0]["days_to_expiry"] <= int(cfg["roll_days"]) and len(cs) > 1 else cs[0]
    else:
        pick, cs = pick_contract(today, holidays, cfg.get("expiry_overrides"), int(cfg["roll_days"]), cfg["_name"])
    spec = SPECS[cfg["_name"]]
    out = {"today": today.isoformat(), "instrument": spec["name"], "contracts": cs, "trade": pick["tradingsymbol"],
           "roll_days": int(cfg["roll_days"]), "spec": {k: spec[k] for k in ("lot", "quote_unit", "multiplier", "tick", "settlement")}}
    if a.json:
        print(json.dumps(out, indent=2))
        return 0
    print("MCX %s futures, %s" % (spec["name"], today.isoformat()))
    print("  Lot %s, quoted in rupees per %s, tick Rs %s = Rs %s a lot. Settles by %s."
          % (spec["lot"], spec["quote_unit"], num(spec["tick"]), num(spec["tick"] * spec["multiplier"]),
             spec["settlement"]))
    for c in cs:
        mark = "  <- trade this" if c["tradingsymbol"] == pick["tradingsymbol"] else ""
        print("  %-14s expires %s (%d days)%s" % (c["tradingsymbol"], c["expiry"], c["days_to_expiry"], mark))
    if pick is not cs[0]:
        print("  The front month is inside your %d-day roll window, so the next contract is the one to trade."
              % int(cfg["roll_days"]))
    if not (a.kite or a.offline):
        print("  Expiry dates are the rule (the 5th, or the business day before). Kite's instrument list "
              "(--kite) has the exchange's own dates.")
    return 0


def cmd_bars(a):
    cfg, holidays, now = _ctx(a)
    day = datetime.date.fromisoformat(a.date) if a.date else now.date()
    sym = a.symbol
    if not sym:
        sym = pick_contract(day, holidays, cfg.get("expiry_overrides"), int(cfg["roll_days"]), cfg["_name"])[0]["tradingsymbol"]
    inst = kite_instrument(sym, offline=a.offline)
    data = kite_get("/instruments/historical/%s/%s" % (inst["instrument_token"], a.interval),
                    {"from": "%s 09:00:00" % day.isoformat(), "to": "%s 23:59:59" % day.isoformat()},
                    offline=a.offline)
    candles = (data.get("data") or {}).get("candles") or []
    if not candles:
        raise MCXError("Kite returned no %s candles for %s on %s" % (a.interval, sym, day.isoformat()))
    out = a.out or os.path.join("trader", "mcx", "bars-%s-%s.csv" % (sym, day.isoformat()))
    os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["time", "open", "high", "low", "close", "volume"])
        for c in candles:
            w.writerow([parse_now(str(c[0])).strftime("%Y-%m-%d %H:%M"), c[1], c[2], c[3], c[4], c[5] if len(c) > 5 else 0])
    print("Wrote %d %s bars of %s on %s to %s" % (len(candles), a.interval, sym, day.isoformat(), out))
    return 0


def cmd_entry(a):
    cfg, holidays, now = _ctx(a)
    if a.or_start:
        cfg["or_start"] = a.or_start
    if a.or_minutes:
        cfg["or_minutes"] = a.or_minutes
    bars = load_bars(a.bars)
    day = datetime.date.fromisoformat(a.date) if a.date else (now.date() if any(
        b[0].date() == now.date() for b in bars) else bars[-1][0].date())
    if not a.now and day != datetime.datetime.now(IST).date():
        now = datetime.datetime(day.year, day.month, day.day, 23, 59, tzinfo=IST)
    side = "SELL" if a.side in ("sell", "short") else "BUY"
    res = opening_range_entry(bars, day, now, cfg, side=side, level=a.level)
    res["tradingsymbol"] = a.symbol or pick_contract(day, holidays, cfg.get("expiry_overrides"),
                                                     int(cfg["roll_days"]), cfg["_name"])[0]["tradingsymbol"]
    res["bars_file"] = a.bars
    if a.write and res["status"] == "triggered":
        write_json(a.write, res)
    if a.json:
        print(json.dumps(res, indent=2))
        return 0
    print("Entry check: %s %s, %s, %d-minute bars" % (res["tradingsymbol"],
          "long" if side == "BUY" else "short", day.isoformat(), res.get("interval_min", 0)))
    if "or_high" in res:
        print("  Opening range  %s to %s IST: %s to %s" % (res["or_start"], res["or_end"],
              num(res["or_low"]), num(res["or_high"])))
    st = res["status"]
    if st == "triggered":
        print("  TRIGGERED      the %s bar closed at %s, past %s (entry at %s IST)"
              % (res["bar_time"], num(res["entry"]), num(res["trigger_level"]), res["entry_time"]))
        if a.write:
            print("  Wrote %s. Next: mcx.py plan" % a.write)
    elif st == "waiting":
        print("  Waiting        last close %s, %s points from %s" % (num(res["last_close"] or 0),
              num(res["distance"] or 0), num(res["trigger_level"])))
    else:
        print("  %s  %s" % (st.upper().ljust(13), res.get("why", "")))
    return 0


def cmd_plan(a):
    cfg, holidays, now = _ctx(a)
    rng, entry, sym, side, day = {}, a.entry, a.symbol, "SELL" if a.side in ("sell", "short") else "BUY", now.date()
    if os.path.exists(a.source):
        e = read_json(a.source, "the entry")
        if e.get("status") == "triggered" or entry is not None:
            rng = {k: e[k] for k in ("or_high", "or_low", "or_start", "or_end") if k in e}
            entry = entry if entry is not None else e["entry"]
            sym = sym or e.get("tradingsymbol")
            side = e.get("side", side) if a.side is None else side
            day = datetime.date.fromisoformat(e["date"]) if e.get("date") else day
    if a.or_high is not None and a.or_low is not None:
        rng = {"or_high": a.or_high, "or_low": a.or_low}
    if entry is None:
        raise MCXError("no entry: run mcx.py entry --write first, or give --entry PRICE")
    if not sym:
        sym = pick_contract(day, holidays, cfg.get("expiry_overrides"), int(cfg["roll_days"]), cfg["_name"])[0]["tradingsymbol"]
    entry = to_tick(entry, spec_for(sym)["tick"], "nearest")
    plan = make_plan(entry, side, a.stop, a.target, cfg, rng, sym, day)
    _o, close_min, _w = session_for(day, holidays)
    if close_min:
        plan["flat_by"] = fmt_min(resolve_time(cfg["flat_by"], close_min))
    if a.write:
        write_json(a.write, plan)
    if a.json:
        print(json.dumps(plan, indent=2))
        return 0
    print("MCX plan: %s %s, %s" % (sym, "long" if side == "BUY" else "short", plan["date"]))
    print("  Entry        %s" % num(entry))
    print("  Stop         %s  %s" % (num(plan["stop"]), plan["stop_rule"]))
    print("  Target       %s  %s" % (num(plan["target"]), plan["target_rule"]))
    print("  Risk         %s points = %s a lot (%s)" % (num(plan["risk_points"]), inr(plan["risk_per_lot_inr"]),
                                                     spec_for(sym)["lot"]))
    print("  Reward:risk  %s" % num(plan["reward_risk"]))
    if plan.get("flat_by"):
        print("  Flat by      %s IST, win or lose" % plan["flat_by"])
    if a.write:
        print("  Wrote %s. Next: mcx.py size" % a.write)
    print("A stop is a plan, not a guarantee: a fast market can fill past it.")
    return 0


def cmd_size(a):
    cfg, holidays, now = _ctx(a)
    plan = read_json(a.plan, "the plan (run mcx.py plan --write)")
    if a.capital:
        cfg["capital_inr"] = a.capital
    s = size_lots(plan, cfg)
    if a.json and not a.write:
        print(json.dumps(s, indent=2))
        return 0 if s["lots"] >= 1 else 1
    print("MCX sizing: %s %s at %s, stop %s" % (plan["tradingsymbol"], "long" if plan["side"] == "BUY" else "short",
          num(plan["entry"]), num(plan["stop"])))
    print("  One lot risks %s at the stop + about %s in charges = %s"
          % (inr(plan["risk_per_lot_inr"]), inr(s["costs_per_lot_inr"]), inr(s["loss_per_lot_inr"])))
    for lim in s["limits"]:
        print("    %-70s -> %d lot%s" % (lim["limit"], lim["lots"], "" if lim["lots"] == 1 else "s"))
    print("  Margin a lot: %s (%s)" % (inr(s["margin_per_lot_inr"]), s["margin_source"]))
    if s["lots"] < 1:
        smaller = ("GOLDM (100 g, a tenth of the risk a lot: --instrument GOLDM)"
                   if spec_for(plan["tradingsymbol"])["name"] == "GOLD" else
                   "GOLDPETAL, which this tool does not cover yet")
        print("  REFUSED: not even one lot fits (%s). Fix: a closer stop, a larger max loss per trade "
              "if you really mean it, or a smaller contract: %s. It never sizes past a limit."
              % (s["decided_by"], smaller))
        return 1
    print("  -> %d lot%s, decided by %s" % (s["lots"], "s" if s["lots"] > 1 else "", s["decided_by"]))
    print("     Contract value %s, margin about %s" % (inr(s["contract_value_inr"]), inr(s["margin_inr"])))
    print("     Max loss at the stop %s with charges; %s at the target before charges"
          % (inr(s["max_loss_inr"]), inr(s["reward_inr"])))
    if a.write:
        doc = {"kind": "entry", "created_ist": now.strftime("%Y-%m-%d %H:%M"), "paper": bool(cfg["paper"]),
               "plan": plan, "sizing": s, "orders": kite_orders(plan, s["lots"], cfg),
               "note": "Nothing is placed. Place the entry first; place the stop and the target only after it fills."}
        write_json(a.write, doc)
        print("  Wrote %s (Kite place_order requests). Next: mcx.py check" % a.write)
    return 0


def _broker_state(path):
    return read_json(path, "the broker log", required=False) or {"trades": [], "approvals": []}


def cmd_check(a):
    cfg, holidays, now = _ctx(a)
    doc = read_json(a.orders, "the orders (run mcx.py size --write)")
    state = _broker_state(a.state)
    verdict, blocks, warns = check_trade(doc, cfg, now, holidays, state)
    fp = fingerprint(doc.get("orders"))
    rec = {"date": now.date().isoformat(), "time_ist": now.strftime("%H:%M"), "fingerprint": fp,
           "verdict": verdict, "blocks": blocks, "warnings": warns, "max_loss_inr": doc.get("_max_loss_inr")}
    if not a.no_write:
        risk = read_json(a.risk, "the risk log", required=False) or {"verdicts": []}
        risk["verdicts"] = [v for v in risk.get("verdicts", []) if v.get("date") == rec["date"]] + [rec]
        write_json(a.risk, risk)
    if a.json:
        print(json.dumps(rec, indent=2))
    else:
        print("MCX risk check, %s IST: %s" % (now.strftime("%Y-%m-%d %H:%M"), verdict))
        for b in blocks:
            print("  BLOCK  %s" % b)
        for w in warns:
            print("  note   %s" % w)
        if verdict == "PASS":
            print("  Next: mcx.py ticket, then the user's own yes.")
    return 0 if verdict == "PASS" else 1


def _verdict(risk_path, fp, today):
    risk = read_json(risk_path, "the risk log", required=False) or {}
    for v in reversed(risk.get("verdicts", [])):
        if v.get("fingerprint") == fp and v.get("date") == today:
            return v
    return None


def plain_ticket(doc):
    o = doc["orders"]
    e = o[0]
    lots = e["quantity"]
    words = ["%s %d lot%s of %s (%s) on MCX, %s, limit %s" % (
        e["transaction_type"].lower().capitalize(), lots, "s" if lots > 1 else "", e["tradingsymbol"],
        weight(lots, spec_for(e["tradingsymbol"])), e["product"], num(e["price"]) if e["order_type"] != "MARKET" else "at market")]
    for leg in o[1:]:
        if leg["order_type"] == "SL":
            words.append("then stop-loss: %s %d at trigger %s (limit %s)" % (
                leg["transaction_type"].lower(), lots, num(leg["trigger_price"]), num(leg["price"])))
        else:
            words.append("then target: %s %d, limit %s" % (leg["transaction_type"].lower(), lots, num(leg["price"])))
    return words


def cmd_ticket(a):
    cfg, holidays, now = _ctx(a)
    doc = read_json(a.orders, "the orders")
    today = now.date().isoformat()
    fp = fingerprint(doc.get("orders"))
    v = _verdict(a.risk, fp, today)
    state = _broker_state(a.state)
    approved = any(x.get("fingerprint") == fp and x.get("date") == today for x in state.get("approvals", []))
    if v is None:
        status = "NOT READY: mcx.py check has not passed this exact ticket today"
    elif v["verdict"] != "PASS":
        status = "BLOCKED: " + "; ".join(v["blocks"])
    elif approved:
        status = "APPROVED: the user's yes is recorded; place the entry, then the exits once it fills"
    else:
        status = "READY: risk PASS, waiting for the user's yes"
    mode = "PAPER (nothing goes to Zerodha; record it with --status paper)" if cfg["paper"] else "LIVE (Zerodha, real money)"
    if a.json:
        print(json.dumps({"status": status, "mode": mode, "fingerprint": fp, "ticket": plain_ticket(doc),
                          "kite_place_order": [kite_params(o) for o in doc["orders"]]}, indent=2))
        return 0
    print("MCX ticket [%s]" % mode)
    for line in plain_ticket(doc):
        print("  " + line)
    s = doc.get("sizing", {})
    if s.get("max_loss_inr"):
        print("  Max loss at the stop %s with charges. Margin about %s." % (inr(s["max_loss_inr"]), inr(s["margin_inr"])))
    print("  Status: %s" % status)
    print("\nKite Connect place_order (POST /orders/regular), one request per leg:")
    for o in doc["orders"]:
        print("  %-6s %s" % (o["leg"], json.dumps(kite_params(o))))
    print("\nThe stop and the target are NOT linked: when one fills, cancel the other at once.")
    if status.startswith("READY"):
        print("Reply \"yes\" to place this one ticket, or \"no\" to skip it.")
    print("Education and tooling, not financial advice.")
    return 0


def cmd_approve(a):
    cfg, holidays, now = _ctx(a)
    doc = read_json(a.orders, "the orders")
    today = now.date().isoformat()
    fp = fingerprint(doc.get("orders"))
    v = _verdict(a.risk, fp, today)
    if not v or v["verdict"] != "PASS":
        raise MCXError("this ticket has no risk PASS today; run mcx.py check first")
    ok, why = parse_yes(a.reply, doc)
    if not ok:
        print("Not recorded: %s." % why)
        return 1
    state = _broker_state(a.state)
    state.setdefault("approvals", []).append({"date": today, "time_ist": now.strftime("%H:%M"),
                                              "fingerprint": fp, "reply": a.reply})
    write_json(a.state, state)
    print("Recorded the user's yes for: %s." % "; ".join(plain_ticket(doc)))
    if cfg["paper"]:
        print("Paper mode: do NOT call Kite. Record it with: mcx.py result --status paper")
    else:
        print("Live: place the ENTRY leg only (Kite MCP place_order, or POST /orders/regular); "
              "Claude's Allow once card asks again. Place the stop and the target after it fills.")
    return 0


def cmd_result(a):
    cfg, holidays, now = _ctx(a)
    doc = read_json(a.orders, "the orders")
    today = now.date().isoformat()
    fp = fingerprint(doc.get("orders"))
    state = _broker_state(a.state)
    if not any(x.get("fingerprint") == fp and x.get("date") == today for x in state.get("approvals", [])):
        raise MCXError("no yes recorded today for this ticket; a result can only follow an approval")
    if a.status == "placed" and cfg["paper"]:
        raise MCXError("the config is in paper mode; record --status paper, or set \"paper\": false to go live")
    loss = doc.get("sizing", {}).get("max_loss_inr")
    state.setdefault("trades", []).append({
        "date": today, "time_ist": now.strftime("%H:%M"), "fingerprint": fp, "kind": doc.get("kind", "entry"),
        "tradingsymbol": doc["orders"][0]["tradingsymbol"], "side": doc["orders"][0]["transaction_type"],
        "lots": doc["orders"][0]["quantity"], "status": a.status, "order_id": a.order_id,
        "max_loss_inr": loss if doc.get("kind", "entry") == "entry" else 0, "note": a.note})
    write_json(a.state, state)
    print("Logged %s: %s. Today's entries count toward the daily loss limit at their full max loss." % (
        a.status, "; ".join(plain_ticket(doc))))
    return 0


def cmd_flatten(a):
    cfg, holidays, now = _ctx(a)
    sym = a.symbol
    if not sym:
        plan = read_json(a.plan, "the plan", required=False) or {}
        sym = plan.get("tradingsymbol")
    if not sym:
        raise MCXError("which contract? give --symbol GOLDyyMONFUT")
    side = "SELL" if a.side == "sell" else "BUY"
    order = {"leg": "exit", "variety": "regular", "exchange": "MCX", "tradingsymbol": sym,
             "transaction_type": side, "quantity": a.lots, "product": a.product or cfg["product"],
             "validity": "DAY", "tag": "trader-mcx-flat"}
    if a.price is not None:
        order.update(order_type="LIMIT", price=to_tick(a.price, spec_for(sym)["tick"], "nearest"))
    else:
        order["order_type"] = "MARKET"
    doc = {"kind": "exit", "created_ist": now.strftime("%Y-%m-%d %H:%M"), "paper": bool(cfg["paper"]),
           "orders": [order], "note": "Flatten ticket. Cancel any open stop or target orders for this contract first."}
    write_json(a.orders, doc)
    print("Flatten ticket written to %s: %s %d lot%s of %s %s." % (
        a.orders, side.lower(), a.lots, "s" if a.lots > 1 else "", sym,
        "at market" if a.price is None else "limit %s" % num(order["price"])))
    print("  First cancel the open stop and target orders for %s, then: mcx.py check, mcx.py ticket, "
          "and the user's yes. Getting out is never blocked by a day limit." % sym)
    return 0


def cmd_quote(a):
    cfg, holidays, now = _ctx(a)
    sym = a.symbol or (read_json(a.plan, "the plan", required=False) or {}).get("tradingsymbol")
    if not sym:
        sym = pick_contract(now.date(), holidays, cfg.get("expiry_overrides"), int(cfg["roll_days"]), cfg["_name"])[0]["tradingsymbol"]
    key = "MCX:" + sym
    data = kite_get("/quote/ltp", {"i": key}, offline=a.offline)
    q = (data.get("data") or {}).get(key)
    if not q:
        raise MCXError("Kite returned no price for %s" % key)
    print("%s last %s (Kite LTP, %s IST)" % (sym, num(q["last_price"]), now.strftime("%H:%M")))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="MCX GOLD and GOLDM futures with Zerodha (trader-mcx). Never places orders.")
    sub = ap.add_subparsers(dest="cmd")

    def common(p):
        p.add_argument("--now", help="pretend it is this India time, e.g. \"2026-12-11 09:20\"")
        p.add_argument("--config", default="trader/config.json")
        p.add_argument("--holidays", default="trader/mcx_holidays.json")
        p.add_argument("--json", action="store_true")
        p.add_argument("--instrument", choices=sorted(SPECS), help="GOLD (1 kg) or GOLDM (100 g); default: the config's")
        return p

    common(sub.add_parser("session", help="is MCX open, close time, entry window, flat-by"))
    p = common(sub.add_parser("contract", help="GOLD / GOLDM contracts, expiry, which one to trade"))
    p.add_argument("--kite", action="store_true", help="read Kite's MCX instrument list (needs keys)")
    p.add_argument("--offline", metavar="DIR")
    p = common(sub.add_parser("bars", help="download a day of Kite candles to CSV"))
    p.add_argument("--symbol")
    p.add_argument("--date")
    p.add_argument("--interval", default="5minute", choices=["minute", "3minute", "5minute", "15minute"])
    p.add_argument("--out")
    p.add_argument("--offline", metavar="DIR")
    p = common(sub.add_parser("entry", help="opening-range breakout on a bars file"))
    p.add_argument("--bars", required=True, help="CSV (time,open,high,low,close,volume) or Kite candles JSON")
    p.add_argument("--symbol")
    p.add_argument("--date")
    p.add_argument("--side", default="buy", choices=["buy", "long", "sell", "short"])
    p.add_argument("--level", type=float, help="enter on a close past this price instead of the range")
    p.add_argument("--or-start", help="start of the opening range, IST (default 09:00)")
    p.add_argument("--or-minutes", type=int)
    p.add_argument("--write", nargs="?", const="trader/mcx/entry.json")
    p = common(sub.add_parser("plan", help="stop and target"))
    p.add_argument("--from", dest="source", default="trader/mcx/entry.json")
    p.add_argument("--entry", type=float)
    p.add_argument("--symbol")
    p.add_argument("--side", choices=["buy", "long", "sell", "short"])
    p.add_argument("--or-high", type=float)
    p.add_argument("--or-low", type=float)
    p.add_argument("--stop", default="or-mid", help="or-mid | or-low | price:X | pts:X")
    p.add_argument("--target", default="2R", help="2R | 1R | 1.5R | price:X")
    p.add_argument("--write", nargs="?", const="trader/mcx/plan.json")
    p = common(sub.add_parser("size", help="lots from your max loss, margin and max_lots"))
    p.add_argument("--plan", default="trader/mcx/plan.json")
    p.add_argument("--capital", type=float, help="override capital_inr")
    p.add_argument("--write", nargs="?", const="trader/mcx/orders.json")
    for name, helptext in (("check", "risk check: PASS or BLOCK"), ("ticket", "the plain ticket and Kite JSON"),
                           ("approve", "record the user's explicit yes"), ("result", "log what happened")):
        p = common(sub.add_parser(name, help=helptext))
        p.add_argument("--orders", default="trader/mcx/orders.json")
        p.add_argument("--risk", default="trader/state/mcx_risk.json")
        p.add_argument("--state", default="trader/state/mcx_broker.json")
        if name == "check":
            p.add_argument("--no-write", action="store_true")
        if name == "approve":
            p.add_argument("--reply", required=True, help="the user's reply, word for word")
        if name == "result":
            p.add_argument("--status", required=True, choices=["placed", "paper", "denied", "failed"])
            p.add_argument("--order-id")
            p.add_argument("--note")
    p = common(sub.add_parser("flatten", help="the ticket that closes the position"))
    p.add_argument("--symbol")
    p.add_argument("--lots", type=int, required=True)
    p.add_argument("--side", required=True, choices=["buy", "sell"], help="sell closes a long, buy closes a short")
    p.add_argument("--price", type=float, help="a limit price (default: market)")
    p.add_argument("--product", choices=["MIS", "NRML"])
    p.add_argument("--plan", default="trader/mcx/plan.json")
    p.add_argument("--orders", default="trader/mcx/orders.json")
    p = common(sub.add_parser("quote", help="Kite last price"))
    p.add_argument("--symbol")
    p.add_argument("--plan", default="trader/mcx/plan.json")
    p.add_argument("--offline", metavar="DIR")

    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 2
    try:
        return globals()["cmd_" + a.cmd](a)
    except MCXError as e:
        print("mcx: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
