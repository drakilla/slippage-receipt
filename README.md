# Slippage Receipt

**What did execution really cost a Solana wallet, and what would have made it cheaper?**

Paste a wallet address. Slippage Receipt rebuilds the pool's mid price just before every swap,
prices the gap to the fill in USD, splits it into pool spread and the wallet's own impact,
flags the swaps that paid far too much, and checks whether a cheaper pool existed for the same pair.
Every number links to its transaction.

Built for the Long Tail hackathon, Trading & Financial Markets track.

![Receipt, findings and charts](docs/overview.png)

## What you get

- **A receipt**: total execution cost in USD and bps, split into pool spread, impact and timing.
- **What to change**: plain findings tied to numbers, for example "the pumpswap pool shows 24.7 bps
  for a small trade against 76.7 bps in the pool you used most: about $24 on your volume there".
- **Outliers and a sandwich check**: swaps that paid 20+ bps over the pool's normal spread, and swaps
  that match the classic same-signer sandwich pattern.
- **Pool comparison**: the most traded pools of your biggest pairs, with what a small trade costs in each right now.
- **Every swap** in a table with its benchmark, confidence and Solscan link, plus CSV export.
- **Network and priority fees** per transaction, read from Solana RPC (optional).

![Every swap](docs/swaps.png)
![Pools of the same pair](docs/pools.png)

## Run it

Needs Python 3.10 or newer.

```bash
pip install -r requirements.txt
streamlit run app.py
```

Click **Load the bundled sample report** to see a full report with no API key.

For live wallets, add a CoinGecko API key (Analyst plan or above):

```bash
cp .env.example .env        # then put your key in .env
```

The same report runs in a terminal, and the maths has a self-check:

```bash
python report.py <solana_wallet> [days_back] [--fees] [--save=report.json]
python test_report.py
```

## How CoinGecko API is used

CoinGecko API is the only market-data source. Seven endpoints drive the report:

| Endpoint | What the report does with it |
| --- | --- |
| `/onchain/networks/solana/wallets/{address}/trades` | Reads every swap of the wallet: pool, DEX, tokens, amounts, USD prices |
| `/onchain/networks/solana/pools/{pool}/trades/range` | Reads the pool's trades in the 10 minutes before each swap: mid price, pool spread, sandwich check |
| `/onchain/networks/solana/pools/multi/{addresses}` | Pool names, liquidity and 24h volume |
| `/onchain/networks/solana/tokens/{token}/pools` | Finds the other pools of the same pair |
| `/onchain/networks/solana/pools/{pool}/trades` | Latest trades of each candidate pool, for its spread right now |
| `/onchain/networks/solana/trending_pools` | Picks a live example wallet |
| `/coins/solana/market_chart/range` | SOL/USD history, to price network fees at the time of each transaction |

## How Solana is used

- The whole report is built on Solana onchain data: a Solana wallet's swaps and the Solana DEX pools
  they went through (Orca, Raydium, Meteora, PumpSwap and others).
- Network and priority fees come straight from Solana RPC (`getTransaction`), counted only when the
  wallet itself paid them. Set `SOLANA_RPC_URL` to use your own endpoint.
- Every swap links to its transaction on Solscan and every pool to its page.

## Method

For each swap, in the pool's quote token:

- **Benchmark** = average of the latest buy and the latest sell in the pool, taken from blocks before
  the swap. A plain last-trade price carries bid-ask bounce; the two-sided mid cancels it. If only one
  side traded in the last 120 seconds, the report falls back to the last trade and says so.
- **Cost** = (fill - benchmark) x size for a buy, the reverse for a sell, converted to USD with the
  quote token's price from the same trade record.
- **Pool spread** = what a small trade costs there at that moment: the median half-gap between
  adjacent buys and sells.
- **Impact and timing** = cost minus pool spread.
- **Sandwich pattern** = another signer trades the same way in the same or previous block, then unwinds
  the same size in the same or next block at a profit. A flagged swap is priced against the mid from
  before the attack.

### Does the benchmark hold up?

On the Orca SOL/USDC pool with a 0.04% fee, the pool spread measured from raw trades is **4.0 bps**,
and a wallet that traded $91k there came out at 4.0 bps overall: $34.86 of spread and $1.52 of impact.
The 0.01% and 0.02% Orca pools of the same pair measure 1.0 and 2.0 bps. The estimate lands on the fee
without being told it.

## Limits

- In a fast market, part of "impact and timing" is the price moving between the last trades and the swap,
  not only the wallet's own size.
- A swap whose benchmark is older than 300 seconds is listed as `stale benchmark` and left out of totals.
- The sandwich check sees the same-signer pattern only. No pattern found is not proof of no attack.
- The public Solana RPC is slow and does not hold every transaction, so network fees cover the newest
  25 transactions unless you set your own RPC.
- A multi-hop or split swap appears as one row per pool. One report covers up to 30 days and 600 swaps.

## Built during the hackathon

Everything in this repository was written from 3 December 2026, during the Long Tail build window.

Powered by [CoinGecko API](https://www.coingecko.com/en/api).
