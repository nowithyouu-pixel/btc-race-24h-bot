"""SlowTrend 24h -- a deterministic slow trend-following bot for cbBTC 1m bars.

Trades Coinbase Wrapped BTC (CBBTC) against USDC, long only, on the
agent-fun/bars-replay/v1 protocol (one JSON bar line in, orders out).
Built for the 24-hour race: slow parameters, few trades, wide stops.

Strategy
---------
* Trend filter: EMA(50) vs EMA(200) of 1-minute closes. Only long when the
  fast EMA is above the slow EMA (a genuine trend, not a scalp wiggle).
* Entries (one open position at most): a golden cross -- EMA(50) crosses
  above EMA(200) while the close is above EMA(50). No pullback-chasing:
  in a flat 24h window every extra entry is a fee paid to noise.
* Sizing: volatility-scaled. Risk budget is 1.5% of equity per entry and the
  stop sits 3x ATR(60) away, so notional = risk / (3 * ATR / price),
  capped at 70% of equity and at available cash. Smaller size when the
  market is jumpy, larger when it is calm -- never a martingale.
* Exits: death cross (EMA(50) below EMA(200)), trailing stop at the highest
  close since entry minus max(3x ATR(60), 1.0% of price), hard stop at
  entry minus max(4x entry ATR, 1.5% of entry price), or a 720-bar (12h)
  time stop, whichever comes first. The 1.0%/1.5% floors matter: 1-minute
  noise is ~7 bps a bar, so a pure 3x ATR stop (~25 bps) gets shaken out
  by chop; the floors let a real trend run.
* Safety: if equity falls 3% below the starting capital, flatten and stop
  trading for the rest of the window. After any exit, wait 30 bars before
  re-entering so a whipsaw cannot churn the account.
* A full round trip costs roughly 30-45 bps in fees, slippage and impact at
  this pool depth, so entries only fire on trend moves, not on noise.

Determinism: every decision is a pure function of the bars seen so far.
No clock, no environment, no randomness, no network, standard library only.
Two runs on the same window produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- strategy parameters (slow trend, 24h race) ---
FAST_N = 50            # fast EMA length (bars)
SLOW_N = 200           # slow EMA length (bars)
ATR_N = 60             # ATR window (bars)
MAX_HOLD_BARS = 720    # 12h time stop
COOLDOWN_BARS = 30     # bars to wait after an exit before re-entering
RISK_BPS = 150         # 1.5% of equity risked per entry (via stop distance)
STOP_ATR = 3.0         # trailing / sizing stop distance in ATR units
HARD_STOP_ATR = 4.0    # hard stop distance in ATR units
MAX_WEIGHT_BPS = 7000  # at most 70% of equity in the position
LOSS_CAP_BPS = 300     # halt trading after a 3% drawdown from start
MAX_SLIPPAGE_BPS = 150  # covers the largest 1m moves seen on the dev window
MIN_NOTIONAL = 1_000_000  # 1 USDC, in quote units
BOUNCE_ENABLED = False    # pullback-continuation entries in an uptrend
MIN_SEP_BPS = 0           # min fast-slow EMA separation at entry (bps of slow)
TRAIL_MIN_BPS = 100       # trailing-stop floor, bps of price (0 = ATR only)
HARD_MIN_BPS = 150        # hard-stop floor, bps of entry price (0 = ATR only)


class SlowTrend:
    """EMA 50/200 trend state, updated once per bar."""

    def __init__(self):
        self.n_bars = 0
        self.ema_fast = None
        self.ema_slow = None
        self.prev_fast = None
        self.prev_slow = None
        self.prev_close = None
        self.atr = None
        self._tr_sum = 0.0
        self._tr_window = []
        # live-trade bookkeeping
        self.entry_close = None
        self.entry_atr = None
        self.peak_close = None
        self.bars_held = 0
        self.cooldown = 0
        self.halted = False
        self.start_equity = None

    def update(self, bar):
        """Fold one closed bar into the indicators. Bar prices are ints."""
        close = int(bar["c"])
        high = int(bar["h"])
        low = int(bar["l"])
        self.n_bars += 1

        # EMAs, seeded on the first close.
        if self.ema_fast is None:
            self.prev_fast = self.ema_fast = float(close)
            self.prev_slow = self.ema_slow = float(close)
        else:
            self.prev_fast = self.ema_fast
            self.prev_slow = self.ema_slow
            self.ema_fast += (close - self.ema_fast) * (2.0 / (FAST_N + 1))
            self.ema_slow += (close - self.ema_slow) * (2.0 / (SLOW_N + 1))

        # True range, then a simple moving average over ATR_N bars.
        if self.prev_close is None:
            tr = float(high - low)
        else:
            tr = float(max(high - low, abs(high - self.prev_close),
                           abs(low - self.prev_close)))
        self._tr_window.append(tr)
        self._tr_sum += tr
        if len(self._tr_window) > ATR_N:
            self._tr_sum -= self._tr_window.pop(0)
        if len(self._tr_window) == ATR_N:
            self.atr = self._tr_sum / ATR_N
        self.prev_close = close
        return close

    # -- signals ---------------------------------------------------------
    def golden_cross(self):
        return (self.prev_fast is not None and self.prev_fast <= self.prev_slow
                and self.ema_fast > self.ema_slow)

    def death_cross(self):
        return (self.prev_fast is not None and self.prev_fast >= self.prev_slow
                and self.ema_fast < self.ema_slow)

    def uptrend(self):
        return self.ema_fast > self.ema_slow


BOT = SlowTrend()


def _buy_size(state, close):
    """Volatility-scaled notional in quote units (micro-USDC)."""
    atr = BOT.atr
    if atr is None or atr <= 0 or close <= 0:
        return 0
    stop_frac = STOP_ATR * atr / close
    if stop_frac <= 0:
        return 0
    risk_budget = state.equity * RISK_BPS // 10_000
    size = int(risk_budget / stop_frac)
    cap = state.equity * MAX_WEIGHT_BPS // 10_000
    size = min(size, cap, state.cash)
    return size if size >= MIN_NOTIONAL else 0


def _sell_all(state):
    pos = state.positions.get(SYMBOL)
    if pos is None or pos.qty <= 0:
        return []
    return [{"side": "sell", "symbol": SYMBOL, "qty": pos.qty,
             "max_slippage_bps": MAX_SLIPPAGE_BPS}]


def on_batch(state, batch):
    if state.warming_up:
        return []
    bar = state.latest.get(SYMBOL)
    if bar is None:
        return []

    if BOT.start_equity is None:
        BOT.start_equity = state.equity

    prev_close_before = BOT.prev_close
    close = BOT.update(bar)
    pos = state.positions.get(SYMBOL)

    # --- safety: 3% loss cap halts all trading after flattening once ---
    if not BOT.halted and state.equity * 10_000 <= BOT.start_equity * (10_000 - LOSS_CAP_BPS):
        BOT.halted = True
    if BOT.halted:
        return _sell_all(state)

    # --- manage an open position ---
    if pos is not None and pos.qty > 0:
        BOT.bars_held += 1
        if BOT.peak_close is None or close > BOT.peak_close:
            BOT.peak_close = close
        atr = BOT.atr if BOT.atr is not None else 0.0
        trail_dist = STOP_ATR * atr
        if TRAIL_MIN_BPS:
            trail_dist = max(trail_dist, close * TRAIL_MIN_BPS / 10_000)
        trail = BOT.peak_close - trail_dist if atr > 0 or TRAIL_MIN_BPS else None
        hard_dist = HARD_STOP_ATR * BOT.entry_atr if BOT.entry_atr else 0.0
        if HARD_MIN_BPS and BOT.entry_close is not None:
            hard_dist = max(hard_dist, BOT.entry_close * HARD_MIN_BPS / 10_000)
        hard = (BOT.entry_close - hard_dist
                if BOT.entry_close is not None and hard_dist else None)
        should_exit = (
            BOT.death_cross()
            or (trail is not None and close <= trail)
            or (hard is not None and close <= hard)
            or BOT.bars_held >= MAX_HOLD_BARS
        )
        if should_exit:
            BOT.entry_close = None
            BOT.entry_atr = None
            BOT.peak_close = None
            BOT.bars_held = 0
            BOT.cooldown = COOLDOWN_BARS
            return _sell_all(state)
        return []

    # --- flat: look for an entry ---
    if BOT.cooldown > 0:
        BOT.cooldown -= 1
        return []
    if BOT.n_bars < SLOW_N or BOT.atr is None or BOT.atr <= 0:
        return []

    golden = (BOT.golden_cross() and close > BOT.ema_fast
              and (BOT.ema_fast - BOT.ema_slow) / BOT.ema_slow * 10_000 >= MIN_SEP_BPS)
    bounce = (BOUNCE_ENABLED and BOT.uptrend() and prev_close_before is not None
              and prev_close_before < BOT.prev_fast and close > BOT.ema_fast)
    if golden or bounce:
        size = _buy_size(state, close)
        if size >= MIN_NOTIONAL:
            BOT.entry_close = close
            BOT.entry_atr = BOT.atr
            BOT.peak_close = close
            BOT.bars_held = 0
            return [{"side": "buy", "symbol": SYMBOL,
                     "notional_quote_units": size,
                     "max_slippage_bps": MAX_SLIPPAGE_BPS}]
    return []


if __name__ == "__main__":
    makefun_bars.run(on_batch)
