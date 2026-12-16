"""Facts: named values read from receipts by a fixed rule, so anyone can recompute each one from fresh data."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

import httpx

from .receipts import Fetcher, Receipt

SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

# How far a re-fetched value may drift before the checker calls a fact wrong.
# Relative drift for amounts; for percentages, the larger of the relative drift and these absolute points.
TOLERANCE = {"live": 0.05, "slow": 0.10, "exact": 0.0}
PCT_POINTS = {"live": 2.0, "slow": 5.0, "exact": 0.0}


# A fact's label is shown to the writer model as is. Keep digits out of labels: the writer may not write a digit
# outside a fact tag, so a label like "a 100 USDC buy" made it copy the number and get its memo rejected.


@dataclass
class Fact:
    id: str
    key: str
    label: str
    value: Any
    unit: str  # usd, price, pct, count, days, score, flag, text
    receipts: list[str]
    rule: str  # "ptr:/a/b/0/c" or "fn:<name>"
    tolerance: str  # live, slow, exact

    def to_dict(self) -> dict:
        return asdict(self)


def resolve(body: Any, pointer: str) -> Any:
    node = body
    for part in pointer.strip("/").split("/"):
        if isinstance(node, list):
            if not part.lstrip("-").isdigit():  # the response has a list where the rule expects an object
                return None
            idx = int(part)
            node = node[idx] if -len(node) <= idx < len(node) else None
        elif isinstance(node, dict):
            node = node.get(part)
        else:
            return None
        if node is None:
            return None
    return node


def _ohlcv(body: dict) -> list[list[float]]:
    return resolve(body, "/data/attributes/ohlcv_list") or []


def _quote_price(bodies: list, params: dict) -> float | None:
    quote, token = bodies
    out_raw, decimals = quote.get("outAmount"), resolve(token, "/data/attributes/decimals")
    if not out_raw or decimals is None:
        return None
    return (int(quote["inAmount"]) / 1e6) / (int(out_raw) / 10 ** int(decimals))


def _quote_gap(bodies: list, params: dict) -> float | None:
    paid = _quote_price(bodies, params)
    market = resolve(bodies[1], "/data/attributes/price_usd")
    if paid is None or not market:
        return None
    return (paid / float(market) - 1) * 100


def _pool_age_days(bodies: list, params: dict) -> float | None:
    created = resolve(bodies[0], "/data/attributes/pool_created_at")
    if not created:
        return None
    born = datetime.fromisoformat(created.replace("Z", "+00:00"))
    return (datetime.now(timezone.utc) - born).total_seconds() / 86400


DERIVED: dict[str, Callable[[list, dict], Any]] = {
    "ohlcv_30d_high": lambda b, p: max((row[2] for row in _ohlcv(b[0])), default=None),
    "ohlcv_30d_low": lambda b, p: min((row[3] for row in _ohlcv(b[0])), default=None),
    "ohlcv_30d_change": lambda b, p: ((_ohlcv(b[0])[0][4] / _ohlcv(b[0])[-1][1] - 1) * 100) if len(_ohlcv(b[0])) > 1 else None,
    "ohlcv_days": lambda b, p: len(_ohlcv(b[0])) or None,
    "quote_price": _quote_price,
    "quote_gap": _quote_gap,
    "quote_impact": lambda b, p: float(b[0]["priceImpactPct"]) * 100 if b[0].get("priceImpactPct") is not None else None,
    "pool_age_days": _pool_age_days,
    "pool_volume_to_liquidity": lambda b, p: (float(resolve(b[0], "/data/attributes/volume_usd/h24") or 0)
                                              / float(resolve(b[0], "/data/attributes/reserve_in_usd") or 0))
    if float(resolve(b[0], "/data/attributes/reserve_in_usd") or 0) else None,
}


def evaluate(rule: str, bodies: list, params: dict, unit: str) -> Any:
    """The value a rule gives on these receipt bodies (the first body for a pointer rule)."""
    if rule.startswith("ptr:"):
        value = resolve(bodies[0], rule[4:])
    else:
        value = DERIVED[rule[3:]](bodies, params)
    if value is None:
        return None
    if unit in ("usd", "price", "pct", "count", "days", "score"):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
    return value


class FactSheet:
    def __init__(self) -> None:
        self.facts: list[Fact] = []

    def add(self, key: str, label: str, receipts: list[Receipt], rule: str, unit: str, tolerance: str) -> Fact | None:
        value = evaluate(rule, [r.body for r in receipts], receipts[0].params, unit)
        if value is None:
            return None
        fact = Fact(f"F{len(self.facts) + 1}", key, label, value, unit, [r.id for r in receipts], rule, tolerance)
        self.facts.append(fact)
        return fact

    def get(self, key: str) -> Fact | None:
        return next((f for f in self.facts if f.key == key), None)


def gather(fetcher: Fetcher, address: str, swap_usd: float) -> tuple[FactSheet, dict]:
    """Fetch everything SwapSentry knows about a Solana token and turn it into facts. Returns (facts, context)."""
    base = f"onchain/networks/solana/tokens/{address}"
    # Top holders is a paid-plan endpoint: on a Demo key it always fails, so it is not called.
    paid = fetcher.cg_plan != "demo"
    quote_params = {"inputMint": USDC_MINT, "outputMint": address, "amount": int(swap_usd * 1e6), "slippageBps": 100}
    fetcher.prefetch([("coingecko", base, None), ("coingecko", f"{base}/info", None),
                      ("coingecko", f"{base}/pools", {"page": 1})]
                     + ([("coingecko", f"{base}/top_holders", None)] if paid else [])
                     + ([("jupiter", "quote", quote_params)] if address != USDC_MINT else []))
    token = fetcher.fetch("coingecko", base)
    info = fetcher.fetch("coingecko", f"{base}/info")
    sheet = FactSheet()
    a = "/data/attributes"
    sheet.add("price_usd", "Price (USD)", [token], f"ptr:{a}/price_usd", "price", "live")
    sheet.add("fdv_usd", "Fully diluted valuation", [token], f"ptr:{a}/fdv_usd", "usd", "live")
    sheet.add("market_cap_usd", "Market cap", [token], f"ptr:{a}/market_cap_usd", "usd", "live")
    sheet.add("volume_24h", "24h trading volume, all pools", [token], f"ptr:{a}/volume_usd/h24", "usd", "slow")
    sheet.add("reserve_usd", "Liquidity across all pools", [token], f"ptr:{a}/total_reserve_in_usd", "usd", "slow")
    sheet.add("mint_authority", "Mint authority still live", [info], f"ptr:{a}/mint_authority", "flag", "exact")
    sheet.add("freeze_authority", "Freeze authority still live", [info], f"ptr:{a}/freeze_authority", "flag", "exact")
    sheet.add("honeypot", "Honeypot check", [info], f"ptr:{a}/is_honeypot", "flag", "exact")
    sheet.add("gt_score", "GeckoTerminal trust score (higher is safer)", [info], f"ptr:{a}/gt_score", "score", "slow")
    sheet.add("gt_verified", "GeckoTerminal verified", [info], f"ptr:{a}/gt_verified", "flag", "exact")
    sheet.add("holders", "Holder count", [info], f"ptr:{a}/holders/count", "count", "slow")
    sheet.add("top10_pct", "Share held by the top 10 wallets", [info],
              f"ptr:{a}/holders/distribution_percentage/top_10", "pct", "slow")
    sheet.add("dev_pct", "Share held by the developer wallet", [info], f"ptr:{a}/developer_holding_percentage", "pct", "slow")
    try:
        if not paid:
            raise httpx.HTTPStatusError("top holders need a paid CoinGecko plan", request=None, response=None)
        holders = fetcher.fetch("coingecko", f"{base}/top_holders")
        sheet.add("top1_pct", "Share held by the largest wallet", [holders], f"ptr:{a}/holders/0/percentage", "pct", "slow")
    except httpx.HTTPStatusError:  # top holders are a paid-plan endpoint; a Demo key simply goes without this fact
        pass

    pools = fetcher.fetch("coingecko", f"{base}/pools", {"page": 1}, keep=False)
    top_pool = resolve(pools.body, "/data/0/attributes/address")
    context = {"address": address, "swap_usd": swap_usd, "name": resolve(token.body, f"{a}/name"),
               "symbol": resolve(token.body, f"{a}/symbol"), "coin_id": resolve(token.body, f"{a}/coingecko_coin_id"),
               "categories": resolve(info.body, f"{a}/categories") or [], "top_pool": top_pool}
    if top_pool:
        fetcher.prefetch([("coingecko", f"onchain/networks/solana/pools/{top_pool}", None),
                          ("coingecko", f"onchain/networks/solana/pools/{top_pool}/ohlcv/day",
                           {"limit": 30, "currency": "usd"})])
        pool = fetcher.fetch("coingecko", f"onchain/networks/solana/pools/{top_pool}")
        context["top_pool_name"] = resolve(pool.body, f"{a}/name")
        sheet.add("pool_liquidity", "Liquidity in the deepest pool", [pool], f"ptr:{a}/reserve_in_usd", "usd", "slow")
        sheet.add("pool_age_days", "Age of the deepest pool", [pool], "fn:pool_age_days", "days", "slow")
        sheet.add("pool_change_24h", "24h price change", [pool], f"ptr:{a}/price_change_percentage/h24", "pct", "live")
        sheet.add("pool_vol_liq", "24h volume to liquidity in the deepest pool", [pool], "fn:pool_volume_to_liquidity",
                  "score", "slow")
        ohlcv = fetcher.fetch("coingecko", f"onchain/networks/solana/pools/{top_pool}/ohlcv/day",
                              {"limit": 30, "currency": "usd"})
        sheet.add("days_traded", "Length of the price history", [ohlcv], "fn:ohlcv_days", "days",
                  "slow")
        sheet.add("high_30d", "Highest daily price in the price history", [ohlcv], "fn:ohlcv_30d_high", "price", "slow")
        sheet.add("low_30d", "Lowest daily price in the price history", [ohlcv], "fn:ohlcv_30d_low", "price", "slow")
        sheet.add("change_30d", "Price change over the price history", [ohlcv], "fn:ohlcv_30d_change", "pct", "slow")

    if address == USDC_MINT:  # the buy is priced in USDC, so there is no swap to quote
        context["quote_note"] = "No swap quote: USDC is the currency the buy is priced in."
        return sheet, context
    try:
        quote = fetcher.fetch("jupiter", "quote", quote_params)
        sheet.add("quote_price", "Price Jupiter quotes for the buy being checked", [quote, token], "fn:quote_price",
                  "price", "live")
        sheet.add("quote_gap", "Quote price above the CoinGecko price", [quote, token], "fn:quote_gap", "pct", "live")
        sheet.add("quote_impact", "Price impact Jupiter reports for the buy", [quote], "fn:quote_impact", "pct", "live")
    except httpx.HTTPStatusError as e:  # no route: the token cannot be bought with USDC through Jupiter right now
        context["quote_error"] = str(e)[:200]
    return sheet, context
