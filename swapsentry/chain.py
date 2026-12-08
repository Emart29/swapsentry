"""Solana: write a memo's hash onchain with the Memo program, read it back, and verify a reader's payment."""

import base64
import json
import os
import time
from pathlib import Path

import httpx
from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import Message
from solders.pubkey import Pubkey
from solders.transaction import Transaction

MEMO_PROGRAM = "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr"
SYSTEM_PROGRAM = "11111111111111111111111111111111"
SOL_MINT = "So11111111111111111111111111111111111111112"
PREFIX = "swapsentry:v1"


def cluster() -> str:
    return os.environ.get("SOLANA_CLUSTER", "devnet")


def rpc_url() -> str:
    return os.environ.get("SOLANA_RPC_URL", f"https://api.{cluster()}.solana.com")


def explorer(signature: str) -> str:
    suffix = "" if cluster() == "mainnet-beta" else f"?cluster={cluster()}"
    return f"https://explorer.solana.com/tx/{signature}{suffix}"


def rpc(method: str, params: list) -> dict | None:
    r = httpx.post(rpc_url(), json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=60)
    r.raise_for_status()
    body = r.json()
    if "error" in body:
        raise RuntimeError(f"Solana RPC {method} failed: {body['error']}")
    return body["result"]


def keypair_path() -> Path:
    return Path(os.environ.get("SWAPSENTRY_KEYPAIR", "service-keypair.json"))


def service_keypair() -> Keypair:
    """The wallet that signs memo records: SWAPSENTRY_KEYPAIR_JSON (a hosting secret) or a file kept out of git."""
    if os.environ.get("SWAPSENTRY_KEYPAIR_JSON"):
        return Keypair.from_bytes(bytes(json.loads(os.environ["SWAPSENTRY_KEYPAIR_JSON"])))
    path = keypair_path()
    if not path.exists():
        raise RuntimeError(f"No service keypair at {path}. Run `python -m swapsentry keypair` and fund it.")
    return Keypair.from_bytes(bytes(json.loads(path.read_text())))


def create_keypair() -> Pubkey:
    path = keypair_path()
    if not path.exists():
        path.write_text(json.dumps(list(bytes(Keypair()))))
        path.chmod(0o600)
    return service_keypair().pubkey()


def memo_text(bundle: dict) -> str:
    return f"{PREFIX}:{bundle['hash']}:{bundle['verdict']['decision']}:{bundle['token']['address']}"


def record(bundle: dict, payer: Keypair | None = None) -> dict:
    """Send a Memo-program transaction holding the bundle hash. Returns the onchain record."""
    payer = payer or service_keypair()
    text = memo_text(bundle)
    ix = Instruction(Pubkey.from_string(MEMO_PROGRAM), text.encode(), [AccountMeta(payer.pubkey(), True, False)])
    blockhash = Hash.from_string(rpc("getLatestBlockhash", [{"commitment": "finalized"}])["value"]["blockhash"])
    tx = Transaction([payer], Message([ix], payer.pubkey()), blockhash)
    signature = rpc("sendTransaction", [base64.b64encode(bytes(tx)).decode(),
                                        {"encoding": "base64", "preflightCommitment": "confirmed"}])
    return {"cluster": cluster(), "signature": signature, "memo": text, "signer": str(payer.pubkey()),
            "explorer": explorer(signature)}


def get_transaction(signature: str, wait_s: float = 30) -> dict | None:
    """The parsed transaction once confirmed, or None if it has not landed within wait_s."""
    deadline = time.time() + wait_s
    while True:
        tx = rpc("getTransaction", [signature, {"encoding": "jsonParsed", "commitment": "confirmed",
                                                "maxSupportedTransactionVersion": 0}])
        if tx or time.time() > deadline:
            return tx
        time.sleep(2)


def _instructions(tx: dict) -> list[dict]:
    return tx["transaction"]["message"]["instructions"]


def memos_in(tx: dict) -> list[str]:
    out = []
    for ix in _instructions(tx):
        if ix.get("programId") == MEMO_PROGRAM:
            parsed = ix.get("parsed")
            out.append(parsed if isinstance(parsed, str) else str(parsed))
    return out


def read_record(signature: str) -> dict:
    """What a SwapSentry record transaction says onchain: hash, verdict, mint and signer."""
    tx = get_transaction(signature)
    if not tx:
        raise RuntimeError(f"Transaction {signature} was not found on {cluster()}.")
    if tx["meta"]["err"] is not None:
        raise RuntimeError(f"Transaction {signature} failed onchain: {tx['meta']['err']}")
    for text in memos_in(tx):
        if text.startswith(PREFIX + ":"):
            _, _, digest, decision, mint = text.split(":", 4)
            signer = tx["transaction"]["message"]["accountKeys"][0]["pubkey"]
            return {"hash": digest, "decision": decision, "mint": mint, "signer": signer,
                    "slot": tx["slot"], "block_time": tx.get("blockTime")}
    raise RuntimeError(f"Transaction {signature} holds no SwapSentry memo.")


def verify_payment(signature: str, recipient: str, min_lamports: int, nonce: str) -> dict:
    """Check that a transaction paid at least min_lamports to recipient and carries the request nonce as a memo.

    Raises ValueError with the reason when it does not."""
    tx = get_transaction(signature)
    if not tx:
        raise ValueError("The payment transaction has not been confirmed yet.")
    if tx["meta"]["err"] is not None:
        raise ValueError("The payment transaction failed onchain.")
    paid = sum(int(ix["parsed"]["info"]["lamports"]) for ix in _instructions(tx)
               if ix.get("programId") == SYSTEM_PROGRAM and isinstance(ix.get("parsed"), dict)
               and ix["parsed"].get("type") == "transfer" and ix["parsed"]["info"]["destination"] == recipient)
    if paid < min_lamports:
        raise ValueError(f"The transaction paid {paid} lamports to {recipient}; {min_lamports} are needed.")
    if f"swapsentry:pay:{nonce}" not in memos_in(tx):
        raise ValueError("The payment does not carry this request's memo.")
    payer = tx["transaction"]["message"]["accountKeys"][0]["pubkey"]
    return {"payer": payer, "lamports": paid, "signature": signature, "slot": tx["slot"]}
