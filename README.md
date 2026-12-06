# PnL Autopsy Agent for Solana Treasuries

**CoinGecko "Long Tail" Hackathon — AI Agents track (Superteam Earn)**

Every treasury dashboard tells you *that* a wallet lost money. This agent tells you
**why** — and proves it with data you can re-fetch yourself.

For each holding in a Solana wallet (any wallet: DAO treasury, Squads vault signer,
team multisig), the agent decomposes the 24h move into three parts:

| Component | Meaning |
|---|---|
| **Market effect** | What the token's CoinGecko category did in the same window |
| **Ecosystem effect** | What SOL did (context, always shown) |
| **Idiosyncratic effect** | `token_change − category_change` — the part that is the token's own fault, or its own credit |

On top of that it runs a **decoupling detector**: today's token-vs-SOL spread as a
z-score against the token's own 30-day daily-spread distribution. When a token breaks
away from its market (idiosyncratic move **and** |z| ≥ 2), the agent raises a
"TOKEN-SPECIFIC STRESS / STRENGTH" verdict — the signal a treasury manager actually
needs, because a sector-wide dip needs no action, but a token breaking away does.

Plus onchain risk flags read live from Solana: mint authority still live, freeze
authority live (USDC-class issuers will flag — correctly), and, with a CoinGecko
Analyst/Pro key, top-10 holder concentration and deepest-pool liquidity.

## Why this is not one of the listing's starter ideas

The listing suggests due-diligence memos, "why did it move" explainers, treasury
watchers, pool scouts and trade price-checkers. This agent is different in kind:

1. **Attribution, not narration.** It never free-writes reasons. It subtracts a
   measured benchmark from a measured move, per token, then value-weights the
   result into portfolio-level *market effect* vs *selection effect* in %.
2. **Decoupling statistics.** The z-score detector compares a token against *its own
   history*, not a fixed % threshold — quiet tokens and volatile tokens get
   appropriately different alarm sensitivities.
3. **Autonomous monitoring with deduped alerts.** `--monitor` polls on an interval,
   alerts only on *new* decoupling incidents (hourly dedup per token/verdict), and
   POSTs JSON to any webhook (Discord/Telegram bridge/your own endpoint).
4. **Provenance-first.** Every figure in the JSON report carries the exact
   CoinGecko endpoint or Solana RPC method it came from, with fetch timestamp and
   status. Anything unfetchable is reported as unavailable **with the error** —
   never invented. Unlisted tokens come back `UNATTRIBUTABLE`, not hallucinated.

## Quick start (judge? start here)

Stdlib-only Python 3. No dependencies, no build step.

```bash
# 1. Offline demo on clearly-labeled synthetic data (works with no network/key):
python3 attribution_agent.py --synthetic-demo --out sample.json --html dashboard.html

# 2. Live, single token (mint address, or CoinGecko id like "jupiter"):
python3 attribution_agent.py token EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v

# 3. Live, whole Solana wallet -> JSON report + HTML dashboard:
python3 attribution_agent.py wallet <SOLANA_ADDRESS> --top 8 \
    --out report.json --html dashboard.html
open dashboard.html

# 4. Autonomous mode: alert on new decoupling incidents
python3 attribution_agent.py wallet <SOLANA_ADDRESS> --monitor --interval 600 \
    --webhook https://your-discord-or-bridge-url
```

Optional environment (set real env vars, **or** put them in a local `.env` file —
see `.env.example`; the real `.env` is gitignored and chmod 600, never commit it) :

| Variable | Effect |
|---|---|
| `COINGECKO_API_KEY` (Analyst/Pro hackathon key) | Used as `x-cg-pro-api-key` on pro-api (auto-detected; falls back to Demo mode if the key is a demo key). Unlocks onchain endpoints: batch phase-1 pricing, top-holders, pools. |
| `CG_PRO_API_KEY` / `CG_DEMO_API_KEY` | Explicit pro/demo key overrides when you prefer separate variables. |
| `SOLANA_RPC_URL` | Your own Solana RPC (recommended; public RPCs rate-limit). |

## Live demo

- **Hosted dashboard (auto-refreshed daily):** https://garap756.github.io/pnl-autopsy-agent/
  GitHub Pages snapshot regenerated every day at 07:17 UTC by
  `.github/workflows/refresh-dashboard.yml` (uses the `COINGECKO_API_KEY` repo
  secret when present; degrades to public endpoints without it).
- **Run it live yourself:** `python3 attribution_agent.py --serve --port 8000`
  serves the same dashboard recomputed on each request (cached 5 min);
  append `?wallet=<solana-address>` to analyze any wallet.

## How it works

```
wallet ──Solana RPC getTokenAccountsByOwner (legacy + Token-2022)──► holdings ─┐
                                                                               │
phase 1: batch onchain prices (with key) ──► top-N by USD value                │
         └─ no key: sequential CoinGecko contract lookups, capped (--max-price-checks)
phase 2 per token:                                                             │
  /coins/solana/contract/{mint}        → price, 24h/7d change, categories      │
  /coins/categories/{id}               → benchmark 24h change                  │
  /coins/{id}/market_chart?days=30     → decoupling z-score vs SOL             │
  Solana RPC getAccountInfo (mint)     → mint/freeze authority flags           │
  /onchain/.../top_holders, /pools     → concentration + liquidity (key only)  │
                                                                               ▼
   verdict per token  +  portfolio market/selection decomposition  +  dashboard
```

Methodology details and caveats are embedded in every report (`methodology` field):
portfolio changes are value-weighted with **current** balances (an attribution of
today's treasury, not a traded-PnL ledger); the decoupling z-score floors the
30-day spread std at 0.25pp so near-perfect SOL-trackers don't produce absurd
z-values; SOL compares against itself (idiosyncratic = 0 by construction).

## Tests

```bash
python3 -m unittest discover -s tests -v   # 15 offline tests, synthetic market
```

Cover the decomposition math, the decoupling detector (including the zero-variance
edge case caught during development), SOL self-benchmarking, and the full wallet
pipeline on synthetic holdings.

## Live verification status (honest)

Verified live during development (artifacts in `evidence/`):

- **Key-enabled full wallet run** on a real treasury wallet (Jupiter Team Hot
  Wallet, publicly disclosed; its 126,376,933 JUP balance matches their published
  audit figure): phase-1 batch pricing priced 18/57 mints; the JUP position
  (~$26.0M) read +15.68% 24h with idiosyncratic +8.64% → TOKEN-SPECIFIC
  OUTPERFORMANCE, top-10 holder concentration 64.7% flagged from the onchain
  holders endpoint. Portfolio decomposition: market +7.04% vs selection +8.64%.
  38 junk-token dust holdings correctly returned UNATTRIBUTABLE.
  (`evidence/report_jupiter_hot_key_live.json`)
- **Token mode on USDC** (real mint, Analyst key): full attribution — price
  $0.9996, category benchmark "fiat-backed-stablecoin", idiosyncratic −0.06% →
  SYSTEMIC; mint/freeze authority flags live via Solana RPC; top-10 holders
  38.9% and deepest-pool reserve from onchain endpoints.
  (`evidence/token_usdc_key_live.json`)
- **Key-mode auto-detection**: an Analyst-class key only works on pro-api with
  `x-cg-pro-api-key` (verified: holders/pools/batch-pricing succeed there and
  fail as demo elsewhere); the client tries Pro first and falls back to Demo,
  remembering what worked.
- **Wallet holdings fetch** on a real wallet (signer of a Jupiter multisig
  transaction cited in their Feb-2025 community audit): 10 aggregated holdings
  across legacy SPL Token. (`evidence/report_jupiter_signer_live.json`)
- **Synthetic end-to-end**: ALPHA −12% vs category −2% → TOKEN-SPECIFIC STRESS
  (z ≈ −4); BETA tracking its sector → SYSTEMIC. (`sample_report_synthetic.json`)

Known environment notes (not code defects): without a key, CoinGecko's public
tier from shared egress IPs rate-limits hard (~a handful of calls/minute), so
rows degrade to `UNATTRIBUTABLE` with the 429 recorded — exactly the designed
degradation; with the Analyst key the full wallet run above completes.
Token-2022 program filtering was rejected by the
public `api.mainnet-beta` RPC (`unrecognized Token program id`); legacy holdings
are always fetched, and Token-2022 support activates on RPCs that accept it.

## Eligibility notes (per listing rules)

- Built during the hackathon window; CoinGecko data is the core of the product
  (benchmarks, history, categories, onchain prices/holders/pools).
- Solana integration is real: holdings, mint security and (optionally) wallet
  monitoring are read from Solana RPC; no funds are ever moved — the agent
  advises and alerts, humans decide.
- No API keys in code or repo; keys come from env vars only.
