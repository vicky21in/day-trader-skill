#!/usr/bin/env python3
"""Chart Scanner for trader-scanner: scan thousands of charts for setups. Standard library only.

    python3 scan.py universe                          # Nasdaq Trader lists -> trader/universe.txt
    python3 scan.py daily                             # before the open: daily setups -> trader/watchlist.json
    python3 scan.py daily --symbols TSLA,NVDA,AMD     # or --watchlist FILE, or --limit 200
    python3 scan.py orb                               # after 9:50 AM ET: opening-range breakouts so far
    python3 scan.py orb --at 10:15 --or-minutes 15    # cut the clock at 10:15 AM ET
    python3 scan.py orb --offline wall5m.json.gz --now "2026-10-19 10:15" --min-price 0

universe  Downloads Nasdaq Trader's symbol directories (nasdaqlisted.txt and
          otherlisted.txt) and keeps US-listed common stocks, ordinary shares
          and ADRs. The rule, in order:
            1. not a test issue, not an ETF, not NextShares
            2. a plain ticker: 1 to 5 letters, or 1 to 4 letters plus one
               class letter after a dot (BRK.B); a .U / .W / .R suffix
               (units, warrants, rights) is out, and so is a $ preferred
            3. out, whatever else the name says: warrants; SPAC units and
               rights ("Units, each consisting of", "Rights to receive");
               notes, ETNs, debentures; a % coupon; "Depositary Shares" that
               are not American or Global (those carry a preferred)
            4. in: the name calls it common stock / shares / units, ordinary
               shares, shares of beneficial interest, ADS / ADR / American or
               Global depositary shares, or partnership / trust units
            5. out: the name still says unit, right, bond, preferred or preference
            6. in: everything else (plain names like "AMETEK, Inc.")

daily     Pre-market scan of daily CLOSES (Yahoo spark: 20 symbols a request,
          3 months of 1-day bars, closes only). Liquidity from the spark meta:
          regularMarketPrice >= --min-price (5) and regularMarketVolume >=
          --min-volume (1,000,000). Setups, from closes only:
            breakout_20d     the last close is above every close of the 20 before it
            bull_flag        up more than 10 % over the 10 sessions before the
                             last 5, then the last 5 closes inside a 5 % range
            reclaim_ma20     closed under the 20-day average, then closed above it
            oversold         RSI 14 (Wilder) under 30
            oversold_bounce  RSI 14 was under 30 yesterday and today closed up
          Today's daily bar is dropped until the session's close.

orb       Opening-range breakouts, 5-minute bars. The range is the first
          --or-minutes (15) of the session. Stage 1: spark closes for every
          symbol (1 day of 5-minute bars, 20 a request); a chart goes on only
          if a completed bar after the range closed at or above the highest
          close of the range (a necessary condition). Stage 2: each candidate's
          v8 chart (real highs and lows): range high = the highest high of the
          range bars, a hit = the first completed bar to CLOSE above it, at that
          bar's close time. Stage 2 fetches at most --max-confirm (200) charts,
          the most traded candidates first (price x volume so far), and says
          so when it stops short. A chart is usable only when every 5-minute
          bar from 9:30 to the cutoff is there (a missing bar is a halt or no
          trades). Floors: --min-price 5 (last close), --min-volume 0.

Bars: null closes are dropped, a bar off the 5-minute grid (the live tick,
like 10:49:45) is dropped, and a bar counts only once it is complete
(start + 5 minutes <= the clock). Times are New York (ET). --now pins the
clock ("2026-10-19 10:15", New York time; ...Z for UTC).

Yahoo's endpoints are free, unofficial and can lag. query2 first, query1 on
a 429 or 5xx, one retry after a pause on a 429. A polite pause between
requests (--pause). Partial results are reported as partial.

--offline PATH reads files instead of the network: universe wants a folder
with nasdaqlisted.txt and otherlisted.txt; daily and orb take a folder of
<T>.json v8 chart files or spark responses, or one file that is a spark
response, a v8 chart, or a bundle {"TSLA": <v8 json>, ...}. .json.gz is fine.

--market nse scans NSE stocks (EQ series from NSE's EQUITY_L.csv, Yahoo
SYMBOL.NS, India time, 9:15 AM to 3:30 PM). --market mcx scans MCX
commodities through PROXIES (COMEX / NYMEX futures x USDINR in the MCX unit),
which are NOT MCX prices. See the markets section below.

A scan is a list of charts that match a rule, not a list of stocks to buy.
Exit code 0 when the scan found something, 1 when it did not or could not run.
"""

import argparse
import datetime
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0; +https://github.com/Jakeschincariol/day-trader-skill)"
YAHOO_HOSTS = ("https://query2.finance.yahoo.com", "https://query1.finance.yahoo.com")
NASDAQ_FILES = ("nasdaqlisted.txt", "otherlisted.txt")
NASDAQ_URL = "https://www.nasdaqtrader.com/dynamic/SymDir/"
SPARK_MAX = 20      # Yahoo's spark answers 400 above 20 symbols
PAUSE = 0.3         # seconds between requests: be polite to free endpoints
BACKOFF = 5.0       # seconds to wait before the one retry after a 429
SLEEP = time.sleep  # tests swap this out
BAR_MIN = 5
MAX_CONFIRM = 200   # stage-2 v8 charts per orb scan, most traded first
MIN_DAILY_BARS = 30
DEFAULT_UNIVERSE = "trader/universe.txt"
NOTE = "A scan is a list of charts that match a rule, not a list of stocks to buy."

NYSE_HOLIDAYS = {
    "2026-01-01": "New Year's Day",
    "2026-01-19": "Martin Luther King, Jr. Day",
    "2026-02-16": "Washington's Birthday",
    "2026-04-03": "Good Friday",
    "2026-05-25": "Memorial Day",
    "2026-06-19": "Juneteenth National Independence Day",
    "2026-07-03": "Independence Day (observed)",
    "2026-09-07": "Labor Day",
    "2026-11-26": "Thanksgiving Day",
    "2026-12-25": "Christmas Day",
    "2027-01-01": "New Year's Day",
    "2027-01-18": "Martin Luther King, Jr. Day",
    "2027-02-15": "Washington's Birthday",
    "2027-03-26": "Good Friday",
    "2027-05-31": "Memorial Day",
    "2027-06-18": "Juneteenth National Independence Day (observed)",
    "2027-07-05": "Independence Day (observed)",
    "2027-09-06": "Labor Day",
    "2027-11-25": "Thanksgiving Day",
    "2027-12-24": "Christmas Day (observed)",
}
NYSE_EARLY_CLOSE = {  # 1:00 p.m. ET
    "2026-11-27": "day after Thanksgiving",
    "2026-12-24": "Christmas Eve",
    "2027-11-26": "day after Thanksgiving",
}
CALENDAR_YEARS = (2026, 2027)
OPEN = datetime.time(9, 30)
CLOSE = datetime.time(16, 0)
EARLY = datetime.time(13, 0)

# ---------------------------------------------------------------- markets
# us   NYSE / Nasdaq stocks, New York time, the NYSE holiday calendar.
# nse  NSE (India) cash-market stocks, EQ series, India time (IST, UTC+5:30),
#      9:15 AM to 3:30 PM. Yahoo symbols end in .NS. No holiday list: a day
#      with no bars at all is reported as closed.
# mcx  MCX commodity futures, IST, 9:00 AM to 11:30 PM (11:55 PM while the US
#      is on standard time). There is no free MCX feed, so this scans PROXIES:
#      the COMEX / NYMEX future on Yahoo times USDINR, turned into the MCX
#      quote unit. That is NOT the MCX price (import duty, GST basis and the
#      contract month differ): read the pattern, not the level.
IST = datetime.timedelta(hours=5, minutes=30)
NSE_URL = "https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv"
NSE_FILE = "EQUITY_L.csv"
NSE_UA = "Mozilla/5.0 (compatible; day-trader-skill/2.0)"
TROY_OZ_G = 31.1034768
LB_KG = 0.45359237
FX_SYMBOL = "USDINR=X"
MCX_PROXIES = [  # MCX symbol, Yahoo proxy, USD unit -> MCX unit factor, MCX unit, what the proxy is
    ("GOLD", "GC=F", 10.0 / TROY_OZ_G, "Rs/10 g", "COMEX gold (USD/oz)"),
    ("SILVER", "SI=F", 1000.0 / TROY_OZ_G, "Rs/kg", "COMEX silver (USD/oz)"),
    ("CRUDEOIL", "CL=F", 1.0, "Rs/bbl", "NYMEX WTI crude (USD/bbl)"),
    ("NATURALGAS", "NG=F", 1.0, "Rs/mmBtu", "NYMEX Henry Hub gas (USD/mmBtu)"),
    ("COPPER", "HG=F", 1.0 / LB_KG, "Rs/kg", "COMEX copper (USD/lb)"),
    ("ALUMINIUM", "ALI=F", 1.0 / 1000.0, "Rs/kg", "COMEX aluminum (USD/t)"),
]
MCX_BY_SYM = {p[0]: p for p in MCX_PROXIES}
MCX_BY_YAHOO = {p[1]: p[0] for p in MCX_PROXIES}
MARKETS = {
    "us": {"key": "us", "name": "US", "tz": "ET", "open": OPEN, "cur": "$",
           "universe": "trader/universe.txt", "watchlist": "trader/watchlist.json",
           "daily_floor": (5.0, 1000000), "orb_floor": (5.0, 0),
           "until_key": "no_entries_after", "until": "15:30"},
    "nse": {"key": "nse", "name": "NSE", "tz": "IST", "open": datetime.time(9, 15), "cur": "Rs ",
            "universe": "trader/universe-nse.txt", "watchlist": "trader/watchlist-nse.json",
            "daily_floor": (20.0, 200000), "orb_floor": (20.0, 0),
            "until_key": "nse_no_entries_after", "until": "15:00"},
    "mcx": {"key": "mcx", "name": "MCX (proxy)", "tz": "IST", "open": datetime.time(9, 0), "cur": "Rs ",
            "universe": None, "watchlist": "trader/watchlist-mcx.json",
            "daily_floor": (0.0, 0), "orb_floor": (0.0, 0),
            "until_key": "mcx_no_entries_after", "until": "23:00"},
}
MKT = MARKETS["us"]


def set_market(key):
    """Point the time, symbol and session helpers at one market (us by default)."""
    global MKT
    if key not in MARKETS:
        raise ScanError("--market wants us, nse or mcx")
    MKT = MARKETS[key]
    return MKT


def is_us():
    return MKT["key"] == "us"

SETUPS = [
    ("breakout_20d", "20-day closing-high breakout"),
    ("bull_flag", "bull flag"),
    ("reclaim_ma20", "reclaimed the 20-day average"),
    ("oversold", "oversold (RSI under 30)"),
    ("oversold_bounce", "oversold bounce"),
]
LABEL = dict(SETUPS)


class ScanError(Exception):
    pass


# ---------------------------------------------------------------- time

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """Hours from UTC for New York: -4 in daylight time, -5 otherwise.
    DST runs from 2:00 a.m. on the second Sunday of March to 2:00 a.m. on the
    first Sunday of November (US rule since 2007)."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))   # 2:00 EST
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))    # 2:00 EDT
    naive = utc.replace(tzinfo=None)
    return -4 if start <= naive < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def ts_to_eastern(ts):
    """Unix seconds -> naive New York time. Never uses the machine's time zone."""
    return to_eastern(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(ts)))


def to_local(utc):
    """Naive UTC -> naive time of the current market (New York, or India for nse and mcx)."""
    if is_us():
        return to_eastern(utc)
    return utc.replace(tzinfo=None) + IST


def local_to_utc(local):
    if is_us():
        return eastern_to_utc(local)
    return local - IST


def ts_to_local(ts):
    """Unix seconds -> naive market time. Never uses the machine's time zone."""
    return to_local(datetime.datetime(1970, 1, 1) + datetime.timedelta(seconds=int(ts)))


def tz_label():
    return MKT["tz"]


def tz_long():
    return "New York" if is_us() else "India"


def parse_now(text):
    """ISO time -> naive UTC. A time without an offset is taken as the market's time
    (New York for us, India for nse and mcx)."""
    if not text:
        return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        raise ScanError('--now wants a time like "2026-10-19 10:15" (%s) or ...Z (UTC)' % tz_long())
    if dt.tzinfo is None:
        return local_to_utc(dt)
    return (dt - dt.utcoffset()).replace(tzinfo=None)


def parse_hhmm(text, flag="--at"):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", text or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise ScanError("%s wants a %s time like %s" % (flag, tz_long(), "10:15" if is_us() else "09:45"))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def us_daylight(d):
    """True while New York is on daylight time on date d (noon UTC)."""
    return eastern_offset(datetime.datetime.combine(d, datetime.time(12, 0))) == -4


def trading_day(d):
    """(is_trading_day, reason). Weekends, and the NYSE holiday list for us. NSE and MCX
    holidays are not listed here: a day with no bars at all is reported as closed."""
    if d.weekday() >= 5:
        return False, "weekend"
    if is_us():
        name = NYSE_HOLIDAYS.get(d.isoformat())
        if name:
            return False, "NYSE holiday: " + name
    return True, ""


def session(d):
    """(open_time, close_time) in market time, or None if closed all day."""
    ok, _ = trading_day(d)
    if not ok:
        return None
    if MKT["key"] == "nse":
        return MKT["open"], datetime.time(15, 30)
    if MKT["key"] == "mcx":  # MCX evening close follows the US clock change
        return MKT["open"], (datetime.time(23, 30) if us_daylight(d) else datetime.time(23, 55))
    return OPEN, (EARLY if d.isoformat() in NYSE_EARLY_CLOSE else CLOSE)


def clock_label(t):
    """datetime or time -> '10:15 AM'."""
    h = t.hour % 12 or 12
    return "%d:%02d %s" % (h, t.minute, "AM" if t.hour < 12 else "PM")


def day_label(d):
    return "%s %s" % (d.strftime("%a"), d.isoformat())


# ---------------------------------------------------------------- network

def http_get(url, timeout=20, ua=None):
    req = urllib.request.Request(url, headers={"User-Agent": ua or UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def yahoo_get(path):
    """GET a Yahoo Finance path. query2 first, query1 on a 429 or 5xx, and one
    more round after BACKOFF seconds if a 429 was seen. 4xx other than 429 is final."""
    last = "no answer"
    for attempt in (0, 1):
        saw_429 = False
        for host in YAHOO_HOSTS:
            try:
                return http_get(host + path)
            except urllib.error.HTTPError as e:
                last = "HTTP %d" % e.code
                try:
                    body = e.read().decode("utf-8", "replace") if 400 <= e.code < 500 and e.code != 429 else ""
                except Exception:
                    body = ""
                finally:
                    e.close()
                if e.code == 429:
                    saw_429 = True
                    continue
                if e.code >= 500:
                    continue
                if body.strip().startswith("{"):
                    return body  # Yahoo's JSON error ("No data found"), parsed by the caller
                raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))
            except (urllib.error.URLError, OSError) as e:
                last = str(getattr(e, "reason", e))
                continue
        if attempt == 0 and saw_429:
            SLEEP(BACKOFF)
            continue
        break
    raise ScanError("Yahoo answered %s for %s" % (last, path.split("?")[0]))


def to_yahoo(sym):
    """Our symbol -> Yahoo's: BRK.B -> BRK-B (us), RELIANCE -> RELIANCE.NS (nse),
    GOLD -> GC=F (mcx proxy). A symbol that is already Yahoo's (USDINR=X) passes through."""
    sym = sym.upper()
    if "=" in sym or sym.startswith("^"):
        return sym
    if MKT["key"] == "nse":
        return sym if sym.endswith(".NS") else sym + ".NS"
    if MKT["key"] == "mcx":
        if sym not in MCX_BY_SYM:
            raise ScanError("no MCX proxy for %s (the proxies: %s)" % (sym, ", ".join(MCX_BY_SYM)))
        return MCX_BY_SYM[sym][1]
    return sym.replace(".", "-")


def from_yahoo(ysym):
    """Yahoo's symbol -> ours (the reverse of to_yahoo)."""
    ysym = ysym.upper()
    if MKT["key"] == "nse" and ysym.endswith(".NS"):
        return ysym[:-3]
    if MKT["key"] == "mcx" and ysym in MCX_BY_YAHOO:
        return MCX_BY_YAHOO[ysym]
    if "=" in ysym or ysym.startswith("^") or not is_us():
        return ysym
    return ysym.replace("-", ".")


def _q(ysym):
    return urllib.parse.quote(ysym, safe="=-.^")  # M&M.NS -> M%26M.NS


def spark_path(symbols, rng, interval):
    return "/v7/finance/spark?symbols=%s&range=%s&interval=%s" % (
        ",".join(_q(to_yahoo(s)) for s in symbols), rng, interval)


def chart_path(sym, rng, interval):
    return "/v8/finance/chart/%s?range=%s&interval=%s" % (_q(to_yahoo(sym)), rng, interval)


# ---------------------------------------------------------------- parsing

def series_from_result(res):
    """A Yahoo chart result (v8 or one spark response) -> plain lists."""
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0] or {}
    t = res.get("timestamp") or []
    n = len(t)

    def col(k):
        v = q.get(k)
        return list(v) + [None] * (n - len(v)) if isinstance(v, list) else None
    return {"t": list(t), "c": col("close") or [None] * n, "o": col("open"), "h": col("high"),
            "l": col("low"), "v": col("volume"), "meta": res.get("meta") or {}}


def parse_spark(text_or_doc, wanted=None):
    """Spark JSON -> {SYM: series}. Symbols Yahoo does not know are simply missing
    from the answer. `wanted` maps Yahoo symbols back to ours (BRK-B -> BRK.B)."""
    doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
    sp = (doc or {}).get("spark") if isinstance(doc, dict) else None
    if not isinstance(sp, dict):
        raise ScanError("Yahoo's spark answer is not the shape this tool knows")
    err = sp.get("error")
    out = {}
    for item in sp.get("result") or []:
        resp = item.get("response") or []
        if not resp:
            continue
        ysym = item.get("symbol") or (resp[0].get("meta") or {}).get("symbol") or ""
        sym = (wanted or {}).get(ysym.upper(), from_yahoo(ysym))
        out[sym] = series_from_result(resp[0])
    if err and not out:
        raise ScanError("Yahoo spark: %s" % (err.get("description") or err.get("code") or err))
    return out


def parse_chart(text_or_doc, sym=""):
    """v8 chart JSON -> series. Raises ScanError for Yahoo's 'no data' answers."""
    try:
        doc = json.loads(text_or_doc) if isinstance(text_or_doc, str) else text_or_doc
        chart = doc["chart"]
    except (ValueError, KeyError, TypeError):
        raise ScanError("Yahoo returned something unexpected for %s" % sym)
    res = chart.get("result")
    if not res:
        err = chart.get("error") or {}
        raise ScanError("no data for %s: %s" % (sym, err.get("description", "unknown ticker")))
    return series_from_result(res[0])


def _read_maybe_gz(path):
    if path.endswith(".gz"):
        with gzip.open(path, "rt", encoding="utf-8") as fh:
            return fh.read()
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _stem(name):
    for ext in (".json.gz", ".json"):
        if name.endswith(ext):
            return name[:-len(ext)]
    return name


def _absorb(doc, name_hint, data, errors):
    """One parsed offline JSON doc -> data / errors."""
    if isinstance(doc, dict) and "spark" in doc:
        data.update(parse_spark(doc))
    elif isinstance(doc, dict) and "chart" in doc:
        sym = name_hint
        if not sym:
            try:
                sym = (doc["chart"].get("result") or [{}])[0]["meta"]["symbol"]
            except (AttributeError, KeyError, TypeError, IndexError):
                raise ScanError("an offline v8 chart without a symbol: name the file <TICKER>.json")
        sym = from_yahoo(sym)
        try:
            data[sym] = parse_chart(doc, sym)
        except ScanError as e:
            errors[sym] = str(e)
    elif isinstance(doc, dict):
        for k, v in doc.items():
            _absorb(v, k, data, errors)
    else:
        raise ScanError("offline file %s is not a spark answer, a v8 chart or a bundle" % name_hint)


def load_offline(path):
    """A folder of <T>.json(.gz) files or one file -> ({SYM: series}, {SYM: error})."""
    data, errors = {}, {}
    if os.path.isdir(path):
        names = sorted(f for f in os.listdir(path) if f.endswith((".json", ".json.gz")))
        if not names:
            raise ScanError("no .json files in %s" % path)
        for f in names:
            try:
                doc = json.loads(_read_maybe_gz(os.path.join(path, f)))
            except ValueError as e:
                raise ScanError("%s is not valid JSON: %s" % (f, e))
            if isinstance(doc, dict) and ("chart" in doc or "spark" in doc):
                _absorb(doc, "" if "spark" in doc else _stem(f), data, errors)
            else:
                _absorb(doc, "", data, errors)
    elif os.path.isfile(path):
        try:
            doc = json.loads(_read_maybe_gz(path))
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        _absorb(doc, "", data, errors)
    else:
        raise ScanError("no offline file or folder at %s" % path)
    return data, errors


# ---------------------------------------------------------------- universe

TICKER = re.compile(r"^[A-Z]{1,5}$|^[A-Z]{1,4}\.[A-Z]$")
ALWAYS_OUT = [
    ("warrant", re.compile(r"\bwarrants?\b")),
    ("unit or right", re.compile(r"\b(units?|rights?),? (each|that|entitling)\b|(?<!the )\brights? to\b")),
    ("note", re.compile(r"\b(notes?|etns?|debentures?)\b")),
    ("coupon", re.compile(r"%")),
    ("depositary", re.compile(r"(?<!american )(?<!global )\bdepositary shares?\b")),
]
COMMON = re.compile(
    r"\bcommon (stock|shares?|units?)\b|\bord(inary)? shares?\b|\bshares? of beneficial interest\b"
    r"|\b(american|global) deposit[ao]ry\b|\bads[s]?\b|\badrs?\b"
    r"|\b(limited partnership|partnership|trust) units?\b|\bl\.?p\.? units?\b"
    r"|\bunits? (of|representing)\b.*\b(limited partner|partnership|beneficial interest|limited liability)")
SOFT_OUT = [
    ("unit", re.compile(r"\bunits?\b")),
    ("right", re.compile(r"\brights?\b")),
    ("bond", re.compile(r"\bbonds?\b")),
    ("preferred", re.compile(r"\bpreferred\b|\bpreference\b")),
]


def classify(row):
    """One symbol-directory row -> 'keep' or the rule that drops it."""
    sym = (row.get("Symbol") or row.get("ACT Symbol") or "").strip()
    if (row.get("Test Issue") or "").strip() != "N":
        return "test issue"
    if (row.get("ETF") or "").strip() != "N":
        return "ETF"
    if (row.get("NextShares") or "N").strip() != "N":
        return "NextShares"
    if not TICKER.match(sym):
        return "not a plain ticker"
    if re.search(r"\.[UWR]$", sym):
        return "unit / warrant / right suffix"
    name = " ".join((row.get("Security Name") or "").lower().split())
    for tag, rx in ALWAYS_OUT:
        if rx.search(name):
            return tag
    if COMMON.search(name):
        return "keep"
    for tag, rx in SOFT_OUT:
        if rx.search(name):
            return tag
    return "keep"


def parse_symdir(text):
    """Nasdaq Trader pipe file -> (rows, file_created). The last line is 'File Creation Time: ...'."""
    lines = [ln for ln in text.replace("\r", "").split("\n") if ln.strip()]
    if not lines or "|" not in lines[0]:
        raise ScanError("not a Nasdaq Trader symbol directory")
    hdr = [h.strip() for h in lines[0].split("|")]
    if "Security Name" not in hdr or not ({"Symbol", "ACT Symbol"} & set(hdr)):
        raise ScanError("not a Nasdaq Trader symbol directory (header %s)" % lines[0][:60])
    rows, created = [], None
    for ln in lines[1:]:
        if ln.startswith("File Creation Time"):
            m = re.search(r"(\d{2})(\d{2})(\d{4})(\d{2}):(\d{2})", ln)
            if m:
                created = "%s-%s-%s %s:%s" % (m.group(3), m.group(1), m.group(2), m.group(4), m.group(5))
            continue
        rows.append(dict(zip(hdr, ln.split("|"))))
    return rows, created


def build_universe(texts):
    """{filename: text} -> (kept [(SYM, name)], counts, created)."""
    kept, counts, created = {}, {}, None
    for fname in NASDAQ_FILES:
        if fname not in texts:
            raise ScanError("missing %s" % fname)
        rows, c = parse_symdir(texts[fname])
        created = created or c
        counts["rows"] = counts.get("rows", 0) + len(rows)
        for r in rows:
            why = classify(r)
            counts[why] = counts.get(why, 0) + 1
            if why == "keep":
                sym = (r.get("Symbol") or r.get("ACT Symbol")).strip()
                kept[sym] = " ".join((r.get("Security Name") or "").split())
    return sorted(kept.items()), counts, created


NSE_TICKER = re.compile(r"^[A-Z0-9][A-Z0-9&\-]{0,19}$")


def build_nse_universe(text):
    """NSE's EQUITY_L.csv -> (kept [(SYM, name)], counts). Keeps the EQ series only: BE and
    BZ are trade-for-trade (no intraday netting), so they are no use to a day trader."""
    import csv
    import io
    rows = list(csv.reader(io.StringIO(text.replace("\r", ""))))
    if not rows:
        raise ScanError("NSE's EQUITY_L.csv is empty")
    hdr = [h.strip().upper() for h in rows[0]]
    if "SYMBOL" not in hdr or "SERIES" not in hdr:
        raise ScanError("not NSE's EQUITY_L.csv (header %s)" % ",".join(rows[0])[:60])
    i_sym, i_ser = hdr.index("SYMBOL"), hdr.index("SERIES")
    i_name = hdr.index("NAME OF COMPANY") if "NAME OF COMPANY" in hdr else None
    kept, counts = {}, {"rows": 0}
    for r in rows[1:]:
        if len(r) <= max(i_sym, i_ser):
            continue
        counts["rows"] += 1
        sym, ser = r[i_sym].strip().upper(), r[i_ser].strip().upper()
        if ser != "EQ":
            why = "%s series (trade-for-trade or other)" % (ser or "no")
        elif not NSE_TICKER.match(sym):
            why = "not a plain ticker"
        else:
            why = "keep"
            kept[sym] = " ".join((r[i_name] if i_name is not None else "").split())
        counts[why] = counts.get(why, 0) + 1
    return sorted(kept.items()), counts


# ---------------------------------------------------------------- daily setups

def rsi(closes, n=14):
    """Wilder's RSI on closes (the same math as the reel's refs/scan.py)."""
    if len(closes) < n + 1:
        return None
    g = [max(0.0, closes[i] - closes[i - 1]) for i in range(1, len(closes))]
    lo = [max(0.0, closes[i - 1] - closes[i]) for i in range(1, len(closes))]
    ag, al = sum(g[:n]) / n, sum(lo[:n]) / n
    for i in range(n, len(g)):
        ag = (ag * (n - 1) + g[i]) / n
        al = (al * (n - 1) + lo[i]) / n
    return 100 - 100 / (1 + ag / al) if al else 100.0


def daily_closes(series, now_utc):
    """[(date, close)] of COMPLETE daily bars: null closes dropped, today's bar dropped
    until the session closes, anything dated after the clock dropped."""
    now = to_local(now_utc)
    today = now.date()
    s = session(today)
    today_done = s is None or now.time() >= s[1]
    out = {}
    for ts, c in zip(series["t"], series["c"]):
        if c is None:
            continue
        d = ts_to_local(ts).date()
        if d > today or (d == today and not today_done):
            continue
        out[d] = float(c)  # one bar a day: a late duplicate (the live tick) wins
    return sorted(out.items())


def find_setups(closes):
    """closes (oldest first, >= 30) -> (setup keys, numbers)."""
    c = closes
    last = c[-1]
    hi20 = max(c[-21:-1])
    ma20 = sum(c[-20:]) / 20.0
    ma20_prev = sum(c[-21:-1]) / 20.0
    run = c[-6] / c[-16] - 1
    rng5 = (max(c[-5:]) - min(c[-5:])) / last
    r = rsi(c)
    r_prev = rsi(c[:-1])
    tags = []
    if last > hi20:
        tags.append("breakout_20d")
    if run > 0.10 and rng5 < 0.05:
        tags.append("bull_flag")
    if c[-2] < ma20_prev and last > ma20:
        tags.append("reclaim_ma20")
    if r is not None and r < 30:
        tags.append("oversold")
    if r_prev is not None and r_prev < 30 and last > c[-2]:
        tags.append("oversold_bounce")
    return tags, {"rsi": r, "rsi_prev": r_prev, "high20": hi20, "ma20": ma20,
                  "run_pct": run * 100, "range5_pct": rng5 * 100}


def scan_daily(data, symbols, now_utc, min_price, min_volume):
    """Pure. data = {SYM: series}. Returns (hits, counts, last_date)."""
    hits, dates = [], {}
    counts = {"requested": len(symbols), "fetched": 0, "illiquid": 0, "short": 0, "scanned": 0}
    for sym in symbols:
        s = data.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = daily_closes(s, now_utc)
        meta = s.get("meta") or {}
        price = meta.get("regularMarketPrice")
        if price is None and bars:
            price = bars[-1][1]
        vol = meta.get("regularMarketVolume")
        if price is None or price < min_price or (min_volume > 0 and (vol is None or vol < min_volume)):
            counts["illiquid"] += 1
            continue
        if len(bars) < MIN_DAILY_BARS:
            counts["short"] += 1
            continue
        counts["scanned"] += 1
        d_last = bars[-1][0]
        dates[d_last] = dates.get(d_last, 0) + 1
        closes = [c for _, c in bars]
        tags, nums = find_setups(closes)
        if tags:
            hits.append({"symbol": sym, "setups": tags, "price": round(closes[-1], 2),
                         "close_date": d_last.isoformat(), "rsi": round(nums["rsi"], 1),
                         "volume": int(vol) if vol is not None else None})
    hits.sort(key=lambda h: (-(h["price"] * (h["volume"] or 0)), h["symbol"]))  # most dollars traded first
    last_date = max(dates, key=lambda d: (dates[d], d)) if dates else None
    counts["hits"] = len(hits)
    return hits, counts, last_date


# ---------------------------------------------------------------- opening-range breakout

def slot(day, k):
    return datetime.datetime.combine(day, MKT["open"]) + datetime.timedelta(minutes=BAR_MIN * k)


def session_bars(series, day, cutoff):
    """5-minute bars of `day` that are complete at `cutoff` (naive market time),
    on the grid, with a close. Sorted, one per slot."""
    s = session(day)
    close_t = s[1] if s else CLOSE
    out = {}
    hs, ls = series.get("h"), series.get("l")
    for i, ts in enumerate(series["t"]):
        c = series["c"][i]
        if c is None:
            continue
        et = ts_to_local(ts)
        if et.date() != day or et.second or et.minute % BAR_MIN:
            continue  # another day, or the live tick off the grid
        if et.time() < MKT["open"] or et.time() >= close_t:
            continue  # pre-market, after hours, the 4:00 PM closing print
        if et + datetime.timedelta(minutes=BAR_MIN) > cutoff:
            continue  # still in progress at the cutoff
        v = series.get("v")
        out[et] = {"start": et, "c": float(c),
                   "h": None if not hs or hs[i] is None else float(hs[i]),
                   "l": None if not ls or ls[i] is None else float(ls[i]),
                   "v": (v[i] or 0) if v else 0}
    return [out[k] for k in sorted(out)]


def usable(bars, day, cutoff, n_range):
    """Every slot from the open (9:30 ET, 9:15 IST NSE, 9:00 IST MCX) to the cutoff is there,
    and at least the range."""
    want = int((cutoff - slot(day, 0)).total_seconds() // (BAR_MIN * 60))
    s = session(day)
    if s:
        want = min(want, int((datetime.datetime.combine(day, s[1]) - slot(day, 0)).total_seconds()
                             // (BAR_MIN * 60)))
    if MKT["key"] == "mcx":
        return usable_proxy(bars, day, cutoff, n_range, want)
    if want < n_range or len(bars) != want:
        return False
    return all(b["start"] == slot(day, k) for k, b in enumerate(bars))


PROXY_LAG_SLOTS = 4      # COMEX / NYMEX on Yahoo run about 10 minutes late
PROXY_MAX_MISSING = 0.1  # a future trades thin in Asian hours: an empty 5-minute bar is no trades


def usable_proxy(bars, day, cutoff, n_range, want):
    """MCX proxies: a bar in the range, the data reaches within PROXY_LAG_SLOTS of the cutoff,
    and no more than PROXY_MAX_MISSING of the slots up to the last bar are empty."""
    if want < n_range or not bars or n_in_range(bars, n_range) == 0:
        return False
    last = int((bars[-1]["start"] - slot(day, 0)).total_seconds() // (BAR_MIN * 60)) + 1
    if last < want - PROXY_LAG_SLOTS or last <= n_range:
        return False
    return (last - len(bars)) <= PROXY_MAX_MISSING * last


def n_in_range(bars, n_range):
    """How many of the bars fall inside the opening range (by clock, so a missing bar is fine)."""
    if not bars:
        return 0
    end = slot(bars[0]["start"].date(), n_range)
    return sum(1 for b in bars if b["start"] < end)


def orb_candidate(bars, n_range):
    """Stage 1, closes only: some completed bar after the range closed at or above
    the highest close of the range. Necessary for a breakout (range high >= any range close)."""
    k = n_in_range(bars, n_range)
    if not k:
        return False
    top = max(b["c"] for b in bars[:k])
    return any(b["c"] >= top for b in bars[k:])


def orb_hit(bars, n_range):
    """Stage 2, real highs and lows: the first completed bar to CLOSE above the range high."""
    n = n_in_range(bars, n_range)
    rng = bars[:n]
    if not rng or any(b["h"] is None or b["l"] is None for b in rng):
        return None
    oh = max(b["h"] for b in rng)
    ol = min(b["l"] for b in rng)
    for k in range(n, len(bars)):
        b = bars[k]
        if b["c"] > oh:
            closes_at = b["start"] + datetime.timedelta(minutes=BAR_MIN)
            return {"price": round(b["c"], 2), "at": clock_label(closes_at),
                    "bar_start": b["start"].strftime("%H:%M"), "bar_index": k,
                    "or_high": round(oh, 2), "or_low": round(ol, 2),
                    "pct_over": round((b["c"] / oh - 1) * 100, 2), "_t": closes_at}
    return None


def orb_window(now_utc, at, or_minutes, until, explicit_day=None):
    """-> (day, cutoff naive market time) or raise ScanError with the plain message."""
    now = to_local(now_utc)
    tz = tz_label()
    day = explicit_day or now.date()
    if or_minutes < BAR_MIN or or_minutes % BAR_MIN or or_minutes > 120:
        raise ScanError("--or-minutes wants a multiple of 5 from 5 to 120 (15 is the classic)")
    ok, why = trading_day(day)
    if not ok:
        raise ScanError("No session on %s (%s): the market is closed. Run orb on a trading day "
                        "after the opening range, or replay a past day with --offline." % (day_label(day), why))
    s = session(day)
    range_end = slot(day, or_minutes // BAR_MIN)
    first_close = range_end + datetime.timedelta(minutes=BAR_MIN)
    close_dt = datetime.datetime.combine(day, s[1])
    if at is not None:
        cutoff = datetime.datetime.combine(day, at)
        if explicit_day is None and cutoff > now + datetime.timedelta(seconds=59):
            raise ScanError("--at %s is later than now (%s %s)." % (at.strftime("%H:%M"), clock_label(now), tz))
        if cutoff > close_dt:
            raise ScanError("--at %s is after the %s close on %s." % (at.strftime("%H:%M"), clock_label(close_dt),
                                                                       day_label(day)))
    else:
        cutoff = now.replace(second=0, microsecond=0)
        if cutoff >= close_dt:
            raise ScanError("The market closed at %s %s on %s. Replay the session with --at %s."
                            % (clock_label(close_dt), tz, day_label(day), "10:15" if is_us() else "09:45"))
    if cutoff < first_close:
        raise ScanError("It is %s %s: the %d-minute opening range runs %s to %s and the first bar after it "
                        "closes at %s. Run orb again after %s."
                        % (clock_label(cutoff), tz, or_minutes, clock_label(slot(day, 0)), clock_label(range_end),
                           clock_label(first_close), clock_label(first_close)))
    if until is not None and cutoff.time() > until:
        raise ScanError("It is %s %s, after %s, your last time for new entries (%s): an "
                        "opening-range breakout found now is expired. Run orb tomorrow after %s, or replay "
                        "today with --at %s." % (clock_label(cutoff), tz, until.strftime("%H:%M"), MKT["until_key"],
                                                 clock_label(first_close), "10:15" if is_us() else "09:45"))
    return day, cutoff


def scan_orb(stage1, symbols, day, cutoff, or_minutes, min_price=0.0, min_volume=0, confirm=None,
             max_confirm=None):
    """stage1 = {SYM: series} with closes (spark or v8). confirm(sym) -> series with highs/lows
    (None = use the stage-1 series). With confirm and max_confirm, only the max_confirm most
    traded candidates (price x volume so far) are confirmed; the rest are counted as unconfirmed.
    Returns (hits, counts, failed {sym: why})."""
    n_range = or_minutes // BAR_MIN
    counts = {"requested": len(symbols), "fetched": 0, "unusable": 0, "illiquid": 0, "scanned": 0,
              "candidates": 0, "confirmed": 0, "unconfirmed": 0, "with_bars": 0}
    hits, failed, cands = [], {}, []
    for sym in symbols:
        s = stage1.get(sym)
        if not s:
            continue
        counts["fetched"] += 1
        bars = session_bars(s, day, cutoff)
        if bars:
            counts["with_bars"] += 1
        if not usable(bars, day, cutoff, n_range):
            counts["unusable"] += 1
            continue
        vol = sum(b["v"] for b in bars) if s.get("v") else (s.get("meta") or {}).get("regularMarketVolume") or 0
        if bars[-1]["c"] < min_price or vol < min_volume:
            counts["illiquid"] += 1
            continue
        counts["scanned"] += 1
        if orb_candidate(bars, n_range):
            cands.append((sym, bars, bars[-1]["c"] * vol))
    counts["candidates"] = len(cands)
    if confirm is not None and max_confirm and len(cands) > max_confirm:
        cands.sort(key=lambda x: -x[2])
        counts["unconfirmed"] = len(cands) - max_confirm
        cands = cands[:max_confirm]
    for sym, bars, _ in cands:
        full = bars
        if confirm is not None:
            try:
                s2 = confirm(sym)
            except ScanError as e:
                failed[sym] = str(e)
                continue
            full = session_bars(s2, day, cutoff)
            if not usable(full, day, cutoff, n_range):
                failed[sym] = "the v8 chart has a missing bar"
                continue
        counts["confirmed"] += 1
        h = orb_hit(full, n_range)
        if h:
            hits.append(dict({"symbol": sym, "setups": ["orb"]}, **h))
    hits.sort(key=lambda x: (x["_t"], x["symbol"]))
    for h in hits:
        del h["_t"]
    counts["hits"] = len(hits)
    return hits, counts, failed


# ---------------------------------------------------------------- MCX proxies

def fx_by_date(fx_series):
    """USDINR series -> [(date, rate)] oldest first."""
    out = {}
    for ts, c in zip(fx_series.get("t") or [], fx_series.get("c") or []):
        if c:
            out[ts_to_local(ts).date()] = float(c)
    return sorted(out.items())


def mcx_convert(data, fx_series, daily):
    """Proxy series in USD -> the MCX quote unit in rupees: price x USDINR x unit factor.
    Daily bars use that day's USDINR close (or the last one before it); intraday bars use
    the latest rate, so the intraday pattern is the proxy's own. NOT the MCX price."""
    import bisect
    fx = fx_by_date(fx_series or {})
    if not fx:
        raise ScanError("no USDINR rate from Yahoo (%s): cannot turn the proxies into rupees" % FX_SYMBOL)
    last_fx = float(((fx_series or {}).get("meta") or {}).get("regularMarketPrice") or fx[-1][1])
    dates = [d for d, _ in fx]

    def rate(ts):
        i = bisect.bisect_right(dates, ts_to_local(ts).date()) - 1
        return fx[max(i, 0)][1]
    out = {}
    for sym, s in data.items():
        if sym not in MCX_BY_SYM:
            continue
        f = MCX_BY_SYM[sym][2]
        mult = [(rate(ts) if daily else last_fx) * f for ts in s["t"]]

        def sc(col):
            return None if col is None else [None if v is None else float(v) * m for v, m in zip(col, mult)]
        meta = dict(s.get("meta") or {})
        if meta.get("regularMarketPrice") is not None:
            meta["regularMarketPrice"] = float(meta["regularMarketPrice"]) * last_fx * f
        meta["usdinr"] = last_fx
        out[sym] = dict(s, c=sc(s["c"]), o=sc(s.get("o")), h=sc(s.get("h")), l=sc(s.get("l")), meta=meta)
    return out


def split_fx(data):
    """Take USDINR out of a fetched / offline set: -> (data without it, fx series)."""
    data = dict(data)
    fx = data.pop(FX_SYMBOL, None)
    if fx is None:
        raise ScanError("no USDINR rate (%s) in the data: the MCX proxies cannot be turned into rupees"
                        % FX_SYMBOL)
    return data, fx


# ---------------------------------------------------------------- fetching

def progress(a, msg):
    if not getattr(a, "json", False) and not getattr(a, "quiet", False):
        print(msg, file=sys.stderr)


def fetch_spark(symbols, rng, interval, pause, a=None):
    """Batches of 20. -> ({SYM: series}, {SYM: error})."""
    data, failed = {}, {}
    batches = [symbols[i:i + SPARK_MAX] for i in range(0, len(symbols), SPARK_MAX)]
    for k, batch in enumerate(batches):
        if k and pause:
            SLEEP(pause)
        wanted = {to_yahoo(s): s for s in batch}
        try:
            got = parse_spark(yahoo_get(spark_path(batch, rng, interval)), wanted)
        except (ScanError, ValueError) as e:
            for s in batch:
                failed[s] = str(e)
            continue
        for s in batch:
            if s in got:
                data[s] = got[s]
            else:
                failed[s] = "no data from Yahoo"
        if a is not None and len(batches) > 25 and (k + 1) % 50 == 0:
            progress(a, "  spark %d of %d requests" % (k + 1, len(batches)))
    return data, failed


def read_symbols(a, offline_syms=None):
    if a.symbols:
        syms = [s for s in re.split(r"[,\s]+", a.symbols.upper()) if s]
    elif a.watchlist:
        syms = symbols_from_file(a.watchlist)
    elif offline_syms is not None and not a.universe:
        syms = sorted(offline_syms)  # offline: every chart in the file, unless a list was given
    elif MKT["key"] == "mcx" and not a.universe:
        syms = [p[0] for p in MCX_PROXIES]
    else:
        path = a.universe or MKT["universe"]
        if not os.path.exists(path):
            raise ScanError("no %s yet: run `scan.py universe%s` first, or pass --symbols"
                            % (path, "" if is_us() else " --market " + MKT["key"]))
        syms = symbols_from_file(path)
    if offline_syms is not None and MKT["key"] == "mcx":
        syms = [x for x in syms if x != FX_SYMBOL]
    out = []
    for s in syms:
        if s not in out:
            out.append(s)
    if a.limit:
        out = out[:a.limit]
    if not out:
        raise ScanError("no symbols to scan")
    return out


def symbols_from_file(path):
    if not os.path.exists(path):
        raise ScanError("no file at %s" % path)
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    if text.lstrip().startswith(("{", "[")):
        try:
            doc = json.loads(text)
        except ValueError as e:
            raise ScanError("%s is not valid JSON: %s" % (path, e))
        items = doc.get("hits", []) if isinstance(doc, dict) else doc
        return [str(x.get("symbol") if isinstance(x, dict) else x).upper() for x in items if x]
    out = []
    for ln in text.splitlines():
        ln = ln.strip()
        if ln and not ln.startswith("#"):
            out.append(ln.split("|")[0].strip().upper())
    return out


def read_config(path):
    if not path or not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            cfg = json.load(fh)
    except ValueError as e:
        raise ScanError("%s is not valid JSON: %s" % (path, e))
    return cfg if isinstance(cfg, dict) else {}


def write_json(path, doc):
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")


def money(x):
    return MKT["cur"] + "{:,.2f}".format(x)


# ---------------------------------------------------------------- commands

def cmd_universe_mcx(a):
    if a.json:
        print(json.dumps({"market": "mcx", "count": len(MCX_PROXIES), "out": None,
                          "proxies": [{"symbol": p[0], "yahoo": p[1], "unit": p[3], "proxy": p[4]}
                                      for p in MCX_PROXIES]}, indent=2))
        return 0
    print("MCX has no free official feed, so the scanner reads a proxy for each contract:")
    for p in MCX_PROXIES:
        print("  %-11s %-6s %-9s %s x USDINR" % (p[0], p[1], p[3], p[4]))
    print("Nothing to download or write: daily and orb use this list. The levels are NOT MCX prices "
          "(import duty, GST basis and the contract month differ); read the pattern, not the level.")
    return 0


def cmd_universe_nse(a):
    t0 = time.time()
    if a.offline:
        p = os.path.join(a.offline, NSE_FILE) if os.path.isdir(a.offline) else a.offline
        if not os.path.exists(p):
            raise ScanError("no %s in %s" % (NSE_FILE, a.offline))
        with open(p, encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    else:
        try:
            text = http_get(NSE_URL, timeout=60, ua=NSE_UA)  # NSE drops a user agent with a URL in it
        except urllib.error.HTTPError as e:
            raise ScanError("nseindia.com answered HTTP %d for %s" % (e.code, NSE_FILE))
        except (urllib.error.URLError, OSError) as e:
            raise ScanError("could not reach nsearchives.nseindia.com: %s" % getattr(e, "reason", e))
    kept, counts = build_nse_universe(text)
    out = a.out or MKT["universe"]
    if not a.no_write:
        d = os.path.dirname(out)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            for sym, name in kept:
                fh.write("%s|%s\n" % (sym, name))
    dropped = {k: v for k, v in counts.items() if k not in ("keep", "rows")}
    if a.json:
        print(json.dumps({"market": "nse", "count": len(kept), "rows": counts["rows"], "dropped": dropped,
                          "out": None if a.no_write else out, "seconds": round(time.time() - t0, 1)}, indent=2))
    else:
        print("NSE equity list (%s): %s rows." % (NSE_FILE, "{:,}".format(counts["rows"])))
        print("Kept %s NSE stocks in the EQ series." % "{:,}".format(len(kept)))
        if dropped:
            print("Dropped: " + ", ".join("%s %s" % ("{:,}".format(v), k)
                                          for k, v in sorted(dropped.items(), key=lambda kv: -kv[1])) + ".")
        if not a.no_write:
            print("Wrote %s (one SYMBOL|Name a line; Yahoo reads SYMBOL.NS)." % out)
    return 0 if kept else 1


def cmd_universe(a):
    if MKT["key"] == "mcx":
        return cmd_universe_mcx(a)
    if MKT["key"] == "nse":
        return cmd_universe_nse(a)
    a.out = a.out or DEFAULT_UNIVERSE
    t0 = time.time()
    texts = {}
    for k, fname in enumerate(NASDAQ_FILES):
        if a.offline:
            p = os.path.join(a.offline, fname)
            if not os.path.exists(p):
                raise ScanError("no %s in %s" % (fname, a.offline))
            with open(p, encoding="utf-8", errors="replace") as fh:
                texts[fname] = fh.read()
        else:
            if k and a.pause:
                SLEEP(a.pause)
            try:
                texts[fname] = http_get(NASDAQ_URL + fname, timeout=60)
            except urllib.error.HTTPError as e:
                raise ScanError("nasdaqtrader.com answered HTTP %d for %s" % (e.code, fname))
            except (urllib.error.URLError, OSError) as e:
                raise ScanError("could not reach nasdaqtrader.com: %s" % getattr(e, "reason", e))
    kept, counts, created = build_universe(texts)
    if not a.no_write:
        d = os.path.dirname(a.out)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(a.out, "w", encoding="utf-8") as fh:
            for sym, name in kept:
                fh.write("%s|%s\n" % (sym, name))
    dropped = {k: v for k, v in counts.items() if k not in ("keep", "rows")}
    if a.json:
        print(json.dumps({"count": len(kept), "rows": counts.get("rows", 0), "files_created": created,
                          "dropped": dropped, "out": None if a.no_write else a.out,
                          "seconds": round(time.time() - t0, 1)}, indent=2))
    else:
        print("Nasdaq Trader symbol directories%s: %s rows." % (
            (", files of %s ET" % created) if created else "", "{:,}".format(counts.get("rows", 0))))
        print("Kept %s US-listed common stocks, ordinary shares and ADRs." % "{:,}".format(len(kept)))
        print("Dropped: " + ", ".join("%s %s" % ("{:,}".format(v), k)
                                      for k, v in sorted(dropped.items(), key=lambda kv: -kv[1])) + ".")
        if not a.no_write:
            print("Wrote %s (one SYMBOL|Name a line)." % a.out)
    return 0 if kept else 1


def cmd_daily(a):
    t0 = time.time()
    now = parse_now(a.now)
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
    symbols = read_symbols(a, offline_syms)
    mcx = MKT["key"] == "mcx"
    if not a.offline:
        want = symbols + ([FX_SYMBOL] if mcx else [])
        progress(a, "Fetching daily closes for %s symbols (%d spark requests)..."
                 % ("{:,}".format(len(symbols)), (len(want) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(want, "3mo", "1d", a.pause, a)
    if mcx:
        data, fx = split_fx(data)
        data = mcx_convert(data, fx, daily=True)
    hits, counts, last_date = scan_daily(data, symbols, now, a.min_price, a.min_volume)
    if mcx:
        for h in hits:
            h["unit"], h["proxy"] = MCX_BY_SYM[h["symbol"]][3], MCX_BY_SYM[h["symbol"]][1]
    nfailed = len(symbols) - counts["fetched"]
    as_of = ("%s close" % last_date.isoformat()) if last_date else None
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "daily",
           "market": MKT["key"], "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"],
           "failed": nfailed, "source": "yahoo proxy x USDINR" if mcx else "yahoo",
           "filters": {"min_price": a.min_price, "min_volume": a.min_volume}, "note": NOTE, "hits": hits}
    if mcx:
        doc["warning"] = MCX_WARNING
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    local = to_local(now)
    print("%sDaily scan, %s %s, closes through %s (Yahoo spark, daily closes only)." % (
        "" if is_us() else MKT["name"] + " ", local.strftime("%a %Y-%m-%d %H:%M"), tz_label(),
        last_date.isoformat() if last_date else "nothing"))
    if mcx:
        print("PROXY: " + MCX_WARNING)
    print("Fetched %s of %s charts%s. %s passed the liquidity filter (%s%s+ and %s+ shares)%s; "
          "%s scanned." % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
                           (" (%s failed or had no data)" % "{:,}".format(nfailed)) if nfailed else "",
                           "{:,}".format(counts["fetched"] - counts["illiquid"]), MKT["cur"], _n(a.min_price),
                           "{:,}".format(a.min_volume),
                           (", %d had under %d days" % (counts["short"], MIN_DAILY_BARS)) if counts["short"] else "",
                           "{:,}".format(counts["scanned"])))
    sess = session(local.date())
    if a.min_volume and not a.offline and sess and sess[0] <= local.time() < sess[1]:
        print("PARTIAL: the market is open, so the volume floor reads today's volume so far and leaves out "
              "liquid stocks that have not traded much yet. Run daily before the open or after the close.")
    if hits:
        per = [(k, sum(1 for h in hits if k in h["setups"])) for k, _ in SETUPS]
        print("%d chart%s matched a setup: %s." % (len(hits), "" if len(hits) == 1 else "s",
                                                  ", ".join("%d %s" % (n, LABEL[k]) for k, n in per if n)))
        print("Most traded first (price x volume):")
    else:
        print("No setups.")
    for h in hits[:a.show]:
        w = (6, 10) if is_us() else (10, 13)
        print("  %-*s %*s%s  RSI %5.1f  %s" % (w[0], h["symbol"], w[1], money(h["price"]),
                                                  ("/%-6s" % h["unit"][3:]) if mcx else "", h["rsi"],
                                                  ", ".join(LABEL[t] for t in h["setups"])))
    if len(hits) > a.show:
        print("  ... and %d more in the watchlist (--show N for more)." % (len(hits) - a.show))
    if not a.no_write:
        print("Wrote %s (mode daily, %d hit%s)." % (a.out, len(hits), "" if len(hits) == 1 else "s"))
    print(NOTE + " " + next_step("daily"))
    return 0 if hits else 1


MCX_WARNING = ("MCX levels here are COMEX / NYMEX futures x USDINR in the MCX unit, NOT MCX prices: import "
               "duty, GST basis and the contract month differ. Read the pattern, not the level.")


def next_step(mode):
    if MKT["key"] == "us":
        return ("Next: pick one chart, then /trader-news TICKER." if mode == "daily"
                else "Next: pick one chart, then /trader-news TICKER and /trader-entry TICKER.")
    if MKT["key"] == "mcx":
        return ("Next: pick one, and check it on the real MCX chart (your broker or TradingView). For gold, "
                "/mcx-gold-trader works on real MCX bars. The other trader-* skills are built for US stocks.")
    return ("Next: pick one chart and check it on NSE (your broker or TradingView). The other trader-* "
            "skills (news, entry, exit, sizing, risk, broker) are built for US stocks and NYSE hours.")


def _n(x):
    x = float(x)
    return str(int(x)) if x == int(x) else "%.2f" % x


def cmd_orb(a):
    t0 = time.time()
    now = parse_now(a.now)
    at = parse_hhmm(a.at) if a.at else None
    cfg = read_config(a.config)
    until = parse_hhmm(a.until or cfg.get(MKT["until_key"]) or MKT["until"], "--until")
    mcx = MKT["key"] == "mcx"
    fx = None
    data = failed = None
    explicit_day = None
    offline_syms = None
    if a.offline:
        data, failed = load_offline(a.offline)
        offline_syms = sorted(set(data) | set(failed))
        if mcx:
            data, fx = split_fx(data)
        if not a.now:
            days = [ts_to_local(s["t"][-1]).date() for s in data.values() if s["t"]]
            if days:
                explicit_day = max(days)
                if at is None:
                    raise ScanError("offline replay: give --at HH:MM or --now \"YYYY-MM-DD HH:MM\"")
    day, cutoff = orb_window(now, at, a.or_minutes, until, explicit_day)
    symbols = read_symbols(a, offline_syms)
    confirm = None
    if not a.offline:
        today = to_local(parse_now(None)).date()
        if (today - day).days > 6:
            raise ScanError("Yahoo's free 5-minute history is short: replay %s with --offline" % day.isoformat())
        # Yahoo's 1d window for a future starts at midnight New York (10:30 AM IST), after the
        # 9:00 AM MCX open, so mcx always asks for 5d
        rng = "1d" if day == today and not mcx else "5d"
        want = symbols + ([FX_SYMBOL] if mcx else [])
        progress(a, "Stage 1: 5-minute closes for %s symbols (%d spark requests)..."
                 % ("{:,}".format(len(symbols)), (len(want) + SPARK_MAX - 1) // SPARK_MAX))
        data, failed = fetch_spark(want, rng, "%dm" % BAR_MIN, a.pause, a)
        if mcx:
            data, fx = split_fx(data)
        done = []

        def confirm(sym):
            if a.pause:
                SLEEP(a.pause)
            done.append(sym)
            if len(done) % 50 == 0:
                progress(a, "  stage 2: %d v8 charts so far" % len(done))
            s2 = parse_chart(yahoo_get(chart_path(sym, rng, "%dm" % BAR_MIN)), sym)
            return mcx_convert({sym: s2}, fx, daily=False)[sym] if mcx else s2
    if mcx:
        data = mcx_convert(data, fx, daily=False)
    hits, counts, failed2 = scan_orb(data, symbols, day, cutoff, a.or_minutes, a.min_price, a.min_volume, confirm,
                                     a.max_confirm)
    failed = dict(failed or {})
    failed.update(failed2)
    nfailed = len([s for s in symbols if s in failed])
    if not is_us() and counts["fetched"] and not counts["with_bars"]:
        raise ScanError("No %s 5-minute bars at all for %s: the market looks closed (a holiday?) or Yahoo "
                        "has nothing yet. Nothing written." % (MKT["name"], day_label(day)))
    if mcx:
        for h in hits:
            h["unit"], h["proxy"] = MCX_BY_SYM[h["symbol"]][3], MCX_BY_SYM[h["symbol"]][1]
    as_of = "%s %s %s" % (day.isoformat(), cutoff.strftime("%H:%M"), tz_label())
    doc = {"created_by": "trader-scanner", "created_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "mode": "orb",
           "market": MKT["key"], "as_of": as_of, "universe": len(symbols), "scanned": counts["scanned"],
           "failed": nfailed, "unconfirmed": counts["unconfirmed"],
           "source": "yahoo proxy x USDINR" if mcx else "yahoo", "or_minutes": a.or_minutes,
           "interval": "%dm" % BAR_MIN,
           "filters": {"min_price": a.min_price, "min_volume": a.min_volume}, "note": NOTE, "hits": hits}
    if mcx:
        doc["warning"] = MCX_WARNING
    if a.offline:
        doc["offline"] = os.path.basename(a.offline.rstrip("/"))
    if not a.no_write:
        write_json(a.out, doc)
    if a.json:
        print(json.dumps(dict(doc, counts=counts, seconds=round(time.time() - t0, 1)), indent=2))
        return 0 if hits else 1
    print("%sOpening-range breakout scan, %s %s %s: %d-minute range (%s to %s), 5-minute bars, Yahoo."
          % ("" if is_us() else MKT["name"] + " ", day_label(day), clock_label(cutoff), tz_label(), a.or_minutes,
             clock_label(slot(day, 0))[:-3], clock_label(slot(day, a.or_minutes // BAR_MIN))))
    if mcx:
        print("PROXY: " + MCX_WARNING)
    print("Fetched %s of %s charts%s; %s usable%s; %s candidates, %s confirmed with real highs and lows."
          % ("{:,}".format(counts["fetched"]), "{:,}".format(len(symbols)),
             (" (%s failed or had no data)" % "{:,}".format(nfailed)) if nfailed else "",
             "{:,}".format(counts["scanned"]),
             (" (%s under the price / volume floor)" % "{:,}".format(counts["illiquid"])) if counts["illiquid"] else "",
             "{:,}".format(counts["candidates"]), "{:,}".format(counts["confirmed"])))
    if counts["unconfirmed"]:
        print("PARTIAL: %s more candidates were not checked (only the %s most traded are; --max-confirm 0 "
              "checks all)." % ("{:,}".format(counts["unconfirmed"]), "{:,}".format(a.max_confirm)))
    if hits:
        print("%d of %s charts closed above their opening-range high by %s:"
              % (len(hits), ("the %s checked" % "{:,}".format(counts["confirmed"])) if counts["unconfirmed"]
                 else "{:,}".format(counts["scanned"]), clock_label(cutoff)))
        for h in hits[:a.show]:
            w = (6, 10) if is_us() else (10, 13)
            print("  %8s  %-*s %*s  range %s to %s  %+.2f%% over" % (
                h["at"], w[0], h["symbol"], w[1], money(h["price"]), _p(h["or_low"]), _p(h["or_high"]),
                h["pct_over"]))
        if len(hits) > a.show:
            print("  ... and %d more in the watchlist (--show N for more)." % (len(hits) - a.show))
    else:
        print("No chart closed above its opening-range high by %s." % clock_label(cutoff))
    if not a.no_write:
        print("Wrote %s (mode orb, %d hit%s)." % (a.out, len(hits), "" if len(hits) == 1 else "s"))
    print(NOTE + " " + next_step("orb"))
    return 0 if hits else 1


def _p(x):
    return "{:,.2f}".format(x)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Chart Scanner (trader-scanner): daily setups and opening-range breakouts.")
    sub = ap.add_subparsers(dest="cmd")

    def market(p):
        p.add_argument("--market", choices=sorted(MARKETS), default="us",
                       help="us (NYSE/Nasdaq, default), nse (India stocks) or mcx (India commodities, via proxies)")

    p = sub.add_parser("universe", help="download the symbol list: Nasdaq Trader (us) or NSE's EQUITY_L.csv (nse)")
    market(p)
    p.add_argument("--out", help="default trader/universe.txt (us), trader/universe-nse.txt (nse)")
    p.add_argument("--offline", metavar="DIR", help="a folder with nasdaqlisted.txt and otherlisted.txt "
                                                     "(us) or EQUITY_L.csv (nse)")
    p.add_argument("--no-write", action="store_true")
    p.add_argument("--pause", type=float, default=PAUSE)
    p.add_argument("--json", action="store_true")

    def common(p, min_price, min_volume):
        market(p)
        g = p.add_mutually_exclusive_group()
        g.add_argument("--symbols", help="comma-separated tickers instead of the universe")
        g.add_argument("--watchlist", metavar="FILE", help="a watchlist.json (hits) or a text file of tickers")
        p.add_argument("--universe", help="symbol list, one SYMBOL|Name a line (default %s, or "
                                          "trader/universe-nse.txt with --market nse)" % DEFAULT_UNIVERSE)
        p.add_argument("--limit", type=int, help="scan only the first N symbols")
        p.add_argument("--min-price", type=float, help="default %s (us), 20 (nse), 0 (mcx)" % _n(min_price))
        p.add_argument("--min-volume", type=int, help="default {:,} (us)".format(min_volume))
        p.add_argument("--offline", metavar="PATH", help="fixture folder or file instead of the network")
        p.add_argument("--now", help='pretend it is this time ("2026-10-19 10:15" in market time, or ...Z)')
        p.add_argument("--out", help="default trader/watchlist.json (us), trader/watchlist-nse.json, "
                                     "trader/watchlist-mcx.json")
        p.add_argument("--no-write", action="store_true")
        p.add_argument("--pause", type=float, default=PAUSE, help="seconds between requests (%.1f)" % PAUSE)
        p.add_argument("--show", type=int, default=50, help="hits to print (all are written)")
        p.add_argument("--quiet", action="store_true")
        p.add_argument("--json", action="store_true")

    p = sub.add_parser("daily", help="pre-market setups from daily closes")
    common(p, 5.0, 1000000)
    p = sub.add_parser("orb", help="opening-range breakouts so far today")
    common(p, 5.0, 0)
    p.add_argument("--or-minutes", type=int, default=15)
    p.add_argument("--max-confirm", type=int, default=MAX_CONFIRM,
                   help="v8 charts to fetch in stage 2, most traded first (%d; 0 = all)" % MAX_CONFIRM)
    p.add_argument("--at", help="cut the clock at this market time, HH:MM (New York, or India for nse / mcx)")
    p.add_argument("--until", help="no new entries after HH:MM (default: config no_entries_after 15:30 for us, "
                                   "nse_no_entries_after 15:00, mcx_no_entries_after 23:00)")
    p.add_argument("--config", default="trader/config.json")
    a = ap.parse_args(argv)
    if not a.cmd:
        ap.print_help()
        return 1
    try:
        set_market(a.market)
        if a.cmd != "universe":
            floor = MKT["daily_floor"] if a.cmd == "daily" else MKT["orb_floor"]
            a.min_price = floor[0] if a.min_price is None else a.min_price
            a.min_volume = floor[1] if a.min_volume is None else a.min_volume
            a.out = a.out or MKT["watchlist"]
        return {"universe": cmd_universe, "daily": cmd_daily, "orb": cmd_orb}[a.cmd](a)
    except ScanError as e:
        print("scan.py: %s" % e, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("scan.py: stopped", file=sys.stderr)
        return 1
    finally:
        set_market("us")


if __name__ == "__main__":
    sys.exit(main())
