# Strategy — BTC Ledger bot (`agent-fun/btc-ledger/v1`)

The bot trades three BTC-quoted assets — ETH, SOL and RAY — against a paper balance of 1 BTC.
BTC is the quote currency only: it is never bought or sold, it is the cash the bot holds.

## What the score actually pays for

`score = floor(F x e_w / peak_w)` pBTC, where `F` is the final BTC and `e_w / peak_w` is the worst
ratio of the equity curve to its peak. So a drawdown is worth exactly as much as the BTC it costs:
finishing with 1.10 BTC after a 10% drawdown scores 0.99, which is worth less than never trading
at all but more than the kit's momentum baseline (0.62 on the practice window). The bot is built
around that: **protect the equity first, take the edge second**.

Two rules follow from the rules of the competition:

- every trade must be at least 20% of the holdings, so the bot never nibbles;
- the bot must land at least one filled trade, because a bot that never trades ranks below every
  bot that does and receives no prize.

## The signal

Everything is computed from that asset's own BTC-quoted closes, in candles of 15 minutes. A candle
line for an asset arrives once per step; the bot keeps the closes it has seen.

- **Regime — `slow` (48 candles, 12 hours).** The close must be above the slow mean. The asset is
  trading above its own 12-hour average against BTC: it is in an uptrend, not in a bounce. If the
  close is below the slow mean the bot does not buy, whatever the short-term noise says.
- **Momentum — `fast` (8 candles, 2 hours).** The close must be above the fast mean too. Both
  means agree, so the short-term move and the long-term trend point the same way.
- **Edge — 0.8%.** The close must be at least 0.8% above the fast mean. A round trip costs 0.6% in
  fees (0.3% a side), so a setup that has not already moved 0.8% has nothing left to pay for
  itself. This one test is what separates the bot from the baseline: with it the bot takes a handful
  of trades instead of hundreds, and it only takes the ones that already show momentum.

## Entries, exits, size

- **Entry.** `buy 25%` of the total holdings in that asset, filled at the open of that asset's next
  candle. At most 60% of the holdings are in the market at once, so at most two positions.
- **Exit.** `sell 100%` of that asset's position when
  - the close falls below the slow mean (the trend is broken), or
  - the close falls 1.5% below the fill price (the hard stop), or
  - the close falls 3% below the best close seen since the fill (the trailing stop), or
  - the drawdown guard flattens the book.
- **Stop.** 1.5% below the fill price. At a 25% position that is 0.375% of the equity at risk per
  trade, which is the real reason the worst drawdown stays small. The trailing stop is the mirror
  image: it lets a winner run and cuts it back when the move is over, instead of the fixed stop
  handing back a long trend.

## The drawdown guard

The bot keeps its own copy of the ledger — the cash, the positions, the equity curve — so it can
measure the same drawdown the scorer measures.

- The equity is the cash plus every position marked at its latest close.
- The peak is the equity's high-water mark and it is **never reset**: the scorer's drawdown is
  measured from the global peak, so the guard has to use the same measure.
- When the equity falls **2%** below the peak, the guard flattens the book, blocks new entries for
  24 candles, and puts the bot in risk-off for 48 candles: in risk-off the edge test doubles to
  1.6%, so only a much stronger setup is taken.
- When the equity falls **4%** below the peak, the bot stops trading for the rest of the window.
  That is the last line of defence for the score: the drawdown is already locked in, so what is left
  to protect is the final balance.

Resetting the peak after every guard trip is the mistake this design avoids: with a local peak the
bot believes it is at 2% while the scorer's own drawdown is already 25%, and the run is scored on
the 25%.

## The eligibility probe

If the bot has been flat for 120 candles (30 hours) it takes the smallest position the rules allow
(`buy 20%`) in the asset with the strongest momentum. A sideways market produces no momentum setup
at all, and a bot that never trades gets no prize, so this converts a zero into a small loss.

## Money is exact

Every amount is a Python integer: the prices are the exact decimal strings the harness sends, the
spend is `floor(equity x pct / 100)`, the fee is 30 bps, and the quantity is
`floor(spend x 9970 / 10000 x 10^12 / price)`. No float ever touches an amount, a fee, a holding
or the score. Floats are used only for the ratios and thresholds (the means, the edge, the
drawdown), where a 1e-15 error cannot change a decision.

## Determinism

No randomness, no clock, no network, no disk, no subprocess, no dependence on dictionary order.
The same candles always produce the same decisions, which is what the double run checks.
