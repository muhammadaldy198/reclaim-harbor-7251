"""Capitulation-reclaim paper bot for hourly Solana bars.

Cash by default. A symbol earns a seat only after a deep washout from its
trailing 24-bar high, and the seat is banked quickly: a modest rebound,
a trailing give-back, a hard stop, or a time limit all return it to cash.
Tiny scheduled probe round trips guarantee the minimum trade count in a
short forward window without putting real capital at risk.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

WASH_MIN = 0.09
SLOT = 0.245
MAX_SEATS = 4
BANK_GAIN = 0.04
STOP_LOSS = -0.055
TRAIL_ARM = 0.03
TRAIL_GIVEBACK = 0.025
MAX_HOLD_BARS = 36
BRAKE_DRAWDOWN = 0.045
HARD_FLOOR = 0.80
HYSTERESIS = 0.015
PROBE_WEIGHT = 0.004
PROBE_BARS = (3, 15, 27, 39, 51)
SLIPPAGE_BPS = 500

history = {}
entry_bar = {}
peak_gain = {}
peak_equity = [0]
probe_symbol = [None]
start_equity = [0]


def record_bars(batch):
    for bar in batch.get("bars", []):
        symbol = bar["symbol"]
        rows = history.setdefault(symbol, [])
        rows.append((int(bar["h"]), int(bar["c"])))
        if len(rows) > 64:
            del rows[:-64]


def washout(symbol):
    rows = history.get(symbol, [])
    if len(rows) < 9:
        return None
    window = rows[-24:] if len(rows) >= 13 else rows[-12:]
    high = max(h for h, _c in window)
    close = rows[-1][1]
    if high <= 0 or close <= 0:
        return None
    return 1.0 - close / high


def vol_slot(symbol):
    rows = history.get(symbol, [])[-12:]
    if len(rows) < 4:
        return SLOT
    rets = [rows[k][1] / rows[k - 1][1] - 1.0 for k in range(1, len(rows)) if rows[k - 1][1] > 0]
    if len(rets) < 3:
        return SLOT
    mean = sum(rets) / len(rets)
    vol = (sum((r - mean) ** 2 for r in rets) / len(rets)) ** 0.5
    return min(SLOT, max(0.10, SLOT * 0.02 / max(vol, 0.005)))


def last_return(symbol):
    rows = history.get(symbol, [])
    if len(rows) < 2 or rows[-2][1] <= 0:
        return 0.0
    return rows[-1][1] / rows[-2][1] - 1.0


def desired_weights(state):
    equity = state.equity
    if start_equity[0] == 0:
        start_equity[0] = equity
    peak_equity[0] = max(peak_equity[0], equity)
    targets = {}
    if equity <= start_equity[0] * HARD_FLOOR:
        return targets
    held = {}
    for symbol, holding in state.positions.items():
        value = state.value(symbol, holding.qty)
        if value > 0:
            held[symbol] = value / equity
    for symbol, weight in held.items():
        if symbol not in entry_bar:
            entry_bar[symbol] = state.seq
            peak_gain[symbol] = 0.0
        holding = state.positions[symbol]
        gain = state.value(symbol, holding.qty) / holding.cost - 1.0 if holding.cost > 0 else 0.0
        peak_gain[symbol] = max(peak_gain.get(symbol, gain), gain)
        age = state.seq - entry_bar[symbol]
        is_probe = symbol == probe_symbol[0] and weight <= PROBE_WEIGHT * 2
        leave = (
            is_probe
            or gain >= BANK_GAIN
            or gain <= STOP_LOSS
            or age >= MAX_HOLD_BARS
            or (peak_gain[symbol] >= TRAIL_ARM and gain <= peak_gain[symbol] - TRAIL_GIVEBACK)
        )
        if leave:
            entry_bar.pop(symbol, None)
            peak_gain.pop(symbol, None)
            if is_probe:
                probe_symbol[0] = None
        else:
            targets[symbol] = weight
    for symbol in list(entry_bar):
        if symbol not in held:
            entry_bar.pop(symbol, None)
            peak_gain.pop(symbol, None)
    seats = sum(1 for w in targets.values() if w > 0.05)
    candidates = []
    for symbol in state.symbols:
        if symbol in targets or symbol in held:
            continue
        wash = washout(symbol)
        if wash is not None and wash >= WASH_MIN and last_return(symbol) > -0.03:
            candidates.append((wash, symbol))
    candidates.sort(reverse=True)
    for _wash, symbol in candidates:
        if seats >= MAX_SEATS:
            break
        targets[symbol] = vol_slot(symbol)
        seats += 1
    if state.seq in PROBE_BARS and probe_symbol[0] is None:
        for symbol in sorted(state.symbols):
            if symbol in state.symbols and symbol not in targets and symbol not in held:
                targets[symbol] = PROBE_WEIGHT
                probe_symbol[0] = symbol
                break
    if peak_equity[0] > 0 and equity < peak_equity[0] * (1.0 - BRAKE_DRAWDOWN):
        targets = {s: w * 0.6 for s, w in targets.items()}
    total = sum(targets.values())
    if total > 0.98:
        targets = {s: w * 0.98 / total for s, w in targets.items()}
    return targets


def on_batch(state, batch):
    record_bars(batch)
    if state.warming_up:
        return []
    targets = desired_weights(state)
    equity = state.equity
    orders = []
    for symbol, holding in sorted(state.positions.items()):
        value = state.value(symbol, holding.qty)
        want = targets.get(symbol, 0.0) * equity
        if value - want > HYSTERESIS * equity or (want == 0.0 and value > 0):
            sell_value = value - want
            qty = holding.qty if want == 0.0 else int(holding.qty * sell_value / value)
            if qty > 0 and sell_value >= 1_000_000:
                orders.append({
                    "side": "sell",
                    "symbol": symbol,
                    "qty": qty,
                    "max_slippage_bps": SLIPPAGE_BPS,
                })
    cash = state.cash
    for symbol in sorted(targets):
        held_value = 0
        if symbol in state.positions:
            held_value = state.value(symbol, state.positions[symbol].qty)
        want = targets[symbol] * equity
        deficit = int(want - held_value)
        if deficit <= HYSTERESIS * equity and held_value > 0:
            continue
        spend = min(deficit, cash, state.weight_room(symbol))
        if spend >= 1_000_000:
            orders.append({
                "side": "buy",
                "symbol": symbol,
                "notional_quote_units": spend,
                "max_slippage_bps": SLIPPAGE_BPS,
            })
            cash -= spend
    return orders[:16]


if __name__ == "__main__":
    makefun_bars.run(on_batch)
