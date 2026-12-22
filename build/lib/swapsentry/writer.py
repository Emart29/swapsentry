"""Memo writer: a model writes the prose but may cite figures only as [F#] tags; the code inserts the values."""

import os
import re
import time

import httpx

from . import tracing
from .facts import FactSheet
from .fmt import fmt
from .verdict import Verdict

TAG = re.compile(r"\[(F\d+)\]")
# Fixed terms that name a window or a group, not a figure.
FIXED_TERMS = re.compile(r"\b(24h|24-hour|top 10|top ten|twenty-four[- ]hours?)\b", re.I)
# Spelled-out numbers that would state a figure no fact backs ("thirty days").
NUMBER_WORDS = re.compile(r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|fifty|"
                          r"sixty|seventy|eighty|ninety|hundred|thousand|million|billion)\b", re.I)
# Which facts each section may cite, so a correct value cannot be attached to the wrong claim.
SECTION_FACTS = {
    "Market": {"price_usd", "market_cap_usd", "fdv_usd", "pool_change_24h", "change_30d", "high_30d", "low_30d",
               "days_traded"},
    "Liquidity and trading": {"reserve_usd", "pool_liquidity", "volume_24h", "pool_age_days", "pool_vol_liq",
                              "days_traded"},
    "Holders": {"holders", "top10_pct", "top1_pct", "dev_pct"},
    "Security": {"mint_authority", "freeze_authority", "honeypot", "gt_score", "gt_verified"},
    "This swap": {"quote_price", "quote_gap", "quote_impact", "price_usd", "pool_liquidity"},
}
UNIT_AFTER_TAG = re.compile(r"\[F\d+\]\s*(hours?|days?|minutes?|weeks?|months?|years?|percent|%|dollars|usd|usdc|sol)\b",
                            re.I)

SYSTEM = """You write short due-diligence memos about Solana tokens for traders and trading agents.
You receive a numbered list of facts. Rules:
- Every figure must be cited as its tag, for example "the price is [F1]". Never write a digit yourself:
  no numbers, dates, percentages or amounts outside tags, and no numbers spelled out as words.
- You may write "24h" and "top 10" as they are, for example "the 24h price change was [F17]".
- To say how long the price history is, cite its length fact, for example "over [F19] of price history".
- Use only the facts given. If something is not in the list, say it is not available.
- A tag already carries its unit ($, %, days). Never put a unit or time word after a tag.
- Use a tag only for the quantity its label names, and only in its section: Market cites price, market cap,
  valuation and price history; Liquidity and trading cites liquidity, volume and pool age; Holders cites holder
  facts; Security cites authority, honeypot and trust facts; This swap cites the Jupiter quote facts.
- Yes/no facts read as "yes" or "no": write "mint authority live: [F6]", not "not live [F6]".
- The facts are listed under the section that may cite them. Cite each fact only in that section.

Example of the style (the tags are placeholders):
## Liquidity and trading
The deepest pool holds [F15] and is [F16] old; across all pools liquidity is [F5] against a daily volume of [F4].
- Do not give investment advice and do not predict prices.
- Use exactly these Markdown sections: ## Market, ## Liquidity and trading, ## Holders, ## Security, ## This swap.
- One to three plain sentences per section, under 220 words in total."""


def fact_lines(sheet: FactSheet) -> str:
    """The facts grouped under the section that may cite them, so the writer sees where each one belongs."""
    out = []
    for section, keys in SECTION_FACTS.items():
        rows = [f"[{f.id}] {f.label}: {fmt(f.value, f.unit)}" for f in sheet.facts if f.key in keys]
        out.append(f"## {section}\n" + ("\n".join(rows) if rows else "(no facts)"))
    return "\n\n".join(out)


def stray_numbers(text: str, context: dict) -> list[str]:
    """Digits in the prose that do not come from a fact tag (the token's own name and symbol are allowed)."""
    clean = FIXED_TERMS.sub("", TAG.sub("", text))
    for word in (context.get("name"), context.get("symbol"), context.get("top_pool_name")):
        if word:
            clean = clean.replace(word, "")
    clean = re.sub(r"^#+ .*$", "", clean, flags=re.M)
    return re.findall(r"\d[\d,.]*", clean) + [w.lower() for w in NUMBER_WORDS.findall(clean)]


def unknown_tags(text: str, known: set[str]) -> list[str]:
    return [t for t in TAG.findall(text) if t not in known]


def misused_tags(text: str, facts: list[dict]) -> list[str]:
    """Tags cited outside the section that owns their fact, or followed by a unit word."""
    key_of = {f["id"]: f["key"] for f in facts}
    problems, section = [], None
    for line in text.splitlines():
        if line.startswith("## "):
            section = line[3:].strip()
            continue
        allowed = SECTION_FACTS.get(section)
        for tag in TAG.findall(line):
            if allowed is not None and key_of.get(tag) not in allowed:
                problems.append(f"{tag} ({key_of.get(tag)}) does not belong in the {section} section")
    problems += [f"unit word after a tag: {m.group(0)!r}" for m in UNIT_AFTER_TAG.finditer(text)]
    return problems


def _llm_config() -> tuple[str, str, str] | None:
    if os.environ.get("LLM_API_KEY"):
        return (os.environ["LLM_BASE_URL"], os.environ["LLM_API_KEY"], os.environ["LLM_MODEL"])
    if os.environ.get("GEMINI_API_KEY"):
        return ("https://generativelanguage.googleapis.com/v1beta/openai",
                os.environ["GEMINI_API_KEY"], os.environ.get("LLM_MODEL", "gemini-3.5-flash-lite"))
    return None


def _ask(config: tuple[str, str, str], messages: list[dict], turn: int = 1) -> str:
    """One chat completion, retried while the provider reports it is busy. Each HTTP attempt is its own chat span."""
    base, key, model = config
    for attempt in range(4):
        with tracing.chat_span(model, messages, turn) as span:
            r = httpx.post(f"{base}/chat/completions", headers={"Authorization": f"Bearer {key}"}, timeout=120,
                           json={"model": model, "messages": messages, "temperature": 0.2})
            if r.status_code >= 400:
                tracing.fail(span, f"http_{r.status_code}")
            else:
                tracing.record_chat(span, r.json())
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
        for turn in range(1, 4):
            try:
                text = _ask(config, messages, turn)
            except httpx.HTTPError as e:
                return template_memo(sheet, context), f"template (model call failed: {str(e)[:80]})"
            problems = (stray_numbers(text, context) + unknown_tags(text, {f.id for f in sheet.facts})
                        + misused_tags(text, [f.to_dict() for f in sheet.facts]))
            if not problems:
                return text, f"model:{config[2]}"
            tracing.writer_rejected(turn, problems)
            messages += [{"role": "assistant", "content": text},
                         {"role": "user", "content": f"Fix these problems and rewrite the whole memo: {problems}. "
                                                     "Every figure is a fact tag in its own section, with no other "
                                                     "digits and no unit word after a tag."}]
        return template_memo(sheet, context), "template (model kept writing untagged figures)"
    return template_memo(sheet, context), "template"


def render(text: str, sheet: FactSheet) -> str:
    """Replace each [F#] with its value, keeping the tag so a reader can trace it."""
    by_id = {f.id: f for f in sheet.facts}
    return TAG.sub(lambda m: f"{fmt(by_id[m.group(1)].value, by_id[m.group(1)].unit)} [{m.group(1)}]", text)
