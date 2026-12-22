"""Command line: memo, recheck, watch, mcp, keypair and serve. Run with --help for each."""

import argparse
import json
import logging
import sys

import uvicorn

from . import chain, tracing
from .checker import check
from .memo import build, load, save
from .mcp_server import main as mcp_main
from .watch import watch


def main() -> None:
    ap = argparse.ArgumentParser(prog="swapsentry")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("memo", help="write and check a memo for a Solana token mint")
    m.add_argument("mint")
    m.add_argument("--usd", type=float, default=100.0, help="size of the buy to check, in USDC")
    m.add_argument("--json", action="store_true")
    r = sub.add_parser("recheck", help="recheck a stored memo against fresh data")
    r.add_argument("memo_id")
    m.add_argument("--record", action="store_true", help="write the memo hash to Solana with the service wallet")
    sub.add_parser("keypair", help="create the service wallet (if missing) and print its address and balance")
    w = sub.add_parser("watch", help="check new and trending Solana pools on a schedule, on its own")
    w.add_argument("--usd", type=float, default=100.0)
    w.add_argument("--per-round", type=int, default=5, help="new tokens to check each round")
    w.add_argument("--interval", type=int, default=900, help="seconds between rounds")
    w.add_argument("--rounds", type=int, help="stop after this many rounds (default: run until stopped)")
    w.add_argument("--record", action="store_true", help="write each memo hash to Solana")
    sub.add_parser("mcp", help="run the MCP server on stdio")
    s = sub.add_parser("serve", help="run the web app")
    s.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    tracing.init()
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.cmd == "keypair":
        pubkey = chain.create_keypair()
        lamports = chain.rpc("getBalance", [str(pubkey)])["value"]
        print(f"{pubkey}  {lamports / 1e9} SOL on {chain.cluster()}  (file: {chain.keypair_path()})")
        return
    if args.cmd == "watch":
        watch(args.usd, args.per_round, args.interval, args.record, args.rounds)
        return
    if args.cmd == "mcp":
        mcp_main()
        return
    if args.cmd == "serve":
        uvicorn.run("swapsentry.app:app", host="0.0.0.0", port=args.port)
        return

    if args.cmd == "memo":
        bundle, bodies = build(args.mint, args.usd)
        if args.record:
            bundle["onchain"] = chain.record(bundle)
        path = save(bundle, bodies)
        if args.json:
            json.dump(bundle, sys.stdout, indent=1)
            return
        t = bundle["token"]
        print(f"# {t['name']} ({t['symbol']})  verdict: {bundle['verdict']['decision'].upper()}  "
              f"check: {bundle['check']['status']}  writer: {bundle['writer']}\n")
        for reason in bundle["verdict"]["reasons"]:
            print(f"- [{reason['level']}] {reason['text']} {' '.join(reason['facts'])}")
        print("\n" + bundle["memo_rendered"] + "\n")
        print(f"hash {bundle['hash']}\nsaved {path}")
        if "onchain" in bundle:
            print(f"onchain {bundle['onchain']['explorer']}")
    else:
        bundle, bodies = load(args.memo_id)
        report = check(bundle, bodies)
        print(report["status"], "failed:", report["failed_facts"], "stray:", report["stray_numbers"],
              "tampered:", report["tampered_receipts"])


if __name__ == "__main__":
    main()
