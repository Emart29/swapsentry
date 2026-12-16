"""Web app: pay with Phantom (or use free mode), get a checked memo, and verify any memo from its Solana record."""

import json
import os
import secrets
import threading
import time
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import chain, tracing
from .checker import check
from .memo import MEMO_DIR, build, load, save, seal
from .receipts import Fetcher
from .watch import feed_path, watch

STATIC = Path(__file__).parent / "static"
PRICE_LAMPORTS = int(os.environ.get("SWAPSENTRY_PRICE_LAMPORTS", "1000000"))  # 0.001 SOL
FREE_MODE = os.environ.get("SWAPSENTRY_FREE", "1") == "1"
FREE_PER_HOUR = int(os.environ.get("SWAPSENTRY_FREE_PER_HOUR", "30"))  # across all visitors
WATCH_INTERVAL_S = int(os.environ.get("SWAPSENTRY_WATCH_INTERVAL", "0"))  # 0 keeps watch mode off
REQUEST_TTL_S = 900

tracing.init()  # before the app exists, so the FastAPI integration wraps it
app = FastAPI(title="SwapSentry")
lock = threading.Lock()
pending: dict[str, dict] = {}
free_calls: list[float] = []


class MemoRequest(BaseModel):
    mint: str = Field(min_length=32, max_length=44)
    usd: float = Field(default=100.0, gt=0, le=1_000_000)


class PaidMemo(BaseModel):
    nonce: str
    signature: str


def _used_payments() -> Path:
    return MEMO_DIR / "used-payments.json"


def _claim_payment(signature: str) -> None:
    """Accept each payment transaction once."""
    with lock:
        path = _used_payments()
        used = set(json.loads(path.read_text())) if path.exists() else set()
        if signature in used:
            raise HTTPException(409, "This payment was already used for a memo.")
        used.add(signature)
        MEMO_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(sorted(used)))


def _issue(mint: str, usd: float, payment: dict | None) -> dict:
    bundle, bodies = build(mint, usd)
    if payment:
        bundle["payment"] = payment
        bundle["hash"] = seal(bundle)
    try:
        bundle["onchain"] = chain.record(bundle)
    except RuntimeError as e:  # the memo still stands; it just has no onchain record
        bundle["onchain"] = {"error": str(e)[:300]}
    save(bundle, bodies)
    return summary(bundle)


def summary(bundle: dict) -> dict:
    return {"id": bundle["hash"][:16], "hash": bundle["hash"], "token": bundle["token"], "swap_usd": bundle["swap_usd"],
            "verdict": bundle["verdict"], "check": {k: v for k, v in bundle["check"].items()}, "writer": bundle["writer"],
            "memo": bundle["memo_rendered"], "facts": bundle["facts"], "receipts": bundle["receipts"],
            "created_at": bundle["created_at"], "onchain": bundle.get("onchain"), "payment": bundle.get("payment")}


@app.on_event("startup")
def start_watch() -> None:
    if WATCH_INTERVAL_S > 0:
        threading.Thread(target=watch, args=(100.0, 3, WATCH_INTERVAL_S, True, None), daemon=True).start()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/memo/{memo_id}")
def memo_page(memo_id: str) -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/api/config")
def config() -> dict:
    try:
        recipient = str(chain.service_keypair().pubkey())
    except RuntimeError:
        recipient = None
    return {"cluster": chain.cluster(), "rpc": chain.rpc_url(), "recipient": recipient,
            "price_lamports": PRICE_LAMPORTS, "free_mode": FREE_MODE}


@app.get("/api/feed")
def feed(limit: int = 20) -> list[dict]:
    """The latest memos watch mode wrote on its own, newest first."""
    path = feed_path()
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()[-limit:]][::-1]


@app.get("/api/fresh")
def fresh() -> dict:
    """The base token of the newest Solana pool CoinGecko lists, for trying a token nobody has vetted yet."""
    pools = Fetcher().fetch("coingecko", "onchain/networks/solana/new_pools", keep=False).body["data"]
    for pool in pools:
        mint = pool["relationships"]["base_token"]["data"]["id"].split("_", 1)[1]
        if mint != chain.SOL_MINT:
            return {"mint": mint, "name": pool["attributes"]["name"], "pool_created_at": pool["attributes"]["pool_created_at"]}
    raise HTTPException(404, "No new pools found.")


@app.post("/api/request")
def request_memo(req: MemoRequest) -> dict:
    nonce = secrets.token_hex(8)
    with lock:
        now = time.time()
        for k in [k for k, v in pending.items() if now - v["at"] > REQUEST_TTL_S]:
            del pending[k]
        pending[nonce] = {"mint": req.mint, "usd": req.usd, "at": now}
    return {"nonce": nonce, "memo": f"swapsentry:pay:{nonce}", "price_lamports": PRICE_LAMPORTS,
            "recipient": config()["recipient"]}


@app.post("/api/memo/paid")
def paid_memo(req: PaidMemo) -> dict:
    with lock:
        job = pending.get(req.nonce)
    if not job:
        raise HTTPException(404, "Unknown or expired request. Start again.")
    try:
        payment = chain.verify_payment(req.signature, config()["recipient"], PRICE_LAMPORTS, req.nonce)
    except ValueError as e:
        raise HTTPException(402, str(e)) from e
    _claim_payment(req.signature)
    with lock:
        pending.pop(req.nonce, None)
    return _issue(job["mint"], job["usd"], payment)


@app.post("/api/memo/free")
def free_memo(req: MemoRequest) -> dict:
    if not FREE_MODE:
        raise HTTPException(403, "Free mode is off on this server. Pay with a Solana wallet.")
    with lock:
        now = time.time()
        free_calls[:] = [t for t in free_calls if now - t < 3600]
        if len(free_calls) >= FREE_PER_HOUR:
            raise HTTPException(429, "The free checks for this hour are used up. Pay with Phantom on devnet, or try later.")
        free_calls.append(now)
    return _issue(req.mint, req.usd, None)


@app.get("/api/memo/{memo_id}")
def get_memo(memo_id: str) -> dict:
    try:
        bundle, _ = load(memo_id)
    except FileNotFoundError as e:
        raise HTTPException(404, "No memo with this id.") from e
    return summary(bundle)


@app.post("/api/memo/{memo_id}/recheck")
def recheck(memo_id: str) -> dict:
    bundle, bodies = load(memo_id)
    return check(bundle, bodies)


@app.get("/api/verify/{signature}")
def verify(signature: str) -> dict:
    """Read the Solana record, find the memo it names, and recompute the memo's hash."""
    try:
        onchain = chain.read_record(signature)
    except RuntimeError as e:
        raise HTTPException(404, str(e)) from e
    try:
        bundle, _ = load(onchain["hash"])
    except FileNotFoundError:
        return {"onchain": onchain, "match": False, "reason": "This server does not hold the memo this record names."}
    recomputed = seal(bundle)
    return {"onchain": onchain, "memo_id": bundle["hash"][:16], "recomputed_hash": recomputed,
            "match": recomputed == onchain["hash"] and bundle["verdict"]["decision"] == onchain["decision"]}
