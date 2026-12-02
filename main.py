"""BTC scalp bot for make.fun btc-race-4h-20261201-1000 (v3: chunked trend rider).

Trend-following on 1-minute cbBTC bars (agent-fun/bars-replay/v1), sized in
$100 chunks so one full trend cycle is ~20 filled orders (the guardrail
counts filled orders, not round trips) while the position rides the trend.

Why chunked: 1-minute ATR is only ~5 bps while a round trip costs ~15 bps,
so frequent full-size round trips cannot clear costs. Instead the bot scales
into a trend $100 at a time, banks partial profits on +0.1% legs and re-buys,
and exits in chunks on a trailing stop or a fast/slow EMA cross down.
Splitting across bars also pays less price impact than one full-size order,
because every bar's pool starts again from its own open depth.

Strategy (parameters in DEFAULT_PARAMS):
- Trend: fast EMA above slow EMA, slow EMA rising over `slow_rise` bars.
- First entry (flat): trend up, ATR above `vol_min`, and a pullback to the
  fast EMA or a breakout above the last `breakout_n` bars' high.
- Scale-in (holding): trend up and ATR above `vol_min` is enough; buy one
  $100 chunk per bar until the position is ~95% of equity.
- Partial profit: when the close is `partial_gain` above the last profit
  reference and at least ~$200 is held, sell two chunks and ratchet the
  reference up; the freed slots re-buy only on a pullback to the fast EMA,
  never immediately (buying back higher the next bar is pure churn).
- Full exit (first trigger wins): a trailing stop (`trail_pct` under the
  peak close since entry) or the drawdown guard. No EMA-cross exit: in a
  choppy uptrend it cuts the position on every pullback and the re-entry
  buys back higher. Exits sell two chunks per bar until flat. A short
  cooldown follows.
- Drawdown guard: equity 10-15% under its peak halts new entries and
  flattens the position; the peak re-bases once flat.
- Deterministic: no clock, no network, no randomness; every decision is a
  pure function of the bars seen so far.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
PRICE_SCALE = 5  # bar prices are integers of 1e-5 USDC
QUOTE_SCALE = 6  # quote amounts are integers of 1e-6 USDC (micro-USDC)
QTY_SCALE = 8    # cbBTC quantity is integers of 1e-8 cbBTC
CHUNK_BUY_RAW = 100_000_000  # $100 buy chunk, in micro-USDC
SELL_CHUNK_TARGET_RAW = 105_000_000  # $105 of position value per sell chunk

DEFAULT_PARAMS = dict(
    fast=8,             # fast EMA length (bars)
    slow=30,            # slow EMA length (bars); slow >= 2 * fast
    slow_rise=5,        # slow EMA must be higher than this many bars ago
    pullback=4,         # pullback window (bars)
    pullback_tol=0.001,  # how near the fast EMA a pullback low must come
    breakout_n=10,      # breakout looks back this many bars' highs
    scale_in_gap=3,     # minimum bars between scale-in buys
    atr_n=14,           # ATR window (bars)
    vol_min=0.0004,     # minimum ATR as a fraction of price to trade
    partial_gain=0.0008,  # close gain vs profit reference for a partial sale
    partial_chunks=3,   # chunks sold per partial-profit event
    trail_pct=0.010,    # trailing stop under the peak close since entry
    exit_chunks_per_bar=2,  # chunks sold per bar while exiting
    cooldown=3,         # bars to wait after a full exit before re-entering
    dd_guard=0.12,      # equity drawdown from peak that halts trading
    max_slippage_bps=150,  # max fill move from the latest close, in bps
)


class Strategy:
    """One bot instance; holds indicator state and position bookkeeping."""

    def __init__(self, params=None):
        self.p = dict(DEFAULT_PARAMS)
        if params:
            self.p.update(params)
        # Per-bar history (floats, USDC).
        self.opens = []
        self.highs = []
        self.lows = []
        self.closes = []
        self.fast_ema = []
        self.slow_ema = []
        self.atr = []
        self.trs = []
        self.prev_close = None
        # Position bookkeeping, learned from fills.
        self.qty = 0            # held quantity, raw asset units
        self.avg_entry = None   # volume-weighted fill price (USDC)
        self.peak_close = None  # highest close since the position opened
        self.profit_ref = None  # close level the next partial sale needs
        self.last_buy_seq = -10 ** 9
        self.last_buy_close = None  # fill price of the most recent buy
        self.exiting = False
        self.only_pullback = False  # after a partial sale, re-buy only on a dip
        self.cooldown_until = -1
        self.peak_equity = None
        self.pending_buys = {}  # client_id -> True
        self.pending_sells = {}  # client_id -> qty

    # -- indicators -----------------------------------------------------
    def _update_indicators(self, o, h, l, c):
        p = self.p
        self.opens.append(o)
        self.highs.append(h)
        self.lows.append(l)
        self.closes.append(c)
        if not self.fast_ema:
            self.fast_ema.append(c)
            self.slow_ema.append(c)
        else:
            af = 2.0 / (p["fast"] + 1)
            aslow = 2.0 / (p["slow"] + 1)
            self.fast_ema.append(self.fast_ema[-1] + af * (c - self.fast_ema[-1]))
            self.slow_ema.append(self.slow_ema[-1] + aslow * (c - self.slow_ema[-1]))
        if self.prev_close is None:
            tr = h - l
        else:
            tr = max(h - l, abs(h - self.prev_close), abs(l - self.prev_close))
        self.trs.append(tr)
        window = self.trs[-p["atr_n"]:]
        self.atr.append(sum(window) / len(window))
        self.prev_close = c

    # -- fills ----------------------------------------------------------
    def _process_fills(self, state, batch):
        for fill in batch.get("fills", []):
            cid = fill.get("client_id", "")
            if fill.get("status") != "filled":
                self.pending_buys.pop(cid, None)
                self.pending_sells.pop(cid, None)
                continue
            price = int(fill["price"]) / 10 ** PRICE_SCALE
            if fill.get("side") == "buy" and cid in self.pending_buys:
                self.pending_buys.pop(cid, None)
                q = int(fill["qty"])
                if self.qty == 0:
                    self.avg_entry = price
                    self.peak_close = self.closes[-1] if self.closes else price
                    self.profit_ref = price
                else:
                    self.avg_entry = (self.avg_entry * self.qty + price * q) / (self.qty + q)
                self.qty += q
                self.last_buy_seq = batch["seq"]
                self.last_buy_close = price
            elif fill.get("side") == "sell" and cid in self.pending_sells:
                self.pending_sells.pop(cid, None)
                self.qty -= int(fill["qty"])
                if self.qty <= 0:
                    self.qty = 0
                    self.avg_entry = None
                    self.peak_close = None
                    self.profit_ref = None
                    self.exiting = False
                    self.only_pullback = False
                    self.cooldown_until = batch["seq"] + self.p["cooldown"]

    def _resync_position(self, state):
        # Safety net: if the account shows a position my fill tracking missed,
        # re-derive it from the account (cost-implied entry price).
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        if held_qty > 0 and self.qty == 0:
            self.qty = held_qty
            cost = held.cost
            self.avg_entry = (cost * 0.9996 * 10 ** (QTY_SCALE + PRICE_SCALE)
                              / (held_qty * 10 ** QUOTE_SCALE)) / 10 ** PRICE_SCALE
            self.peak_close = self.closes[-1]
            self.profit_ref = self.avg_entry
        elif held_qty == 0 and self.qty != 0:
            self.qty = 0
            self.avg_entry = None
            self.peak_close = None
            self.profit_ref = None
            self.exiting = False
            self.only_pullback = False

    # -- helpers --------------------------------------------------------
    def _value_raw(self, qty):
        # What `qty` raw asset units are worth at the latest close, micro-USDC.
        if qty <= 0 or not self.closes:
            return 0
        close_raw = int(round(self.closes[-1] * 10 ** PRICE_SCALE))
        return qty * close_raw * 10 ** QUOTE_SCALE // 10 ** (QTY_SCALE + PRICE_SCALE)

    def _sell_chunk_qty(self, qty_available):
        # Quantity worth ~$105 at the latest close, capped at qty_available.
        if qty_available <= 0 or not self.closes:
            return 0
        close_raw = int(round(self.closes[-1] * 10 ** PRICE_SCALE))
        qty = (SELL_CHUNK_TARGET_RAW * 10 ** (QTY_SCALE + PRICE_SCALE)
               // (close_raw * 10 ** QUOTE_SCALE))
        return max(0, min(qty, qty_available))

    def _sell_orders(self, state, n_chunks):
        # Up to n_chunks sell orders of ~$105 each (the last empties the rest
        # if it is smaller). Returns the orders; fills decrement self.qty.
        orders = []
        remaining = self.qty
        for _ in range(n_chunks):
            if remaining <= 0:
                break
            q = self._sell_chunk_qty(remaining)
            if q <= 0:
                break
            cid = state.client_id()
            self.pending_sells[cid] = q
            orders.append({"side": "sell", "symbol": SYMBOL, "qty": q,
                           "max_slippage_bps": self.p["max_slippage_bps"],
                           "client_id": cid})
            remaining -= q
        return orders

    def _trend_up(self):
        p = self.p
        if len(self.closes) < p["slow"] + p["slow_rise"] + 1:
            return False
        return (self.fast_ema[-1] > self.slow_ema[-1]
                and self.slow_ema[-1] > self.slow_ema[-1 - p["slow_rise"]])

    # -- decisions ------------------------------------------------------
    def on_batch(self, state, batch):
        p = self.p
        if state.warming_up:
            return []
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        if bars:
            bar = bars[0]
            scale = 10 ** PRICE_SCALE
            self._update_indicators(int(bar["o"]) / scale, int(bar["h"]) / scale,
                                    int(bar["l"]) / scale, int(bar["c"]) / scale)
        self._process_fills(state, batch)
        self._resync_position(state)

        if self.qty > 0 and self.closes:
            if self.peak_close is None or self.closes[-1] > self.peak_close:
                self.peak_close = self.closes[-1]

        # Drawdown guard on marked equity.
        if self.peak_equity is None or state.equity > self.peak_equity:
            self.peak_equity = state.equity
        dd = (self.peak_equity - state.equity) / self.peak_equity if self.peak_equity else 0.0
        guard_hit = dd >= p["dd_guard"]
        if guard_hit and self.qty == 0:
            # Re-base the peak so the guard cannot block trading forever.
            self.peak_equity = state.equity
            guard_hit = False

        close = self.closes[-1] if self.closes else None
        trend_up = self._trend_up()

        if self.qty > 0:
            # --- full exit: trailing stop or drawdown guard only --------
            # No EMA-cross exit: in a choppy uptrend it cuts the position on
            # every pullback and the re-entry buys back higher.
            trail_hit = (close is not None and self.peak_close is not None
                         and close < self.peak_close * (1.0 - p["trail_pct"]))
            if self.exiting or guard_hit or trail_hit:
                self.exiting = True
                return self._sell_orders(state, p["exit_chunks_per_bar"])
            # --- partial profit: sell into strength, re-buy the dip -------
            # Only when extended above the fast EMA, so a pullback is likely
            # to offer a cheaper re-buy; selling into a grind and buying back
            # higher the next bar is pure churn.
            pos_value = self._value_raw(self.qty)
            if (self.avg_entry is not None and self.profit_ref is not None
                    and close is not None and pos_value >= 2 * CHUNK_BUY_RAW
                    and close >= self.profit_ref * (1.0 + p["partial_gain"])
                    and close > self.fast_ema[-1] * 1.002):
                orders = self._sell_orders(state, p["partial_chunks"])
                if orders:
                    self.profit_ref = close
                    self.only_pullback = True
                return orders
            # --- scale-in: only on a signal, never every bar -------------
            if (trend_up and close is not None
                    and self.atr[-1] / close >= p["vol_min"]
                    and batch["seq"] - self.last_buy_seq >= p["scale_in_gap"]
                    and self._value_raw(self.qty) < int(state.equity * 0.95)
                    and state.cash >= CHUNK_BUY_RAW):
                pullback = (min(self.lows[-p["pullback"]:])
                            <= self.fast_ema[-1] * (1.0 + p["pullback_tol"])
                            and close > self.fast_ema[-1])
                breakout = close > max(self.highs[-p["breakout_n"] - 1:-1])
                pyramid = (self.last_buy_close is not None
                           and close > self.last_buy_close)
                if pullback or (not self.only_pullback and (breakout or pyramid)):
                    if pullback:
                        self.only_pullback = False
                    cid = state.client_id()
                    self.pending_buys[cid] = True
                    return [{"side": "buy", "symbol": SYMBOL,
                             "notional_quote_units": CHUNK_BUY_RAW,
                             "max_slippage_bps": p["max_slippage_bps"],
                             "client_id": cid}]
            return []

        # --- first entry (flat) ---------------------------------------
        if guard_hit or batch["seq"] < self.cooldown_until or close is None:
            return []
        if not trend_up:
            return []
        if self.atr[-1] / close < p["vol_min"]:
            return []
        pullback = (min(self.lows[-p["pullback"]:]) <= self.fast_ema[-1] * (1.0 + p["pullback_tol"])
                    and close > self.fast_ema[-1])
        breakout = close > max(self.highs[-p["breakout_n"] - 1:-1])
        if not (pullback or breakout):
            return []
        if state.cash < CHUNK_BUY_RAW:
            return []
        cid = state.client_id()
        self.pending_buys[cid] = True
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": CHUNK_BUY_RAW,
                 "max_slippage_bps": p["max_slippage_bps"], "client_id": cid}]


def on_batch(state, batch):
    return _STRATEGY.on_batch(state, batch)


_STRATEGY = Strategy()


if __name__ == "__main__":
    makefun_bars.run(on_batch)
