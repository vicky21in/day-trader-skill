---
name: trader-comex
description: >-
  COMEX Gold with Interactive Brokers. Runs the same day-trade method on CME
  gold futures: GC (100 oz, tick $0.10 = $10 a contract) and MGC, Micro Gold
  (10 oz, $1 a tick). Knows the Globex session in New York time (Sunday 18:00
  to Friday 17:00 ET with the daily 17:00 halt), your holiday list, which
  contract to trade and when to roll before first notice day, the
  opening-range breakout from the 08:20 ET COMEX open on Yahoo or CSV bars, a
  stop and a target on the tick, sizing in whole contracts from your max loss
  (fees included) and margin, a risk check (PASS or BLOCK), and one IBKR
  bracket order where IBKR links the stop and the target. Paper account by
  default, never without your yes. Use when the user says "COMEX gold", "gold
  futures", "GC", "MGC", "micro gold", "GCG7", "trade gold on IBKR",
  "Interactive Brokers futures", "first notice day", "is Globex open", or "how
  many contracts".
argument-hint: "[session|contract|entry|plan|size|check|ticket]"
---

# trader-comex

This skill takes the pack's method (opening range, stop, target, size, risk
check, a ticket you say yes to) and applies it to **COMEX gold futures traded
through Interactive Brokers**. Alpaca does not trade futures, so the stock
skills cannot. It covers two contracts:

- **GC:** 100 troy ounces.
- **MGC (Micro Gold):** 10 troy ounces.

Pick one with `"instrument"` in the config or `--instrument MGC`.

GC is a big contract. With gold near $4,200, one contract controls about
$420,000 of gold, and a $7 stop risks $700. MGC is a tenth of that. Futures
are leveraged: you can lose more than your margin. Day trading loses most
people money.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/comex.py" session                      # Globex open? day-trade window, flat-by (ET)
python3 "${CLAUDE_SKILL_DIR}/comex.py" contract --instrument MGC    # which contract, first notice day, roll
python3 "${CLAUDE_SKILL_DIR}/comex.py" bars --date 2026-12-11       # Yahoo GC=F / MGC=F 5-minute bars -> CSV
python3 "${CLAUDE_SKILL_DIR}/comex.py" entry --bars trader/comex/bars-GC-2026-12-11.csv --write
python3 "${CLAUDE_SKILL_DIR}/comex.py" plan --stop or-mid --target 2R --write
python3 "${CLAUDE_SKILL_DIR}/comex.py" size --write                 # contracts -> trader/comex/orders.json
python3 "${CLAUDE_SKILL_DIR}/comex.py" check                        # PASS / BLOCK
python3 "${CLAUDE_SKILL_DIR}/comex.py" ticket                       # plain ticket + the IBKR bracket JSON
python3 "${CLAUDE_SKILL_DIR}/comex.py" approve --reply "yes"        # the user's reply, word for word
python3 "${CLAUDE_SKILL_DIR}/comex.py" result --status paper        # or placed --order-id ID
python3 "${CLAUDE_SKILL_DIR}/comex.py" flatten --contracts 1 --side sell
```

Every command takes:
- `--now "2026-12-11 10:00"`: New York time. Add `Z` or an offset for
  another zone.
- `--config`, `--holidays`, `--instrument` and `--json`.

Some commands take more:
- `entry`: `--or-start`, `--or-minutes`, `--level PRICE`, `--side sell`,
  and `--contract GCJ7` to name a contract.
- `plan`: `--entry PRICE` and `--or-high` / `--or-low`.
- `size`: `--conid ID`, IBKR's contract id, if you have it.

## The contracts

| | GC | MGC (Micro Gold) |
| --- | --- | --- |
| Size | 100 troy oz | 10 troy oz |
| Quote | dollars an ounce | dollars an ounce |
| Tick | $0.10 = $10 a contract | $0.10 = $1 a contract |
| P&L | dollars x 100 x contracts | dollars x 10 x contracts |
| Months traded here | Feb, Apr, Jun, Aug, Oct, Dec | Feb, Apr, Jun, Aug, Oct, Dec |
| First notice day | last business day of the month before | the same |
| Last trade | third last business day of the month | the same |
| Settlement | physical delivery | physical delivery |
| IBKR local symbol | `GCG7` = Feb 2027 | `MGCG7` |

Month codes: G Feb, J Apr, M Jun, Q Aug, V Oct, Z Dec.

`contract` lists the next three contracts and picks the one to trade: the
front month, unless its first notice day is within `roll_days` (5). Then it
picks the next one. IBKR does not let retail accounts take delivery and
closes physically settled futures positions on its own ahead of first notice,
so trade the next contract well before then. The dates follow CME's rule.
IBKR's contract details have the exchange's own dates.

## The session

All times are New York time.

- **Globex:** gold trades from Sunday 18:00 to Friday 17:00 ET, with a halt
  from 17:00 to 18:00 every day.
- **The day trade:** built around the COMEX day session.
  - The opening range is 08:20 to 08:35 ET (`or_start`, `or_minutes`).
  - Entries are allowed until 13:30.
  - Flat by 16:30, before the halt.
  - `--or-start 09:30` builds the range on the US stock open instead.
- **Holidays:** CME publishes its calendar each year, so the skill ships
  none. Copy `cme_holidays.example.json` to `trader/cme_holidays.json`:
  - `closed` means no trading that day;
  - `"13:30"` means Globex halts early at 13:30 ET, which is common on US
    holidays.

  An early halt pulls the flat-by and the entry cutoff in with it. Without a
  list, only weekends count as closed, first notice days ignore holidays, and
  every command says so.

## Prices

- **Yahoo:** `bars` reads Yahoo's 5-minute chart for `GC=F` or `MGC=F`.
  It is free and unofficial, and it is the continuous front month: near a
  roll it can be a different contract from the one you trade.
- **CSV:** export the bars from IBKR (TWS or the Client Portal) or any
  terminal, with columns `time, open, high, low, close, volume` (time in ET),
  and pass `--bars FILE`.

Check prices that matter against IBKR before acting.

## Sizing

Contracts = the smallest of three limits. `size` says which one decided:

1. **Max loss per trade:** one contract loses (entry - stop) x 100 (GC) or
   x 10 (MGC) at the stop, plus round-trip fees from `fees_per_side_usd`.
   The defaults are an estimate of IBKR's commission plus exchange fees;
   check them against your IBKR statement.
2. **Margin:** `account_usd` less the `cash_buffer_pct` buffer, divided by
   the margin per contract. Set `margin_per_contract_usd` from IBKR's margin
   for the contract. Without it, the tool estimates 8% of the notional and
   says that it is an estimate.
3. **`max_contracts`:** 1 by default.

If not even one contract fits, it refuses and says why. For GC, it points
you to MGC.

## The risk check

`check` blocks an entry for:

- **format:**
  - the contract is not a GC or MGC local symbol;
  - contracts are not whole;
  - a missing price, or a price off the $0.10 tick;
  - the stop and target are not children of the entry.
- **account:** paper is on, but `ibkr_account` is not a paper account (IBKR
  paper accounts start with `DU`).
- **contract:** it has stopped trading, or first notice is inside the roll
  window.
- **stop and loss:**
  - no stop, or a stop on the wrong side;
  - a loss at the stop (fees included) over `max_loss_per_trade_usd`;
  - reward:risk under `min_reward_risk`.
- **day limits:** today's logged entries plus this one over
  `max_daily_loss_usd`, or `max_trades_per_day` already used.
- **window:** Globex is closed (weekend, holiday, the daily halt), or it is
  outside the entry window.
- **size:** over `max_contracts`, or not enough margin after the buffer.
- **short:** a SELL entry, unless `allow_short` is true.

A flatten (exit) ticket is checked for format only. Getting out is never
blocked by a day limit. The verdict and a fingerprint of the exact ticket go
to `trader/state/comex_risk.json`, so `ticket` shows READY only for the
ticket that passed today.

## The order: one IBKR bracket

`size --write` builds one bracket in the IBKR Web API's order format
(`POST /iserver/account/{accountId}/orders`), sent as one request:

1. **Entry:** a LMT parent with a `cOID`.
2. **Stop:** a STP child (`parentId` = the entry's `cOID`).
3. **Target:** a LMT child (`parentId` = the entry's `cOID`).

IBKR sends the children only after the parent fills, and treats them as one
group: when the stop or the target fills, it cancels the other. The ticket
also carries the contract (symbol, exchange COMEX, local symbol, contract
month, multiplier). The `conid` is IBKR's id for the contract. The connector
looks it up, or you pass `--conid`.

## Placing with Interactive Brokers

Interactive Brokers publishes a verified connector in Claude's directory
(connector URL `https://api.ibkr.com/v1/api/mcp`). Add it from Customize >
Connectors and sign in to IBKR there, never in the chat. Its listing says
Claude drafts trade instructions that are sent to your IBKR account for your
review and approval, and never submits orders to the market directly. So
with IBKR the final yes happens in IBKR too. Set its order tools to "Needs
approval". Check its tool list for what it supports, futures brackets
included. If it cannot draft a bracket, enter the ticket in TWS or IBKR
Mobile yourself.

**Paper first.** IBKR gives every account a paper trading account (account
ids start with `DU`). With `"paper": true` (the default), put that id in
`ibkr_account`. A live id is blocked until you set `"paper": false` yourself.

## Steps

1. `session` and `contract`: is Globex open, and which contract to trade. If
   there is no holiday list, say so once.
2. Get the bars: `bars`, or ask the user for a CSV export.
3. `entry --bars FILE --write`: waiting, triggered or expired.
4. `plan --write`: entry, stop, target, risk an ounce and a contract. If it
   refuses, give the reason. Never loosen a stop to make it pass.
5. `size --write`: contracts, which limit decided, max loss with fees, and
   margin. Say if the margin is an estimate.
6. `check`: PASS or BLOCK with every reason.
7. `ticket`: the plain ticket and the IBKR JSON. Ask the user to reply yes
   for this one ticket.
8. `approve --reply "<their words>"` exactly as typed. Then send the bracket
   through the user's IBKR connector. Claude's Allow once card asks again,
   and IBKR asks the user to confirm. Log `result --status paper` (paper
   account) or `--status placed --order-id ID`.
9. At the flat-by time, cancel the open children and build `flatten`. It
   goes through `check` and a yes like any other ticket.

## Example

These numbers come from the test bars, which are synthetic, not real market
data. Friday 2026-12-11. GC Feb 2027 (GCG7), first notice 2027-01-29. The
08:20 to 08:35 range is 4198.2 to 4206.0. The 08:35 bar closes at 4209.3
(entry at 08:40 ET).

```
COMEX plan: GC Feb 2027 (GCG7) long, 2026-12-11
  Entry        4209.3
  Stop         4202.1  or-mid (opening-range midpoint)
  Target       4223.7  2R
  Risk         $7.2 an ounce = $720.00 a contract (100 oz)
  Reward:risk  2
  Flat by      16:30 ET, win or lose
```

With a $1,500 max loss, one GC contract risks $720 + $5 in fees = $725. The
same plan on MGC risks $72 + $2.40 = $74.40 a contract.

## What it never does

It never places an order, never sizes past a limit, never moves a stop
further away once the trade is on, never calls a stop a guarantee, and never
asks for IBKR logins in the chat.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`, an IBKR `DU` paper account). Going live is the user's own
  decision, in their own config.
- An order reaches IBKR only when all three hold:
  - this skill's risk check passed that exact ticket today;
  - the user typed an explicit yes for that one ticket in the chat;
  - the user clicked Allow once on Claude's own card, because the order tool
    is set to "Needs approval".
- IBKR then asks for its own confirmation. Never set an order tool to "Always allow".
- Futures are leveraged: a gap or a fast market can fill a stop well past its price and lose more than
  the max loss shown. No shorts unless the config allows them.
- Broker logins live in the connector, never in the chat.
