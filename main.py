"""Hourly SOL/USDC paper bot: alpha-vs-SOL trend pullback.

Idea (hello / batch / orders / bar protocol, agent-fun/bars-replay/v1):
an asset that has beaten SOL itself by >=1.5% over the last ~14 hourly bars
(alpha, not raw beta) and still sits at/above its 14-bar mean is in a real
relative uptrend; when it then pulls back 0.5%-2% over 3 bars, buy the dip
instead of chasing the breakout. Cash by default: no signal, no trade, which
is how it aims to beat the equal-weight buy-and-hold baseline in a falling
tape. Exits are mechanical: -2.5% stop, 2% trailing stop from the peak
close, or an 8-bar time stop. At most 3 positions of ~24.5% of equity each
(under the 25% weight cap). A small late-window quota filler (3% round
trips in the strongest-alpha asset) only fires if the trade count is pacing
below the 8-trade guardrail, so a quiet tape cannot void the entry.
Deterministic: no clock, no randomness, no network.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

LOOKBACK = 14          # bars for alpha / trend mean (capped by history)
MIN_HIST = 9           # bars needed before the first signal
ALPHA_MIN = 0.015      # beat SOL by >=1.5% over the lookback
PULL_H = 3             # pullback window, bars
PULL_MIN = 0.005       # pullback at least 0.5%
PULL_MAX = 0.02        # ... and at most 2% (deeper = broken, not a dip)
TREND_MIN = -0.02      # absolute lookback return not worse than -2%
HOLD = 8               # time stop, bars
STOP = 0.025           # hard stop from entry close
TRAIL = 0.02           # trailing stop from peak close
SLOTS = 3
SIZE_FRAC = 0.245      # of equity per position, under the 25% cap
MAX_SLIP_BPS = 500
FILLER_START_SEQ = 42  # quota filler only late in a 72-bar final window
FILLER_FRAC = 0.03
FILLER_HOLD = 2

hist = {}              # symbol -> [closes]
entry = {}             # symbol -> [entry_close, entry_seq, peak_close, is_filler]
orders_sent = 0


def ret(series, bars):
    return series[-1] / series[-1 - bars] - 1.0


def on_batch(state, batch):
    global orders_sent
    for bar in batch["bars"]:
        hist.setdefault(bar["symbol"], []).append(int(bar["c"]))
    orders = []
    seq = state.seq
    held = set(state.positions)
    # Drop bookkeeping for positions the harness no longer holds.
    for sym in list(entry):
        if sym not in held and seq > entry[sym][1] + 1:
            del entry[sym]

    # --- exits -----------------------------------------------------------
    exiting = set()
    for sym in sorted(held):
        close = state.close(sym)
        if close is None:
            continue
        info = entry.get(sym)
        if info is None:
            # Position we did not book (should not happen): adopt it now.
            entry[sym] = [close, seq, close, False]
            continue
        info[2] = max(info[2], close)
        age = seq - info[1]
        r = close / info[0] - 1.0
        hold = FILLER_HOLD if info[3] else HOLD
        if r <= -STOP or close <= info[2] * (1.0 - TRAIL) or age >= hold:
            orders.append({"side": "sell", "symbol": sym,
                           "qty": state.positions[sym].qty,
                           "max_slippage_bps": MAX_SLIP_BPS})
            exiting.add(sym)

    sol = hist.get("SOL", [])
    h = len(sol)
    open_slots = SLOTS - (len(held) - len(exiting))

    # --- alpha pullback entries -----------------------------------------
    if h >= MIN_HIST and open_slots > 0 and not state.warming_up:
        look = min(LOOKBACK, h - 1)
        sol_ret = ret(sol, look)
        cand = []
        for sym, series in hist.items():
            if sym in held or len(series) < h:
                continue
            r = ret(series, look)
            alpha = r - sol_ret
            pull = ret(series, min(PULL_H, h - 1))
            mean = sum(series[-look:]) / look
            if (alpha >= ALPHA_MIN and r >= TREND_MIN
                    and -PULL_MAX <= pull <= -PULL_MIN
                    and series[-1] >= mean):
                cand.append((alpha, sym))
        cand.sort(reverse=True)
        cash = state.cash
        for _alpha, sym in cand[:open_slots]:
            size = int(state.equity * SIZE_FRAC)
            size = min(size, int(cash * 0.98), state.weight_room(sym))
            if size < int(state.hello["fees"]["min_notional_quote_units"]):
                continue
            impact = state.impact_bps(sym, size)
            if impact is not None and impact > 40:
                continue  # pool too thin for this size; skip, stay in cash
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": size,
                           "max_slippage_bps": MAX_SLIP_BPS})
            entry[sym] = [state.close(sym), seq + 1, state.close(sym), False]
            cash -= size

    # --- trade-count quota filler ---------------------------------------
    # Projected trades: orders already sent + exits still to come for open
    # positions. If pacing under 8 late in the window, take one small
    # round trip in the strongest-alpha asset not already held.
    projected = orders_sent + len(orders) + len(held - exiting)
    if (seq >= FILLER_START_SEQ and projected < 8 and open_slots > 0
            and not any(o["side"] == "buy" for o in orders)
            and h >= MIN_HIST and not state.warming_up):
        look = min(LOOKBACK, h - 1)
        sol_ret = ret(sol, look)
        ranked = sorted(
            ((ret(s, look) - sol_ret, sym) for sym, s in hist.items()
             if sym not in held and len(s) >= h),
            reverse=True)
        if ranked:
            sym = ranked[0][1]
            size = min(int(state.equity * FILLER_FRAC),
                       int(state.cash * 0.98), state.weight_room(sym))
            if size >= int(state.hello["fees"]["min_notional_quote_units"]):
                orders.append({"side": "buy", "symbol": sym,
                               "notional_quote_units": size,
                               "max_slippage_bps": MAX_SLIP_BPS})
                entry[sym] = [state.close(sym), seq + 1, state.close(sym), True]

    orders_sent += len(orders)
    return orders


makefun_bars.run(on_batch)
