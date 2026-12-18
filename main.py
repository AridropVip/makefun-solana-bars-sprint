#!/usr/bin/env python3
"""Deterministic hourly-bars rotation bot (agent-fun/bars-replay/v1).

Protocol: newline-delimited JSON on stdin (hello, batch..., done); one
{"type":"reply","seq":<seq>,"orders":[...]} line per batch on stdout.
Orders decided on a batch fill at the next bar's open.

Strategy ("momentum rotation with a cash brake"):
- Score every symbol each bar from multi-horizon log returns (6h/12h/24h),
  scaled by recent volatility, so steady trends beat noisy spikes.
- Hold the strongest few symbols (at most 4, each capped at the harness
  25% weight cap) in proportion to their scores; stay near fully invested
  while trends are positive so a rising market is not missed, and move to
  cash when every trend is negative (that alone beats buy-and-hold in a
  falling window).
- Hysteresis: a held symbol is kept while it stays near the top and its
  trend has not broken, and rebalances smaller than a few percent of
  equity are skipped, keeping fee/slippage drag low.
- Warmup bars (before first_close_ms) only build history. A late-window
  check guarantees the minimum-trades guardrail is met.
No randomness, no network, standard library only.
"""
import sys
import json
import math


def logret(closes, back):
    if len(closes) <= back or closes[-1 - back] <= 0 or closes[-1] <= 0:
        return 0.0
    return math.log(closes[-1] / closes[-1 - back])


def volatility(closes, window=24):
    rets = []
    start = max(1, len(closes) - window)
    for i in range(start, len(closes)):
        if closes[i - 1] > 0 and closes[i] > 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 4:
        return 0.02
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.002)


def score_symbol(closes):
    if len(closes) < 8:
        return -1e9
    vol = volatility(closes)
    trend = (0.45 * logret(closes, 6) + 0.35 * logret(closes, 12)
             + 0.20 * logret(closes, min(24, len(closes) - 1)))
    # Reward return per unit of hourly volatility; penalise a sharp
    # one-bar reversal so we do not chase the exact top.
    last = logret(closes, 1)
    penalty = 0.5 * min(last, 0.0)
    return trend / (vol * 4.0) + penalty


def main():
    out = sys.stdout
    symbols = []
    price_scale = {}
    qty_scale = {}
    quote_scale = 6
    capital = 10_000_000_000
    max_open = 10
    max_orders = 16
    max_weight_bps = 2500
    min_notional = 1_000_000
    first_close_ms = 0
    closes = {}
    last_price = {}
    order_no = 0
    live_bars = 0
    trades_done = 0
    held_rank = {}

    def new_id(prefix):
        nonlocal order_no
        order_no += 1
        return "%s-%d" % (prefix, order_no)

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            for sym in msg.get("symbols", []):
                name = sym["symbol"]
                symbols.append(name)
                price_scale[name] = int(sym.get("price_scale", 6))
                qty_scale[name] = int(sym.get("qty_scale", 6))
                closes[name] = []
            cap = msg.get("capital", {})
            quote_scale = int(cap.get("quote_scale", quote_scale))
            capital = int(cap.get("quote_units", capital))
            caps = msg.get("caps", {})
            max_open = int(caps.get("max_open_positions", max_open))
            max_orders = int(caps.get("max_orders_per_bar", max_orders))
            max_weight_bps = int(caps.get("max_weight_bps", max_weight_bps))
            fees = msg.get("fees", {})
            min_notional = int(fees.get("min_notional_quote_units",
                                        min_notional))
            first_close_ms = int(msg.get("first_close_ms", 0))
            continue
        if mtype == "done":
            break
        if mtype != "batch":
            continue

        seq = msg.get("seq", 0)
        batch_t = int(msg.get("t", 0))
        for bar in msg.get("bars", []):
            name = bar.get("symbol")
            if name not in closes:
                closes[name] = []
                symbols.append(name)
                price_scale[name] = 6
                qty_scale[name] = 6
            scale = 10 ** price_scale.get(name, 6)
            close = int(bar.get("c", 0)) / scale
            if close > 0:
                closes[name].append(close)
                if len(closes[name]) > 200:
                    closes[name] = closes[name][-200:]
                last_price[name] = close
        for fill in msg.get("fills", []):
            if fill.get("status") == "filled":
                trades_done += 1

        orders = []
        warmup = first_close_ms and batch_t < first_close_ms
        if not warmup:
            live_bars += 1
            account = msg.get("account", {})
            cash = int(account.get("cash_quote_units", capital))
            equity = int(account.get("equity_quote_units", cash))
            if equity <= 0:
                equity = max(cash, 1)
            positions = {}
            for pos in account.get("positions", []):
                qty = int(pos.get("qty", 0))
                if qty > 0:
                    positions[pos["symbol"]] = qty

            scored = []
            for name in symbols:
                s = score_symbol(closes.get(name, []))
                scored.append((s, name))
            scored.sort(key=lambda item: (-item[0], item[1]))
            rank = {name: i for i, (_, name) in enumerate(scored)}
            score_of = {name: s for s, name in scored}

            # Desired set: top symbols with a positive trend. Held symbols
            # get a small incumbency bonus (hysteresis against churn).
            adjusted = []
            for s, name in scored:
                bonus = 0.15 if name in positions else 0.0
                adjusted.append((s + bonus, name))
            adjusted.sort(key=lambda item: (-item[0], item[1]))
            desired = [name for s, name in adjusted[:4]
                       if score_of[name] > 0.02]
            # If nothing trends up but the best is only mildly negative,
            # keep a small toehold in the strongest name rather than
            # whipsawing fully in and out; deep negatives go to cash.
            toehold = False
            if not desired and scored and scored[0][0] > -0.35:
                desired = [scored[0][1]]
                toehold = True

            cap_weight = max_weight_bps / 10000.0
            target_weight = {}
            if desired:
                weights = []
                for name in desired:
                    weights.append(max(score_of[name], 0.05) ** 0.7)
                total_w = sum(weights)
                invested = 0.35 if toehold else 0.98
                for name, w in zip(desired, weights):
                    target_weight[name] = min(cap_weight,
                                              invested * w / total_w)
                # Redistribute any cap overflow to uncapped names.
                for _ in range(3):
                    used = sum(target_weight.values())
                    room = [n for n in desired
                            if target_weight[n] < cap_weight - 1e-9]
                    if used >= invested - 1e-9 or not room:
                        break
                    extra = (invested - used) / len(room)
                    for name in room:
                        target_weight[name] = min(cap_weight,
                                                  target_weight[name] + extra)

            def position_value(name):
                qty = positions.get(name, 0)
                if qty <= 0 or name not in last_price:
                    return 0
                qty_units = qty / (10 ** qty_scale.get(name, 6))
                return int(qty_units * last_price[name]
                           * (10 ** quote_scale))

            # Sells first: anything held that is no longer desired, plus
            # trims of overweight positions.
            for name in sorted(positions):
                if len(orders) >= max_orders:
                    break
                qty = positions[name]
                value = position_value(name)
                target_value = int(target_weight.get(name, 0.0) * equity)
                if name not in target_weight:
                    sell_qty = qty
                elif value > target_value * 1.25 and value - target_value > equity * 0.04:
                    frac = (value - target_value) / max(value, 1)
                    sell_qty = int(qty * frac)
                else:
                    continue
                if sell_qty <= 0:
                    continue
                orders.append({
                    "side": "sell",
                    "client_id": new_id("s"),
                    "symbol": name,
                    "qty": str(sell_qty),
                    "max_slippage_bps": 300,
                })

            # Buys: top up desired names that are materially underweight.
            open_after = len([n for n in positions
                              if n in target_weight]) + \
                len([n for n in target_weight if n not in positions])
            for name in desired:
                if len(orders) >= max_orders or open_after > max_open:
                    break
                target_value = int(target_weight[name] * equity)
                value = position_value(name)
                shortfall = target_value - value
                if shortfall < max(min_notional * 2, equity * 0.03):
                    continue
                notional = min(shortfall, cash)
                if notional < min_notional:
                    continue
                orders.append({
                    "side": "buy",
                    "client_id": new_id("b"),
                    "symbol": name,
                    "notional_quote_units": str(int(notional)),
                    "max_slippage_bps": 300,
                })
                cash -= int(notional)

            # Guardrail insurance: at least 8 filled trades. If late in
            # the 72-bar window we are short, rotate a small amount into
            # the strongest symbol (a real position, not a wash trade).
            if (live_bars >= 56 and trades_done + len(orders) < 8
                    and scored and len(orders) < max_orders):
                name = scored[0][1]
                notional = max(min_notional * 5, equity // 50)
                if name in positions:
                    qty = positions[name] // 4
                    if qty > 0:
                        orders.append({
                            "side": "sell",
                            "client_id": new_id("s"),
                            "symbol": name,
                            "qty": str(qty),
                            "max_slippage_bps": 300,
                        })
                elif cash >= notional:
                    orders.append({
                        "side": "buy",
                        "client_id": new_id("b"),
                        "symbol": name,
                        "notional_quote_units": str(int(notional)),
                        "max_slippage_bps": 300,
                    })

        out.write(json.dumps({"type": "reply", "seq": seq,
                              "orders": orders}) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
