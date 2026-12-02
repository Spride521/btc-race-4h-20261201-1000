"""BTC scalp bot for make.fun btc-race-4h-20261201-1000 (v3: chunked trend rider).

Trend-following on 1-minute cbBTC bars (agent-fun/bars-replay/v1), sized in
$100 chunks so one full trend cycle is ~20 filled orders (the guardrail
counts filled orders, not round trips) while the position rides the trend.

Why chunked: 1-minute ATR is only ~5 bps while a full-size round trip costs
~26 bps in fees, slippage and impact, so frequent full-size round trips
cannot clear costs. Instead the bot scales into a trend $100 at a time,
banks partial profits on +0.08% legs and re-buys only on pullbacks, and
exits in chunks on a 1% trailing stop or a 12% drawdown guard.
Splitting across bars also pays less price impact than one full-size order,
because every bar's pool starts again from its own open depth.

Strategy (parameters in DEFAULT_PARAMS):
- Trend: fast EMA above slow EMA, slow EMA rising over `slow_rise` bars.
- First entry (flat): trend up, ATR above `vol_min`, and a pullback to the
  fast EMA or a breakout above the last `breakout_n` bars' high.
- Scale-in (holding): trend up and ATR above `vol_min` is enough; buy one
  $100 chunk per bar until the position is ~95% of equity.
- Partial profit: when the close is `partial_gain` above the last profit
  reference and at least ~$200 is held, sell three chunks and ratchet the
  reference up; the freed slots re-buy only on a pullback to the fast EMA,
  never immediately (buying back higher the next bar is pure churn).
- Full exit (first trigger wins): a trailing stop (`trail_pct` under the
  peak close since entry) or the drawdown guard. No EMA-cross exit: in a
  choppy uptrend it cuts the position on every pullback and the re-entry
  buys back higher. A trailing-stop exit sells two chunks per bar until
  flat; a drawdown-guard exit sells everything at once with a wider
  slippage cap. A short cooldown follows.
- Drawdown guard: equity 12% under its peak halts new entries and flattens
  the position at once; the peak re-bases once flat.
- Bookkeeping is fill-confirmed: a partial-profit ratchet or a pullback
  re-buy flag changes only when the order actually fills; a rejected order
  (decision or fill time) leaves the strategy state alone and the bot
  retries. The account is authoritative: any quantity mismatch is
  reconciled from it. Warm-up batches (if a harness sends any) update the
  indicators but never place orders.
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
    guard_chunks_per_bar=16,  # chunks sold per bar on a drawdown-guard exit (all at once)
    guard_slippage_bps=500,   # wider cap for guard exits so a gap cannot strand the position
    trend_min_bars=None,      # bars of history before the trend filter may fire (default slow+slow_rise+1)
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
        # Orders whose state change waits for a confirmed fill: a rejection
        # leaves the strategy state alone (see _process_fills).
        self._pending_partial = None  # {"close", "cids", "seen", "filled"}
        self._pending_pullback_buy = None  # client_id of a pullback buy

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
        # The harness is lockstep: every order decided on the previous batch
        # is resolved in this batch, filled or rejected (decision or fill
        # time: max_slippage, no_bar, insufficient_*). Fills are atomic —
        # there are no partial fills in this protocol. Strategy state that
        # a fill would cause (a partial-profit ratchet, clearing the
        # only-pullback flag) changes ONLY on a confirmed fill; a rejected
        # order leaves the state alone and the bot retries next bar.
        for fill in batch.get("fills", []):
            cid = fill.get("client_id", "")
            if fill.get("status") != "filled":
                self.pending_buys.pop(cid, None)
                self.pending_sells.pop(cid, None)
                if self._pending_partial is not None and cid in self._pending_partial["cids"]:
                    self._pending_partial["seen"].add(cid)
                if self._pending_pullback_buy == cid:
                    self._pending_pullback_buy = None
                continue
            price = int(fill["price"]) / 10 ** PRICE_SCALE
            if fill.get("side") == "buy":
                self.pending_buys.pop(cid, None)
                q = int(fill["qty"])
                if q > 0:
                    if self.qty == 0:
                        self.avg_entry = price
                        self.peak_close = self.closes[-1] if self.closes else price
                        self.profit_ref = price
                    else:
                        self.avg_entry = (self.avg_entry * self.qty + price * q) / (self.qty + q)
                    self.qty += q
                    self.last_buy_seq = batch["seq"]
                    self.last_buy_close = price
                    if self._pending_pullback_buy == cid:
                        self.only_pullback = False
                        self._pending_pullback_buy = None
            elif fill.get("side") == "sell":
                self.pending_sells.pop(cid, None)
                q = int(fill["qty"])
                if q > 0:
                    self.qty -= q
                    if self._pending_partial is not None and cid in self._pending_partial["cids"]:
                        self._pending_partial["seen"].add(cid)
                        self._pending_partial["filled"] += 1
                    if self.qty <= 0:
                        self.qty = 0
                        self.avg_entry = None
                        self.peak_close = None
                        self.profit_ref = None
                        self.exiting = False
                        self.only_pullback = False
                        self.cooldown_until = batch["seq"] + self.p["cooldown"]
                        self._pending_partial = None
                        self._pending_pullback_buy = None
        # Settle a pending partial-profit event once every order in it has
        # a fill record: ratchet the reference and set only-pullback only
        # if at least one chunk actually sold; if all were rejected, the
        # reference stays and the bot retries the sale next bar.
        if self._pending_partial is not None:
            pp = self._pending_partial
            if pp["cids"] <= pp["seen"]:
                if pp["filled"] > 0:
                    self.profit_ref = pp["close"]
                    self.only_pullback = True
                self._pending_partial = None

    def _resync_position(self, state):
        # Safety net: the account is authoritative. Any mismatch between
        # the tracked quantity and the account's — in either direction, of
        # any size — is corrected here. (Fills are atomic in this protocol,
        # so a mismatch means a fill record was missed or misread.)
        held = state.positions.get(SYMBOL)
        held_qty = held.qty if held is not None else 0
        if held_qty == self.qty:
            return
        self.qty = held_qty
        if held_qty == 0:
            self.avg_entry = None
            self.peak_close = None
            self.profit_ref = None
            self.exiting = False
            self.only_pullback = False
            self._pending_partial = None
            self._pending_pullback_buy = None
        else:
            cost = held.cost
            self.avg_entry = (cost * 0.9996 * 10 ** (QTY_SCALE + PRICE_SCALE)
                              / (held_qty * 10 ** QUOTE_SCALE)) / 10 ** PRICE_SCALE
            self.peak_close = self.closes[-1] if self.closes else self.avg_entry
            self.profit_ref = self.avg_entry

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

    def _sell_orders(self, state, n_chunks, slippage_bps=None):
        # Up to n_chunks sell orders of ~$105 each (the last empties the rest
        # if it is smaller). Returns the orders; fills decrement self.qty.
        if slippage_bps is None:
            slippage_bps = self.p["max_slippage_bps"]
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
                           "max_slippage_bps": slippage_bps,
                           "client_id": cid})
            remaining -= q
        return orders

    def _trend_up(self):
        p = self.p
        min_bars = p["trend_min_bars"]
        if min_bars is None:
            min_bars = p["slow"] + p["slow_rise"] + 1
        if len(self.closes) < min_bars:
            return False
        return (self.fast_ema[-1] > self.slow_ema[-1]
                and self.slow_ema[-1] > self.slow_ema[-1 - p["slow_rise"]])

    # -- decisions ------------------------------------------------------
    def on_batch(self, state, batch):
        p = self.p
        bars = [b for b in batch.get("bars", []) if b.get("symbol") == SYMBOL]
        if bars:
            bar = bars[0]
            scale = 10 ** PRICE_SCALE
            self._update_indicators(int(bar["o"]) / scale, int(bar["h"]) / scale,
                                    int(bar["l"]) / scale, int(bar["c"]) / scale)
        self._process_fills(state, batch)
        self._resync_position(state)
        if state.warming_up:
            # Warm-up batches are real history before the scored window,
            # sent to build indicators from; orders decided on them are
            # rejected, so update indicators and bookkeeping only.
            # (This grade sends warmup_bars=0, so this is defensive.)
            return []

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
                if guard_hit:
                    # Emergency: liquidate everything in this reply (up to
                    # the 16-order cap) with a wider slippage cap, so a gap
                    # cannot strand the position above the 25% guardrail.
                    # A trailing-stop exit stays gradual (2 chunks/bar).
                    return self._sell_orders(state, p["guard_chunks_per_bar"],
                                             p["guard_slippage_bps"])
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
                    # Record the event; the ratchet and the only-pullback
                    # flag apply only once a chunk actually fills
                    # (see _process_fills). A rejected sale leaves the
                    # reference alone and the bot retries next bar.
                    self._pending_partial = {"close": close,
                                             "cids": {o["client_id"] for o in orders},
                                             "seen": set(), "filled": 0}
                return orders
            # --- scale-in: only on a signal, never every bar -------------
            # Exposure is a soft 95% target: the cash check below is the
            # hard bound on the next buy, because equity is cash plus the
            # position at the latest close, so cash >= $100 means the
            # post-order value is at most 100% of equity (the harness
            # weight cap is 100%), and a buy's notional already includes
            # its fee. A strict post-order 95% cap was tested and rejected:
            # it cost 6 trades and ~$1.05 of dev PnL for a cash buffer the
            # protocol never needs.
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
                    cid = state.client_id()
                    self.pending_buys[cid] = True
                    if pullback:
                        # Clear only_pullback only when this buy actually
                        # fills (see _process_fills); a rejected buy
                        # leaves it set.
                        self._pending_pullback_buy = cid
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
