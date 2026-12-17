"""Receipts: every API response the agent reads, with where it came from, when, and a hash of what came back."""

import contextvars
import hashlib
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx
import sentry_sdk

from . import tracing

COINGECKO_PRO = "https://pro-api.coingecko.com/api/v3"
COINGECKO_DEMO = "https://api.coingecko.com/api/v3"
JUPITER = "https://lite-api.jup.ag/swap/v1"


def canonical(obj: Any) -> bytes:
    """Stable JSON bytes: sorted keys, no whitespace. Used for every hash SwapSentry publishes."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sha256(obj: Any) -> str:
    return hashlib.sha256(canonical(obj)).hexdigest()


@dataclass
class Receipt:
    id: str
    source: str  # "coingecko" or "jupiter"
    path: str
    params: dict
    fetched_at: str
    sha256: str
    body: Any = field(repr=False)

    def url(self) -> str:
        """Public URL of the call, without any key."""
        base = JUPITER if self.source == "jupiter" else "https://api.coingecko.com/api/v3"
        query = "&".join(f"{k}={v}" for k, v in self.params.items())
        return f"{base}/{self.path}" + (f"?{query}" if query else "")

    def header(self) -> dict:
        """The receipt without its body: what the memo bundle publishes and hashes."""
        d = asdict(self)
        d.pop("body")
        d["url"] = self.url()
        return d


class Fetcher:
    """Calls CoinGecko and Jupiter and keeps a receipt for every response."""

    def __init__(self, cg_key: str | None = None, cg_plan: str | None = None, client: httpx.Client | None = None):
        self.cg_key = cg_key or os.environ.get("COINGECKO_API_KEY")
        if not self.cg_key:
            raise RuntimeError("COINGECKO_API_KEY is not set. Copy .env.example to .env and add your key.")
        plan = (cg_plan or os.environ.get("COINGECKO_PLAN", "pro")).lower()
        self.cg_base = COINGECKO_PRO if plan == "pro" else COINGECKO_DEMO
        self.cg_header = "x-cg-pro-api-key" if plan == "pro" else "x-cg-demo-api-key"
        self.cg_plan = plan
        self.client = client or httpx.Client(timeout=30)
        self.receipts: list[Receipt] = []
        self.phase = "gather"  # shown on each tool span: gather (memo facts) or recheck (checker)
        self._prefetched: dict[str, tuple[Any, Exception | None]] = {}

    def _get(self, url: str, params: dict, headers: dict) -> Any:
        for attempt in range(5):
            r = self.client.get(url, params=params, headers=headers)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(1.5 * (attempt + 1))
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    def _call(self, source: str, path: str, params: dict, parent=None) -> Any:
        """One API call, traced as a tool span."""
        with tracing.tool_span(source, path, params, self.phase, parent) as span:
            if source == "coingecko":
                body = self._get(f"{self.cg_base}/{path}", params, {self.cg_header: self.cg_key})
            elif source == "jupiter":
                body = self._get(f"{JUPITER}/{path}", params, {})
            else:
                raise ValueError(f"unknown source {source!r}")
            span.set_attribute("gen_ai.tool.call.result",
                               json.dumps({"sha256": sha256(body), "bytes": len(json.dumps(body))}))
        return body

    @staticmethod
    def _key(source: str, path: str, params: dict | None) -> str:
        return json.dumps([source, path, params or {}], sort_keys=True)

    def prefetch(self, calls: list[tuple[str, str, dict | None]]) -> None:
        """Make independent calls at the same time. fetch() then takes each result in its usual order,
        so receipt ids stay the same as when the calls ran one by one."""
        parent = sentry_sdk.get_current_span()

        def one(call):
            source, path, params = call
            # Each thread gets its own scope, and its tool span hangs off the agent span explicitly. Threads that
            # shared a scope nested each other's spans in the trace.
            with sentry_sdk.new_scope():
                try:
                    return call, self._call(source, path, dict(params or {}), parent), None
                except httpx.HTTPError as e:
                    return call, None, e

        with ThreadPoolExecutor(max_workers=max(1, len(calls))) as pool:
            futures = [pool.submit(contextvars.copy_context().run, one, c) for c in calls]  # keep the trace context
            for f in futures:
                call, body, error = f.result()
                self._prefetched[self._key(*call)] = (body, error)

    def fetch(self, source: str, path: str, params: dict | None = None, keep: bool = True) -> Receipt:
        params = dict(params or {})
        if (key := self._key(source, path, params)) in self._prefetched:
            body, error = self._prefetched.pop(key)
            if error:
                raise error
        else:
            body = self._call(source, path, params)
        receipt = Receipt(id=f"R{len(self.receipts) + 1}", source=source, path=path, params=params,
                          fetched_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          sha256=sha256(body), body=body)
        if keep:
            self.receipts.append(receipt)
        return receipt
