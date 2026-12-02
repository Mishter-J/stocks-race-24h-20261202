import sys
import json

# Long-only cross-sectional momentum rotation for agent-fun/bars-replay/v1.
#
# Every 30 bars the bot ranks the universe by trailing 240-bar return and
# holds the top two assets whose trailing return clears 30 bps, each at 42%
# of equity. A round trip costs roughly 30 bps in fees and slippage plus
# price impact, so the threshold keeps the bot out of moves too small to
# pay for themselves. Positions are topped up or trimmed back to target
# weight when they drift 2% of equity away, exits are staged over two
# rebalances (half, then the rest) unless the trailing return has collapsed
# below -150 bps, and no new position opens in the last 120 bars. Late in
# the window the entry threshold relaxes if the filled-trade count is
# behind the pace the guardrails need. All arithmetic is integer and the
# bot reads nothing but its stdin, so two runs answer identically.

LOOKBACK = 240
REBALANCE_EVERY = 30
TOP_K = 2
ENTRY_THRESHOLD_BPS = 30
TARGET_WEIGHT_BPS = 4200
DRIFT_BAND_BPS = 200
PANIC_BPS = -150
TOTAL_BARS = 1440
NO_ENTRY_AFTER = TOTAL_BARS - 120
PACE_RELAX_BAR = 900
PACE_RELAX_TRADES = 16
PACE_FORCE_BAR = 1200
PACE_FORCE_TRADES = 20
BUY_SLIPPAGE_BPS = 300
SELL_SLIPPAGE_BPS = 300
PANIC_SLIPPAGE_BPS = 800


def main():
    out = sys.stdout
    symbols = []
    scales = {}
    quote_scale = 6
    min_notional = 1000000
    max_weight_bps = 5000
    closes = {}
    last_close = {}
    exit_stage = {}
    filled_trades = 0

    def value(qty, price, symbol):
        price_scale, qty_scale = scales[symbol]
        return qty * price * 10 ** quote_scale // 10 ** (qty_scale + price_scale)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            symbols = [entry["symbol"] for entry in msg["symbols"]]
            for entry in msg["symbols"]:
                scales[entry["symbol"]] = (entry["price_scale"], entry["qty_scale"])
                closes[entry["symbol"]] = []
                exit_stage[entry["symbol"]] = 0
            quote_scale = msg["capital"]["quote_scale"]
            min_notional = int(msg["fees"]["min_notional_quote_units"])
            max_weight_bps = msg["caps"]["max_weight_bps"]
        elif kind == "batch":
            seq = msg["seq"]
            for fill in msg["fills"]:
                if fill["status"] == "filled":
                    filled_trades += 1
            for bar in msg["bars"]:
                symbol = bar["symbol"]
                close = int(bar["c"])
                closes[symbol].append(close)
                if len(closes[symbol]) > LOOKBACK + 1:
                    del closes[symbol][0]
                last_close[symbol] = close
            orders = []
            if seq >= LOOKBACK and seq % REBALANCE_EVERY == 0 and all(
                len(closes[s]) > LOOKBACK for s in symbols
            ):
                returns = {}
                for symbol in symbols:
                    history = closes[symbol]
                    returns[symbol] = history[-1] * 10000 // history[-1 - LOOKBACK] - 10000
                threshold = ENTRY_THRESHOLD_BPS
                if seq >= PACE_FORCE_BAR and filled_trades < PACE_FORCE_TRADES:
                    threshold = -20
                elif seq >= PACE_RELAX_BAR and filled_trades < PACE_RELAX_TRADES:
                    threshold = 0
                ranked = sorted(symbols, key=lambda s: (-returns[s], s))
                members = [s for s in ranked[:TOP_K] if returns[s] > threshold]
                account = msg["account"]
                cash = int(account["cash_quote_units"])
                equity = int(account["equity_quote_units"])
                held = {}
                for position in account["positions"]:
                    held[position["symbol"]] = int(position["qty"])
                target = equity * TARGET_WEIGHT_BPS // 10000
                counter = 0
                for symbol in symbols:
                    qty = held.get(symbol, 0)
                    current_value = value(qty, last_close[symbol], symbol) if qty else 0
                    if symbol in members:
                        exit_stage[symbol] = 0
                        gap = target - current_value
                        if qty == 0:
                            if seq <= NO_ENTRY_AFTER:
                                room = max_weight_bps * equity // 10000
                                amount = min(cash, target, room)
                                if amount >= min_notional:
                                    orders.append({
                                        "side": "buy",
                                        "client_id": "o%d-%d" % (seq, counter),
                                        "symbol": symbol,
                                        "notional_quote_units": str(amount),
                                        "max_slippage_bps": BUY_SLIPPAGE_BPS,
                                    })
                                    counter += 1
                                    cash -= amount
                        elif gap * 10000 >= DRIFT_BAND_BPS * equity:
                            room = max_weight_bps * equity // 10000 - current_value
                            amount = min(cash, gap, room)
                            if amount >= min_notional:
                                orders.append({
                                    "side": "buy",
                                    "client_id": "o%d-%d" % (seq, counter),
                                    "symbol": symbol,
                                    "notional_quote_units": str(amount),
                                    "max_slippage_bps": BUY_SLIPPAGE_BPS,
                                })
                                counter += 1
                                cash -= amount
                        elif gap < 0 and (-gap) * 10000 >= DRIFT_BAND_BPS * equity:
                            sell_qty = qty * (-gap) // current_value
                            if sell_qty > 0:
                                orders.append({
                                    "side": "sell",
                                    "client_id": "o%d-%d" % (seq, counter),
                                    "symbol": symbol,
                                    "qty": str(sell_qty),
                                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                                })
                                counter += 1
                    elif qty:
                        if returns[symbol] < PANIC_BPS:
                            orders.append({
                                "side": "sell",
                                "client_id": "o%d-%d" % (seq, counter),
                                "symbol": symbol,
                                "qty": str(qty),
                                "max_slippage_bps": PANIC_SLIPPAGE_BPS,
                            })
                            counter += 1
                            exit_stage[symbol] = 0
                        elif exit_stage[symbol] == 0:
                            sell_qty = qty // 2
                            if sell_qty <= 0 or value(qty - sell_qty, last_close[symbol], symbol) < min_notional:
                                sell_qty = qty
                            orders.append({
                                "side": "sell",
                                "client_id": "o%d-%d" % (seq, counter),
                                "symbol": symbol,
                                "qty": str(sell_qty),
                                "max_slippage_bps": SELL_SLIPPAGE_BPS,
                            })
                            counter += 1
                            exit_stage[symbol] = 1
                        else:
                            orders.append({
                                "side": "sell",
                                "client_id": "o%d-%d" % (seq, counter),
                                "symbol": symbol,
                                "qty": str(qty),
                                "max_slippage_bps": SELL_SLIPPAGE_BPS,
                            })
                            counter += 1
                            exit_stage[symbol] = 0
            out.write(json.dumps({"type": "reply", "seq": seq, "orders": orders}) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
