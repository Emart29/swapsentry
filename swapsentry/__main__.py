"""Command line: python -m swapsentry memo <mint> [--usd 100] | recheck <memo id>"""

import argparse
import json
import sys

from .checker import check
from .memo import build, load, save


def main() -> None:
    ap = argparse.ArgumentParser(prog="swapsentry")
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("memo", help="write and check a memo for a Solana token mint")
    m.add_argument("mint")
    m.add_argument("--usd", type=float, default=100.0, help="size of the buy to check, in USDC")
    m.add_argument("--json", action="store_true")
    r = sub.add_parser("recheck", help="recheck a stored memo against fresh data")
    r.add_argument("memo_id")
    args = ap.parse_args()

    if args.cmd == "memo":
        bundle, bodies = build(args.mint, args.usd)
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
    else:
        bundle, bodies = load(args.memo_id)
        report = check(bundle, bodies)
        print(report["status"], "failed:", report["failed_facts"], "stray:", report["stray_numbers"],
              "tampered:", report["tampered_receipts"])


if __name__ == "__main__":
    main()
