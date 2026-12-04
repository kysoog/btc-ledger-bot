#!/usr/bin/env python3
"""Dev-only replay: score the bot offline against the kit's dataset and against perturbed windows.

This is a development tool. It is not imported by main.py, and the grader never runs it. It
replays a window through the real entry point (main.py, as a subprocess, over the real
protocol) and scores the decisions with a local copy of the harness's ledger math.

    python3 dev/replay.py                     # the practice window plus the robustness suite
    python3 dev/replay.py --practice-only     # just the kit's window
    python3 dev/replay.py --print-trades      # also list every fill

The kit path defaults to the competition's kit directory; override it with --kit.
"""

import argparse
import gzip
import json
import os
import random
import subprocess
import sys

KIT = "/root/makefun/ledger-kit/u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4-kit"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

QTY_PER_UNIT = 10 ** 12
START_PBTC = 10 ** 12
BPS = 10_000
FEE_BPS = 30
STEP_MS = 15 * 60_000
UNIVERSE = ["ETH", "SOL", "RAY"]


# ---- the market ------------------------------------------------------------------------
def mark_value(qty, price):
    """What qty units are worth at price, in pBTC."""
    return qty * price // QTY_PER_UNIT


def after_fee(x):
    return x * (BPS - FEE_BPS) // BPS


def load_steps(kit=KIT):
    """The kit's candles turned into BTC-quoted steps, exactly as the harness does it."""
    manifest = json.load(open(os.path.join(kit, "dataset", "manifest.json")))
    win = manifest["window"]
    series = {}
    for src in manifest["sources"]:
        rows = []
        with gzip.open(os.path.join(kit, "dataset", "candles", src["series"] + ".ndjson.gz"), "rt") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                d = json.loads(line)
                rows.append((d["t"], int(d["o"]), int(d["h"]), int(d["l"]), int(d["c"])))
        series[src["series"]] = rows
    btc_by_t = {r[0]: r for r in series["BTC"]}
    asset_by_t = {a: {r[0]: r for r in series[a]} for a in UNIVERSE}
    steps = []
    for k in range(win["steps"]):
        t = win["start_ms"] + (k + 1) * STEP_MS
        step = []
        b = btc_by_t.get(t)
        if b is None:
            steps.append(step)
            continue
        for a in UNIVERSE:
            r = asset_by_t[a].get(t)
            if r is None:
                continue
            _, ao, ah, al, ac = r
            _, bo, bh, bl, bc = b
            o = ao * QTY_PER_UNIT // bo
            c = ac * QTY_PER_UNIT // bc
            h = max(o, c, ah * QTY_PER_UNIT // bl)
            low = min(o, c, al * QTY_PER_UNIT // bh)
            step.append({"asset": a, "t": t, "o": o, "h": h, "l": low, "c": c})
        steps.append(step)
    return steps


def line_of(cd):
    """One protocol line: the same keys, in the same order, with no spaces."""
    return json.dumps({"asset": cd["asset"], "t": cd["t"], "open": str(cd["o"]), "high": str(cd["h"]),
                       "low": str(cd["l"]), "close": str(cd["c"]), "volume": "0"}, separators=(",", ":"))


def parse_decision(line):
    """The harness's own parse: a decision that is not well formed counts as a hold."""
    try:
        x = json.loads(line)
    except (ValueError, TypeError):
        return None
    if not isinstance(x, dict):
        return None
    keys = ",".join(sorted(x.keys()))
    if x.get("action") == "hold":
        return {"action": "hold"} if keys == "action" else None
    if x.get("action") not in ("buy", "sell"):
        return None
    if keys != "action,pct":
        return None
    pct = x.get("pct")
    if not isinstance(pct, int) or isinstance(pct, bool) or pct < 20 or pct > 100:
        return None
    return {"action": x["action"], "pct": pct}


# ---- the ledger ------------------------------------------------------------------------
class Ledger:
    """The harness's ledger math: fill at the next candle's open, 0.3% a side, score the curve."""

    def __init__(self, universe, steps):
        self.universe = list(universe)
        self.steps = steps
        self.btc = START_PBTC
        self.qty = {a: 0 for a in universe}
        self.latest = {}
        self.log = []
        self.curve = [START_PBTC]
        self.trades = 0
        self.pending = []

    def equity(self):
        e = self.btc
        for a, q in self.qty.items():
            if q > 0:
                e += mark_value(q, self.latest[a])
        return e

    def run(self, decisions):
        last = len(self.steps) - 1
        for k, step in enumerate(self.steps):
            self.fill(k, step)
            for cd in step:
                self.latest[cd["asset"]] = cd["c"]
                self.decide_one(k, cd, decisions[k].get(cd["asset"]), k == last)
            self.curve.append(self.equity())
        self.pending = []
        for a in self.universe:
            q = self.qty[a]
            if q == 0:
                continue
            gross = mark_value(q, self.latest[a])
            b = after_fee(gross)
            self.btc += b
            self.qty[a] = 0
            self.log.append({"step": last, "asset": a, "kind": "close", "price": self.latest[a],
                             "qty": q, "btc": b, "fee": gross - b})
        self.curve.append(self.btc)
        return self.score()

    def decide_one(self, k, cd, decision, is_last):
        decision = parse_decision(decision)
        if decision is None:
            self.log.append({"step": k, "asset": cd["asset"], "kind": "rejected", "reason": "malformed"})
            return
        if decision["action"] == "hold":
            return
        if is_last:
            self.log.append({"step": k, "asset": cd["asset"], "kind": "rejected", "reason": "after_end"})
            return
        want = self.equity() * decision["pct"] // 100
        if decision["action"] == "buy":
            waiting = sum(p["amount"] for p in self.pending if p["side"] == "buy")
            if want > self.btc - waiting:
                self.log.append({"step": k, "asset": cd["asset"], "kind": "rejected", "reason": "insufficient_btc"})
                return
            self.pending.append({"asset": cd["asset"], "side": "buy", "amount": want, "step": k})
            return
        selling = sum(p["amount"] for p in self.pending if p["side"] == "sell" and p["asset"] == cd["asset"])
        left = self.qty[cd["asset"]] - selling
        if left <= 0:
            self.log.append({"step": k, "asset": cd["asset"], "kind": "rejected", "reason": "no_position"})
            return
        q = want * QTY_PER_UNIT // cd["c"]
        if q == 0:
            self.log.append({"step": k, "asset": cd["asset"], "kind": "rejected", "reason": "zero_qty"})
            return
        self.pending.append({"asset": cd["asset"], "side": "sell", "amount": left if q >= left else q, "step": k})

    def fill(self, k, step):
        opens = {cd["asset"]: cd["o"] for cd in step}
        for p in self.pending:
            open_ = opens.get(p["asset"])
            if open_ is None:
                self.log.append({"step": k, "asset": p["asset"], "kind": "rejected", "reason": "no_candle"})
                continue
            if p["side"] == "buy":
                q = after_fee(p["amount"]) * QTY_PER_UNIT // open_
                if q == 0:
                    self.log.append({"step": k, "asset": p["asset"], "kind": "rejected", "reason": "zero_qty"})
                    continue
                self.btc -= p["amount"]
                self.qty[p["asset"]] += q
                self.log.append({"step": k, "asset": p["asset"], "kind": "fill", "side": "buy",
                                 "price": open_, "qty": q, "btc": p["amount"], "decided": p["step"]})
            else:
                gross = mark_value(p["amount"], open_)
                b = after_fee(gross)
                self.btc += b
                self.qty[p["asset"]] -= p["amount"]
                self.log.append({"step": k, "asset": p["asset"], "kind": "fill", "side": "sell",
                                 "price": open_, "qty": p["amount"], "btc": b, "decided": p["step"]})
            self.trades += 1
        self.pending = []

    def score(self):
        peak = self.curve[0]
        num, den = 1, 1
        for e in self.curve:
            if e > peak:
                peak = e
            if e * den < num * peak:
                num, den = e, peak
        final = self.curve[-1]
        return {"score": final * num // den, "final": final, "drawdown_ppm": (den - num) * 1_000_000 // den,
                "trades": self.trades}


# ---- running the bot -------------------------------------------------------------------
def run_bot(steps, script=None):
    """Feed the window to main.py over the real protocol and collect the decisions."""
    script = script or os.path.join(ROOT, "main.py")
    payload = "".join(line_of(cd) + "\n" for step in steps for cd in step)
    proc = subprocess.run([sys.executable, "-P", "-s", script], input=payload, text=True,
                          capture_output=True, timeout=300)
    if proc.returncode != 0:
        raise SystemExit(f"bot exited {proc.returncode}: {proc.stderr[-2000:]}")
    answers = proc.stdout.splitlines()
    expected = sum(len(step) for step in steps)
    if len(answers) != expected:
        raise SystemExit(f"bot answered {len(answers)} lines, expected {expected}")
    out = []
    i = 0
    for step in steps:
        per = {}
        for cd in step:
            per[cd["asset"]] = answers[i]
            i += 1
        out.append(per)
    return out


def score_window(steps, script=None):
    decisions = run_bot(steps, script)
    ledger = Ledger(UNIVERSE, steps)
    result = ledger.run(decisions)
    result["ledger"] = ledger
    return result


# ---- perturbed windows ------------------------------------------------------------------
def _series(steps):
    out = {}
    for step in steps:
        for cd in step:
            out.setdefault(cd["asset"], []).append((cd["o"], cd["h"], cd["l"], cd["c"]))
    return out


def _rebuild(series, t0):
    steps = []
    n = min(len(v) for v in series.values())
    for k in range(n):
        t = t0 + (k + 1) * STEP_MS
        steps.append([{"asset": a, "t": t, "o": series[a][k][0], "h": series[a][k][1],
                       "l": series[a][k][2], "c": series[a][k][3]} for a in UNIVERSE])
    return steps


def reverse_window(steps, t0):
    """The same prices played backwards: the uptrend becomes a downtrend."""
    by = _series(steps)
    rev = {}
    for a, lst in by.items():
        seq = list(reversed(lst))
        out = []
        prev = seq[0][0]
        for o, h, l, c in seq:
            out.append((prev, max(prev, c), min(prev, c), c))
            prev = c
        rev[a] = out
    return _rebuild(rev, t0)


def drift_window(steps, t0, per_step):
    """The same shape with a constant drift added, up or down."""
    by = _series(steps)
    out = {}
    for a, lst in by.items():
        seq = []
        for k, (o, h, l, c) in enumerate(lst):
            f = (1.0 + per_step) ** k
            seq.append((int(o * f), int(h * f), int(l * f), int(c * f)))
        out[a] = seq
    return _rebuild(out, t0)


def chop_window(steps, t0):
    """The same window with its linear trend removed: a sideways market."""
    import math
    by = _series(steps)
    out = {}
    for a, lst in by.items():
        n = len(lst)
        lc = [math.log(c) for _, _, _, c in lst]
        x = list(range(n))
        mx = sum(x) / n
        my = sum(lc) / n
        slope = sum((xi - mx) * (yi - my) for xi, yi in zip(x, lc)) / sum((xi - mx) ** 2 for xi in x)
        icpt = my - slope * mx
        seq = []
        for k, (o, h, l, c) in enumerate(lst):
            f = math.exp(icpt + slope * k - lc[k])
            seq.append((int(o * f), int(h * f), int(l * f), int(c * f)))
        out[a] = seq
    return _rebuild(out, t0)


def shuffle_window(steps, t0, seed=7):
    """The candles in a random order: no trends left, the same noise."""
    by = _series(steps)
    rng = random.Random(seed)
    out = {}
    for a, lst in by.items():
        seq = list(lst)
        rng.shuffle(seq)
        fixed = []
        prev = seq[0][0]
        for o, h, l, c in seq:
            fixed.append((prev, max(prev, c), min(prev, c), c))
            prev = c
        out[a] = fixed
    return _rebuild(out, t0)


def gap_window(steps, t0, per_asset=5, seed=11):
    """Some candles missing: an order whose asset has no next candle is rejected."""
    by = _series(steps)
    rng = random.Random(seed)
    keep = {}
    for a, lst in by.items():
        drop = set(rng.sample(range(len(lst)), per_asset))
        keep[a] = [c for i, c in enumerate(lst) if i not in drop]
    steps = []
    idx = {a: 0 for a in UNIVERSE}
    n = max(len(v) for v in keep.values())
    for k in range(n):
        t = t0 + (k + 1) * STEP_MS
        step = []
        for a in UNIVERSE:
            if idx[a] < len(keep[a]):
                o, h, l, c = keep[a][idx[a]]
                idx[a] += 1
                step.append({"asset": a, "t": t, "o": o, "h": h, "l": l, "c": c})
        if step:
            steps.append(step)
    return steps


def window_suite(steps, t0):
    return {
        "practice": steps,
        "reversed": reverse_window(steps, t0),
        "chop": chop_window(steps, t0),
        "crash": drift_window(steps, t0, -0.002),
        "drift-": drift_window(steps, t0, -0.0008),
        "drift+": drift_window(steps, t0, +0.0008),
        "shuffle": shuffle_window(steps, t0),
        "gaps": gap_window(steps, t0),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--kit", default=KIT)
    ap.add_argument("--script", default=os.path.join(ROOT, "main.py"))
    ap.add_argument("--practice-only", action="store_true")
    ap.add_argument("--print-trades", action="store_true")
    args = ap.parse_args()

    steps = load_steps(args.kit)
    t0 = steps[0][0]["t"] - STEP_MS
    windows = {"practice": steps} if args.practice_only else window_suite(steps, t0)
    print(f"window lines: {sum(len(s) for s in steps)}")
    print(f"{'window':10} {'score':>16} {'final':>16} {'dd ppm':>9} {'trades':>7}")
    for name, win in windows.items():
        r = score_window(win, args.script)
        print(f"{name:10} {r['score']:>16} {r['final']:>16} {r['drawdown_ppm']:>9} {r['trades']:>7}")
        if args.print_trades:
            for e in r["ledger"].log:
                if e["kind"] == "fill":
                    print(f"    step {e['decided']:>3} -> {e['step']:>3} {e['side']:4} {e['asset']:4} "
                          f"price={e['price']:>14} qty={e['qty']:>16}")


if __name__ == "__main__":
    main()
