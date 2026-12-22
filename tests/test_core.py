"""Offline tests: a fake fetcher serves fixed responses, so the checker's verdicts can be pinned."""

import copy

import httpx
import pytest

from swapsentry import memo as memo_mod
from swapsentry.checker import check
from swapsentry.receipts import Fetcher, Receipt, sha256
from swapsentry.verdict import decide
from swapsentry.facts import gather

MINT = "TestMint1111111111111111111111111111111111111"
POOL = "Pool111111111111111111111111111111111111111"


def responses(mint_authority: str = "no", price: str = "0.5", coin_id: str | None = None) -> dict:
    a = {"name": "Test", "symbol": "TST", "decimals": 6, "price_usd": price, "fdv_usd": "500000",
         "market_cap_usd": "400000", "volume_usd": {"h24": "90000"}, "total_reserve_in_usd": "300000",
         "coingecko_coin_id": coin_id}
    info = {"mint_authority": mint_authority, "freeze_authority": "no", "is_honeypot": "no", "gt_score": 70.0,
            "gt_verified": True, "categories": ["Meme"], "developer_holding_percentage": "1.0",
            "holders": {"count": 5000, "distribution_percentage": {"top_10": "30.0"}}}
    pool = {"address": POOL, "name": "TST / SOL", "reserve_in_usd": "250000", "pool_created_at": "2026-01-01T00:00:00Z",
            "price_change_percentage": {"h24": "2.5"}, "volume_usd": {"h24": "80000"}}
    base = f"onchain/networks/solana/tokens/{MINT}"
    return {
        base: {"data": {"attributes": a}},
        f"{base}/info": {"data": {"attributes": info}},
        f"{base}/top_holders": {"data": {"attributes": {"holders": [{"percentage": "8.0"}]}}},
        f"{base}/pools": {"data": [{"attributes": {"address": POOL}}]},
        f"onchain/networks/solana/pools/{POOL}": {"data": {"attributes": pool}},
        f"onchain/networks/solana/pools/{POOL}/ohlcv/day": {"data": {"attributes": {"ohlcv_list": [
            [3, 0.5, 0.6, 0.45, 0.5, 1], [2, 0.4, 0.55, 0.35, 0.5, 1], [1, 0.4, 0.45, 0.3, 0.4, 1]]}}},
        "quote": {"inAmount": "100000000", "outAmount": "199000000", "priceImpactPct": "0.004"},
    }


class FakeFetcher(Fetcher):
    def __init__(self, data: dict) -> None:
        self.data, self.receipts = data, []
        self.cg_plan, self.phase = "pro", "gather"

    def prefetch(self, calls):
        """The fake answers instantly, so there is nothing to run at the same time."""

    def fetch(self, source, path, params=None, keep=True):
        body = copy.deepcopy(self.data["quote" if source == "jupiter" else path])
        r = Receipt(f"R{len(self.receipts) + 1}", source, path, dict(params or {}), "2026-12-08T00:00:00+00:00",
                    sha256(body), body)
        if keep:
            self.receipts.append(r)
        return r


@pytest.fixture(autouse=True)
def no_model(monkeypatch):
    for var in ("GEMINI_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(var, raising=False)


def build(data: dict, recheck: dict | None = None) -> tuple[dict, dict]:
    original = memo_mod.Fetcher
    memo_mod.Fetcher = lambda: FakeFetcher(recheck or data)
    try:
        return memo_mod.build(MINT, 100.0, FakeFetcher(data))
    finally:
        memo_mod.Fetcher = original


def test_clean_token_is_verified_and_allowed():
    bundle, _ = build(responses())
    assert bundle["check"]["status"] == "VERIFIED", bundle["check"]
    assert bundle["verdict"]["decision"] == "allow"
    assert {f["key"] for f in bundle["facts"]} >= {"price_usd", "top1_pct", "quote_gap", "pool_age_days"}


def test_live_mint_authority_blocks():
    bundle, _ = build(responses(mint_authority="yes"))
    assert bundle["verdict"]["decision"] == "block"
    assert any("Mint authority" in r["text"] for r in bundle["verdict"]["reasons"])


def test_price_moving_past_tolerance_fails_the_check():
    bundle, _ = build(responses(price="0.5"), recheck=responses(price="0.6"))
    assert bundle["check"]["status"] == "BLOCKED"
    assert bundle["verdict"]["decision"] == "block"
    price = next(f["id"] for f in bundle["facts"] if f["key"] == "price_usd")
    assert price in bundle["check"]["failed_facts"]


def test_number_typed_into_the_memo_is_caught():
    bundle, bodies = build(responses())
    bundle["memo"] += "\nThe price will reach 2.5 soon."
    report = check(bundle, bodies, FakeFetcher(responses()))
    assert report["status"] == "BLOCKED" and report["stray_numbers"] == ["2.5"]


def test_edited_receipt_body_is_caught():
    bundle, bodies = build(responses())
    bodies["R1"]["data"]["attributes"]["price_usd"] = "9.9"
    report = check(bundle, bodies, FakeFetcher(responses()))
    assert report["tampered_receipts"] == ["R1"]


def test_seal_changes_with_the_memo_text():
    bundle, _ = build(responses())
    edited = dict(bundle, memo=bundle["memo"] + " ")
    assert memo_mod.seal(edited) != bundle["hash"] == memo_mod.seal(bundle)


def test_verdict_cites_facts_that_exist():
    sheet, context = gather(FakeFetcher(responses(mint_authority="yes")), MINT, 100.0)
    ids = {f.id for f in sheet.facts}
    for reason in decide(sheet, context).reasons:
        assert set(reason["facts"]) <= ids


def test_fact_cited_in_the_wrong_section_is_caught():
    bundle, bodies = build(responses())
    volume = next(f["id"] for f in bundle["facts"] if f["key"] == "volume_24h")
    bundle["memo"] = bundle["memo"].replace("## Holders\n", f"## Holders\nHolders traded [{volume}] today. ")
    report = check(bundle, bodies, FakeFetcher(responses()))
    assert report["status"] == "BLOCKED" and report["misused_tags"]


def test_unit_word_after_a_tag_is_caught():
    bundle, bodies = build(responses())
    age = next(f["id"] for f in bundle["facts"] if f["key"] == "pool_age_days")
    bundle["memo"] = bundle["memo"].replace(f"[{age}] old", f"[{age}] days old")
    report = check(bundle, bodies, FakeFetcher(responses()))
    assert any("unit word" in p for p in report["misused_tags"])


def test_listed_verified_issuer_with_mint_authority_is_a_warning_not_a_block():
    bundle, _ = build(responses(mint_authority="yes", coin_id="usd-coin"))
    assert bundle["verdict"]["decision"] == "warn"
    assert any("trusting the issuer" in r["text"] for r in bundle["verdict"]["reasons"])


def test_unexpected_response_shape_drops_the_fact_instead_of_crashing():
    data = responses()
    data[f"onchain/networks/solana/tokens/{MINT}/top_holders"] = {"data": []}
    bundle, _ = build(data)
    assert "top1_pct" not in {f["key"] for f in bundle["facts"]}
    assert bundle["check"]["status"] == "VERIFIED"


def test_number_spelled_out_in_words_is_caught_but_fixed_terms_are_not():
    bundle, bodies = build(responses())
    bundle["memo"] += "\nThe top ten wallets traded over the last twenty-four hours, the highest in thirty days."
    report = check(bundle, bodies, FakeFetcher(responses()))
    assert report["stray_numbers"] == ["thirty"]


def test_prefetch_keeps_receipt_ids_in_call_order(monkeypatch):
    """Calls made at the same time still get the receipt ids they would get one by one."""
    import random
    import time as _time

    monkeypatch.setenv("COINGECKO_API_KEY", "test")
    f = Fetcher()

    def slow(source, path, params, parent=None):
        _time.sleep(random.random() / 50)
        return {"path": path}

    f._call = slow
    calls = [("coingecko", f"p{i}", None) for i in range(8)]
    f.prefetch(calls)
    ids = [f.fetch(*c).body["path"] for c in calls]
    assert ids == [f"p{i}" for i in range(8)]
    assert [r.id for r in f.receipts] == [f"R{i + 1}" for i in range(8)]
    assert not f._prefetched


def test_fact_labels_carry_no_figures_the_writer_could_copy():
    """Labels go to the model word for word; a digit in one gets copied into the memo and the memo rejected."""
    from swapsentry.writer import stray_numbers

    sheet, _ = gather(FakeFetcher(responses()), MINT, 100.0)
    assert {f.label: stray_numbers(f.label, {}) for f in sheet.facts if stray_numbers(f.label, {})} == {}


class PaidOnlyFetcher(FakeFetcher):
    """A server whose plan may not read one endpoint, like top holders on a Demo key."""
    code = 401

    def fetch(self, source, path, params=None, keep=True):
        if path.endswith("/info"):
            request = httpx.Request("GET", "https://example.test")
            raise httpx.HTTPStatusError("refused", request=request, response=httpx.Response(self.code, request=request))
        return super().fetch(source, path, params, keep)


def test_facts_the_plan_cannot_refetch_are_partial_never_verified():
    bundle, bodies = build(responses())
    report = check(bundle, bodies, PaidOnlyFetcher(responses()))
    assert report["status"] == "PARTIAL" and report["not_rechecked"] and not report["failed_facts"]


def test_a_real_failure_still_blocks_when_some_facts_cannot_be_refetched():
    bundle, bodies = build(responses(price="0.5"))
    report = check(bundle, bodies, PaidOnlyFetcher(responses(price="0.6")))
    assert report["status"] == "BLOCKED" and report["failed_facts"]


def test_other_api_errors_are_not_hidden_as_partial():
    bundle, bodies = build(responses())
    fetcher = PaidOnlyFetcher(responses())
    fetcher.code = 404
    with pytest.raises(httpx.HTTPStatusError):
        check(bundle, bodies, fetcher)
