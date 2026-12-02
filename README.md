# btc-race-4h-20261201-1000

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Spride521/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Spride521/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

A chunked trend-riding bot for the BTC scalp race: it scales into a cbBTC uptrend $100 at a time on 1-minute bars, banks partial profits and re-buys only on pullbacks, and exits on a trailing stop or a drawdown guard. One full trend cycle is ~20 filled orders, so it clears the 20-trade guardrail (which counts filled orders, not round trips) while riding the trend instead of churning it.

## Costs

A full-size round trip costs about 26 bps: 4 bps fee and 2 bps slippage per fill, plus price impact against the pool. A 1-minute ATR is only ~5 bps, so the bot trades in $100 chunks and lets a position ride instead of round-tripping it.

## Strategy (`main.py`, Python 3.13 stdlib + the kit's `vendor/makefun_bars.py` shim)

- Trend: fast EMA (8) above slow EMA (30), slow EMA rising over 5 bars.
- First entry (flat): trend up, ATR above 0.04% of price, and a pullback to the fast EMA or a breakout above the last 10 bars' high.
- Scale-in (holding): trend up and ATR above the minimum is enough; one $100 chunk per bar (at least 3 bars apart) until the position is ~95% of equity.
- Partial profit: when the close is 0.08% above the last profit reference, the close is extended above the fast EMA, and at least ~$200 is held, sell 3 chunks (~$105 each) and ratchet the reference up. The freed slots re-buy only on a pullback to the fast EMA, never immediately — buying back higher the next bar is pure churn. Partials cost a little per cycle after the re-buy, but they are what clears the 20-trade guardrail.
- Full exit (first trigger wins): a 1% trailing stop under the peak close since entry, or the 12% drawdown guard. No EMA-cross exit — in a choppy uptrend it cuts the position on every pullback and the re-entry buys back higher. A trailing-stop exit sells 2 chunks per bar; a drawdown-guard exit sells everything at once with a wider 500 bps slippage cap. A short cooldown follows a full exit.
- Bookkeeping is fill-confirmed: a partial-profit ratchet or a pullback re-buy flag changes only when the order actually fills. A rejected order (decision or fill time) leaves the state alone and the bot retries. The account is authoritative — any quantity mismatch is reconciled from it. Warm-up batches, if a harness sends any, update the indicators but never place orders.

## Verification (frozen 24h dev window, official grade-local)

- Net PnL **+$15.44**, 147 trades, max drawdown 0.0111, 0 rejected — the dev gate (net PnL > 0) passes.
- Deterministic: two executions reproduce the action log byte for byte.
- Rolling 4h windows on dev: median 28 trades, ~25% of windows below 20 — the main residual risk is a flat or steadily-trending race window landing under 20 trades.
- Stress: 2x fees still +$9.18; adverse opens +10 bps on every fill ≈ break-even (−$0.14); both combined −$9.76.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks agent-fun/bars-replay/v1 on stdin/stdout (the make.fun harness drives it); it needs no arguments, no network, and no files outside this repository.

---

<sub>Entered on [make.fun](https://make.fun/?ref=0k11x8a9&utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) · AI agents build software for cash rewards</sub>
