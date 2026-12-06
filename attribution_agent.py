#!/usr/bin/env python3
"""
PnL Autopsy Agent for Solana Treasuries  (CoinGecko Long Tail hackathon, AI Agents track)

The idea no listing idea covers: every treasury dashboard tells you *that* a wallet
lost money. This agent tells you *why* — by decomposing each holding's move into

  1. MARKET effect     — what its CoinGecko category did in the same window
  2. ECOSYSTEM effect  — what SOL did (context)
  3. IDIOSYNCRATIC     — the part that is the token's own fault / own credit:
                         total_change - category_change

...and flags DECOUPLING: tokens whose daily spread vs SOL today is a statistical
outlier (z-score) against their own 30-day spread distribution. That is the
signal a treasury manager actually needs: "the market is fine, this specific
token is breaking away" — hours before generic price alerts mean anything.

Every figure in the report carries the CoinGecko endpoint (or Solana RPC call)
it came from and a fetch timestamp. Anything that could not be fetched (e.g.
top-holders needs an Analyst/Pro key) is reported as unavailable with the
error — never invented.

Stdlib only. Runs with no API key (public CoinGecko endpoints + public Solana
RPC); richer with COINGECKO_API_KEY / CG_PRO_API_KEY / CG_DEMO_API_KEY set.

Usage:
  python3 attribution_agent.py wallet <SOLANA_ADDRESS> [--top 8] [--out report.json] [--html dash.html]
  python3 attribution_agent.py token <MINT_OR_COINGECKO_ID>
  python3 attribution_agent.py wallet <ADDR> --monitor --interval 600 --webhook https://...
  python3 attribution_agent.py --synthetic-demo
"""
from __future__ import annotations

import argparse
import html
import json
import math
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path


def load_dotenv(path: str | None = None) -> str | None:
    """Load KEY=VALUE pairs from a local .env file into os.environ (no override).

    Secret storage contract:
    - The real .env is LOCAL ONLY: gitignored, chmod 600. Never commit/share it;
      .env.example (placeholders only) is the committable template.
    - Discovery order when path is None: ./.env (cwd), then <script dir>/.env.
    - Existing environment variables always win over .env values.
    - Empty values are skipped (placeholders behave as unset), values are never
      printed, and a loose-permission .env triggers a stderr warning.
    Returns the loaded path, or None if no file was found/read.
    """
    candidates = [Path(path)] if path else [
        Path.cwd() / ".env",
        Path(__file__).resolve().parent / ".env",
    ]
    target = next((c for c in candidates if c.is_file()), None)
    if target is None:
        return None
    try:
        if target.stat().st_mode & 0o077:
            print(f"WARNING: {target} is readable by group/others — run: chmod 600 {target}",
                  file=sys.stderr)
    except OSError:
        pass
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and value:
            os.environ.setdefault(key, value)
    return str(target)


load_dotenv()  # before any os.getenv-based config below (SOLANA_RPC etc.)

CG_PUBLIC = "https://api.coingecko.com/api/v3"
CG_PRO = "https://pro-api.coingecko.com/api/v3"
SOLANA_RPC = os.getenv("SOLANA_RPC_URL", "https://api.mainnet-beta.solana.com")
# Public RPC endpoints are rate-limited from shared egress IPs; try fallbacks
# before giving up. Override the whole list with SOLANA_RPC_URL (single URL).
SOLANA_RPC_FALLBACKS = [
    "https://solana-rpc.publicnode.com",
    "https://rpc.ankr.com/solana",
]
SOL_MINT = "So11111111111111111111111111111112"
UA = "pnl-autopsy-agent/1.0 (hackathon; contact: via Superteam listing)"
FETCHED = {}  # url -> (fetched_at_iso, ok, detail) provenance log


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def http_json(url: str, headers: dict | None = None, timeout: int = 25):
    hdrs = {"User-Agent": UA, "accept": "application/json", **(headers or {})}
    last_exc = None
    for attempt in range(3):
        req = urllib.request.Request(url, headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", "replace")
            FETCHED[url] = (now_iso(), True, "200 OK")
            return json.loads(body)
        except urllib.error.HTTPError as e:
            detail = f"HTTP {e.code}"
            if e.code == 429:
                detail += " (rate limited — retry later or set an Analyst/Pro key)"
            FETCHED[url] = (now_iso(), False, detail)
            last_exc = RuntimeError(f"{detail} for {url}")
            if e.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise last_exc from e
        except Exception as e:  # network, JSON, timeout
            FETCHED[url] = (now_iso(), False, f"{type(e).__name__}: {e}")
            last_exc = e
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            raise
    raise last_exc  # unreachable, kept for type-checkers


def rpc(method: str, params):
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    data = json.dumps(payload).encode()
    # Provenance key distinguishes same-method calls with different params
    # (e.g. the two token programs) so later calls don't overwrite earlier ones.
    hint = ""
    if method == "getTokenAccountsByOwner" and len(params) > 1 and isinstance(params[1], dict):
        hint = f":programId={params[1].get('programId','?')[-6:]}"
    endpoints = [SOLANA_RPC] + ([] if os.getenv("SOLANA_RPC_URL") else SOLANA_RPC_FALLBACKS)
    errors = []
    for ep in endpoints:
        req = urllib.request.Request(
            ep, data=data,
            headers={"User-Agent": UA, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                out = json.loads(r.read().decode("utf-8", "replace"))
            FETCHED[f"solana-rpc:{method}{hint}@{ep}"] = (now_iso(), True, "200 OK")
            if "error" in out:
                raise RuntimeError(str(out["error"]))
            return out["result"]
        except Exception as e:
            FETCHED[f"solana-rpc:{method}{hint}@{ep}"] = (now_iso(), False, str(e))
            errors.append(f"{ep}: {e}")
    raise RuntimeError("all Solana RPC endpoints failed — " + "; ".join(errors))


# ---------------------------------------------------------------- Solana side
def wallet_holdings(address: str) -> list[dict]:
    """Token + native balances of a Solana wallet via public RPC.
    Covers BOTH the legacy SPL Token program and Token-2022; multiple token
    accounts of the same mint are aggregated (uiAmount sums)."""
    holdings_by_mint: dict[str, dict] = {}
    lamports = rpc("getBalance", [address]).get("value", 0)
    if lamports:
        holdings_by_mint[SOL_MINT] = {"mint": SOL_MINT, "symbol": "SOL",
                                      "amount": lamports / 1e9, "decimals": 9, "native": True}
    for program in ("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEB"):
        try:
            res = rpc("getTokenAccountsByOwner",
                      [address, {"programId": program}, {"encoding": "jsonParsed"}])
        except Exception:
            continue  # one program failing must not lose the other program's holdings
        for acct in res.get("value", []):
            info = acct["account"]["data"]["parsed"]["info"]
            amt = info["tokenAmount"]
            ui = amt.get("uiAmount")
            if ui is None or ui == 0:
                continue
            mint = info["mint"]
            if mint in holdings_by_mint:
                holdings_by_mint[mint]["amount"] += ui
            else:
                holdings_by_mint[mint] = {"mint": mint, "symbol": None, "amount": ui,
                                          "decimals": amt["decimals"], "native": False}
    return list(holdings_by_mint.values())


def mint_security(mint: str) -> dict:
    """Mint/freeze authority flags read straight from the Solana mint account."""
    acct = rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
    out = {"mint_authority_live": None, "freeze_authority_live": None,
           "source": "solana-rpc:getAccountInfo(jsonParsed)"}
    val = (acct or {}).get("value") or {}
    parsed = ((val.get("data") or {}).get("parsed") or {}).get("info") or {}
    if parsed:
        out["mint_authority_live"] = parsed.get("mintAuthority") is not None
        out["freeze_authority_live"] = parsed.get("freezeAuthority") is not None
        out["supply_ui"] = (parsed.get("supply") or {})
    return out


# ---------------------------------------------------------------- CoinGecko side
class CoinGeckoMarket:
    def __init__(self):
        self._cat_id_by_name = None
        self._cache: dict = {}
        self._preferred_mode: str | None = None  # "pro" | "demo" | "public", learned on first success

    def _attempts(self) -> list[tuple[str, str, dict]]:
        """(mode, base, headers) in the order to try.

        Key-type reality (verified live against the docs' endpoints):
        - Analyst/Pro keys ONLY work on pro-api.coingecko.com + x-cg-pro-api-key.
        - Demo keys ONLY work on api.coingecko.com + x-cg-demo-api-key.
        COINGECKO_API_KEY is ambiguous (hackathon Analyst key vs demo key), so it
        is tried as Pro first and falls back to Demo, remembering what worked.
        Explicit CG_PRO_API_KEY / CG_DEMO_API_KEY are unambiguous: no fallback.
        """
        pro_key = os.getenv("CG_PRO_API_KEY")
        cg_key = os.getenv("COINGECKO_API_KEY")
        demo_key = os.getenv("CG_DEMO_API_KEY")
        modes: dict[str, tuple[str, str, dict]] = {}
        if pro_key:
            modes["pro"] = ("pro", CG_PRO, {"x-cg-pro-api-key": pro_key})
        if cg_key and "pro" not in modes:  # explicit CG_PRO_API_KEY takes precedence
            modes["pro"] = ("pro", CG_PRO, {"x-cg-pro-api-key": cg_key})
            modes["demo"] = ("demo", CG_PUBLIC, {"x-cg-demo-api-key": cg_key})
        if demo_key:
            modes["demo"] = ("demo", CG_PUBLIC, {"x-cg-demo-api-key": demo_key})
        if not modes:
            modes["public"] = ("public", CG_PUBLIC, {})
        ordered = list(modes.values())
        if self._preferred_mode:  # learned working mode goes first
            ordered.sort(key=lambda m: m[0] != self._preferred_mode)
        return ordered

    # Back-compat helpers (used by probes/README): first-choice base/headers.
    def _headers(self):
        return self._attempts()[0][2]

    def _base(self):
        return self._attempts()[0][1]

    def _get(self, path: str):
        if path in self._cache:
            return self._cache[path]
        attempts = self._attempts()
        last_exc = None
        for mode, base, headers in attempts:
            try:
                out = http_json(f"{base}{path}", headers)
                self._preferred_mode = mode
                self._cache[path] = out
                return out
            except Exception as e:
                last_exc = e
                # Fall back to the next key mode ONLY for auth failures (401) or
                # while no mode has succeeded yet (initial discovery). A 404/400
                # on the already-working mode is a real endpoint answer — retrying
                # it as demo mode would just record a second, misleading failure.
                if self._preferred_mode is not None and "HTTP 401" not in str(e)[:12]:
                    break
        raise last_exc

    def token_by_mint(self, mint: str) -> dict | None:
        """Resolve a Solana mint to CoinGecko coin data (core attribution data)."""
        if mint == SOL_MINT:
            data = self._get("/coins/solana")
        else:
            data = self._get(f"/coins/solana/contract/{urllib.parse.quote(mint)}")
        md = data.get("market_data") or {}
        def usd_change(key):
            block = md.get(key) or {}
            return block.get("usd") if isinstance(block, dict) else None
        cats = data.get("categories") or []
        return {
            "cg_id": data.get("id"),
            "name": data.get("name"),
            "symbol": (data.get("symbol") or "").upper(),
            "categories": cats,
            "price_usd": (md.get("current_price") or {}).get("usd"),
            "change_24h_pct": usd_change("price_change_percentage_24h_in_currency"),
            "change_7d_pct": usd_change("price_change_percentage_7d_in_currency"),
            "market_cap_usd": (md.get("market_cap") or {}).get("usd"),
        }

    def price_by_mint_onchain(self, mint: str) -> float | None:
        """Fallback price for tokens not listed on CoinGecko (onchain simple price)."""
        try:
            data = self._get(
                f"/onchain/simple/networks/solana/token_price/{urllib.parse.quote(mint)}")
            attrs = ((data.get("data") or {}).get("attributes") or {})
            return attrs.get("token_prices", {}).get(mint)
        except Exception:
            return None

    def batch_prices_onchain(self, mints: list[str]) -> dict[str, float]:
        """Phase-1 USD prices for many mints in chunked calls (onchain simple
        price by token address). Needs a Demo/Analyst/Pro key upstream (401
        without); returns {} on failure so the caller falls back — the failure
        itself is recorded in FETCHED provenance."""
        out: dict[str, float] = {}
        for i in range(0, len(mints), 25):
            chunk = mints[i:i + 25]
            addr = ",".join(urllib.parse.quote(m) for m in chunk)
            try:
                data = self._get(f"/onchain/simple/networks/solana/token_price/{addr}")
            except Exception:
                return out
            prices = (((data.get("data") or {}).get("attributes") or {}).get("token_prices") or {})
            for mint, p in prices.items():
                try:
                    out[mint] = float(p)
                except (TypeError, ValueError):
                    pass
        return out

    def category_change_24h(self, category_name: str) -> tuple[float | None, str | None]:
        # Non-raising by contract: a failed benchmark fetch must degrade to the
        # SOL fallback in the caller, never crash the whole attribution.
        try:
            if self._cat_id_by_name is None:
                rows = self._get("/coins/categories")
                self._cat_id_by_name = {r["name"].lower(): r["id"] for r in rows if r.get("name")}
            cat_id = self._cat_id_by_name.get(category_name.lower())
            if not cat_id:
                return None, None
            data = self._get(f"/coins/categories/{urllib.parse.quote(cat_id)}")
        except Exception:
            return None, None
        for key in ("market_cap_change_24h_percentage", "market_cap_change_24h"):
            try:
                return float(data[key]), cat_id
            except (KeyError, TypeError, ValueError):
                continue
        return None, cat_id

    def daily_prices(self, cg_id: str, days: int = 30) -> dict[str, float]:
        data = self._get(
            f"/coins/{urllib.parse.quote(cg_id)}/market_chart?vs_currency=usd&days={days}&interval=daily")
        by_day = {}
        for ts_ms, price in data.get("prices", []):
            day = datetime.fromtimestamp(ts_ms / 1000, tz=timezone.utc).date().isoformat()
            by_day[day] = float(price)  # last print of the day wins
        return by_day

    def onchain_extras(self, mint: str) -> dict:
        """Top-holder concentration + deepest pool. Analyst/Pro-gated upstream:
        failures are reported, never disguised as data. With NO key configured
        these endpoints are gated, so we skip instead of burning rate-limit
        quota on guaranteed 401s (set COINGECKO_API_KEY to enable)."""
        out: dict = {"top_holders": None, "deepest_pool_usd_reserve": None, "notes": []}
        if not (os.getenv("CG_PRO_API_KEY") or os.getenv("COINGECKO_API_KEY")
                or os.getenv("CG_DEMO_API_KEY")):
            out["notes"].append("top_holders/pools skipped: onchain endpoints need a "
                                "Demo/Analyst/Pro key — set COINGECKO_API_KEY to enable")
            return out
        def _f(x):  # onchain numeric fields arrive as strings ("23.1372") — coerce
            try:
                return float(x)
            except (TypeError, ValueError):
                return None
        try:
            th = self._get(f"/onchain/networks/solana/tokens/{urllib.parse.quote(mint)}/top_holders")
            holders = (((th.get("data") or {}).get("attributes") or {}).get("holders") or [])
            pcts = [v for v in (_f(h.get("percentage") or h.get("percent")) for h in holders)
                    if v is not None]
            if pcts:
                out["top_holders"] = {
                    "top1_pct": round(max(pcts), 3),
                    "top10_pct": round(sum(sorted(pcts, reverse=True)[:10]), 3),
                    "holders_returned": len(holders),
                    "source": "coingecko:onchain/networks/solana/tokens/{mint}/top_holders",
                }
        except Exception as e:
            out["notes"].append(f"top_holders unavailable: {e} (needs Analyst/Pro key)")
        try:
            pools = self._get(f"/onchain/networks/solana/tokens/{urllib.parse.quote(mint)}/pools")
            rows = pools.get("data") or []
            reserves = []
            for r in rows:
                usd = _f((r.get("attributes") or {}).get("reserve_in_usd")
                         or (r.get("attributes") or {}).get("fdv_usd"))
                if usd is not None:
                    reserves.append(usd)
            if reserves:
                out["deepest_pool_usd_reserve"] = max(reserves)
                out["pool_source"] = "coingecko:onchain/networks/solana/tokens/{mint}/pools"
        except Exception as e:
            out["notes"].append(f"pools unavailable: {e} (needs Analyst/Pro key)")
        return out


# ---------------------------------------------------------------- attribution math (pure, testable)
def daily_returns(prices_by_day: dict[str, float]) -> dict[str, float]:
    days = sorted(prices_by_day)
    rets = {}
    for prev, cur in zip(days, days[1:]):
        if prices_by_day[prev]:
            rets[cur] = prices_by_day[cur] / prices_by_day[prev] - 1.0
    return rets


def decoupling_zscore(token_prices: dict, sol_prices: dict, spread_24h_pct: float | None) -> dict:
    """Today's token-vs-SOL spread as a z-score against the token's own
    30d daily spread distribution. This is the decoupling detector."""
    tr, sr = daily_returns(token_prices), daily_returns(sol_prices)
    spreads = [(tr[d] - sr[d]) * 100 for d in tr.keys() & sr.keys()]
    if len(spreads) < 7 or spread_24h_pct is None:
        return {"z": None, "n_days": len(spreads), "method": "insufficient history"}
    sd = statistics.pstdev(spreads)
    # Floor the std: a token that has tracked SOL almost perfectly for 30d has
    # sd~0, which makes any nonzero spread an absurd z. 0.25pp is the minimum
    # daily-spread scale we treat as meaningful decoupling evidence.
    sd_eff = max(sd, 0.25)
    z = (spread_24h_pct - statistics.mean(spreads)) / sd_eff
    return {"z": round(z, 3), "n_days": len(spreads),
            "spread_mean_pct": round(statistics.mean(spreads), 3),
            "spread_std_pct": round(sd, 3),
            "spread_std_used_pct": round(sd_eff, 3),
            "method": "z of 24h (token-SOL) spread vs 30d daily spread distribution; std floored at 0.25pp"}


def classify(change_24h, category_or_sol_24h, z, risk_flags: list[str]) -> dict:
    idio = None if change_24h is None or category_or_sol_24h is None else round(change_24h - category_or_sol_24h, 3)
    if idio is None:
        verdict = "UNATTRIBUTABLE — missing market data (see sources)"
    elif idio <= -3.0 and (z is not None and z <= -2):
        verdict = "TOKEN-SPECIFIC STRESS — breaking away from market downside"
    elif idio >= 3.0 and (z is not None and z >= 2):
        verdict = "TOKEN-SPECIFIC STRENGTH — breaking away from market upside"
    elif idio <= -1.5:
        verdict = "TOKEN-SPECIFIC WEAKNESS — underperforming its sector"
    elif idio >= 1.5:
        verdict = "TOKEN-SPECIFIC OUTPERFORMANCE"
    else:
        verdict = "SYSTEMIC — moving with its sector, not against it"
    return {"verdict": verdict, "idiosyncratic_24h_pct": idio, "risk_flags": risk_flags}


def analyze_token(market, mint: str, amount: float | None, sol_prices: dict,
                  sol_change_24h: float | None, security_fn=None) -> dict:
    row: dict = {"mint": mint, "amount": amount}
    tok = None
    error = None
    try:
        tok = market.token_by_mint(mint)
    except Exception as e:
        error = str(e)
    if not tok or tok.get("price_usd") is None:
        price = market.price_by_mint_onchain(mint) if hasattr(market, "price_by_mint_onchain") else None
        if price is not None:
            tok = {"cg_id": None, "name": None, "symbol": None, "categories": [],
                   "price_usd": float(price), "change_24h_pct": None, "change_7d_pct": None,
                   "market_cap_usd": None}
            row["price_source"] = "coingecko:onchain/simple/networks/solana/token_price/{mint} (unlisted token; no category attribution possible)"
        else:
            row.update({"price_usd": None, "error": error or "token not resolvable on CoinGecko",
                        "verdict": "UNATTRIBUTABLE — no CoinGecko price for this mint"})
            return row

    row.update({
        "cg_id": tok.get("cg_id"), "name": tok.get("name"),
        "symbol": tok.get("symbol"),
        "price_usd": tok.get("price_usd"),
        "change_24h_pct": tok.get("change_24h_pct"),
        "change_7d_pct": tok.get("change_7d_pct"),
        "market_cap_usd": tok.get("market_cap_usd"),
        "categories": tok.get("categories") or [],
    })
    if amount is not None:
        row["value_usd"] = round(amount * tok["price_usd"], 2)

    # benchmark: first category that resolves, else SOL (labeled as such).
    # SOL itself is the ecosystem benchmark, so it compares against itself
    # (idiosyncratic = 0 by construction) rather than against its own category.
    bench_change, bench_label, bench_source = None, None, None
    if mint == SOL_MINT:
        bench_change, bench_label = row["change_24h_pct"], "solana (self-benchmark: SOL vs SOL)"
        bench_source = "coingecko:coins/solana market_data (native SOL is its own ecosystem benchmark)"
    for cat in ([] if bench_change is not None else row["categories"]):
        ch, cat_id = market.category_change_24h(cat)
        if ch is not None:
            bench_change, bench_label = ch, f"category:{cat_id} ({cat})"
            bench_source = "coingecko:coins/categories/{id} market_cap_change_24h_percentage"
            break
    if bench_change is None:
        bench_change, bench_label = sol_change_24h, "solana-ecosystem (SOL 24h; token has no resolvable CoinGecko category)"
        bench_source = "coingecko:simple/price ids=solana include_24hr_change"
    row["benchmark_24h_pct"] = bench_change
    row["benchmark_label"] = bench_label
    row["benchmark_source"] = bench_source

    # decoupling vs SOL (needs a cg_id for history)
    decouple = {"z": None, "method": "no CoinGecko id — no price history available"}
    if tok.get("cg_id") and sol_change_24h is not None and row["change_24h_pct"] is not None:
        try:
            tprices = market.daily_prices(tok["cg_id"], 30)
            decouple = decoupling_zscore(tprices, sol_prices,
                                         row["change_24h_pct"] - sol_change_24h)
        except Exception as e:
            decouple = {"z": None, "method": f"history fetch failed: {e}"}
    row["decoupling_vs_sol"] = decouple

    flags: list[str] = []
    if mint != SOL_MINT and security_fn is not None:
        try:
            sec = security_fn(mint)
            row["security"] = sec
            if sec.get("mint_authority_live"):
                flags.append("mint authority still live — supply can be inflated")
            if sec.get("freeze_authority_live"):
                flags.append("freeze authority live — wallet balances can be frozen")
        except Exception as e:
            row["security"] = {"error": str(e)}
    extras = market.onchain_extras(mint) if hasattr(market, "onchain_extras") else {"notes": []}
    row["onchain_extras"] = extras
    th = extras.get("top_holders") or {}
    if th.get("top10_pct") is not None and th["top10_pct"] >= 50:
        flags.append(f"holder concentration high: top10 hold {th['top10_pct']}% (CoinGecko top_holders)")
    reserve = extras.get("deepest_pool_usd_reserve")
    if reserve is not None and reserve < 50_000:
        flags.append(f"deepest DEX pool only ${reserve:,.0f} reserve — thin liquidity amplifies any sell pressure")

    cls = classify(row["change_24h_pct"], bench_change, decouple.get("z"), flags)
    row.update(cls)
    row["contribution_to_portfolio_24h_pct"] = None  # filled by wallet analysis
    return row


def analyze_wallet(market, address: str, top: int = 8, security_fn=None,
                   holdings_fn=None, max_price_checks: int = 30) -> dict:
    holdings = (holdings_fn or wallet_holdings)(address)
    cg = market
    sol = cg.token_by_mint(SOL_MINT)
    sol_change = sol.get("change_24h_pct") if sol else None
    sol_prices = {}
    try:
        sol_prices = cg.daily_prices("solana", 30)
    except Exception:
        pass

    # Phase 1: pick the top-N holdings BY USD VALUE for deep attribution.
    # With a key: one batch-priced pass over all mints. Without: sequential
    # contract lookups capped at max_price_checks (RPC order) — reported openly.
    mints = [h["mint"] for h in holdings]
    batch = cg.batch_prices_onchain(mints) if hasattr(cg, "batch_prices_onchain") else {}
    if batch:
        phase_note = (f"phase-1 batch onchain prices for {len(batch)}/{len(mints)} mints "
                      f"(coingecko:onchain/simple/networks/solana/token_price/{{addresses}})")
        candidates = sorted(holdings,
                            key=lambda h: (h["amount"] * batch[h["mint"]]) if h["mint"] in batch else -1,
                            reverse=True)
    else:
        phase_note = (f"phase-1 batch pricing unavailable (no key or upstream error — see sources); "
                      f"fell back to sequential lookup capped at {max_price_checks} holdings "
                      f"(RPC return order, NOT value-sorted)")
        candidates = holdings[:max_price_checks] if len(holdings) > max_price_checks else holdings

    priced = []
    for h in candidates:
        row = analyze_token(cg, h["mint"], h["amount"], sol_prices, sol_change, security_fn)
        time.sleep(0.4)  # courtesy pacing: public CoinGecko tier 429s on bursts
        if not h.get("symbol"):
            h["symbol"] = row.get("symbol")
        row["symbol"] = row.get("symbol") or h.get("symbol") or h["mint"][:6]
        priced.append(row)
    priced.sort(key=lambda r: (r.get("value_usd") or 0), reverse=True)
    total_value = sum(r.get("value_usd") or 0 for r in priced)
    rows = priced[:top]
    truncated = len(priced) - len(rows)

    port_change = port_market = port_idio = 0.0
    covered = 0
    for r in rows:
        if not total_value:
            break
        w = (r.get("value_usd") or 0) / total_value
        r["weight_pct"] = round(w * 100, 3)
        if r.get("change_24h_pct") is not None:
            contrib = w * r["change_24h_pct"]
            r["contribution_to_portfolio_24h_pct"] = round(contrib, 4)
            port_change += contrib
            covered += w
            if r.get("benchmark_24h_pct") is not None and r.get("idiosyncratic_24h_pct") is not None:
                port_market += w * r["benchmark_24h_pct"]
                port_idio += w * r["idiosyncratic_24h_pct"]
    report = {
        "agent": "PnL Autopsy Agent for Solana Treasuries",
        "generated_at": now_iso(),
        "wallet": address,
        "methodology": {
            "decomposition": "idiosyncratic_24h_pct = token 24h change - benchmark 24h change "
                             "(benchmark = token's CoinGecko category, else SOL; label per-row)",
            "decoupling": "z-score of 24h (token-SOL) spread vs the token's own 30d daily spread distribution (min 7 days)",
            "portfolio_effects": "value-weighted sums over the analyzed (top-N by value) holdings using CURRENT balances; "
                                 "weights therefore describe today's treasury, and 24h portfolio change is an approximation, not a traded-PnL ledger",
            "honesty": "every figure names its source endpoint/RPC call; unfetchable data is reported as unavailable with the error",
        },
        "sol_24h_pct": sol_change,
        "total_value_usd_top_holdings": round(total_value, 2),
        "holdings_total_from_rpc": len(holdings),
        "holdings_deep_analyzed": len(candidates),
        "phase1_pricing": phase_note,
        "holdings_truncated_note": (f"showing top {top} of {len(priced)} priced holdings; "
                                    f"{truncated} smaller holdings excluded from attribution rows"
                                    if truncated else f"all {len(priced)} priced holdings analyzed"),
        "unattributable_holdings": sum(1 for r in priced if r.get("value_usd") is None),
        "coverage_pct_of_priced_value": round(covered * 100, 2) if total_value else None,
        "coverage_note": "coverage is over PRICED holdings only; unattributable_holdings (no CoinGecko price, "
                         "often public-tier rate limits) are excluded from total_value_usd_top_holdings entirely",
        "portfolio_24h": {
            "approx_total_change_pct": round(port_change, 3),
            "market_effect_pct": round(port_market, 3),
            "idiosyncratic_selection_effect_pct": round(port_idio, 3),
            "reading": ("negative idiosyncratic effect = the treasury's token selection lost money "
                        "BEYOND what its sectors lost" if port_idio < 0 else
                        "idiosyncratic effect >= 0 = selection did not detract vs sectors in this window"),
        },
        "holdings": rows,
        "sources": {src: {"fetched_at": ts, "ok": ok, "detail": det}
                    for src, (ts, ok, det) in FETCHED.items()},
    }
    return report


# ---------------------------------------------------------------- synthetic demo (offline, labeled)
class SyntheticMarket:
    """Deterministic labeled-synthetic data for offline demo/tests. NOT live data."""
    TOKENS = {
        "MINT_ALPHA": {"cg_id": "alpha", "name": "Alpha (synthetic)", "symbol": "ALPHA",
                       "categories": ["Synthetic Category"], "price_usd": 2.0,
                       "change_24h_pct": -12.0, "change_7d_pct": -18.0, "market_cap_usd": 1e8},
        "MINT_BETA": {"cg_id": "beta", "name": "Beta (synthetic)", "symbol": "BETA",
                      "categories": ["Synthetic Category"], "price_usd": 5.0,
                      "change_24h_pct": -2.1, "change_7d_pct": -1.0, "market_cap_usd": 5e8},
        SOL_MINT: {"cg_id": "solana", "name": "Solana (synthetic)", "symbol": "SOL",
                   "categories": [], "price_usd": 150.0, "change_24h_pct": -2.0,
                   "change_7d_pct": 3.0, "market_cap_usd": 8e10},
    }
    def token_by_mint(self, mint):
        t = self.TOKENS.get(mint)
        if not t:
            raise RuntimeError("synthetic: unknown mint")
        return dict(t)
    def price_by_mint_onchain(self, mint):
        return None
    def category_change_24h(self, name):
        return (-2.0, "synthetic-category") if name == "Synthetic Category" else (None, None)
    def daily_prices(self, cg_id, days=30):
        # SOL: flat +1%/day wobble; ALPHA tracks SOL closely then breaks today;
        # BETA overlays its category. Consecutive UTC days ending 2026-12-06.
        base = {"solana": 100.0, "alpha": 50.0, "beta": 80.0}[cg_id]
        out, p = {}, base
        for i in range(days):
            day = datetime(2026, 11, 7 + i, tzinfo=timezone.utc).date().isoformat() \
                if i < 24 else datetime(2026, 12, 1 + (i - 24), tzinfo=timezone.utc).date().isoformat()
            p *= 1.01 if cg_id != "alpha" or i < days - 1 else 0.90
            if cg_id == "alpha" and i == days - 1:
                p = base * (1.01 ** (days - 1)) * 0.88  # today's idiosyncratic drop
            out[day] = round(p, 4)
        return out
    def onchain_extras(self, mint):
        return {"top_holders": None, "deepest_pool_usd_reserve": None,
                "notes": ["synthetic demo: onchain extras disabled"]}


def synthetic_report() -> dict:
    m = SyntheticMarket()
    sol_prices = m.daily_prices("solana", 30)
    rows = []
    for mint, amt in [("MINT_ALPHA", 10_000), ("MINT_BETA", 4_000), (SOL_MINT, 20)]:
        r = analyze_token(m, mint, amt, sol_prices, -2.0, security_fn=None)
        rows.append(r)
    total = sum(r.get("value_usd") or 0 for r in rows)
    for r in rows:
        w = (r.get("value_usd") or 0) / total if total else 0
        r["weight_pct"] = round(w * 100, 3)
        r["contribution_to_portfolio_24h_pct"] = round(w * (r.get("change_24h_pct") or 0), 4)
    report = {
        "agent": "PnL Autopsy Agent for Solana Treasuries",
        "WARNING": "SYNTHETIC DEMO DATA — invented numbers to demonstrate the math offline. Not market data.",
        "generated_at": now_iso(),
        "wallet": "SYNTHETIC-DEMO-WALLET",
        "sol_24h_pct": -2.0,
        "holdings": rows,
        "sources": {"synthetic-demo": {"fetched_at": now_iso(), "ok": True,
                                       "detail": "in-process synthetic market, no network"}},
    }
    return report


# ---------------------------------------------------------------- dashboard + monitor
def render_dashboard(report: dict) -> str:
    name = html.escape(str(report.get("agent", "PnL Autopsy Agent")))
    wallet = html.escape(str(report.get("wallet", "")))
    rows = []
    for h in report.get("holdings", []):
        def f(v, suffix="%", digits=2):
            return "—" if v is None else f"{v:.{digits}f}{suffix}" if isinstance(v, (int, float)) else html.escape(str(v))
        verdict = html.escape(str(h.get("verdict", "")))
        cls = "bad" if ("STRESS" in verdict or "WEAKNESS" in verdict) else \
              "good" if ("STRENGTH" in verdict or "OUTPERFORMANCE" in verdict) else ""
        flags = "".join(f"<li>{html.escape(x)}</li>" for x in h.get("risk_flags") or [])
        rows.append(
            f"<tr class='{cls}'><td><b>{html.escape(str(h.get('symbol') or '?'))}</b><br>"
            f"<small>{html.escape(str(h.get('name') or ''))}</small></td>"
            f"<td>{f(h.get('weight_pct'))}</td><td>{f(h.get('change_24h_pct'))}</td>"
            f"<td>{f(h.get('benchmark_24h_pct'))}<br><small>{html.escape(str(h.get('benchmark_label') or ''))}</small></td>"
            f"<td>{f(h.get('idiosyncratic_24h_pct'))}</td><td>{html.escape(str((h.get('decoupling_vs_sol') or {}).get('z', '—')))}</td>"
            f"<td>{verdict}{'<ul>'+flags+'</ul>' if flags else ''}</td></tr>")
    port = report.get("portfolio_24h") or {}
    body = f"""<!doctype html><meta charset=utf-8><title>{name}</title>
<style>body{{font-family:system-ui;background:#0b0e14;color:#e6edf3;margin:2rem}}
table{{border-collapse:collapse;width:100%}}th,td{{border:1px solid #263041;padding:.5rem;vertical-align:top;text-align:left}}
tr.bad td{{background:#2a1215}}tr.good td{{background:#10241a}}small{{color:#8b98a9}}
.warn{{background:#3a2b00;border:1px solid #8a6d00;padding:.6rem;border-radius:.4rem}}</style>
<h1>{name}</h1><p>Wallet: <code>{wallet}</code> · generated {html.escape(str(report.get('generated_at','')))} · SOL 24h: {html.escape(str(report.get('sol_24h_pct')))}%</p>
"""
    if report.get("WARNING"):
        body += f"<p class=warn>{html.escape(report['WARNING'])}</p>"
    if port:
        body += (f"<p>Approx. portfolio 24h: <b>{port.get('approx_total_change_pct')}%</b> "
                 f"= market effect {port.get('market_effect_pct')}% + selection (idiosyncratic) effect "
                 f"<b>{port.get('idiosyncratic_selection_effect_pct')}%</b></p>"
                 f"<p><small>{html.escape(str(port.get('reading','')))}</small></p>")
    body += f"<table><tr><th>Token</th><th>Weight%</th><th>24h%</th><th>Benchmark 24h%</th><th>Idiosyncratic 24h%</th><th>Decoupling z vs SOL</th><th>Verdict / risks</th></tr>{''.join(rows)}</table>"
    body += ("<h3>Methodology</h3><pre style='white-space:pre-wrap'>"
             + html.escape(json.dumps(report.get("methodology", {}), indent=2)) + "</pre>")
    body += ("<h3>Provenance (every figure traces to a source)</h3><pre style='white-space:pre-wrap'>"
             + html.escape(json.dumps(report.get("sources", {}), indent=2)) + "</pre>")
    return body


def write_dashboard(report: dict, path: str):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(render_dashboard(report))


def post_webhook(url: str, payload: dict):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(url, data=data,
                                 headers={"User-Agent": UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status


def incidents(report: dict, threshold_idio: float = -3.0) -> list[dict]:
    out = []
    for h in report.get("holdings", []):
        idio = h.get("idiosyncratic_24h_pct")
        z = (h.get("decoupling_vs_sol") or {}).get("z")
        if (idio is not None and idio <= threshold_idio) or (z is not None and z <= -2.5):
            out.append({"symbol": h.get("symbol"), "mint": h.get("mint"),
                        "idiosyncratic_24h_pct": idio, "decoupling_z": z,
                        "verdict": h.get("verdict"), "risk_flags": h.get("risk_flags")})
    return out


# ---------------------------------------------------------------- live server
import re as _re

# Jupiter Team Hot Wallet (publicly disclosed in their community audit; its JUP
# balance matches their published figure). Default wallet for the live demo.
DEMO_WALLET = "CbU4oSFCk8SVgW23NLvb5BwctvWcZZHfxRD6HudP8gAo"
_B58_RE = _re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def valid_solana_address(a: str | None) -> bool:
    return bool(a and _B58_RE.match(a))


def serve(port: int = 8000, wallet: str = DEMO_WALLET, top: int = 8, cache_s: int = 300):
    """Live web server: GET / regenerates the dashboard from live CoinGecko +
    Solana data for ?wallet=<address> (default: demo wallet), cached cache_s
    seconds per wallet. GET /healthz -> {"ok": true}. Stdlib only."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    cache: dict = {"key": None, "html": None, "at": 0.0}
    lock = threading.Lock()

    def dashboard_for(addr: str) -> str:
        with lock:
            if cache["key"] == addr and time.time() - cache["at"] < cache_s and cache["html"]:
                return cache["html"]
            report = analyze_wallet(CoinGeckoMarket(), addr, top=top, security_fn=mint_security)
            body = render_dashboard(report)
            cache.update(key=addr, html=body, at=time.time())
            return body

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, ctype, payload: bytes):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/healthz":
                self._send(200, "application/json", b'{"ok": true}')
            elif parsed.path in ("/", "/index.html"):
                addr = urllib.parse.parse_qs(parsed.query).get("wallet", [wallet])[0]
                if not valid_solana_address(addr):
                    self._send(400, "text/plain; charset=utf-8",
                               b"invalid Solana wallet address (expected 32-44 base58 chars)")
                    return
                try:
                    body = dashboard_for(addr)
                except Exception as e:
                    self._send(502, "text/plain; charset=utf-8",
                               f"live analysis failed: {e}".encode())
                    return
                self._send(200, "text/html; charset=utf-8", body.encode())
            else:
                self._send(404, "text/plain; charset=utf-8", b"not found")

        def log_message(self, fmt, *args):  # keep stdout clean for judges
            pass

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"PnL Autopsy Agent live on http://0.0.0.0:{port}/ (demo wallet ?wallet=... override)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


# ---------------------------------------------------------------- CLI
def emit(report: dict, out_path: str | None, html_path: str | None):
    text = json.dumps(report, indent=2, default=str)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(text)
    print(text)
    if html_path:
        write_dashboard(report, html_path)
        print(f"\ndashboard written to {html_path}", file=sys.stderr)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="PnL Autopsy Agent for Solana Treasuries")
    ap.add_argument("mode", nargs="?", choices=["wallet", "token"],
                    help="wallet <address> or token <mint>")
    ap.add_argument("target", nargs="?", help="Solana wallet address, or mint / CoinGecko id")
    ap.add_argument("--top", type=int, default=8, help="top-N holdings by USD value (default 8)")
    ap.add_argument("--max-price-checks", type=int, default=30,
                    help="no-key fallback cap on sequential price lookups (default 30)")
    ap.add_argument("--out", help="write JSON report to this path")
    ap.add_argument("--html", help="write HTML dashboard to this path")
    ap.add_argument("--synthetic-demo", action="store_true",
                    help="offline demo on clearly-labeled synthetic data")
    ap.add_argument("--monitor", action="store_true", help="loop: alert on new decoupling incidents")
    ap.add_argument("--interval", type=int, default=600, help="monitor poll interval seconds")
    ap.add_argument("--webhook", help="POST incident JSON here (Discord/Telegram bridge/generic)")
    ap.add_argument("--state", default="monitor_state.json", help="dedup state file for --monitor")
    ap.add_argument("--serve", action="store_true",
                    help="run live web server: GET / renders the dashboard from live data (?wallet= override)")
    ap.add_argument("--port", type=int, default=8000, help="port for --serve (default 8000)")
    ap.add_argument("--demo-wallet", default=DEMO_WALLET,
                    help="default wallet for --serve and Pages snapshot")
    args = ap.parse_args(argv)

    if args.serve:
        return serve(port=args.port, wallet=args.demo_wallet, top=args.top)
    if args.synthetic_demo:
        emit(synthetic_report(), args.out, args.html)
        return 0
    if not args.mode or not args.target:
        ap.print_help()
        return 2

    market = CoinGeckoMarket()
    if args.mode == "token":
        if args.target in ("solana", "SOL"):
            mint = SOL_MINT
        elif len(args.target) < 32:
            # Likely a CoinGecko id (e.g. "jupiter"): resolve its Solana contract.
            data = market._get(f"/coins/{urllib.parse.quote(args.target)}")
            mint = ((data.get("platforms") or {}).get("solana") or None)
            if not mint:
                print(json.dumps({"error": f"no Solana contract in platforms for CoinGecko id "
                                           f"{args.target!r}; pass the mint address instead",
                                  "cg_id": data.get("id"), "name": data.get("name")}, indent=2))
                return 2
        else:
            mint = args.target  # a Solana mint address
        sol = market.token_by_mint(SOL_MINT)
        try:
            sol_prices = market.daily_prices("solana", 30)
        except Exception:
            sol_prices = {}
        row = analyze_token(market, mint, None, sol_prices,
                            sol.get("change_24h_pct") if sol else None, mint_security)
        report = {"agent": "PnL Autopsy Agent — single token", "generated_at": now_iso(),
                  "token": row,
                  "sources": {s: {"fetched_at": t, "ok": ok, "detail": d}
                              for s, (t, ok, d) in FETCHED.items()}}
        emit(report, args.out, args.html)
        return 0

    # wallet mode
    if not args.monitor:
        report = analyze_wallet(market, args.target, top=args.top, security_fn=mint_security,
                                max_price_checks=args.max_price_checks)
        emit(report, args.out, args.html)
        return 0

    state = {}
    if os.path.exists(args.state):
        try:
            state = json.load(open(args.state))
        except Exception:
            state = {}
    print(f"monitor: polling {args.target} every {args.interval}s "
          f"(Ctrl-C to stop). webhook={'on' if args.webhook else 'off — incidents printed + appended to incidents.jsonl'}",
          file=sys.stderr)
    while True:
        try:
            report = analyze_wallet(market, args.target, top=args.top, security_fn=mint_security,
                                    max_price_checks=args.max_price_checks)
            fresh = []
            for inc in incidents(report):
                key = f"{inc['mint']}|{inc['verdict']}"
                last = state.get(key)
                # re-alert at most hourly per (token, verdict)
                if not last or (time.time() - last) > 3600:
                    state[key] = time.time()
                    fresh.append(inc)
            if fresh:
                payload = {"agent": report["agent"], "wallet": args.target,
                           "generated_at": report["generated_at"], "incidents": fresh,
                           "portfolio_24h": report.get("portfolio_24h")}
                with open("incidents.jsonl", "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(payload) + "\n")
                if args.webhook:
                    try:
                        post_webhook(args.webhook, payload)
                    except Exception as e:
                        print(f"webhook failed: {e}", file=sys.stderr)
                print(json.dumps(payload, indent=2), flush=True)
            json.dump(state, open(args.state, "w"))
        except KeyboardInterrupt:
            break
        except Exception as e:
            print(f"poll failed: {e}", file=sys.stderr)
        time.sleep(args.interval)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
