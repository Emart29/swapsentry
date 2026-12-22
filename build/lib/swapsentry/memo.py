"""Builds a memo bundle: receipts, facts, verdict, memo text and its check, sealed by one hash."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path

import uuid

import sentry_sdk.ai

from . import __version__, tracing
from .checker import check
from .facts import gather
from .receipts import Fetcher, sha256
from .verdict import LIMITS, decide
from .writer import render, write

MEMO_DIR = Path(os.environ.get("SWAPSENTRY_MEMO_DIR", "memos"))
UNSEALED = ("hash", "onchain")


def seal(bundle: dict) -> str:
    """The bundle's hash: everything except the hash itself and the onchain record of it."""
    return sha256({k: v for k, v in bundle.items() if k not in UNSEALED})


def build(address: str, swap_usd: float = 100.0, fetcher: Fetcher | None = None) -> tuple[dict, dict]:
    """Gather, decide, write and check a memo. Returns (bundle, receipt bodies)."""
    with tracing.agent_span(f"Check a buy of {swap_usd:g} USDC of Solana token {address}") as span:
        sentry_sdk.ai.set_conversation_id(f"memo-{uuid.uuid4().hex[:12]}")
        bundle, bodies = _build(address, swap_usd, fetcher)
        span.set_attribute("gen_ai.output.messages", json.dumps([{"role": "assistant", "parts": [
            {"type": "text", "content": bundle["memo_rendered"]}]}]))
        for key, value in (("decision", bundle["verdict"]["decision"]), ("check", bundle["check"]["status"]),
                           ("writer", bundle["writer"]), ("receipts", len(bundle["receipts"]))):
            span.set_attribute(f"swapsentry.{key}", value)
        return bundle, bodies


def _build(address: str, swap_usd: float, fetcher: Fetcher | None) -> tuple[dict, dict]:
    fetcher = fetcher or Fetcher()
    sheet, context = gather(fetcher, address, swap_usd)
    verdict = decide(sheet, context)
    text, writer = write(sheet, context, verdict)
    bundle = {
        "kind": "swapsentry.memo", "version": __version__,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "token": context, "swap_usd": swap_usd, "limits": LIMITS,
        "receipts": [r.header() for r in fetcher.receipts],
        "facts": [f.to_dict() for f in sheet.facts],
        "verdict": {"decision": verdict.decision, "reasons": verdict.reasons},
        "writer": writer, "memo": text, "memo_rendered": render(text, sheet),
    }
    bodies = {r.id: r.body for r in fetcher.receipts}
    bundle["check"] = check(bundle, bodies, Fetcher())
    if bundle["check"]["status"] != "VERIFIED":
        c = bundle["check"]
        moved_only = not (c["stray_numbers"] or c["unknown_tags"] or c["misused_tags"] or c["tampered_receipts"])
        text = ("Figures changed past tolerance while the memo was being written: the market is moving too fast "
                "to vouch for these numbers." if moved_only else "The memo failed its own check.")
        reasons = [r for r in bundle["verdict"]["reasons"] if r["level"] != "allow"]
        bundle["verdict"]["reasons"] = reasons + [{"level": "block", "text": text, "facts": c["failed_facts"]}]
        bundle["verdict"]["decision"] = "block"
    bundle["hash"] = seal(bundle)
    return bundle, bodies


def save(bundle: dict, bodies: dict) -> Path:
    MEMO_DIR.mkdir(parents=True, exist_ok=True)
    path = MEMO_DIR / f"{bundle['hash'][:16]}.json"
    path.write_text(json.dumps({"bundle": bundle, "bodies": bodies}, indent=1, ensure_ascii=False))
    return path


def load(memo_id: str) -> tuple[dict, dict]:
    data = json.loads((MEMO_DIR / f"{memo_id[:16]}.json").read_text())
    return data["bundle"], data["bodies"]
