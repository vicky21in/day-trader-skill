---
name: trader-mcx
description: >-
  MCX Gold with Zerodha. Runs the same day-trade method on MCX GOLD futures
  (1 kg lot, a Rs 1 move = Rs 100 a lot) and GOLDM, Gold Mini (100 g lot,
  Rs 10 a lot), both quoted in rupees per 10 g: the MCX
  session in India time (09:00 to 23:30, or 23:55 while the US is on winter
  time), your holiday list, which contract to trade and when to roll before
  physical delivery, the opening-range breakout on Kite candles or a CSV, a
  stop and a target on the Rs 1 tick, sizing in whole lots from your max loss
  per trade (charges included) and your margin, a risk check (PASS or BLOCK),
  and the Kite Connect place_order JSON for each leg. Paper by default, never
  without your yes. Use when the user says "MCX gold", "gold futures",
  "GOLD27FEBFUT", "GOLDM", "gold mini", "trade gold on Zerodha", "Kite", "how many lots", "is MCX
  open", "which gold contract", "when does gold expire", or "MCX".
argument-hint: "[session|contract|entry|plan|size|check|ticket]"
---

# trader-mcx

This skill takes the pack's method (opening range, stop, target, size, risk
check, a ticket you say yes to) and applies it to **MCX gold futures traded
through Zerodha**. It covers two contracts: GOLD (1 kg) and GOLDM, Gold Mini
(100 g). Pick one with `"instrument"` in the config or `--instrument GOLDM` on
any command. The tradingsymbol (`GOLD27FEBFUT`, `GOLDM27JANFUT`) also says
which one it is. The other skills are built for US stocks in dollars. This
one works in rupees, lots, India time and Kite.

GOLD is a big contract. One lot is 1 kg. With gold near Rs 1,30,000 per 10 g,
one lot is worth about Rs 1.3 crore, and a 250-point stop risks Rs 25,000.
Charges on a round trip come to roughly Rs 2,000 to 2,500 a lot, most of it
CTT on the sell side. GOLDM is a tenth of that: the same 250 points risk
Rs 2,500 a lot. That makes it the contract to use when one GOLD lot is over
your max loss per trade. Futures are leveraged: you can lose more than the
margin you put up. Day trading loses most people money.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/mcx.py" session                       # open? close time, entry window, flat-by (IST)
python3 "${CLAUDE_SKILL_DIR}/mcx.py" contract                      # GOLD contracts, expiry, which one to trade
python3 "${CLAUDE_SKILL_DIR}/mcx.py" contract --instrument GOLDM   # the same for Gold Mini (any command takes it)
python3 "${CLAUDE_SKILL_DIR}/mcx.py" bars --date 2026-12-11        # Kite 5-minute candles -> trader/mcx/bars-*.csv
python3 "${CLAUDE_SKILL_DIR}/mcx.py" entry --bars trader/mcx/bars-GOLD27FEBFUT-2026-12-11.csv --write
python3 "${CLAUDE_SKILL_DIR}/mcx.py" plan --stop or-mid --target 2R --write
python3 "${CLAUDE_SKILL_DIR}/mcx.py" size --write                  # lots -> trader/mcx/orders.json
python3 "${CLAUDE_SKILL_DIR}/mcx.py" check                         # PASS / BLOCK
python3 "${CLAUDE_SKILL_DIR}/mcx.py" ticket                        # plain ticket + Kite JSON, READY or not
python3 "${CLAUDE_SKILL_DIR}/mcx.py" approve --reply "yes"         # the user's reply, word for word
python3 "${CLAUDE_SKILL_DIR}/mcx.py" result --status paper         # or placed --order-id ID
python3 "${CLAUDE_SKILL_DIR}/mcx.py" flatten --lots 1 --side sell  # the ticket that gets you out
python3 "${CLAUDE_SKILL_DIR}/mcx.py" quote                         # Kite last price
```

Every command takes `--now "2026-12-11 09:20"` (India time), `--config`,
`--holidays` and `--json`. `entry` also takes `--or-start 17:00` (a range
built on the evening session), `--or-minutes`, `--level PRICE` and `--side
sell`. `plan` takes `--entry PRICE` and `--or-high` / `--or-low` to plan
without a bars file.

## The contracts

| | GOLD | GOLDM (Gold Mini) |
| --- | --- | --- |
| Lot | 1 kg | 100 g |
| Quote | rupees per 10 g | rupees per 10 g |
| Tick | Rs 1 = Rs 100 a lot | Rs 1 = Rs 10 a lot |
| P&L | points x 100 x lots | points x 10 x lots |
| Contract months | Feb, Apr, Jun, Aug, Oct, Dec | every month |
| Expiry | the 5th, or the business day before | the 5th, or the business day before |
| Settlement | physical delivery | physical delivery |
| Kite symbol | `GOLD27FEBFUT` | `GOLDM27JANFUT` |
| Kite quantity | in lots | in lots |

GOLDPETAL and GOLDGUINEA are not covered.

`contract` (with `--instrument GOLDM` for the mini) lists the next three
contracts and picks the one to trade: the
front month, unless it is within `roll_days` (7) of expiry. Then it picks the
next one, because GOLD settles by delivery. Zerodha generally makes you close
delivery contracts before the tender period: check its current rule. `contract --kite` reads Kite's
MCX instrument list instead, which has the exchange's own expiry dates, lot
size and tick. If an exchange date differs from the rule, put it in
`expiry_overrides` (`{"GOLD27FEBFUT": "2027-02-04"}`).

## The session

MCX trades GOLD from 09:00 to 23:30 IST while the US is on summer time. While
the US is on winter time (first Sunday of November to the second Sunday of
March) it trades to 23:55. `session` works this out. Every time is India time
(UTC+5:30, no daylight saving).

- **Holidays.** MCX publishes its list each year by circular, so the skill
  ships none. Copy `mcx_holidays.example.json` to `trader/mcx_holidays.json`
  and fill in the dates. `closed` means shut all day. `evening` means the
  morning session is shut and trading opens at 17:00, which happens on many
  Indian holidays. Without a list, only weekends count as closed, and every
  command says so.
- **Entry window.** No entries before 09:15 (the default 15-minute opening
  range) or after `close-60`. Flat by `close-30`, win or lose. Times can be
  `HH:MM` or `close-N`.
- **Which range.** Gold moves most in the evening, when London and New York
  trade. `--or-start 17:00` or `18:30` builds the range on that move instead
  of the 09:00 open.

## Prices

Kite Connect gives MCX prices: `bars`, `quote` and `contract --kite` read it
with `KITE_API_KEY` and `KITE_ACCESS_TOKEN` from the environment. The access
token expires every day, so log in each morning. Historical candles need the
historical-data add-on on your Kite Connect app. Never paste keys in the
chat.

Without the API, export the day's candles from Kite or any terminal to a CSV
with columns `time, open, high, low, close, volume` (time in IST) and pass
`--bars FILE`. A Kite candles JSON works too.

## Sizing

Lots = the smallest of three limits. `size` prints which one decided:

1. **Max loss per trade.** One lot loses (entry - stop) x 100 at the stop,
   plus round-trip charges. `max_loss_per_trade_inr` divided by that.
2. **Margin.** `capital_inr` less the `cash_buffer_pct` buffer, divided by
   the margin a lot. Set `margin_per_lot_inr` from Zerodha's margin
   calculator, as one number or per contract (`{"GOLD": ..., "GOLDM": ...}`). Without it the tool estimates 12% of the contract value and
   says that it is an estimate.
3. **`max_lots`.** 1 by default.

If not even one lot fits, it refuses and says why. It never rounds up. For
GOLD it points you to GOLDM. With the same Rs 20,000 max loss that refuses one
GOLD lot, the example below fits 7 GOLDM lots, each risking Rs 2,540 plus
charges.

Charges are estimated from the rates in the config's `costs` block. The
defaults are Zerodha brokerage of Rs 20 or 0.03% an order, whichever is
lower, CTT of 0.01% on the sell side, exchange charges, the SEBI fee, stamp
duty on the buy side and 18% GST. Rates change, so check them against
Zerodha's brokerage calculator.

## The risk check

`check` blocks an entry for:

- **format:** not MCX, not a GOLD or GOLDM future, lots not whole, missing prices, or
  a price off the Rs 1 tick.
- **contract:** the contract has expired or is inside the roll window.
- **stop and loss:**
  - no stop, or a stop on the wrong side;
  - a loss at the stop, charges included, over `max_loss_per_trade_inr`;
  - reward:risk under `min_reward_risk`.
- **day limits:** today's logged entries plus this one over
  `max_daily_loss_inr`, or `max_trades_per_day` already used.
- **window:** MCX closed (weekend, holiday, outside the session), before
  `no_entries_before`, after `no_entries_after` or past `flat_by`.
- **size:** over `max_lots`, or not enough margin after the buffer.
- **short:** a SELL entry, unless `allow_short` is true. Futures can be
  shorted, but this pack trades longs unless you turn shorts on.

A flatten (exit) ticket is checked for format only. Getting out is never
blocked by a day limit. The verdict and a fingerprint of the exact orders go
to `trader/state/mcx_risk.json`, so `ticket` shows READY only for the ticket
that passed today.

## The orders

Zerodha no longer offers bracket orders, so a trade is three separate Kite
`place_order` requests (`variety: regular, exchange: MCX`):

1. **Entry:** a LIMIT at the entry price.
2. **Stop:** after the entry fills, an SL order with its trigger at the stop
   and its limit `stop_limit_buffer_ticks` (20) further away.
3. **Target:** after the entry fills, a LIMIT at the target.

**The stop and the target are not linked.** When one fills, cancel the other
at once, or a second fill opens a new position the other way. `product: MIS`
(intraday) is the default. Zerodha squares off open MIS positions on its own
near the close, so your flat-by time should come first.

## Placing with Zerodha

There are two ways to connect Zerodha, and both are the user's own setup:

- **Kite MCP.** Zerodha's own MCP server (`https://mcp.kite.trade/mcp`) can
  be added as a connector in Claude. If it offers order tools, set them to
  "Needs approval" under Customize > Connectors > tool permissions. Never set
  them to "Always allow". Check its tool list for what it can do today.
- **Kite Connect API.** `POST https://api.kite.trade/orders/regular` with the
  JSON from `ticket`, with the keys in environment variables.

**Zerodha has no paper account.** Here, `"paper": true` (the default) means
nothing is sent to Zerodha. The trade is recorded with `result --status
paper` and still counts toward the day's limits. Going live means setting
`"paper": false` in your own config. That is your decision, not Claude's.

## Steps

1. `session` and `contract`: is MCX open, and which contract to trade. If
   there is no holiday list, say so once.
2. Get the bars: `bars` (Kite), or ask the user for a CSV export.
3. `entry --bars FILE --write`: waiting, triggered or expired. Say the range
   and how far the price is from it.
4. `plan --write`: entry, stop, target, risk in points and in rupees a lot.
   If it refuses, give the reason. Never loosen a stop to make it pass.
5. `size --write`: lots, which limit decided, the max loss with charges, and
   the margin. Say if the margin is an estimate.
6. `check`: PASS or BLOCK with the reasons, read out in full.
7. `ticket`: the plain ticket and the Kite JSON. Ask the user to reply yes
   for this one ticket.
8. `approve --reply "<their words>"` exactly as typed. Then:
   - **Paper:** `result --status paper`.
   - **Live:** place the entry leg only, through the user's Kite connector
     (Claude's Allow once card asks again). Then place the stop and the
     target once the entry fills, and log `result --status placed --order-id ID`.
9. Watch the position. At the flat-by time, cancel the open exit orders and
   build `flatten`. It goes through `check` and a yes like any other ticket.

## Example

These numbers come from the test bars, which are synthetic, not real
market data. Friday 2026-12-11. GOLD27FEBFUT, the front month, expires
2027-02-05. The 09:00 to 09:15 range is 130959 to 131020. The 09:15 bar
closes at 131243 (entry at 09:20 IST).

```
MCX plan: GOLD27FEBFUT long, 2026-12-11
  Entry        131243
  Stop         130989  or-mid (opening-range midpoint)
  Target       131751  2R
  Risk         254 points = Rs 25,400 a lot (1 kg)
  Reward:risk  2
  Flat by      23:25 IST, win or lose
```

With a Rs 30,000 max loss per trade, one lot risks Rs 25,400 + about
Rs 2,300 in charges = Rs 27,700, so the size is 1 lot. With a Rs 20,000 max
loss, `size` refuses GOLD. With `--instrument GOLDM` the same plan on
GOLDM27JANFUT risks Rs 2,540 a lot, so it sizes 7 lots (700 g).

## What it never does

It never places an order. It never sizes past a limit, never moves a stop
further away once the trade is on, and never calls a stop a guarantee. It
never asks for Kite keys in the chat.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Paper trading by default (`"paper": true`). Going live is the user's own decision, in their own config.
- An order reaches Zerodha only when all three hold:
  - this skill's risk check passed that exact ticket today;
  - the user typed an explicit yes for that one ticket in the chat;
  - the user clicked Allow once on Claude's own card, because the order tool
    is set to "Needs approval".
- Never set an order tool to "Always allow".
- Futures are leveraged: a gap or a fast market can fill a stop well past its price and lose more than
  the max loss shown. No shorts unless the config allows them.
- Kite keys live in environment variables or the connector's own login, never in the chat.
