"""Self-check for the logic the numbers depend on.  Run: python test_report.py"""
import report as R


def p(block, side, fill, sender="x", tx=None, amount=10.0, ts=None, usd=100.0):
    return {"block": block, "ts": ts if ts is not None else block, "side": side, "fill": fill, "sender": sender,
            "tx": tx or f"{sender}{block}{side}", "base_amount": amount, "usd": usd, "anomalous": False}


# cost: buy 100 units at 1.01 against a 1.00 benchmark, quote token worth $2 -> 100 bps, $2
bps, usd = R.cost("buy", 100, 1.01, 1.00, 2.0)
assert abs(bps - 100) < 1e-6 and abs(usd - 2.0) < 1e-9
bps, usd = R.cost("sell", 100, 0.99, 1.00, 2.0)
assert abs(bps - 100) < 1e-6 and abs(usd - 2.0) < 1e-9
assert R.cost("sell", 100, 1.01, 1.00, 2.0)[1] < 0  # sold above the benchmark: a gain

# benchmark: prints are newest first; the swap's own block is never used
prints = [p(100, "buy", 1.5), p(99, "buy", 1.02), p(98, "sell", 0.98), p(90, "buy", 1.10)]
assert R.benchmark(prints, 100, 100) == (1.0, "mid", 2)  # (1.02 + 0.98) / 2, older print is 2 s old
assert R.benchmark([p(99, "buy", 1.02)], 100, 100) == (1.02, "last print", 1)  # one side only
assert R.benchmark([p(99, "buy", 1.02, ts=0)], 100, 1000)[1] == "stale"
assert R.benchmark(prints, 90, 90) == (None, None, None)  # nothing traded before it

# half spread: buys print 0.04% above mid and sells 0.04% below -> 4 bps
ladder = [p(b, "buy" if b % 2 else "sell", 1.0004 if b % 2 else 0.9996) for b in range(20, 8, -1)]
assert abs(R.half_spread_bps(ladder) - 4.0) < 0.01
assert R.half_spread_bps(ladder[:3]) is None  # too few samples to call it

# sandwich: bot buys before the victim's buy and sells the same size after, higher
me = p(50, "buy", 1.05, sender="victim")
attack = [p(50, "buy", 1.00, sender="bot", tx="f"), p(50, "sell", 1.08, sender="bot", tx="b")]
assert R.find_sandwich(attack, me)["tx"] == "f"
loss = [p(50, "buy", 1.00, sender="bot", tx="f"), p(50, "sell", 0.99, sender="bot", tx="b")]
assert R.find_sandwich(loss, me) is None  # a round trip that loses money is a volume bot, not an attack
other = [p(50, "buy", 1.00, sender="bot", tx="f"), p(50, "sell", 1.08, sender="someone", tx="b")]
assert R.find_sandwich(other, me) is None

# measure: an attacked swap is priced against the mid from before the attack
row = R.measure({**me, "time": "t", "dex": "d", "pool": "pool", "base": "B", "quote": "Q", "quote_usd": 1.0},
                attack + [p(49, "buy", 1.001), p(48, "sell", 0.999)])
assert row["sandwich"] and row["benchmark_kind"] == "mid" and abs(row["cost_bps"] - 500) < 1e-6

# windows: swaps within reach of one page share a call
swaps = [{"ts": t} for t in (1000, 990, 950, 400, 395)]
assert [[s["ts"] for s in w] for w in R.plan_windows(swaps)] == [[1000, 990, 950], [400, 395]]
print("ok")
