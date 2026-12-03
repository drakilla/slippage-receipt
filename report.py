"""Slippage Receipt: execution-quality report for a Solana wallet.

For every swap the wallet made:
  1. rebuild the pool's pre-trade mid price from the trades just before it,
  2. price the gap between that mid and the fill in USD,
  3. split it into pool spread (the cost of any small trade there) and impact and timing,
  4. flag swaps that look sandwiched,
then compare the pools the wallet used with the other pools of the same pair.

Market data: CoinGecko API (onchain endpoints). Network fees: Solana RPC.

CLI:  python report.py <solana_wallet> [days_back] [--fees] [--save=report.json]
"""
import bisect
import http.client
import json
import os
import re
import statistics
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

API = "https://pro-api.coingecko.com/api/v3"
SOL = "/onchain/networks/solana"
RPC = "https://api.mainnet-beta.solana.com"
WSOL = "So11111111111111111111111111111111111111112"
MAJORS = {WSOL, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
WALLET_RE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}")

LOOKBACK_S = 120    # the latest buy and the latest sell must both be this fresh to form a mid
STALE_S = 300       # a benchmark older than this measures market drift, not execution
WINDOW_S = 600      # pool trades read before each swap
MIN_PRINT_USD = 1   # dust trades carry rounding noise in their price
OUTLIER_BPS = 20    # paid this much over the pool's normal spread: worth a look
BUCKETS = [(0, "under $100"), (100, "$100 to $1k"), (1_000, "$1k to $10k"), (10_000, "$10k and up")]

_lock, _next_call = threading.Lock(), [0.0]


def load_env(path=".env"):
    """Read KEY=value lines into the environment so the key stays out of the code."""
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            key, sep, value = line.strip().partition("=")
            if sep and not key.startswith("#"):
                os.environ.setdefault(key, value)


def get(path, **params):
    """One CoinGecko API call. All threads share a 7-calls-per-second budget (the plan allows 500 a minute)."""
    key = os.environ.get("CG_KEY")
    if not key:
        raise RuntimeError("CG_KEY is not set. Copy .env.example to .env and add your CoinGecko API key.")
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, headers={"x-cg-pro-api-key": key})
    for attempt in range(4):
        with _lock:
            wait = _next_call[0] - time.monotonic()
            _next_call[0] = max(time.monotonic(), _next_call[0]) + 0.14
        if wait > 0:
            time.sleep(wait)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(min(int(e.headers.get("Retry-After") or 2 * (attempt + 1)), 20))
                continue
            raise RuntimeError(f"CoinGecko API {e.code}: {e.read().decode(errors='replace')[:200]}") from None
        except (OSError, http.client.HTTPException) as e:  # dropped connection, timeout, DNS: retry
            if attempt == 3:
                raise RuntimeError(f"CoinGecko API unreachable: {e}") from None
            time.sleep(1)


def epoch(iso):
    return int(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp())


def to_print(a):
    """Normalise a CoinGecko trade. Side and fill price are relative to the pool's base token."""
    sell = a["kind"] == "sell"
    base_amount = float((a["from_token_amount"] if sell else a["to_token_amount"]) or 0)
    quote_amount = float((a["to_token_amount"] if sell else a["from_token_amount"]) or 0)
    if base_amount <= 0 or quote_amount <= 0:
        return None
    return {
        "ts": epoch(a["block_timestamp"]), "time": a["block_timestamp"], "block": a["block_number"],
        "side": "sell" if sell else "buy", "fill": quote_amount / base_amount, "base_amount": base_amount,
        "usd": float(a["volume_in_usd"] or 0),
        "quote_usd": float((a["price_to_in_usd"] if sell else a["price_from_in_usd"]) or 0),
        "base": a["from_token_address"] if sell else a["to_token_address"],
        "quote": a["to_token_address"] if sell else a["from_token_address"],
        "sender": a["tx_from_address"], "tx": a["tx_hash"], "anomalous": bool(a.get("is_anomalous")),
        "pool": a.get("pool_address"), "dex": a.get("pool_dex"),
    }


def benchmark(prints, block, ts):
    """Pre-trade price from prints (newest first) in blocks before `block`: (price, kind, age_s).

    'mid' averages the latest buy and the latest sell, which cancels the bid-ask bounce
    that a plain last-trade price carries."""
    before = [p for p in prints if p["block"] < block]
    buy = next((p for p in before if p["side"] == "buy"), None)
    sell = next((p for p in before if p["side"] == "sell"), None)
    if buy and sell and ts - min(buy["ts"], sell["ts"]) <= LOOKBACK_S:
        return (buy["fill"] + sell["fill"]) / 2, "mid", ts - min(buy["ts"], sell["ts"])
    if before:
        age = ts - before[0]["ts"]
        return before[0]["fill"], "last print" if age <= STALE_S else "stale", age
    return None, None, None


def half_spread_bps(prints):
    """What a small trade costs in this pool: the median half-gap between adjacent buy and sell prints."""
    gaps = [(a["fill"] - b["fill"]) / (a["fill"] + b["fill"]) * 1e4 * (1 if a["side"] == "buy" else -1)
            for a, b in zip(prints, prints[1:]) if a["side"] != b["side"] and abs(a["ts"] - b["ts"]) <= 30]
    return max(statistics.median(gaps), 0.0) if len(gaps) >= 5 else None


def find_sandwich(prints, me):
    """The front-run of a likely sandwich, or None.

    Pattern: another sender trades the same way as the wallet in the same or previous block,
    then unwinds the same size in the same or next block, at a profit."""
    near = [p for p in prints if abs(p["block"] - me["block"]) <= 1 and p["sender"] != me["sender"]]
    for front in near:
        if front["side"] != me["side"] or front["block"] > me["block"]:
            continue
        for back in near:
            if (back["sender"] == front["sender"] and back["tx"] != front["tx"] and back["side"] != me["side"]
                    and back["block"] >= me["block"]
                    and abs(back["base_amount"] / front["base_amount"] - 1) <= 0.05
                    and (back["fill"] > front["fill"]) == (me["side"] == "buy")):
                return front
    return None


def cost(side, base_amount, fill, price, quote_usd):
    """(bps, usd). Positive = paid more (buy) or received less (sell) than the benchmark price."""
    sign = 1 if side == "buy" else -1
    return sign * (fill / price - 1) * 1e4, sign * (fill - price) * base_amount * quote_usd


def measure(me, prints):
    """One report row for swap `me`, given the pool's prints (newest first) around it."""
    others = [p for p in prints if p["tx"] != me["tx"] and not p["anomalous"] and p["usd"] >= MIN_PRINT_USD]
    front = find_sandwich(others, me)
    block = min(me["block"], front["block"]) if front else me["block"]  # price before the attack started
    price, kind, age = benchmark(others, block, me["ts"])
    r = {
        "time": me["time"], "pair": "", "dex": me["dex"], "side": me["side"], "volume_usd": me["usd"],
        "fill": me["fill"], "benchmark": price, "benchmark_kind": kind, "benchmark_age_s": age,
        "cost_bps": None, "cost_usd": None, "spread_bps": None, "spread_usd": None,
        "impact_bps": None, "impact_usd": None, "sandwich": bool(front),
        "sandwich_by": front["sender"] if front else None, "network_fee_usd": None,
        "status": {"mid": "ok", "last print": "ok", "stale": "stale benchmark"}.get(kind, "no benchmark"),
        "pool": me["pool"], "base": me["base"], "quote": me["quote"], "tx_hash": me["tx"],
        "tx": "https://solscan.io/tx/" + me["tx"],
    }
    if not price:
        return r
    r["cost_bps"], r["cost_usd"] = cost(me["side"], me["base_amount"], me["fill"], price, me["quote_usd"])
    spread = half_spread_bps([p for p in others if p["block"] < block])
    if spread is not None:
        r["spread_bps"], r["spread_usd"] = spread, spread / 1e4 * me["usd"]
        r["impact_bps"], r["impact_usd"] = r["cost_bps"] - spread, r["cost_usd"] - r["spread_usd"]
    return r


def fetch_window(pool, anchor_ts):
    """Pool trades from WINDOW_S before `anchor_ts` to just after it, newest first: (covered_from_ts, prints)."""
    page = get(f"{SOL}/pools/{pool}/trades/range", **{"from": anchor_ts - WINDOW_S, "to": anchor_ts + 3, "per_page": 300})
    prints = sorted((p for p in map(to_print, (t["attributes"] for t in page["data"])) if p),
                    key=lambda p: (-p["block"], -p["ts"]))
    complete = not (page.get("meta") or {}).get("next_cursor")
    return (anchor_ts - WINDOW_S if complete or not prints else prints[-1]["ts"]), prints


def plan_windows(swaps):
    """Group one pool's swaps so that swaps close in time share a single API call: [[swap, ...], ...]."""
    windows = []
    for s in sorted(swaps, key=lambda s: -s["ts"]):
        if windows and s["ts"] - STALE_S >= windows[-1][0]["ts"] - WINDOW_S:
            windows[-1].append(s)
        else:
            windows.append([s])
    return windows


def window_rows(swaps):
    """Rows for one window. The first swap is the newest and anchors the fetch."""
    covered_from, prints = fetch_window(swaps[0]["pool"], swaps[0]["ts"])
    rows = []
    for me in swaps:
        if me is not swaps[0] and covered_from > me["ts"] - STALE_S:  # busy pool: the 300-trade page fell short
            rows.append(measure(me, fetch_window(me["pool"], me["ts"])[1]))
        else:
            rows.append(measure(me, prints))
    return rows


def wallet_swaps(wallet, days, limit):
    now = int(time.time())
    params = {"from": now - days * 86400, "to": now, "per_page": 300}
    swaps = []
    while len(swaps) < limit:
        page = get(f"{SOL}/wallets/{wallet}/trades", **params)
        swaps += [p for p in map(to_print, (t["attributes"] for t in page["data"])) if p]
        cursor = (page.get("meta") or {}).get("next_cursor")
        if not cursor:
            break
        params["cursor"] = cursor
    return swaps[:limit]


def pools_meta(addresses):
    """Name, liquidity, 24h volume, DEX and tokens for up to 30 pools per call."""
    out = {}
    for i in range(0, len(addresses), 30):
        for p in get(f"{SOL}/pools/multi/{','.join(addresses[i:i + 30])}")["data"]:
            a, rel = p["attributes"], p["relationships"]
            out[a["address"]] = {
                "name": a["name"], "dex": rel["dex"]["data"]["id"],
                "liquidity_usd": float(a.get("reserve_in_usd") or 0),
                "volume_24h_usd": float((a.get("volume_usd") or {}).get("h24") or 0),
                "tokens": {rel["base_token"]["data"]["id"].split("_", 1)[1],
                           rel["quote_token"]["data"]["id"].split("_", 1)[1]},
            }
    return out


def analyse(wallet, days=7, limit=300, progress=None):
    """One row per swap, newest first. `progress(done, total)` is called from this thread."""
    if not WALLET_RE.fullmatch(wallet):
        raise ValueError("That is not a Solana wallet address.")
    by_pool = {}
    for s in wallet_swaps(wallet, min(max(int(days), 1), 30), limit):
        by_pool.setdefault(s["pool"], []).append(s)
    rows, done, total = [], 0, sum(map(len, by_pool.values()))
    windows = [w for swaps in by_pool.values() for w in plan_windows(swaps)]
    with ThreadPoolExecutor(8) as workers:
        for job in as_completed([workers.submit(window_rows, w) for w in windows]):
            part = job.result()
            rows += part
            done += len(part)
            if progress:
                progress(done, total)
    meta = pools_meta(sorted(by_pool)) if by_pool else {}
    for r in rows:
        r["pair"] = meta.get(r["pool"], {}).get("name", r["pool"][:6]).replace(" / ", "/")
    return sorted(rows, key=lambda r: r["time"], reverse=True)


def rpc(method, params):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(os.environ.get("SOLANA_RPC_URL", RPC), data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.load(r).get("result")


def add_network_fees(rows, wallet, cap=25):
    """Base + priority fee of each transaction the wallet paid for, read from Solana RPC.

    shortcut: the public RPC rate-limits after a few calls a second and does not hold every transaction,
    so only the newest `cap` are tried, one per second; set SOLANA_RPC_URL to a private endpoint and
    raise `cap` for full coverage. Returns how many fees were read."""
    first_row = {}
    for r in rows:  # a multi-leg swap is one transaction: count its fee once
        first_row.setdefault(r["tx_hash"], r)
    hashes = list(first_row)[:cap]
    if not hashes:
        return 0
    times = [epoch(first_row[h]["time"]) for h in hashes]
    history = get("/coins/solana/market_chart/range", vs_currency="usd",
                  **{"from": min(times) - 7200, "to": max(times) + 7200})["prices"]
    stamps = [p[0] / 1000 for p in history]
    read = 0
    for h, ts in zip(hashes, times):
        try:
            tx = rpc("getTransaction", [h, {"encoding": "json", "maxSupportedTransactionVersion": 0}])
        except (OSError, http.client.HTTPException, ValueError):
            break  # rate limited or down: keep what was read
        time.sleep(1.0 if "SOLANA_RPC_URL" not in os.environ else 0.05)
        if not tx or tx["transaction"]["message"]["accountKeys"][0] != wallet:
            continue  # someone else paid the fee
        sol_usd = history[min(bisect.bisect_left(stamps, ts), len(history) - 1)][1]
        first_row[h]["network_fee_usd"] = tx["meta"]["fee"] / 1e9 * sol_usd
        read += 1
    return read


def is_outlier(r):
    """A swap that paid well over what a small trade costs in its pool, or matches the sandwich pattern."""
    return r["status"] == "ok" and (r["sandwich"] or (r["impact_bps"] is not None and r["impact_bps"] >= OUTLIER_BPS
                                                      and r["impact_usd"] >= 1))


def example_wallet():
    """A wallet with a readable week of swaps, picked from the trending Solana pools right now."""
    for pool in get(f"{SOL}/trending_pools")["data"][:4]:
        trades = get(f"{SOL}/pools/{pool['attributes']['address']}/trades", trade_volume_in_usd_greater_than=500)["data"]
        for wallet in list(dict.fromkeys(t["attributes"]["tx_from_address"] for t in trades))[:6]:
            if 8 <= len(get(f"{SOL}/wallets/{wallet}/trades", per_page=150)["data"]) < 150:
                return wallet
    return None


def summarise(rows):
    ok = [r for r in rows if r["status"] == "ok"]
    split = [r for r in ok if r["spread_bps"] is not None]
    hit = [r for r in ok if r["sandwich"]]
    volume, usd = sum(r["volume_usd"] for r in ok), sum(r["cost_usd"] for r in ok)
    return {
        "swaps": len(rows), "measured": len(ok), "volume_usd": volume, "cost_usd": usd,
        "cost_bps": usd / volume * 1e4 if volume else 0.0,
        "spread_usd": sum(r["spread_usd"] for r in split), "impact_usd": sum(r["impact_usd"] for r in split),
        "unsplit_usd": usd - sum(r["cost_usd"] for r in split),
        "sandwiches": len(hit), "sandwich_usd": sum(r["cost_usd"] for r in hit),
        "network_fee_usd": sum(r["network_fee_usd"] or 0 for r in rows),
        "high_confidence": sum(r["benchmark_kind"] == "mid" for r in ok),
        "outliers": sum(map(is_outlier, rows)),
        "outlier_excess_usd": sum(r["impact_usd"] or 0 for r in rows if is_outlier(r) and not r["sandwich"]),
    }


def group(rows, key):
    """Volume-weighted cost per group, costliest first: [{key, swaps, volume_usd, cost_usd, cost_bps}]."""
    out = {}
    for r in rows:
        if r["status"] != "ok":
            continue
        g = out.setdefault(key(r), {"swaps": 0, "volume_usd": 0.0, "cost_usd": 0.0})
        g["swaps"] += 1
        g["volume_usd"] += r["volume_usd"]
        g["cost_usd"] += r["cost_usd"]
    return sorted(({"key": k, **g, "cost_bps": g["cost_usd"] / g["volume_usd"] * 1e4 if g["volume_usd"] else 0.0}
                   for k, g in out.items()), key=lambda g: -g["cost_usd"])


def size_bucket(r):
    return [name for floor, name in BUCKETS if r["volume_usd"] >= floor][-1]


def pair_alternatives(rows, top_pairs=3, top_pools=5):
    """For the wallet's biggest pairs: the most traded pools of the same two tokens,
    and what a small trade costs in each right now (from its latest trades)."""
    used = {}
    for r in rows:
        if r["status"] == "ok":
            u = used.setdefault(frozenset((r["base"], r["quote"])), {"pair": r["pair"], "pools": {}})
            u["pools"][r["pool"]] = u["pools"].get(r["pool"], 0.0) + r["volume_usd"]
    out = []
    for tokens, u in sorted(used.items(), key=lambda kv: -sum(kv[1]["pools"].values()))[:top_pairs]:
        found = set(u["pools"])
        for token in ([t for t in tokens if t not in MAJORS] or list(tokens)):
            for p in get(f"{SOL}/tokens/{token}/pools", sort="h24_volume_usd_desc")["data"]:
                rel = p["relationships"]
                if {rel[k]["data"]["id"].split("_", 1)[1] for k in ("base_token", "quote_token")} == set(tokens):
                    found.add(p["attributes"]["address"])
        meta = pools_meta(sorted(found))
        ranked = sorted(meta, key=lambda a: -meta[a]["volume_24h_usd"])
        pair_volume = sum(u["pools"].values())
        mine = [a for a in ranked if u["pools"].get(a, 0) >= 0.02 * pair_volume]  # skip pools the wallet barely touched
        for address in mine + [a for a in ranked if a not in u["pools"]][:top_pools]:
            out.append({"pair": u["pair"], "dex": meta[address]["dex"], "pool": address,
                        "your_volume_usd": u["pools"].get(address, 0.0), "spread_bps_now": None,
                        "volume_24h_usd": meta[address]["volume_24h_usd"],
                        "liquidity_usd": meta[address]["liquidity_usd"]})

    def spread_now(a):
        prints = [p for p in map(to_print, (t["attributes"] for t in get(f"{SOL}/pools/{a['pool']}/trades")["data"]))
                  if p and not p["anomalous"] and p["usd"] >= MIN_PRINT_USD]
        a["spread_bps_now"] = half_spread_bps(prints)

    with ThreadPoolExecutor(8) as workers:
        list(workers.map(spread_now, out))
    return out


def advice(rows, s, alternatives):
    """Plain-language findings, each tied to a number in the report."""
    tips = []
    if s["sandwiches"]:
        tips.append(f"{s['sandwiches']} swap(s) look sandwiched and cost ${s['sandwich_usd']:,.2f} between them. "
                    "Send through an MEV-protected route and tighten the slippage limit.")
    if s["outliers"] - s["sandwiches"] > 0:
        tips.append(f"{s['outliers'] - s['sandwiches']} swap(s) paid {OUTLIER_BPS}+ bps over the pool's normal spread. "
                    f"That excess alone was ${s['outlier_excess_usd']:,.2f}. They are marked in the swap table.")
    buckets = {g["key"]: g for g in group(rows, size_bucket)}
    small = next((buckets[n] for _, n in BUCKETS if n in buckets), None)
    big = next((buckets[n] for _, n in reversed(BUCKETS) if n in buckets), None)
    if (small and big and small is not big and big["cost_bps"] > 1.5 * max(small["cost_bps"], 0.5)
            and s["impact_usd"] >= 0.2 * s["cost_usd"] > 0):
        tips.append(f"Swaps {big['key']} cost {big['cost_bps']:.1f} bps against {small['cost_bps']:.1f} bps for swaps "
                    f"{small['key']}. Splitting large orders targets the ${s['impact_usd']:,.2f} paid in impact and timing.")
    for pair in {a["pair"] for a in alternatives}:
        pools = [a for a in alternatives if a["pair"] == pair and a["spread_bps_now"] is not None]
        mine = max((a for a in pools if a["your_volume_usd"]), key=lambda a: a["your_volume_usd"], default=None)
        best = min((a for a in pools if a["liquidity_usd"] >= 50_000), key=lambda a: a["spread_bps_now"], default=None)
        gap = mine["spread_bps_now"] - best["spread_bps_now"] if mine and best else 0
        if gap >= 1 and best["pool"] != mine["pool"] and gap / 1e4 * mine["your_volume_usd"] >= 1:
            tips.append(f"{pair}: the {best['dex']} pool {best['pool'][:6]} shows {best['spread_bps_now']:.1f} bps for a "
                        f"small trade against {mine['spread_bps_now']:.1f} bps in the pool you used most. On your "
                        f"${mine['your_volume_usd']:,.0f} there, that gap is about ${gap / 1e4 * mine['your_volume_usd']:,.2f}.")
    if not tips and s["measured"]:
        tips.append(f"Execution is tight: {s['cost_bps']:.1f} bps overall, no sandwich pattern and no cheaper pool found.")
    return tips


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if not args:
        sys.exit(__doc__)
    load_env()
    try:
        rows = analyse(args[0], args[1] if len(args) > 1 else 7)
        if "--fees" in sys.argv:
            add_network_fees(rows, args[0])
        alternatives = pair_alternatives(rows)
    except (ValueError, RuntimeError) as e:
        sys.exit(str(e))
    for arg in sys.argv:
        if arg.startswith("--save="):  # what the UI loads as its bundled sample
            json.dump({"wallet": args[0], "days": int(args[1]) if len(args) > 1 else 7, "rows": rows,
                       "alternatives": alternatives, "fees_read": sum(r["network_fee_usd"] is not None for r in rows) or None},
                      open(arg[7:], "w", encoding="utf-8"), indent=1)
    s = summarise(rows)
    print(f"{s['measured']} of {s['swaps']} swaps measured ({s['high_confidence']} against a two-sided mid) | "
          f"volume ${s['volume_usd']:,.2f}")
    print(f"execution cost ${s['cost_usd']:,.2f} ({s['cost_bps']:.1f} bps) = pool spread ${s['spread_usd']:,.2f} "
          f"+ impact and timing ${s['impact_usd']:,.2f} + not split ${s['unsplit_usd']:,.2f}")
    print(f"sandwich pattern: {s['sandwiches']} | outliers: {s['outliers']} (excess ${s['outlier_excess_usd']:,.2f}) | "
          f"network fees read: ${s['network_fee_usd']:,.4f}")
    for g in group(rows, size_bucket):
        print(f"  {g['key']:13} {g['swaps']:4} swaps  ${g['volume_usd']:>12,.2f}  {g['cost_bps']:>6.1f} bps  ${g['cost_usd']:>9.2f}")
    for a in alternatives:
        spread = "n/a" if a["spread_bps_now"] is None else f"{a['spread_bps_now']:.1f} bps"
        print(f"  {a['pair']:12} {a['dex']:14} {a['pool'][:6]}  spread now {spread:>9}  24h vol ${a['volume_24h_usd']:>14,.0f}"
              f"  yours ${a['your_volume_usd']:>10,.0f}")
    for tip in advice(rows, s, alternatives):
        print("->", tip)
