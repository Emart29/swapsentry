"""Checker: re-fetches every receipt a memo cites and recomputes each fact from fresh data, independently of the writer."""

from datetime import datetime, timezone

from .facts import PCT_POINTS, TOLERANCE, evaluate
from .receipts import Fetcher, sha256
from .writer import misused_tags, stray_numbers, unknown_tags


def agrees(old, new, unit: str, tolerance: str) -> bool:
    if new is None:
        return False
    if tolerance == "exact" or not isinstance(old, (int, float)):
        return str(old).strip().lower() == str(new).strip().lower()
    rel = TOLERANCE[tolerance] * abs(old)
    if unit == "pct":
        return abs(new - old) <= max(rel, PCT_POINTS[tolerance])
    if unit == "days":  # an age keeps growing between the memo and its recheck
        return abs(new - old) <= max(rel, 1 / 24)
    return abs(new - old) <= rel


def check(bundle: dict, bodies: dict, fetcher: Fetcher | None = None) -> dict:
    """Recheck a memo bundle. Returns a report whose status is VERIFIED only if every check passed."""
    fetcher = fetcher or Fetcher()
    fetcher.phase = "recheck"
    receipts = {r["id"]: r for r in bundle["receipts"]}
    tampered = [rid for rid, body in bodies.items() if sha256(body) != receipts[rid]["sha256"]]

    fetcher.prefetch([(r["source"], r["path"], r["params"]) for r in receipts.values()])
    fresh = {}
    for rid, r in receipts.items():
        fresh[rid] = fetcher.fetch(r["source"], r["path"], r["params"], keep=False).body

    rows = []
    for fact in bundle["facts"]:
        params = receipts[fact["receipts"][0]]["params"]
        new = evaluate(fact["rule"], [fresh[r] for r in fact["receipts"]], params, fact["unit"])
        ok = agrees(fact["value"], new, fact["unit"], fact["tolerance"])
        rows.append({"id": fact["id"], "label": fact["label"], "value": fact["value"], "recheck": new, "ok": ok})

    context = bundle["token"]
    stray = stray_numbers(bundle["memo"], context)
    unknown = unknown_tags(bundle["memo"], {f["id"] for f in bundle["facts"]})
    misused = misused_tags(bundle["memo"], bundle["facts"])
    failed = [r["id"] for r in rows if not r["ok"]]
    status = "VERIFIED" if not (failed or stray or unknown or misused or tampered) else "BLOCKED"
    return {"status": status, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "facts": rows, "failed_facts": failed, "stray_numbers": stray, "unknown_tags": unknown, "misused_tags": misused,
            "tampered_receipts": tampered}

