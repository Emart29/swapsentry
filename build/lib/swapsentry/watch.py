"""Watch mode: on its own, picks up new and trending Solana pools, writes and checks a memo for each new token,
records it on Solana, and posts it to a feed (and to Telegram when configured)."""

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from . import chain
from .memo import MEMO_DIR, build, save
from .receipts import Fetcher

FEED = "feed.jsonl"


def candidates(fetcher: Fetcher, limit: int) -> list[dict]:
    """Base tokens of the newest and the trending Solana pools, newest first, without repeats."""
    seen, out = set(), []
    for path in ("onchain/networks/solana/new_pools", "onchain/networks/solana/trending_pools"):
        for pool in fetcher.fetch("coingecko", path, keep=False).body.get("data", []):
            mint = pool["relationships"]["base_token"]["data"]["id"].split("_", 1)[1]
            if mint in seen or mint == chain.SOL_MINT:
                continue
            seen.add(mint)
            out.append({"mint": mint, "pool": pool["attributes"]["name"], "source": path.rsplit("/", 1)[1]})
    return out[:limit]


def feed_path() -> Path:
    return MEMO_DIR / FEED


def already_checked() -> set[str]:
    path = feed_path()
    return {json.loads(line)["mint"] for line in path.open()} if path.exists() else set()


def post_telegram(entry: dict) -> None:
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not (token and chat):
        return
    reasons = "\n".join(f"- {r['text']}" for r in entry["reasons"][:4])
    text = (f"{entry['decision'].upper()} · {entry['name']} ({entry['symbol']})\n{reasons}\n"
            f"check: {entry['check']} · memo {entry['memo_id']}" + (f"\n{entry['explorer']}" if entry.get("explorer") else ""))
    httpx.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat, "text": text}, timeout=30)


def run_once(usd: float, limit: int, record: bool) -> list[dict]:
    done = already_checked()
    entries = []
    for c in candidates(Fetcher(), limit * 3):
        if c["mint"] in done or len(entries) >= limit:
            continue
        try:
            bundle, bodies = build(c["mint"], usd)
        except httpx.HTTPError as e:
            print(f"skip {c['mint']}: {e}")
            continue
        if record:
            try:
                bundle["onchain"] = chain.record(bundle)
            except RuntimeError as e:
                bundle["onchain"] = {"error": str(e)[:300]}
        save(bundle, bodies)
        entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "mint": c["mint"], "pool": c["pool"],
                 "source": c["source"], "name": bundle["token"]["name"], "symbol": bundle["token"]["symbol"],
                 "decision": bundle["verdict"]["decision"], "reasons": bundle["verdict"]["reasons"],
                 "check": bundle["check"]["status"], "memo_id": bundle["hash"][:16],
                 "explorer": (bundle.get("onchain") or {}).get("explorer")}
        MEMO_DIR.mkdir(parents=True, exist_ok=True)
        with feed_path().open("a") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        post_telegram(entry)
        print(f"{entry['decision'].upper():5} {entry['check']:8} {entry['symbol']:>12}  {entry['pool']}  memo {entry['memo_id']}")
        entries.append(entry)
    return entries


def watch(usd: float, limit: int, interval_s: int, record: bool, rounds: int | None) -> None:
    n = 0
    while rounds is None or n < rounds:
        run_once(usd, limit, record)
        n += 1
        if rounds is None or n < rounds:
            time.sleep(interval_s)
