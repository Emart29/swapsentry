"""Verdict: allow, warn or block a swap, from fixed rules over the facts. Every reason names the facts it rests on."""

from dataclasses import dataclass, field

from .facts import FactSheet

# Thresholds a reviewer can read and change in one place.
LIMITS = {
    "block_quote_gap_pct": 10.0, "warn_quote_gap_pct": 3.0,
    "block_impact_pct": 10.0, "warn_impact_pct": 3.0,
    "min_liquidity_multiple": 20.0,  # deepest pool should hold at least 20x the swap
    "warn_liquidity_usd": 50_000.0,
    "warn_top10_pct": 50.0, "warn_top1_pct": 20.0, "warn_dev_pct": 10.0,
    "warn_pool_age_days": 3.0, "warn_gt_score": 30.0,
}


@dataclass
class Verdict:
    decision: str = "allow"  # allow, warn, block
    reasons: list[dict] = field(default_factory=list)

    def flag(self, level: str, text: str, facts: list[str]) -> None:
        self.reasons.append({"level": level, "text": text, "facts": facts})
        rank = {"allow": 0, "warn": 1, "block": 2}
        if rank[level] > rank[self.decision]:
            self.decision = level


def _yes(value) -> bool:
    return str(value).strip().lower() in ("yes", "true")


def decide(sheet: FactSheet, context: dict) -> Verdict:
    v = Verdict()
    f = sheet.get
    swap = context["swap_usd"]

    if (x := f("honeypot")) and _yes(x.value):
        v.flag("block", "Flagged as a honeypot: buyers may not be able to sell.", [x.id])
    if (x := f("mint_authority")) and _yes(x.value):
        v.flag("block", "Mint authority is still live: the supply can be inflated at any time.", [x.id])
    if (x := f("freeze_authority")) and _yes(x.value):
        v.flag("block", "Freeze authority is still live: holders' tokens can be frozen.", [x.id])

    if "quote_error" in context:
        v.flag("block", "Jupiter found no route to buy this token with USDC.", [])
    if (x := f("quote_gap")) and x.value > LIMITS["block_quote_gap_pct"]:
        v.flag("block", "The quoted price is far above the market price.", [x.id])
    elif x and x.value > LIMITS["warn_quote_gap_pct"]:
        v.flag("warn", "The quoted price is noticeably above the market price.", [x.id])
    if (x := f("quote_impact")) and x.value > LIMITS["block_impact_pct"]:
        v.flag("block", "This swap would move the price a lot.", [x.id])
    elif x and x.value > LIMITS["warn_impact_pct"]:
        v.flag("warn", "This swap would move the price noticeably.", [x.id])

    if (x := f("pool_liquidity")) and x.value < swap * LIMITS["min_liquidity_multiple"]:
        v.flag("warn", "The deepest pool is thin for a swap of this size.", [x.id])
    elif x and x.value < LIMITS["warn_liquidity_usd"]:
        v.flag("warn", "Liquidity is low.", [x.id])
    if (x := f("top10_pct")) and x.value > LIMITS["warn_top10_pct"]:
        v.flag("warn", "The top 10 wallets hold most of the supply.", [x.id])
    if (x := f("top1_pct")) and x.value > LIMITS["warn_top1_pct"]:
        v.flag("warn", "One wallet holds a large share of the supply.", [x.id])
    if (x := f("dev_pct")) and x.value > LIMITS["warn_dev_pct"]:
        v.flag("warn", "The developer wallet holds a large share.", [x.id])
    if (x := f("pool_age_days")) and x.value < LIMITS["warn_pool_age_days"]:
        v.flag("warn", "The deepest pool is only days old.", [x.id])
    if (x := f("gt_score")) and x.value < LIMITS["warn_gt_score"]:
        v.flag("warn", "GeckoTerminal gives it a low trust score.", [x.id])
    if not v.reasons:
        v.reasons.append({"level": "allow", "text": "No rule was triggered.", "facts": []})
    return v
