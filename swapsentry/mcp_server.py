"""MCP server: lets any agent ask SwapSentry for a checked memo and verdict before it signs a swap."""

from mcp.server.mcpserver import MCPServer

from . import chain
from .memo import build, load, save, seal

mcp = MCPServer("swapsentry", instructions="Call check_token before signing any Solana swap.")


@mcp.tool()
def check_token(mint: str, usd: float = 100.0, record: bool = False) -> dict:
    """Due-diligence check of a Solana token before buying `usd` worth of it with USDC.

    Returns the verdict (allow, warn or block) with its reasons, whether every figure passed the independent
    recheck, and the memo itself, where each figure carries a [F#] tag that points to the API call it came from.
    An agent should not sign the swap unless decision is allow (or warn, if it accepts the listed risks) and
    check_status is VERIFIED. With record=true the memo hash is also written to Solana."""
    bundle, bodies = build(mint, usd)
    if record:
        bundle["onchain"] = chain.record(bundle)
    save(bundle, bodies)
    return {"decision": bundle["verdict"]["decision"], "reasons": bundle["verdict"]["reasons"],
            "check_status": bundle["check"]["status"], "memo_id": bundle["hash"][:16], "hash": bundle["hash"],
            "memo": bundle["memo_rendered"], "facts": {f["id"]: {"label": f["label"], "value": f["value"]}
                                                       for f in bundle["facts"]},
            "onchain": bundle.get("onchain")}


@mcp.tool()
def verify_record(signature: str) -> dict:
    """Read a SwapSentry record from Solana and confirm it matches the stored memo's recomputed hash."""
    onchain = chain.read_record(signature)
    bundle, _ = load(onchain["hash"])
    return {"onchain": onchain, "match": seal(bundle) == onchain["hash"]}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
