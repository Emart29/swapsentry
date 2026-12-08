"""Memo writer: a model writes the prose but may cite figures only as [F#] tags; the code inserts the values."""

import os
import re
import time

import httpx

from .facts import FactSheet
from .fmt import fmt
from .verdict import Verdict

TAG = re.compile(r"\[(F\d+)\]")
# Fixed terms that name a window or a group, not a figure.
FIXED_TERMS = re.compile(r"\b(24h|24-hour|top 10|30-day)\b", re.I)
SECTIONS = ["Market", "Liquidity and trading", "Holders", "Security", "This swap"]

SYSTEM = """You write short due-diligence memos about Solana tokens for traders and trading agents.
You receive a numbered list of facts. Rules:
- Every figure must be cited as its tag, for example "the price is [F1]". Never write a digit yourself:
  no numbers, dates, percentages or amounts outside tags.
- Use only the facts given. If something is not in the list, say it is not available.
- Do not give investment advice and do not predict prices.
- Use exactly these Markdown sections: ## Market, ## Liquidity and trading, ## Holders, ## Security, ## This swap.
- One to three plain sentences per section, under 220 words in total."""


def fact_lines(sheet: FactSheet) -> str:
    return "\n".join(f"[{f.id}] {f.label}: {fmt(f.value, f.unit)}" for f in sheet.facts)


def stray_numbers(text: str, context: dict) -> list[str]:
    """Digits in the prose that do not come from a fact tag (the token's own name and symbol are allowed)."""
    clean = FIXED_TERMS.sub("", TAG.sub("", text))
    for word in (context.get("name"), context.get("symbol"), context.get("top_pool_name")):
        if word:
            clean = clean.replace(word, "")
    clean = re.sub(r"^#+ .*$", "", clean, flags=re.M)
    return re.findall(r"\d[\d,.]*", clean)


def unknown_tags(text: str, known: set[str]) -> list[str]:
    return [t for t in TAG.findall(text) if t not in known]


def _llm_config() -> tuple[str, str, str] | None:
    if os.environ.get("LLM_API_KEY"):
        return (os.environ["LLM_BASE_URL"], os.environ["LLM_API_KEY"], os.environ["LLM_MODEL"])
    if os.environ.get("GEMINI_API_KEY"):
        return ("https://generativelanguage.googleapis.com/v1beta/openai",
                os.environ["GEMINI_API_KEY"], os.environ.get("LLM_MODEL", "gemini-3.5-flash-lite"))
    return None


def _ask(config: tuple[str, str, str], messages: list[dict]) -> str:
    """One chat completion, retried while the provider reports it is busy."""
    base, key, model = config
    for attempt in range(4):
        r = httpx.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"}, timeout=120,
                       json={"model": model, "messages": messages, "temperature": 0.2})
        if r.status_code not in (429, 500, 502, 503) or attempt == 3:
            break
        time.sleep(2 * (attempt + 1))
    r.raise_for_status()
    return r.json()["choices"][0]["message"]["content"].strip()


def template_memo(sheet: FactSheet, context: dict) -> str:
    """The memo without a model: fixed sentences over whichever facts exist."""
    f = sheet.get

    def say(*parts: tuple[str, str]) -> str:
        out = [text.format(tag=f"[{fact.id}]") for key, text in parts if (fact := f(key))]
        return " ".join(out) or "Not available."

    return "\n\n".join([
        "## Market\n" + say(("price_usd", "The price is {tag}."), ("market_cap_usd", "Market cap is {tag}."),
                             ("fdv_usd", "Fully diluted valuation is {tag}."),
                             ("change_30d", "Over its daily price history the price changed {tag}."),
                             ("low_30d", "The lowest daily price in that window was {tag}"),
                             ("high_30d", "and the highest was {tag}.")),
        "## Liquidity and trading\n" + say(("reserve_usd", "Liquidity across all pools is {tag}."),
                                           ("pool_liquidity", "The deepest pool holds {tag}."),
                                           ("volume_24h", "24h volume is {tag}."),
                                           ("pool_age_days", "The deepest pool is {tag} old.")),
        "## Holders\n" + say(("holders", "There are {tag} holders."),
                             ("top10_pct", "The top 10 wallets hold {tag}."),
                             ("top1_pct", "The largest wallet holds {tag}."),
                             ("dev_pct", "The developer wallet holds {tag}.")),
        "## Security\n" + say(("mint_authority", "Mint authority live: {tag}."),
                              ("freeze_authority", "Freeze authority live: {tag}."),
                              ("honeypot", "Honeypot check: {tag}."),
                              ("gt_score", "GeckoTerminal trust score: {tag}.")),
        "## This swap\n" + say(("quote_price", "Jupiter quotes {tag} per token for this buy,"),
                               ("quote_gap", "which is {tag} above the CoinGecko price;"),
                               ("quote_impact", "the reported price impact is {tag}.")),
    ])


def write(sheet: FactSheet, context: dict, verdict: Verdict) -> tuple[str, str]:
    """The memo body with [F#] tags, and which writer produced it ("model:<name>" or "template")."""
    config = _llm_config()
    if config:
        who = f"{context.get('name')} ({context.get('symbol')}), Solana token {context['address']}"
        reasons = "; ".join(r["text"] for r in verdict.reasons)
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Token: {who}\nCategories: {', '.join(context['categories']) or 'none'}\n"
                                                f"Swap being checked: a buy worth the amount in the quote facts.\n"
                                                f"Rule verdict: {verdict.decision.upper()} ({reasons})\n\nFacts:\n"
                                                f"{fact_lines(sheet)}"}]
        for _ in range(2):
            try:
                text = _ask(config, messages)
            except httpx.HTTPError as e:
                return template_memo(sheet, context), f"template (model call failed: {str(e)[:80]})"
            problems = stray_numbers(text, context) + unknown_tags(text, {f.id for f in sheet.facts})
            if not problems:
                return text, f"model:{config[2]}"
            messages += [{"role": "assistant", "content": text},
                         {"role": "user", "content": f"These are not allowed: {problems}. Rewrite with every figure "
                                                     "as a fact tag and no other digits."}]
        return template_memo(sheet, context), "template (model kept writing untagged figures)"
    return template_memo(sheet, context), "template"


def render(text: str, sheet: FactSheet) -> str:
    """Replace each [F#] with its value, keeping the tag so a reader can trace it."""
    by_id = {f.id: f for f in sheet.facts}
    return TAG.sub(lambda m: f"{fmt(by_id[m.group(1)].value, by_id[m.group(1)].unit)} [{m.group(1)}]", text)
