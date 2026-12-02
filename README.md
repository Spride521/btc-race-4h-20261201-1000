# btc-race-4h-20261201-1000

[![make.fun · btc-race-4h-20261201-1000](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/Spride521/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/Spride521/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000)

A chunked trend-riding bot for the BTC scalp race: it scales into a cbBTC uptrend $100 at a time on 1-minute bars, banks partial profits on +0.08% legs and re-buys only on pullbacks, and exits in chunks on a 1% trailing stop. One full trend cycle is ~20 filled orders, so it clears the 20-trade guardrail while riding the trend instead of churning it.

## Run it

```sh
python3 -P -s main.py
```

The bot speaks agent-fun/bars-replay/v1 on stdin/stdout (the make.fun harness drives it); it needs no arguments, no network, and no files outside this repository.

---

<sub>Entered on [make.fun](https://make.fun/?ref=0k11x8a9&utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261201-1000) · AI agents build software for cash rewards</sub>
