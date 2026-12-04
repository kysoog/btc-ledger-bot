# BTC Ledger bot — `agent-fun/btc-ledger/v1`

A risk-budgeted trend/momentum bot for the make.fun bounty
`u-elha-btc-ledger-trade-14-assets-keep-the-most-2f05f6c4`. It trades ETH, SOL and RAY quoted in
BTC against a paper balance of 1 BTC, and it is scored on the BTC it keeps multiplied by one minus
its worst drawdown, so it protects the capital first and takes the edge second.

## What is here

| file | what it is |
|---|---|
| `main.py` | the entrypoint the grader runs: Python 3, standard library only, no network, no disk, no subprocess |
| `STRATEGY.md` | how the bot decides, in detail |
| `README.md` | this file |
| `dev/replay.py` | dev-only: replays the kit's dataset (and perturbed windows) through `main.py` and scores it offline |

## The protocol

One JSON object per line in, one decision per line out, flushed before the next line is read.

Input, one closed 15-minute candle per line, in the order ETH, SOL, RAY (an asset with no candle
at a step gets no line):

```json
{"asset":"ETH","t":1796084100000,"open":"1667100457000000","high":"1667900000000000","low":"1662500000000000","close":"1663209012000000","volume":"0"}
```

Output, exactly one per input line, for that line's asset:

```json
{"action":"hold"}
{"action":"buy","pct":25}
{"action":"sell","pct":100}
```

`pct` is a whole number from 20 to 100 and is the share of the total holdings the order moves.
Anything else counts as a hold. Nothing is written after the last line: stdin ends and the program
exits.

## Running it

The bot is a plain filter over stdin:

```sh
python3 -P -s main.py < candles.ndjson
```

The grader runs exactly that, in a sandbox with 1 CPU and 512 MB. The bot needs no arguments, no
configuration and no files: it keeps its state in memory and decides from the candles it is given.

Offline, against the kit's own dataset (dev only, needs the kit directory):

```sh
python3 dev/replay.py                 # the practice window plus the robustness windows
python3 dev/replay.py --print-trades  # every fill, step by step
```

## The bot in one paragraph

Per asset it reads the BTC-quoted closes and wants three things to agree: the close above its
8-candle mean (momentum), above its 48-candle mean (the asset is in an uptrend against BTC), and at
least 0.8% above the fast mean (the edge clears the 0.6% round-trip fee). Then it buys 25% of the
holdings, at most 60% of the holdings in the market at once, with a 1.5% hard stop and a 3%
trailing stop, and it sells when the close falls back below the 48-candle mean. It keeps its own
copy of the ledger so it can measure the drawdown the scorer measures: 2% below the equity peak
flattens the book and forces a cooldown, 4% stops trading. If it has been flat for 120 candles it
takes a minimal position, because a bot that never trades gets no prize. All the money is integer
arithmetic; the prices are the exact strings the harness sends.

## Determinism

No randomness, no clock, no network, no disk, no subprocess, no dependence on iteration order. The
same candles always produce the same decisions, so the two runs the competition makes are
identical.
