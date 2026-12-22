# SwapSentry

SwapSentry writes a due-diligence memo for a Solana token before you, or your trading agent, buy it, and it
refuses to release a memo with a number it cannot prove. Every figure in the memo is read from a CoinGecko or
Jupiter response that SwapSentry keeps as a receipt. A separate checker fetches all of those responses again and
recomputes every figure before the memo goes out. The memo's hash is then written to Solana, so anyone can check
later that the memo they are reading is the one that was issued.

**Live demo:** https://swapsentry-production.up.railway.app (Solana devnet; the free check needs no wallet)

Built for the Long Tail hackathon (CoinGecko API × Superteam), AI Agents track. All code was written from
Dec 8, 2026.

![The web page with the feed of tokens checked by watch mode](docs/home.png)

## What you get

- **A verdict for the buy:** allow, warn or block a USDC buy of the size you give. Each reason names the facts it
  rests on: a live mint or freeze authority, a honeypot flag, a Jupiter quote far above CoinGecko's price, price
  impact, a thin or brand-new pool, holder concentration, a low GeckoTerminal score.
- **A memo where every figure is a fact.** The writer model never types a number. It cites facts as `[F3]`, and
  SwapSentry inserts the value, so a figure cannot be invented or mistyped. Each fact may appear only in the
  section that owns it, so a correct value cannot be attached to the wrong claim.
- **An independent check.** Before release, the checker re-fetches every receipt and recomputes each fact. The
  memo is blocked if a figure moved past its tolerance, if the prose contains a number that is not a fact, if a
  fact is cited for the wrong claim, or if a stored response was edited after it was hashed.
  If a later recheck runs on an API plan that cannot read an endpoint (top holders on a Demo key), those facts are
  shown as not rechecked and the status is PARTIAL, never VERIFIED.
- **A record on Solana.** The memo hash, verdict and mint go into a Memo-program transaction. The Verify button
  reads that transaction back and recomputes the memo's hash.
- **Three ways to use it:** the web page (pay 0.001 SOL with Phantom on devnet, or use the free check), an MCP
  tool that any agent can call before it signs a swap, and a watch mode that checks new and trending Solana pools
  on its own.

![A memo for a brand-new token: blocked, with each reason tied to its facts](docs/memo.png)

![The check: every fact recomputed from a fresh fetch, with a link to the call it came from](docs/check.png)

## Quick start

You need Python 3.11 or newer and a CoinGecko API key. Every registered Long Tail builder gets an Analyst key; a
free Demo key works too (set `COINGECKO_PLAN=demo`), without the top-holder fact.

```bash
git clone https://github.com/Emart29/swapsentry && cd swapsentry
pip install -e ".[dev]"
cp .env.example .env        # add COINGECKO_API_KEY, and GEMINI_API_KEY for model-written memos
set -a && . ./.env && set +a
```

Check a token from the command line:

```bash
python -m swapsentry memo DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263 --usd 250
```

Run the web page at http://localhost:8000:

```bash
python -m swapsentry serve
```

The free check works with no wallet. To take payments and record memos on Solana, create the service wallet and
send it some devnet SOL from Phantom (Settings, Developer settings, Testnet mode):

```bash
python -m swapsentry keypair
```

Without a model key, SwapSentry writes the memo from fixed sentences. The facts, the verdict and the check are the
same either way.

## How it works

```mermaid
flowchart LR
  A[Mint + buy size] --> B[Fetch CoinGecko + Jupiter<br/>keep each response as a receipt]
  B --> C[Facts: each read from a receipt<br/>by a fixed rule]
  C --> D[Verdict rules<br/>allow / warn / block]
  C --> E[Writer cites facts as F-tags]
  D --> F[Checker: re-fetch every receipt,<br/>recompute every fact]
  E --> F
  F -->|all pass| G[Memo VERIFIED]
  F -->|any fails| H[Memo BLOCKED]
  G --> I[Hash on Solana]
  H --> I
```

| Step | Code | What it does |
|---|---|---|
| Receipts | `swapsentry/receipts.py` | Calls the APIs and keeps the path, parameters, time and SHA-256 of every response |
| Facts | `swapsentry/facts.py` | Reads each fact from a receipt by a fixed rule (a JSON pointer, or a named formula such as the Jupiter quote gap) |
| Verdict | `swapsentry/verdict.py` | Fixed thresholds over the facts, kept in one `LIMITS` table |
| Writer | `swapsentry/writer.py` | Gemini, or any OpenAI-compatible model, writes the prose with `[F#]` tags; rejected and retried if it types a number or misuses a tag |
| Checker | `swapsentry/checker.py` | Re-fetches every receipt and recomputes every fact; prices may drift 5%, slower figures 10%, yes/no facts not at all |
| Solana | `swapsentry/chain.py` | Writes `swapsentry:v1:<hash>:<verdict>:<mint>` with the Memo program, reads it back, and checks payments |

A memo is stored as one JSON bundle (receipts, facts, verdict, memo text, check report) plus the raw responses.
The bundle hash covers the SHA-256 of every response, so changing a stored response, a fact or a word of the memo
changes the hash and no longer matches the Solana record.

## How the CoinGecko API is used

CoinGecko's onchain (GeckoTerminal) data drives every fact and every rule. SwapSentry calls these endpoints, all
on the `solana` network:

| Endpoint | Facts it gives |
|---|---|
| `/onchain/networks/solana/tokens/{mint}` | Price, market cap, fully diluted valuation, 24h volume, liquidity across pools, decimals for the quote |
| `/onchain/networks/solana/tokens/{mint}/info` | Mint and freeze authority, honeypot flag, GeckoTerminal score and verification, holder count, top-10 share, developer share, categories |
| `/onchain/networks/solana/tokens/{mint}/top_holders` | Share held by the largest wallet (paid plans) |
| `/onchain/networks/solana/tokens/{mint}/pools` | Which pool is deepest |
| `/onchain/networks/solana/pools/{pool}` | Liquidity, age, 24h price change and volume of that pool |
| `/onchain/networks/solana/pools/{pool}/ohlcv/day` | High, low and change over up to 30 days |
| `/onchain/networks/solana/new_pools`, `/trending_pools` | What watch mode checks next |

The checker calls the same endpoints a second time to recompute each fact. Each memo shows the receipts with links
to the calls. The page credits the data with "Powered by CoinGecko API" under the memo, the check and the receipts.

## How Solana is used

- **Records:** each memo's hash, verdict and mint are written to Solana with the Memo program
  (`MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr`), signed by the service wallet. `GET /api/verify/<signature>`
  and the Verify button read the transaction from Solana and compare it with the memo's recomputed hash.
- **Payments:** the web page asks Phantom to sign one transaction with a 0.001 SOL transfer to the service wallet
  and a memo naming the request. The server checks the confirmed transaction (amount, recipient, memo) and accepts
  each payment once.
- **Swap check:** the verdict compares a live Jupiter quote for the buy with CoinGecko's price, and uses Jupiter's
  price impact.

Everything runs on devnet by default. Set `SOLANA_CLUSTER=mainnet-beta` to record on mainnet.

## For agents: the MCP tool

```bash
python -m swapsentry mcp
```

Add it to an MCP client (Claude Code, Cursor, Codex) as a stdio server with that command and your `.env`. It offers
two tools:

- `check_token(mint, usd, record)` returns the decision, its reasons, the check status, the memo and its facts.
  An agent should sign the swap only when `check_status` is `VERIFIED` and the decision is `allow` (or `warn`, if
  it accepts the listed risks).
- `verify_record(signature)` confirms a Solana record against the stored memo.

## Watch mode

```bash
python -m swapsentry watch --per-round 5 --interval 900 --record
```

Every 15 minutes it takes the newest and trending Solana pools, checks each token it has not seen, records the
memo on Solana and adds it to the feed on the web page. With `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` set, it
also posts each verdict to a Telegram chat.

## Tests

```bash
pytest -q
```

The tests run offline against fixed responses. They check that a clean token is verified, that a live mint
authority blocks, that a price moving past tolerance fails the check, and that the checker catches a number typed
into the memo, a fact used in the wrong section, a unit word after a fact, and an edited response.

## Limits

- The rules are thresholds, not a model of risk. A token can pass every rule and still fall.
- A token whose price moves more than 5% between writing and checking is blocked, even if nothing is wrong with the
  token itself. On fresh memecoins this happens often, and the memo says so.
- CoinGecko's endpoints can disagree with each other (a pool's liquidity above the token's total across pools).
  SwapSentry reports both as they are.
- The memo store is files on the server (a Railway volume for the live demo). Verifying a record needs the server
  that holds the memo.
- The live demo allows 30 free checks an hour across all visitors; paid checks with Phantom have no limit.
- Not financial advice.

## License

MIT
