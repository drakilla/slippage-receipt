"""Streamlit UI for Slippage Receipt.  Run: streamlit run app.py"""
import html
import json
import os

import altair as alt
import pandas as pd
import streamlit as st

import report

BLUE, ORANGE, AQUA = "#338ced", "#e76624", "#00a888"  # validated together for the dark surface
SURFACE = "#191919"
SAMPLE = os.path.join(os.path.dirname(__file__), "sample_report.json")  # written by: python report.py <wallet> --save=...

report.load_env()
st.set_page_config(page_title="Slippage Receipt", layout="wide")
st.title("Slippage Receipt")
st.caption("What did execution really cost this Solana wallet? Every swap is priced against the pool's "
           "mid price just before it, then split into pool spread and your own impact.")

with st.form("run"):
    wallet = st.text_input("Solana wallet address", value=st.session_state.get("wallet", ""))
    c1, c2, c3 = st.columns([2, 1, 2])
    days = c1.slider("Days back", 1, 30, 7)
    limit = c2.selectbox("Max swaps", [100, 300, 600], index=1)
    fees = c3.checkbox("Add network and priority fees from Solana RPC (slow: one transaction a second)")
    go = st.form_submit_button("Print the receipt", type="primary")
pick, sample = st.columns(2)
if pick.button("No wallet at hand? Pick a live one from the trending pools"):
    try:
        with st.spinner("Looking for an active wallet..."):
            st.session_state["wallet"] = report.example_wallet() or ""
        st.rerun()
    except RuntimeError as e:
        st.error(str(e))
if os.path.exists(SAMPLE) and sample.button("Load the bundled sample report (no API key needed)"):
    st.session_state["result"] = json.load(open(SAMPLE, encoding="utf-8"))

if go and wallet.strip():
    wallet = wallet.strip()
    try:
        bar = st.progress(0.0, text="Reading swaps from CoinGecko API...")
        rows = report.analyse(wallet, days, limit,
                              progress=lambda done, total: bar.progress(done / total, text=f"{done} of {total} swaps priced"))
        bar.progress(1.0, text="Comparing pools...")
        alternatives = report.pair_alternatives(rows)
        fees_read = None
        if fees:
            bar.progress(1.0, text="Reading network fees from Solana RPC...")
            fees_read = report.add_network_fees(rows, wallet)
        bar.empty()
        st.session_state["result"] = {"wallet": wallet, "days": days, "rows": rows,
                                      "alternatives": alternatives, "fees_read": fees_read}
    except (ValueError, RuntimeError) as e:
        st.session_state.pop("result", None)
        st.error(str(e))

result = st.session_state.get("result")
if result:
    rows, alternatives = result["rows"], result["alternatives"]
    s = report.summarise(rows)
    if not s["measured"]:
        st.info("No swaps could be measured for this wallet in that window.")
        st.stop()

    def line(label, value):
        return f"<tr><td>{label}</td><td style='text-align:right'>{value}</td></tr>"

    fee_line = line("Network fees read", f"${s['network_fee_usd']:,.4f}") if result["fees_read"] else ""
    short = html.escape(result["wallet"][:4] + "..." + result["wallet"][-4:])
    receipt = f"""
    <div style="font-family: ui-monospace, Menlo, Consolas, monospace; background:#f4f1ea; color:#191919;
                padding:20px 22px; border-radius:6px; font-size:15px; line-height:1.55">
      <div style="text-align:center; font-weight:700; letter-spacing:0.14em">SLIPPAGE RECEIPT</div>
      <div style="text-align:center; color:#555">{short} &middot; last {result['days']} days</div>
      <hr style="border:0; border-top:1px dashed #777; margin:10px 0">
      <table style="width:100%; border-collapse:collapse">
        {line("Swaps measured", f"{s['measured']} of {s['swaps']}")}
        {line("Volume", f"${s['volume_usd']:,.2f}")}
      </table>
      <hr style="border:0; border-top:1px dashed #777; margin:10px 0">
      <table style="width:100%; border-collapse:collapse">
        {line("Pool spread", f"${s['spread_usd']:,.2f}")}
        {line("Impact and timing", f"${s['impact_usd']:,.2f}")}
        {line("Not split", f"${s['unsplit_usd']:,.2f}")}
        {fee_line}
      </table>
      <hr style="border:0; border-top:1px dashed #777; margin:10px 0">
      <table style="width:100%; border-collapse:collapse; font-weight:700">
        {line("EXECUTION COST", f"${s['cost_usd']:,.2f}")}
        {line("per $ traded", f"{s['cost_bps']:.1f} bps")}
      </table>
      <hr style="border:0; border-top:1px dashed #777; margin:10px 0">
      <div style="color:#555">{s['outliers']} outlier swap(s) &middot; {s['sandwiches']} sandwich pattern(s)<br>
      {s['high_confidence']} of {s['measured']} priced against a two-sided mid</div>
    </div>"""

    left, right = st.columns([1, 2], gap="large")
    left.markdown(receipt, unsafe_allow_html=True)
    with right:
        a, b, c = st.columns(3)
        a.metric("Execution cost", f"${s['cost_usd']:,.2f}")
        b.metric("Per $ traded", f"{s['cost_bps']:.1f} bps")
        c.metric("Of which impact and timing", f"${s['impact_usd']:,.2f}")
        st.subheader("What to change")
        for tip in report.advice(rows, s, alternatives):
            st.markdown(f"- {tip}")
        if result["fees_read"] is not None:
            st.caption(f"Network fees were read for {result['fees_read']} transaction(s) from Solana RPC.")

    df = pd.DataFrame(rows)
    df["outlier"] = [report.is_outlier(r) for r in rows]
    ok = df[df["status"] == "ok"].copy()
    ok["time"] = pd.to_datetime(ok["time"])
    overview, swaps, pools, method = st.tabs(["Overview", "Every swap", "Pools", "Method and limits"])

    with overview:
        ok = ok.sort_values("time")
        ok["running_cost"] = ok["cost_usd"].cumsum()
        st.markdown("**Execution cost adding up over time (USD)**")
        st.altair_chart(alt.Chart(ok).mark_line(color=BLUE, strokeWidth=2, interpolate="step-after").encode(
            x=alt.X("time:T", title=None), y=alt.Y("running_cost:Q", title="USD"),
            tooltip=[alt.Tooltip("time:T", format="%d %b %H:%M"), "pair", alt.Tooltip("volume_usd:Q", format="$,.2f"),
                     alt.Tooltip("cost_usd:Q", format="$,.4f"), alt.Tooltip("running_cost:Q", format="$,.2f")],
        ).properties(height=240))

        col1, col2 = st.columns(2, gap="large")
        with col1:
            st.markdown("**Cost against swap size** (bps, log scale for size)")
            ok["kind"] = ok["outlier"].map({True: "Outlier", False: "Swap"})
            st.altair_chart(alt.Chart(ok[ok["volume_usd"] > 0]).mark_circle(size=90, stroke=SURFACE, strokeWidth=2).encode(
                x=alt.X("volume_usd:Q", scale=alt.Scale(type="log"), axis=alt.Axis(tickCount=5), title="Swap size (USD)"),
                y=alt.Y("cost_bps:Q", title="Cost (bps)"),
                color=alt.Color("kind:N", title=None, scale=alt.Scale(domain=["Swap", "Outlier"], range=[BLUE, ORANGE])),
                tooltip=["pair", "dex", "side", alt.Tooltip("volume_usd:Q", format="$,.2f"),
                         alt.Tooltip("cost_bps:Q", format=".1f"), alt.Tooltip("cost_usd:Q", format="$,.4f")],
            ).properties(height=300))
        with col2:
            st.markdown("**Where the cost came from** (USD, costliest pairs)")
            ok["not_split"] = ok["cost_usd"].where(ok["spread_usd"].isna(), 0.0)
            by_pair = ok.groupby("pair")[["spread_usd", "impact_usd", "not_split", "cost_usd"]].sum()
            by_pair = by_pair.sort_values("cost_usd", ascending=False).head(8).drop(columns="cost_usd")
            long = by_pair.rename(columns={"spread_usd": "Pool spread", "impact_usd": "Impact and timing",
                                           "not_split": "Not split"}).reset_index().melt("pair", var_name="part", value_name="usd")
            st.altair_chart(alt.Chart(long).mark_bar(size=18, cornerRadiusEnd=4, stroke=SURFACE, strokeWidth=2).encode(
                y=alt.Y("pair:N", sort=list(by_pair.index), title=None), x=alt.X("usd:Q", title="USD"),
                color=alt.Color("part:N", title=None, scale=alt.Scale(
                    domain=["Pool spread", "Impact and timing", "Not split"], range=[BLUE, ORANGE, AQUA])),
                tooltip=["pair", "part", alt.Tooltip("usd:Q", format="$,.2f")],
            ).properties(height=300))

        st.markdown("**By swap size**")
        order = [name for _, name in report.BUCKETS]
        by_size = sorted(report.group(rows, report.size_bucket), key=lambda g: order.index(g["key"]))
        st.dataframe(pd.DataFrame(by_size).rename(columns={"key": "size"}), hide_index=True,
                     column_config={"volume_usd": st.column_config.NumberColumn("Volume", format="dollar"),
                                    "cost_usd": st.column_config.NumberColumn("Cost", format="dollar"),
                                    "cost_bps": st.column_config.NumberColumn("Cost (bps)", format="%.1f")})

    with swaps:
        only = st.toggle("Outliers only")
        table = df[df["outlier"]] if only else df
        table = table[["time", "pair", "dex", "side", "volume_usd", "cost_bps", "cost_usd", "tx", "spread_bps", "impact_bps",
                       "benchmark_kind", "benchmark_age_s", "outlier", "sandwich", "network_fee_usd", "status"]]
        st.dataframe(table, hide_index=True, column_config={
            "tx": st.column_config.LinkColumn("Transaction", display_text="Solscan"),
            "volume_usd": st.column_config.NumberColumn("Volume", format="dollar"),
            "cost_bps": st.column_config.NumberColumn("Cost (bps)", format="%.1f"),
            "cost_usd": st.column_config.NumberColumn("Cost", format="$%.4f"),
            "spread_bps": st.column_config.NumberColumn("Pool spread (bps)", format="%.1f"),
            "impact_bps": st.column_config.NumberColumn("Impact and timing (bps)", format="%.1f"),
            "benchmark_kind": "Benchmark", "benchmark_age_s": "Benchmark age (s)",
            "network_fee_usd": st.column_config.NumberColumn("Network fee", format="$%.4f")})
        st.download_button("Download CSV", df.to_csv(index=False), "slippage-receipt.csv", "text/csv")

    with pools:
        st.markdown("**Pools of your biggest pairs, right now.** Spread is what a small trade costs there, "
                    "measured from the pool's latest trades.")
        if alternatives:
            alt_table = pd.DataFrame(alternatives)
            alt_table["pool"] = "https://www.geckoterminal.com/solana/pools/" + alt_table["pool"]
            st.dataframe(alt_table, hide_index=True, column_config={
                "pool": st.column_config.LinkColumn("Pool", display_text=r"pools/(.{6})"),
                "your_volume_usd": st.column_config.NumberColumn("Your volume", format="dollar"),
                "spread_bps_now": st.column_config.NumberColumn("Spread now (bps)", format="%.1f"),
                "volume_24h_usd": st.column_config.NumberColumn("24h volume", format="dollar"),
                "liquidity_usd": st.column_config.NumberColumn("Liquidity", format="dollar")})
        st.markdown("**Your cost by DEX**")
        st.dataframe(pd.DataFrame(report.group(rows, lambda r: r["dex"])).rename(columns={"key": "dex"}), hide_index=True,
                     column_config={"volume_usd": st.column_config.NumberColumn("Volume", format="dollar"),
                                    "cost_usd": st.column_config.NumberColumn("Cost", format="dollar"),
                                    "cost_bps": st.column_config.NumberColumn("Cost (bps)", format="%.1f")})

    with method:
        st.markdown(f"""
- **Benchmark.** For each swap the tool reads the pool's trades in the {report.WINDOW_S // 60} minutes before it and takes the
  average of the latest buy and the latest sell from earlier blocks. That mid price cancels the bid-ask bounce a plain
  last-trade price carries. If only one side traded in the last {report.LOOKBACK_S} s it falls back to the last trade and says so.
- **Cost** = gap between the fill and that mid, times the swap size, in USD. Positive means the wallet paid.
- **Pool spread** = what a small trade costs in that pool at that moment: the median half-gap between adjacent buys and sells.
  On the Orca SOL/USDC 0.04% pool this lands on 4.0 bps.
- **Impact and timing** = cost minus pool spread: the wallet's own size, plus any move between the last trades and its swap.
- **Outlier** = paid {report.OUTLIER_BPS}+ bps over the pool spread. **Sandwich pattern** = another signer trades the same way
  just before the swap and unwinds the same size just after, at a profit. No pattern found is not proof of no attack.
- Swaps whose benchmark is older than {report.STALE_S} s are listed but left out of the totals.
- A multi-hop or split swap appears as one row per pool. Network fees are optional and come from Solana RPC.
""")

st.markdown("[Powered by CoinGecko API](https://www.coingecko.com/en/api?utm_source=slippage-receipt&utm_medium=referral)")
