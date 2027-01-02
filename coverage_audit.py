"""Public diagnostic records. Never publish raw text or turn a backfill into an alert."""
import datetime as dt
import json
import re

from sources import SourceError, UTC

WINDOW = dt.timedelta(days=7)
FORMS = {"8-K", "8-K/A", "6-K", "6-K/A", "4", "4/A", "SC 13D", "SCHEDULE 13D",
         "SC 13D/A", "SCHEDULE 13D/A", "S-1", "S-3", "424B5", "10-Q", "10-K"}
ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}")


def record_hour(state, now, new):
    """Count actual feed attempts, including partial runs. Do not copy stale heartbeats."""
    audit = state.setdefault("feed_hours", {})
    slot = now.strftime("%Y%m%dT%H")
    for old in list(audit):
        if old < (now - WINDOW).strftime("%Y%m%dT%H"):
            del audit[old]
    minute = now.strftime("%M:%S")
    row = audit.setdefault(slot, dict(first=minute, runs=0, signals=0, ok={}, failed={}))
    row["last"] = minute
    row["runs"] += 1
    row["signals"] += len(new)
    for name, info in state.get("source_health", {}).items():
        if info.get("last_attempt_utc") == now.isoformat():
            counts = row["ok" if info.get("last_attempt_ok") else "failed"]
            counts[name] = counts.get(name, 0) + 1


def recent_filings(data, cik, ticker, now):
    if int(data["cik"]) != cik or ticker not in data["tickers"]:
        raise ValueError("identity mismatch")
    recent = data["filings"]["recent"]
    fields = [recent[k] for k in ("accessionNumber", "form", "acceptanceDateTime")]
    if not all(isinstance(v, list) for v in fields) or not fields[0]:
        raise ValueError("empty submissions")
    rows = []
    for acc, form, instant in zip(*fields, strict=True):
        if form not in FORMS:
            continue
        if not ACCESSION.fullmatch(acc):
            raise ValueError("bad accession")
        when = dt.datetime.fromisoformat(instant.replace("Z", "+00:00"))
        if when.tzinfo is None:
            raise ValueError("missing zone")
        if now - WINDOW <= when <= now:
            rows.append((acc, form, when.astimezone(UTC).isoformat(timespec="seconds")))
    return rows


def reconcile(client, config, state, now, identity_for_accession):
    """Read one issuer's rolling filings independently of the size of the Atom window."""
    universe = state.get("universe", {})
    if not config.get("universe") or universe.get("status") not in {"ok", "mismatch"}:
        return
    if universe.get("revision") != config["universe"]["revision"]:
        return
    if universe.get("checked_utc", "")[:10] != now.date().isoformat():
        return
    cut = (now - WINDOW).isoformat(timespec="seconds")
    audit = state.setdefault("filing_audit", {})
    stamps = audit.setdefault("checked", {})
    queue = audit.setdefault("review", {})
    tracked = set(state.get("seen", {}))
    tracked.update(row["id"] for row in state.get("signals", ()))
    for acc, item in list(queue.items()):
        if item["accepted"] < cut or identity_for_accession(acc) in tracked:
            del queue[acc]
    now_s = now.isoformat(timespec="seconds")
    if now_s < audit.get("next_attempt", ""):
        return
    eligible = sorted(set(config["companies"]) - set(universe.get("paused", [])))
    if not eligible or {"www.sec.gov", "data.sec.gov"} & getattr(client, "blocked", set()):
        return
    # Successful checks and failed attempts both advance the rotation.
    attempts = audit.setdefault("failed", {})
    def last(t):
        return max(stamps.get(t, ""), attempts.get(t, ""))
    ticker = min(eligible, key=last)
    if last(ticker) >= (now - dt.timedelta(hours=10)).isoformat(timespec="seconds"):
        return
    cik = int(config["companies"][ticker]["cik"])
    url = f"https://data.sec.gov/submissions/CIK{cik:010d}.json"
    try:
        filings = recent_filings(json.loads(client.get(url)), cik, ticker, now)
    except (SourceError, ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        attempts[ticker] = now_s
        # Back off project-wide on rejected reads. No alternate host retries.
        restricted = isinstance(exc, SourceError) and (
            str(exc) in {"HTTP 403", "HTTP 429", "HTTP 503"} or "data.sec.gov" in getattr(client, "blocked", set()))
        delay = 360 if restricted else 30
        audit["next_attempt"] = (now + dt.timedelta(minutes=delay)).isoformat(timespec="seconds")
        audit["status"] = "backoff" if restricted else "unavailable"
        return
    stamps[ticker] = now_s
    attempts.pop(ticker, None)
    audit.pop("next_attempt", None)
    audit.update(status="ok", last_ticker=ticker, last_checked=now_s)
    for acc, form, accepted in filings:
        if identity_for_accession(acc) not in tracked:
            queue.setdefault(acc, dict(ticker=ticker, cik=cik, form=form, accepted=accepted,
                                       found=now_s))
    if len(queue) > 250:
        for acc in sorted(queue, key=lambda a: queue[a]["accepted"])[:-250]:
            del queue[acc]
        audit["truncated_utc"] = now_s
