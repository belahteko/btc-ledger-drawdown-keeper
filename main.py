#!/usr/bin/env python3
"""
BTC Ledger bot: trade ETH/SOL/RAY against BTC on 15-minute candles.

Protocol (verified from the official bounty page / requirements):
  - Starts with 1.0 BTC of paper money.
  - Answers each input line with one decision: buy, sell or hold,
    including a position size in percent ("pct"), at least 20% of
    total holdings for a trade. Every trade pays a 0.3% fee.
  - Score = final BTC x (1 - worst drawdown) over the final window.
  - At least one trade must be filled.

Exact line protocol (verified from the official kit's RULES.txt,
kit.json sha256 matched against the API): each input line is
{"asset":"ETH","t":<close ms>,"open":"...","high":"...","low":"...",
"close":"...","volume":"0"} with prices as decimal integer strings
in pBTC per whole unit, one line per asset per step in ETH, SOL,
RAY order.  Each line is answered with exactly one of
{"action":"hold"}, {"action":"buy","pct":N} or
{"action":"sell","pct":N}; any other key makes the answer count as
a hold, so the output carries no extra fields.  Orders fill at the
next candle's open; a sell asking for more than the position holds
sells the whole position, so exits use pct=100.  The parser still
tolerates a few layout variants, but the output is exact.

Strategy (see STRATEGY.md): stay in BTC by default.  Only buy a
confirmed uptrend (fast EMA above slow EMA, price above slow EMA,
strong 4-hour momentum, not parabolic, volatility sane), size
20-40% of holdings, one position at a time, exit on trailing stop /
hard stop / trend break / time limit, with a portfolio drawdown
brake and a cap on the number of round trips so the 0.3% fee
cannot bleed the ledger.  If no trend qualifies in time, one
minimum-size round trip is forced so the "at least one filled
trade" rule is met at the smallest possible cost.

Standard library only.  No network, no files, no randomness:
the same candle stream always produces the same decisions.
"""

import json
import math
import sys

# ------------------------------------------------------------------
# Tunable constants (rationale in STRATEGY.md)
# ------------------------------------------------------------------
FEE = 0.003               # 0.3% per trade, per the brief
MIN_PCT = 20              # minimum position size, per the brief
MAX_PCT = 40              # never risk more than 40% of holdings
FAST = 12                 # fast EMA span, candles (3 h)
SLOW = 36                 # slow EMA span, candles (9 h)
MOM = 16                  # momentum lookback, candles (4 h)
MIN_HISTORY = 30          # candles needed before a trend entry
ENTRY_MOM = 0.018         # 4 h momentum at least +1.8% to enter
ENTRY_EMA_GAP = 0.0015    # fast EMA at least 0.15% above slow EMA
ENTRY_ABOVE_SLOW = 0.002  # price at least 0.2% above slow EMA
MAX_CHASE = 0.02          # do not buy >2% above the fast EMA
MAX_VOL = 0.012           # per-candle return stdev ceiling to enter
TRAIL_STOP = 0.018        # exit 1.8% below the best close since entry
HARD_STOP = 0.025         # exit 2.5% below entry price
TAKE_PROFIT = 0.06        # lock in a +6% asset move once it stalls
MAX_HOLD = 64             # asset-candles (16 h) if not clearly winning
HARD_MAX_HOLD = 96        # asset-candles (24 h) absolute limit
COOLDOWN = 12             # asset-candles to wait after an exit
MAX_ENTRIES = 3           # round-trip cap: fees are a real cost
DD_NO_ENTRY = 0.025       # no new entries past 2.5% portfolio drawdown
DD_EXIT = 0.03            # exit and stand down past 3% drawdown
FORCED_AT = 64            # asset-candles with no trade -> force one
FORCED_HARD_AT = 160      # ... unconditionally by here (of 288 in 72 h)

ASSETS = ("ETH", "SOL", "RAY")


# ------------------------------------------------------------------
# Small numeric helpers
# ------------------------------------------------------------------
def _num(value):
    """Best-effort float conversion; None when not a finite number."""
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _ema_series(values, span):
    if not values:
        return None
    k = 2.0 / (span + 1.0)
    ema = values[0]
    for v in values[1:]:
        ema += k * (v - ema)
    return ema


def _stdev(values):
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    return math.sqrt(var)


def _clean_symbol(raw):
    """'ETH/BTC', 'ethbtc', 'ETH' -> 'ETH'; unknown symbols kept upper."""
    if not isinstance(raw, str):
        return None
    s = raw.strip().upper()
    for sep in ("/", "-", "_", ":"):
        if sep in s:
            s = s.split(sep)[0]
            break
    if s.endswith("BTC") and len(s) > 3:
        s = s[:-3]
    return s or None


# ------------------------------------------------------------------
# Defensive input parsing
# ------------------------------------------------------------------
def _candle_close(obj):
    """Extract a close price from a candle-ish dict, or None."""
    if not isinstance(obj, dict):
        return None
    for key in ("close", "c", "price", "last", "close_price", "Close"):
        v = _num(obj.get(key))
        if v is not None and v > 0:
            return v
    return None


def parse_line(line):
    """
    Return (candles, holdings) where candles maps symbol -> close
    price for every candle in the line, and holdings maps symbol ->
    amount when the line reports a portfolio (else None).
    """
    candles = {}
    holdings = None
    try:
        data = json.loads(line)
    except (ValueError, TypeError):
        return candles, holdings

    # OHLC array form: [ts, open, high, low, close, ...]
    if isinstance(data, list):
        if len(data) >= 5:
            close = _num(data[4])
            if close is not None and close > 0:
                candles["ETH"] = close
        return candles, holdings
    if not isinstance(data, dict):
        return candles, holdings

    # Unwrap one level of {"type": ..., "data": {...}} style envelopes.
    for key in ("data", "payload", "event"):
        inner = data.get(key)
        if isinstance(inner, dict) and _candle_close(data) is None:
            merged = dict(inner)
            for k, v in data.items():
                merged.setdefault(k, v)
            data = merged
            break

    # Portfolio snapshot, when the harness provides one.  This lets
    # the bot reconcile its own bookkeeping with the real ledger.
    for key in ("holdings", "positions", "balances", "portfolio"):
        snap = data.get(key)
        if isinstance(snap, dict):
            holdings = {}
            for sym, amt in snap.items():
                if isinstance(amt, dict):
                    amt = amt.get("amount", amt.get("qty", amt.get("balance")))
                v = _num(amt)
                s = _clean_symbol(sym)
                if s and v is not None:
                    holdings[s] = v
            break

    # Multi-asset map: {"candles": {"ETH": {...}, "SOL": {...}}}
    for key in ("candles", "assets", "prices", "market"):
        group = data.get(key)
        if isinstance(group, dict):
            for sym, candle in group.items():
                s = _clean_symbol(sym)
                close = _candle_close(candle) if isinstance(candle, dict) else _num(candle)
                if s and close is not None and close > 0:
                    candles[s] = close
            if candles:
                return candles, holdings

    # Asset-keyed top level: {"ETH": {...}, "SOL": {...}}
    for sym in ASSETS:
        candle = data.get(sym) or data.get(sym.lower())
        if isinstance(candle, dict):
            close = _candle_close(candle)
            if close is not None:
                candles[sym] = close
    if candles:
        return candles, holdings

    # Single candle, flat or nested under "candle".
    symbol = None
    for key in ("symbol", "asset", "pair", "ticker", "s", "name"):
        symbol = _clean_symbol(data.get(key))
        if symbol:
            break
    close = _candle_close(data)
    if close is None and isinstance(data.get("candle"), dict):
        close = _candle_close(data["candle"])
        if symbol is None:
            for key in ("symbol", "asset", "pair", "ticker", "s"):
                symbol = _clean_symbol(data["candle"].get(key))
                if symbol:
                    break
    if close is not None:
        candles[symbol or "ETH"] = close
    return candles, holdings


# ------------------------------------------------------------------
# The bot
# ------------------------------------------------------------------
class Bot:
    def __init__(self):
        self.history = {s: [] for s in ASSETS}   # closes per asset
        self.last_price = {}
        self.cash = 1.0                          # BTC not invested
        self.position = None                     # dict or None
        self.peak_equity = 1.0
        self.entries = 0
        self.cooldown_until = {s: 0 for s in ASSETS}
        self.stand_down = False

    # -- bookkeeping ------------------------------------------------
    def equity(self):
        total = self.cash
        if self.position:
            price = self.last_price.get(self.position["symbol"],
                                        self.position["entry_price"])
            total += self.position["units"] * price
        return total

    def drawdown(self):
        eq = self.equity()
        self.peak_equity = max(self.peak_equity, eq)
        if self.peak_equity <= 0:
            return 0.0
        return 1.0 - eq / self.peak_equity

    def _reconcile(self, holdings):
        """Trust a reported portfolio over internal bookkeeping."""
        if not holdings:
            return
        held = {s: a for s, a in holdings.items()
                if s in ASSETS and a > 0}
        if self.position and self.position["symbol"] not in held:
            # The ledger says we are flat (e.g. a sell filled fully).
            self.position = None
        elif not self.position and held:
            sym = max(held, key=held.get)
            price = self.last_price.get(sym)
            if price:
                self.position = {
                    "symbol": sym, "units": held[sym],
                    "entry_price": price, "peak_close": price,
                    "held_for": 0, "forced": False,
                    "spent": held[sym] * price,
                }

    # -- indicators ---------------------------------------------------
    def indicators(self, symbol):
        closes = self.history.get(symbol, [])
        n = len(closes)
        if n == 0:
            return None
        close = closes[-1]
        fast = _ema_series(closes[-SLOW * 2:], FAST)
        slow = _ema_series(closes[-SLOW * 2:], SLOW)
        mom = close / closes[-1 - MOM] - 1.0 if n > MOM else 0.0
        mom4 = close / closes[-5] - 1.0 if n > 4 else 0.0
        rets = [closes[i] / closes[i - 1] - 1.0
                for i in range(max(1, n - MOM), n)]
        return {
            "n": n, "close": close, "fast": fast, "slow": slow,
            "mom": mom, "mom4": mom4, "vol": _stdev(rets),
        }

    def trend_ok(self, ind):
        return (
            ind is not None
            and ind["n"] >= MIN_HISTORY
            and ind["fast"] > ind["slow"] * (1.0 + ENTRY_EMA_GAP)
            and ind["close"] > ind["slow"] * (1.0 + ENTRY_ABOVE_SLOW)
            and ind["mom"] >= ENTRY_MOM
            and ind["mom4"] >= -0.001
            and ind["close"] <= ind["fast"] * (1.0 + MAX_CHASE)
            and ind["vol"] <= MAX_VOL
        )

    # -- order sizing -------------------------------------------------
    def entry_pct(self, ind):
        pct = MIN_PCT
        if ind["mom"] >= 0.025:
            pct += 10
        if ind["mom"] >= 0.04 and ind["vol"] <= 0.006:
            pct += 10
        if self.drawdown() > 0.01:
            pct = MIN_PCT          # already giving back: minimum size
        return min(pct, MAX_PCT)

    def exit_pct(self):
        """Exits ask for 100%: the harness caps a sell at the whole
        position, so this always closes it in one order."""
        return 100

    # -- simulated fills (for equity / drawdown tracking only) -------
    def _apply_buy(self, symbol, pct, price, forced):
        spend = self.equity() * pct / 100.0
        spend = min(spend, self.cash)
        if spend <= 0 or price <= 0:
            return
        self.cash -= spend
        self.position = {
            "symbol": symbol,
            "units": spend * (1.0 - FEE) / price,
            "entry_price": price,
            "peak_close": price,
            "held_for": 0,
            "forced": forced,
            "spent": spend,
        }
        self.entries += 1

    def _apply_sell(self, price):
        if not self.position:
            return
        proceeds = self.position["units"] * price * (1.0 - FEE)
        self.cash += proceeds
        sym = self.position["symbol"]
        self.cooldown_until[sym] = len(self.history[sym]) + COOLDOWN
        self.position = None

    # -- one decision ---------------------------------------------------
    def decide(self, candles, holdings):
        for sym, close in candles.items():
            if sym not in self.history:
                self.history[sym] = []
                self.cooldown_until.setdefault(sym, 0)
            self.history[sym].append(close)
            self.last_price[sym] = close
        self._reconcile(holdings)
        dd = self.drawdown()

        # The asset this line is about: prefer a known asset present
        # in the line; only ever trade the asset whose candle just
        # arrived, so the decision always matches the line.
        current = None
        for sym in ASSETS:
            if sym in candles:
                current = sym
                break
        if current is None and candles:
            current = next(iter(candles))
        if current is None:
            return "hold", "ETH", MIN_PCT

        price = self.last_price[current]
        ind = self.indicators(current)

        # ---- exit logic -------------------------------------------
        if self.position and self.position["symbol"] == current:
            pos = self.position
            pos["held_for"] += 1
            pos["peak_close"] = max(pos["peak_close"], price)
            gain = price / pos["entry_price"] - 1.0
            exit_now = (
                pos["forced"] and pos["held_for"] >= 1
                or price <= pos["peak_close"] * (1.0 - TRAIL_STOP)
                or price <= pos["entry_price"] * (1.0 - HARD_STOP)
                or (ind and ind["fast"] < ind["slow"] and ind["mom4"] < 0)
                or (gain >= TAKE_PROFIT and ind and ind["mom4"] < 0.002)
                or (pos["held_for"] >= MAX_HOLD and gain < 0.01)
                or pos["held_for"] >= HARD_MAX_HOLD
                or dd >= DD_EXIT
            )
            if exit_now:
                pct = self.exit_pct()
                if dd >= DD_EXIT:
                    self.stand_down = True
                self._apply_sell(price)
                return "sell", current, pct
            return "hold", current, MIN_PCT

        if self.position:
            # Holding a different asset; wait for its candle to act.
            return "hold", current, MIN_PCT

        # ---- entry logic ------------------------------------------
        seen = max((len(v) for v in self.history.values()), default=0)
        may_enter = (
            not self.stand_down
            and self.entries < MAX_ENTRIES
            and dd < DD_NO_ENTRY
            and len(self.history[current]) >= self.cooldown_until.get(current, 0)
        )
        if may_enter and self.trend_ok(ind):
            pct = self.entry_pct(ind)
            self._apply_buy(current, pct, price, forced=False)
            return "buy", current, pct

        # ---- forced minimum trade ---------------------------------
        # The brief requires at least one filled trade.  If no trend
        # has qualified by FORCED_AT candles, take one minimum-size
        # round trip in the calmest-looking of ETH/SOL (RAY only as
        # a last resort) and exit on its next candle: the expected
        # cost is roughly the two 0.3% fees on 20% of holdings.
        if self.entries == 0 and not self.stand_down:
            calm = current in ("ETH", "SOL")
            mild = ind is not None and ind["mom"] >= -0.005 and ind["vol"] <= 0.01
            if seen >= FORCED_AT and calm and mild:
                self._apply_buy(current, MIN_PCT, price, forced=True)
                return "buy", current, MIN_PCT
            if seen >= FORCED_HARD_AT and calm:
                self._apply_buy(current, MIN_PCT, price, forced=True)
                return "buy", current, MIN_PCT
            if seen >= FORCED_HARD_AT + 64:
                self._apply_buy(current, MIN_PCT, price, forced=True)
                return "buy", current, MIN_PCT

        return "hold", current, MIN_PCT


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        if not line.strip():
            continue
        candles, holdings = parse_line(line)
        try:
            action, symbol, pct = bot.decide(candles, holdings)
        except Exception:
            # Never crash the ledger: a hold keeps the BTC.
            action, symbol, pct = "hold", "ETH", MIN_PCT
        # Exact protocol: no extra keys, or the answer counts as hold.
        if action in ("buy", "sell"):
            pct = int(max(MIN_PCT, min(100, pct)))
            answer = {"action": action, "pct": pct}
        else:
            answer = {"action": "hold"}
        out.write(json.dumps(answer) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
