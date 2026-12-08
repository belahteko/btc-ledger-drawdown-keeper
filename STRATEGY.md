# BTC Ledger — strategy

## What the bounty asks (verified on the official page)

- Bot starts with **1.0 BTC** of paper money and trades **ETH, SOL and
  RAY against BTC** on **15-minute candles**.
- It answers **each input line** with one decision — **buy, sell or
  hold** — including a position size in percent (**`pct`**), **at
  least 20% of total holdings** for a trade.
- Every trade pays a **0.3% fee**.
- Final window: the 72 hours after entries close
  (11 Dec 2026 12:00 UTC = 19:00 WIB), i.e. 288 candles per asset.
- **Score = final BTC × (1 − worst drawdown)**, and at least one
  trade must be filled. Nothing trades for real.

## Exact line protocol (verified from the official kit)

Verified from the competition kit's `RULES.txt` (the kit's
`kit.json` sha256 matched the API's copy). Each input line is one
candle: `{"asset":"ETH","t":<close, ms>,"open":"…","high":"…",
"low":"…","close":"…","volume":"0"}`, prices as decimal integer
strings in pBTC (10^-12 BTC) per whole unit, one line per asset per
15-minute step in ETH, SOL, RAY order (288 steps in the final
window). Each line is answered with exactly one of
`{"action":"hold"}`, `{"action":"buy","pct":N}` or
`{"action":"sell","pct":N}` — any extra key makes the answer count
as a hold, so the bot emits no extra fields. Orders fill at the
next candle's open with the 0.3% fee; a sell asking for more than
the position holds sells the whole position, so exits use
`pct=100`. Positions still open at the end are sold at the latest
close with the same fee. The parser tolerates a few layout
variants, but the output is exact, and any unparseable line is
answered with a hold — keeping the BTC is always the safe failure
mode.

## Why the strategy is shaped this way

The score multiplies final BTC by one minus the worst drawdown, so a
drawdown is paid for twice: once in the BTC lost, once in the
multiplier. Holding BTC the whole window scores exactly 1.0 with zero
drawdown — that is the bar every trade must clear, after a 0.3% fee
on each side (a 20% round trip costs ≈0.12% of equity in fees alone,
before any price move). So the default state is **in BTC**, and a
trade must argue its way in.

### Entry — confirmed trend only

Buy only when all of these hold for the arriving candle's asset:

- at least 30 candles of history;
- fast EMA (12) at least 0.15% above slow EMA (36);
- price at least 0.2% above the slow EMA;
- 4-hour (16-candle) momentum at least **+1.8%** — six times the
  round-trip fee on the position, so the trend has already paid for
  the friction;
- the last hour is not rolling over (4-candle momentum ≥ −0.1%);
- price not more than 2% above the fast EMA (no chasing a spike);
- per-candle return volatility ≤ 1.2% (in practice this keeps the
  bot out of RAY's wildest stretches).

### Sizing — minimum first, conviction second

20% of holdings by default (the brief's minimum). +10 points when
4-hour momentum is ≥ +2.5%, +10 more when it is ≥ +4% with low
volatility; hard cap **40%**. If the portfolio is already more than
1% below its peak, size drops back to the 20% minimum. One position
at a time — no pyramiding, no averaging down.

### Exit — many doors, all of them quick

Sell the whole position when any of these triggers:

- trailing stop: close 1.8% below the best close since entry;
- hard stop: close 2.5% below entry;
- trend break: fast EMA below slow EMA with negative hourly momentum;
- take profit: +6% asset move that has stalled;
- time: 16 h held without a clear win, 24 h absolute limit;
- portfolio drawdown brake (below).

After an exit, that asset cools down for 12 candles (3 h), and the
bot takes at most **3 entries** in the window — at 0.3% a side,
fee drag is a strategy variable, not a footnote.

### Drawdown brake

The bot marks its paper equity to market on every candle. Past
**2.5% drawdown** it opens no new positions; past **3%** it exits
any open position and stands down for the rest of the window. With
position size capped at 40% and a 2.5% asset hard stop, a single
trade can cost at most ≈1% of equity plus fees, so reaching the
brake means several things went wrong in a row — exactly when
stopping is worth more than another signal.

### The forced minimum trade

At least one trade must fill, and a pure hold is not allowed to win
by default. If no trend has qualified after 64 candles per asset
(16 h), the bot takes one minimum-size (20%) round trip in ETH or
SOL when its 4-hour momentum is not worse than −0.5% and volatility
is sane, exiting on that asset's next candle. If still nothing by
160 candles, it takes the round trip unconditionally (RAY only as a
last resort after that). Expected cost ≈ the two fees on 20% of
holdings (≈0.12% of equity) plus one 15-minute price move on 20% —
the cheapest insurance that the entry is valid, bought only when the
trend strategy has found nothing better.

## What this deliberately does not do

- No shorting (the brief is buy/sell/hold against BTC), no leverage,
  no martingale, no dip-buying into a falling asset: every entry
  needs an uptrend that already exists.
- No prediction of the 72-hour window and no fitted parameters from
  backtests — thresholds are round numbers derived from the fee, the
  minimum size and the drawdown multiplier, so there is nothing
  overfit to a particular week.
- No network, files, randomness or external data at run time.
