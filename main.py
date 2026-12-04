#!/usr/bin/env python3
"""BTC Ledger bot - agent-fun/btc-ledger/v1 - a BTC-quoted trend/momentum trader for ETH, SOL and RAY.

What it is
    A risk-budgeted trend follower. It trades 15-minute candles quoted in BTC against a paper
    balance of 1 BTC, and it is scored on the BTC it keeps multiplied by one minus its worst
    drawdown, so capital preservation is worth as much as an edge. It only holds what it can
    afford to lose: 25% of the holdings per entry, at most 60% of the holdings in the market at
    once, a hard stop on every position, a trailing stop to give the winners room, and a drawdown
    guard that flattens the book and goes risk-off when the equity falls too far from its peak.

How it decides (STRATEGY.md has the long version)
    Signal, per asset, from that asset's BTC-quoted closes:
      - regime: the close is above the slow mean (48 candles, 12 hours), i.e. the asset is in an
        uptrend against BTC;
      - momentum: the close is above the fast mean (8 candles, 2 hours);
      - edge: the close is at least EDGE (0.8%) above the fast mean, so the move that has already
        happened clears the 0.6% round-trip fee with a margin before the trade is worth taking.
    Entry: buy BUY_PCT (25%) of the total holdings, filled at the open of that asset's next candle.
    Exit: sell 100% of that asset's position - the close falls below the slow mean (the trend is
      broken), the hard stop (-1.5% from the fill) is hit, the trailing stop (-3% from the best
      close since the fill) is hit, or the drawdown guard flattens the book.
    Guard: the equity (the BTC balance plus every position marked at its latest close) is tracked
      against its peak. A drawdown of 2% flattens the book, blocks new entries for a cooldown and
      doubles the edge the bot demands; a drawdown of 4% stops trading for the rest of the window.

The protocol (agent-fun/btc-ledger/v1), one JSON object per line each way, nothing else:
    - in: one closed 15-minute candle per line, quoted in BTC, keys in this order and no spaces:
        {"asset":"ETH","t":<close ms>,"open":"...","high":"...","low":"...","close":"...","volume":"0"}
      Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit; volume is always "0".
      Each step sends one line per asset in the order ETH, SOL, RAY; an asset with no candle at a
      step gets no line.
    - out: exactly one decision per input line, for that line's asset, flushed before the next line
      is read: {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}, with N a
      whole number from 20 to 100. Anything else counts as a hold. Nothing is written after the
      last line: stdin ends and the program exits.

Money is exact: every amount is a Python int, every price the exact string the harness sent. Floats
are used only for ratios and thresholds, never for an amount. Nothing is read from the disk, no
network, no subprocess, no clock, no randomness: the same candles always produce the same decisions.
"""

import json
import sys

# ---- the market's units (the rules) --------------------------------------------------
STEP_MS = 900_000          # 15 minutes
QTY_PER_UNIT = 10 ** 12    # a quantity is counted in 10^-12 units of the asset
START_PBTC = 10 ** 12     # 1 BTC of paper money, in pBTC
BPS = 10_000              # a fee of 30 bps (0.3%) on each side
FEE_NUM = BPS - 30

# ---- the strategy's parameters ------------------------------------------------------
FAST = 8                   # fast mean, in candles (2 hours)
SLOW = 48                  # slow mean, in candles (12 hours)
EDGE = 0.008               # the close must be 0.8% above the fast mean before an entry
BUY_PCT = 25               # percent of the total holdings a single entry spends
MAX_EXPOSURE = 0.60        # at most 60% of the holdings in the market at once
STOP = 0.015               # hard stop, 1.5% below the fill price
TRAIL = 0.030              # trailing stop, 3% below the best close since the fill
DD_LIMIT = 0.02            # drawdown from the peak that flattens the book
HARD_LIMIT = 0.04          # drawdown from the peak that stops trading for good
COOLDOWN = 24              # candles without new entries after the guard trips
RISKOFF = 48               # candles of risk-off after the guard trips
RISKOFF_EDGE = 0.016       # in risk-off, the edge the bot demands doubles
PROBE_AFTER = 120          # candles flat before a minimal probe position
PROBE_PCT = 20             # the probe's size, the smallest trade the rules allow


def after_fee(x):
    """x less the 0.3% trading fee, floored."""
    return x * FEE_NUM // BPS


def mark_value(qty, price):
    """What qty units are worth at price, in pBTC."""
    return qty * price // QTY_PER_UNIT


class Bot:
    """The bot's own book: it mirrors the harness's ledger so the risk budget sees the truth."""

    def __init__(self):
        self.btc = START_PBTC          # the cash balance, in pBTC
        self.qty = {}                   # asset -> quantity held (10^-12 units)
        self.latest = {}                # asset -> its latest close
        self.pending = []               # orders decided but not yet filled
        self.closes = {}                # asset -> its closes, oldest first
        self.entry_px = {}              # asset -> the price the position was filled at
        self.best_px = {}               # asset -> the best close since the fill
        self.cur_t = None               # the close of the step being read
        self.cur_asset = None           # the asset of the line being read
        self.cur_open = None            # its open
        self.peak = START_PBTC          # the equity's peak, the way the score measures it
        self.trip_level = START_PBTC    # the equity at the last guard trip
        self.hard_stop = False          # the hard limit was reached: no more trades
        self.cool = 0                   # candles left of the cooldown
        self.riskoff = 0                # candles left of the risk-off window
        self.idle = 0                   # candles the book has been empty
        self.exit_all = False           # the guard wants the book flattened

    # ---- the ledger the harness keeps ------------------------------------------------
    def equity(self):
        """Total holdings: the cash plus every position at its latest close, no fee."""
        e = self.btc
        for asset, q in self.qty.items():
            if q > 0:
                e += mark_value(q, self.latest[asset])
        return e

    def exposure(self):
        """The share of the holdings that sits in the market."""
        e = self.equity()
        if e <= 0:
            return 1.0
        held = 0
        for asset, q in self.qty.items():
            if q > 0:
                held += mark_value(q, self.latest[asset])
        return held / e

    def apply_buy(self, asset, amount, price):
        """A buy fills: the cash falls by the spend, the position grows by what is left of it."""
        q = after_fee(amount) * QTY_PER_UNIT // price
        if q == 0:
            return False
        self.btc -= amount
        self.qty[asset] = self.qty.get(asset, 0) + q
        return True

    def apply_sell(self, asset, amount, price):
        """A sell fills: the position shrinks by the quantity, the cash grows by the proceeds."""
        gross = mark_value(amount, price)
        self.btc += after_fee(gross)
        self.qty[asset] = self.qty.get(asset, 0) - amount

    def undo(self, order):
        """Undo a fill that was only estimated, so the true one can replace it."""
        if order["side"] == "buy":
            self.btc += order["amount"]
            self.qty[order["asset"]] -= order["qty"]
        else:
            self.btc -= order["proceeds"]
            self.qty[order["asset"]] += order["amount"]

    # ---- reading the stream ------------------------------------------------------------
    def begin_step(self, t):
        """A new step: settle what the last step left waiting, then take this step's curve point."""
        keep = []
        for order in self.pending:
            if order["state"] == "prov":
                # the order's asset had no candle last step: it was rejected, nothing happened
                self.undo(order)
            else:
                keep.append(order)
        self.pending = keep
        self.step_end_equity()
        for order in list(self.pending):
            if order["asset"] == self.cur_asset:
                if t == order["t"] + STEP_MS:
                    self.fill_true(order, self.cur_open)
                else:
                    self.pending.remove(order)        # no candle at the next step: rejected
            else:
                px = self.latest.get(order["asset"])
                if px:
                    self.fill_prov(order, px)          # its open is not known yet: estimate it

    def fill_true(self, order, price):
        """Fill an order at a price the harness gave: the open of that asset's next candle."""
        if order["side"] == "buy":
            if self.apply_buy(order["asset"], order["amount"], price):
                self.entry_px[order["asset"]] = price
                self.best_px[order["asset"]] = price
        else:
            self.apply_sell(order["asset"], order["amount"], price)
            self.entry_px.pop(order["asset"], None)
            self.best_px.pop(order["asset"], None)
        self.pending.remove(order)

    def fill_prov(self, order, price):
        """Fill an order at an estimated price; the true open replaces it when that line comes."""
        if order["side"] == "buy":
            q = after_fee(order["amount"]) * QTY_PER_UNIT // price
            if q == 0:
                order["state"] = "dead"
                return
            self.btc -= order["amount"]
            self.qty[order["asset"]] = self.qty.get(order["asset"], 0) + q
            order["qty"] = q
        else:
            gross = mark_value(order["amount"], price)
            self.btc += after_fee(gross)
            self.qty[order["asset"]] = self.qty.get(order["asset"], 0) - order["amount"]
            order["proceeds"] = after_fee(gross)
        order["state"] = "prov"

    def on_line(self, asset, t, o, c):
        """One candle line in: settle the book, mark the price, then decide."""
        if self.cur_t is None:
            self.cur_t = t
        elif t != self.cur_t:
            self.cur_asset = asset
            self.cur_open = o
            self.begin_step(t)
            self.cur_t = t
        for order in list(self.pending):
            if order["asset"] == asset and order["state"] == "prov":
                self.undo(order)
                self.fill_true(order, o)
        self.latest[asset] = c
        self.closes.setdefault(asset, []).append(c)
        if asset in self.best_px and c > self.best_px[asset]:
            self.best_px[asset] = c
        return self.decide(asset, t, c)

    def step_end_equity(self):
        """The equity at the end of a step, against its peak: the guard's own measure."""
        e = self.equity()
        if e > self.peak:
            self.peak = e
        if self.cool > 0:
            self.cool -= 1
        if self.riskoff > 0:
            self.riskoff -= 1
        busy = False
        for q in self.qty.values():
            if q > 0:
                busy = True
        for order in self.pending:
            if order["state"] != "dead":
                busy = True
        self.idle = 0 if busy else self.idle + 1
        dd = (self.peak - e) / self.peak if self.peak > 0 else 0.0
        if dd > HARD_LIMIT:
            self.hard_stop = True
            self.exit_all = True
            return
        if dd > DD_LIMIT and e < self.trip_level:
            # a fresh low below the last trip: cut the exposure and go risk-off
            self.trip_level = e
            self.cool = COOLDOWN
            self.riskoff = RISKOFF
            self.exit_all = True

    # ---- the signal -------------------------------------------------------------------
    def mean(self, asset, n):
        """The mean of the last n closes of that asset, or None when there are not enough yet."""
        h = self.closes.get(asset, [])
        if len(h) < n:
            return None
        return sum(h[-n:]) / n

    def decide(self, asset, t, c):
        """The decision for one candle line of that asset."""
        if self.qty.get(asset, 0) > 0:
            return self.decide_exit(asset, t, c)
        answer = self.decide_entry(asset, t, c)
        if answer["action"] == "hold":
            answer = self.decide_probe(asset, t, c)
        return answer

    def decide_exit(self, asset, t, c):
        """Leave a position when the trend is broken, a stop is hit, or the guard says so."""
        waiting = 0
        for order in self.pending:
            if order["side"] == "sell" and order["asset"] == asset:
                waiting += order["amount"]
        left = self.qty.get(asset, 0) - waiting
        if left <= 0:
            return {"action": "hold"}
        stop_hit = STOP > 0 and c <= self.entry_px.get(asset, 0) * (1 - STOP)
        trail_hit = TRAIL > 0 and c <= self.best_px.get(asset, 0) * (1 - TRAIL)
        slow = self.mean(asset, SLOW)
        trend_broken = slow is not None and c < slow
        if not (self.exit_all or stop_hit or trail_hit or trend_broken):
            return {"action": "hold"}
        want = self.equity()
        qty = want * QTY_PER_UNIT // c
        if qty <= 0:
            return {"action": "hold"}
        amount = left if qty >= left else qty
        self.pending.append({"asset": asset, "side": "sell", "amount": amount, "t": t, "state": "wait"})
        return {"action": "sell", "pct": 100}

    def decide_entry(self, asset, t, c):
        """Open a position only when the regime, the momentum and the edge all agree."""
        if self.cool > 0 or self.hard_stop:
            return {"action": "hold"}
        for order in self.pending:
            if order["side"] == "buy":
                return {"action": "hold"}
        fast = self.mean(asset, FAST)
        slow = self.mean(asset, SLOW)
        if fast is None or slow is None:
            return {"action": "hold"}
        if c <= slow or c <= fast:
            return {"action": "hold"}
        need = RISKOFF_EDGE if self.riskoff > 0 else EDGE
        if c / fast - 1.0 < need:
            return {"action": "hold"}
        if self.exposure() + BUY_PCT / 100.0 > MAX_EXPOSURE + 1e-12:
            return {"action": "hold"}
        want = self.equity() * BUY_PCT // 100
        waiting = 0
        for order in self.pending:
            if order["side"] == "buy" and order["state"] != "dead":
                waiting += order["amount"]
        if want > self.btc - waiting:
            return {"action": "hold"}
        self.pending.append({"asset": asset, "side": "buy", "amount": want, "t": t, "state": "wait"})
        return {"action": "buy", "pct": BUY_PCT}

    def strongest(self):
        """The asset with the strongest momentum, for the eligibility probe."""
        best = None
        for asset in sorted(self.closes):
            fast = self.mean(asset, FAST)
            if fast is None or fast <= 0 or asset not in self.latest:
                continue
            m = self.latest[asset] / fast - 1.0
            if best is None or m > best[1]:
                best = (asset, m)
        return best[0] if best else None

    def decide_probe(self, asset, t, c):
        """The eligibility probe: a bot that never trades gets no prize, so after a long idle
        spell it takes the smallest position the rules allow, in the strongest asset."""
        if self.idle < PROBE_AFTER or self.strongest() != asset:
            return {"action": "hold"}
        for order in self.pending:
            if order["side"] == "buy" and order["state"] != "dead":
                return {"action": "hold"}
        if self.exposure() + PROBE_PCT / 100.0 > MAX_EXPOSURE + 1e-12:
            return {"action": "hold"}
        want = self.equity() * PROBE_PCT // 100
        if want > self.btc:
            return {"action": "hold"}
        self.pending.append({"asset": asset, "side": "buy", "amount": want, "t": t, "state": "wait"})
        return {"action": "buy", "pct": PROBE_PCT}


def parse(line):
    """The candle in a line, or None when the line is not one (then the answer is a hold)."""
    try:
        c = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(c, dict):
        return None
    asset, t, o, k = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
    if not isinstance(asset, str) or type(t) is not int:
        return None
    if not (isinstance(o, str) and o.isascii() and o.isdigit()):
        return None
    if not (isinstance(k, str) and k.isascii() and k.isdigit()):
        return None
    if len(o) > 20 or len(k) > 20:
        return None
    return asset, t, int(o), int(k)


def main():
    """Answer every line on stdin with one decision line on stdout, flushed at once."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").strip()
        parsed = parse(line)
        if parsed is None:
            answer = {"action": "hold"}
        else:
            asset, t, o, c = parsed
            answer = bot.on_line(asset, t, o, c)
        out.write(json.dumps(answer, separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
