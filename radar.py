"""Poll public events, score new candidates, and save one atomic checkpoint."""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path

from sources import Client, Event, FEEDS, SourceError, UTC, feed_events, insider_purchase, load_awards, timestamp

ROOT = Path(__file__).resolve().parent
RULES = (
    ("insolvency", r"files? for (?:chapter 11|bankruptcy)|going concern|item\s+1\.03", 47, True),
    ("financing_risk", r"item\s+(?:2\.04|3\.01)|receives? delisting notice|defaults? on", 43, True),
    ("dilution", r"public offering|registered direct offering|at.the.market offering|equity offering|item\s+3\.02", 41, True),
    ("merger", r"definitive merger agreement|to acquire|agrees? to acquire|merger completed|item\s+2\.01", 46, False),
    ("award", r"awarded.{0,70}(?:contract|task order)|(?:dod|department of defense|u\.s\. army).{0,80}contract", 44, False),
    ("fda_approval", r"fda (?:grants? (?:accelerated )?approval|approv(?:es|ed))|receives? fda approval", 48, False),
    ("partnership", r"strategic partnership|strategic collaboration", 40, False),
    ("financing", r"secures? (?:new )?financing|financing commitment|committed credit facility", 41, False),
    ("restructuring", r"restructuring plan|turnaround plan|completes? restructuring", 40, False),
    ("clinical", r"(?:met|meets) (?:its |the )?primary endpoint|positive (?:phase|topline)|statistically significant improvement", 45, False),
    ("material_agreement", r"item\s+1\.01", 36, False),
)
UNCERTAIN = r"\b(?:rumor|rumour|reportedly|explor(?:es|ing)|in talks|non.binding|could|seeks?|plans? to|previously announced)\b"
NEGATED = r"\b(?:did not meet|failed to meet|not approved|rejects?|denies|not granted|complete response letter)\b"


def classify(entry):
    """Retain the original SEC item-code entry point."""
    text = re.sub(r"<[^>]+>", " ", entry["summary"])
    return [label for label, pattern, _, _ in RULES if re.search(pattern, text, re.I)]


def ticker_for(event, companies):
    if event.ticker:
        return event.ticker if event.ticker in companies else ""
    if event.source == "SEC":
        cik = re.search(r"/edgar/data/(\d+)/", event.url, re.I)
        if cik:
            return next((ticker for ticker, cfg in companies.items()
                         if int(cfg["cik"]) == int(cik[1])), "")
        return ""
    matches = [
        ticker for ticker, cfg in companies.items()
        if any(re.search(r"\b" + re.escape(alias) + r"\b", event.title, re.I) for alias in cfg["aliases"])
    ]
    return matches[0] if len(matches) == 1 else ""


def assess(event, company, now):
    text = event.title + " " + event.description
    age = max(0, (now - event.published).total_seconds() / 3600)
    uncertain = bool(re.search(UNCERTAIN, text, re.I))
    matches = [(label, impact, risk) for label, rule, impact, risk in RULES
               if re.search(rule, text, re.I)]
    if re.search(NEGATED, text, re.I):
        matches = [match for match in matches if match[0] not in ("clinical", "fda_approval")]
    if event.kind == "award":
        matches = [("award", 44, False)]
    if event.kind == "purchase":
        matches = [("insider_purchase", 43, False)]
    if not matches:
        return None
    label, impact, risk = max(matches, key=lambda match: (match[2], match[1]))
    amount = event.amount
    # Monetary values outside official award records can describe unrelated totals.
    cap = company.get("market_cap_usd")
    ratio = amount / cap if cap and amount > 0 else None
    size = min(15, round(ratio * 300)) if ratio is not None else 0
    age_points = max(0, round(20 - age * 0.6))
    priced = "hoch" if re.search(r"\bpreviously announced\b", text, re.I) else "unbekannt"
    penalty = 15 if uncertain else 0
    item_only = event.source == "SEC" and event.kind != "purchase"
    status = ("Risikowarnung" if risk else "Bestätigter Katalysator"
              if event.source in ("IR", "SEC") and not (uncertain or item_only)
              else "Frühindikator")
    parts = dict(event=impact, freshness=age_points, source=event.trust, materiality=size, penalty=-penalty)
    return dict(category=label, status=status, score=max(0, min(100, sum(parts.values()))),
                components=parts, amount_to_market_cap=ratio, priced_in=priced)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def identity(event):
    accession = re.search(r"\b\d{10}-\d{2}-\d{6}\b", event.url)
    if event.source == "SEC" and accession:
        return digest(f"SEC:{accession[0]}")
    parsed = urllib.parse.urlsplit(event.url)
    canonical = parsed._replace(query="", fragment="").geturl()
    return digest(f"{event.source}:{canonical}")


def correlate(event, result, ticker):
    # Identical syndicated headlines are merged, distinct events can still pass.
    if not event.title or event.source == "SEC":
        return identity(event)
    normalized = " ".join(re.findall(r"[a-z0-9]+", event.title.lower()))
    return digest(f"{ticker}:{result['category']}:{normalized}")


def save(path, data):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def scan(client, config, state, now, probe=False):
    companies = config["companies"]
    feeds = [(f"SEC_{form}", lambda form=form, url=url:
              feed_events(client.get(url), "SEC", 22, kind=form)) for form, url in FEEDS.items()]
    feeds.extend((feed["id"], lambda f=feed: feed_events(
        client.get(f["url"]), f["source"], 22 if f["source"] == "IR" else 14, f.get("ticker", "")))
        for feed in config["feeds"])
    feeds.append(("USAspending", lambda: load_awards(client, now, companies)))
    results, errors = [], []
    seen = state.setdefault("seen", {})
    recent = state.setdefault("correlations", {})
    initialized = state.setdefault("initialized", [])
    history = state.setdefault("signals", [])
    health = {}
    if not probe:
        previous_health = state.get("source_health", {})
        health = {
            name: previous_health.get(name, {
                "monitoring_since_utc": now.isoformat(),
                "last_success_utc": None,
                "outage_alerted": False,
            })
            for name, _ in feeds
        }
        state["source_health"] = health
    day = now.date().isoformat()
    if not probe:
        stats = state.setdefault("daily_counts", {})
        for old in sorted(set(stats) | {day})[:-30]:
            stats.pop(old, None)
        rejected = state.setdefault("rejections", [])
    for name, load in feeds:
        if not probe:
            counts = stats.setdefault(day, {}).setdefault(name, {})
            def count(reason):
                counts[reason] = counts.get(reason, 0) + 1
            def reject(reason, score=None):
                count(reason)
                rejected.append(dict(id=key, ticker=ticker, reason=reason,
                                     score=score, feed=name, utc=now.isoformat()))
                del rejected[:-500]
        status = health.get(name)
        if (name == "USAspending" and status and status["last_success_utc"]
                and state.get("awards_checked") == now.date().isoformat()):
            continue
        if status is not None:
            status["last_attempt_utc"] = now.isoformat()
            status["last_attempt_ok"] = False
        try:
            events = list(load())
        except (SourceError, ValueError, TypeError, ET.ParseError, KeyError) as error:
            reason = str(error) if isinstance(error, SourceError) else type(error).__name__
            if not probe:
                count("source_error")
            errors.append(name)
            print(f"{name}: {reason}")
            continue
        print(f"{name}: {len(events)} entries")
        if probe:
            continue
        count("polls")
        is_first = name not in initialized
        for event in events:
            key = identity(event)
            ticker = ticker_for(event, companies)
            age = (now - event.published).total_seconds() / 3600
            count("entries")
            if not ticker:
                count("unmatched")
                continue
            if key in seen:
                count("repeat")
                continue
            if not -0.25 <= age <= config["max_age_hours"]:
                count("outside_window")
                continue
            if event.kind == "4" and not is_first:
                try:
                    if not insider_purchase(client, event):
                        reject("not_purchase")
                        seen[key] = now.isoformat()
                        continue
                    if event.ticker != ticker:
                        reject("ticker_mismatch")
                        seen[key] = now.isoformat()
                        continue
                except (SourceError, ValueError, ET.ParseError):
                    count("detail_error")
                    if name not in errors:
                        errors.append(name)
                    continue
            seen[key] = now.isoformat()
            result = assess(event, companies[ticker], now)
            if is_first or not result or result["score"] < config["threshold"]:
                reject("baseline" if is_first else "no_rule" if not result else "below_threshold",
                       result["score"] if result else None)
                continue
            fingerprint = correlate(event, result, ticker)
            if fingerprint in recent:
                reject("correlated")
                continue
            recent[fingerprint] = now.isoformat()
            row = dict(id=key, ticker=ticker, source=event.source, published=event.published.isoformat(),
                       detected_utc=now.isoformat(), **result)
            # Store only allowlisted corporate symbols and structured fields in public history.
            count("qualified")
            history.append(row)
            results.append(row)
        if is_first:
            initialized.append(name)
        if name == "USAspending":
            state["awards_checked"] = now.date().isoformat()
        if name not in errors:
            status["last_attempt_ok"] = True
            status["last_success_utc"] = now.isoformat()
            status["outage_alerted"] = False
    cutoff = now - dt.timedelta(days=45)
    for field in ("seen", "correlations"):
        state[field] = {key: value for key, value in state[field].items() if timestamp(value) >= cutoff}
    state["signals"] = history[-1000:]
    return results, errors


def signal_line(signal):
    return f"{signal['ticker']} | {signal['category']} | {signal['score']} | {signal['status']}"


def notify_discord(client, webhook, lines, *, title="**Catalyst Fast Radar**"):
    if not re.fullmatch(r"https://discord\.com/api/(?:v\d+/)?webhooks/\d+/[A-Za-z0-9_-]+", webhook):
        print("Discord: DISCORD_WEBHOOK_URL fehlt oder ist ungültig")
        return False

    repository = os.environ.get("GITHUB_REPOSITORY", "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if repository and run_id:
        title += f" · [GitHub-Lauf](https://github.com/{repository}/actions/runs/{run_id})"
    for start in range(0, len(lines), 15):
        body = "\n".join([title, *(line[:115] for line in lines[start:start + 15])])
        try:
            result = json.loads(client.get(webhook + "?wait=true", {
                "content": body,
                "allowed_mentions": {"parse": []},
            }))
            if not isinstance(result, dict) or not result.get("id"):
                raise SourceError("delivery unconfirmed")
        except (SourceError, ValueError):
            print("Discord: Zustellung fehlgeschlagen")
            return False
    print("Discord: Zustellung bestätigt")
    return True


def notify_source_health(client, config, state, now, *, title="**Fast Radar · Quellenalarm**"):
    thresholds = config.get("source_outage_hours", {})
    outages = []
    lines = []
    for name, status in state.get("source_health", {}).items():
        if status["outage_alerted"]:
            continue
        threshold = thresholds.get(name, thresholds.get("default", 2))
        last_success = status["last_success_utc"]
        reference = timestamp(last_success or status["monitoring_since_utc"])
        if now - reference >= dt.timedelta(hours=threshold):
            shown_time = f"<t:{int(reference.timestamp())}:f>"
            detail = f"letzter Erfolg {shown_time}" if last_success else f"seit {shown_time} nie erfolgreich"
            lines.append(f"{name} · mindestens {threshold:g} h ohne Erfolg · {detail}")
            outages.append(status)
    if not lines:
        return True
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if not notify_discord(client, webhook, lines, title=title):
        return False
    for status in outages:
        status["outage_alerted"] = True
    return True


def notify(client, signals):
    if not signals:
        return True
    webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    if webhook:
        return notify_discord(client, webhook, [signal_line(signal) for signal in signals])
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat:
        return True
    if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", token) or not re.fullmatch(r"-?\d+", chat):
        print("Telegram: invalid configuration")
        return False
    for start in range(0, len(signals), 25):
        lines = [signal_line(signal) for signal in signals[start:start + 25]]
        try:
            result = json.loads(client.get(f"https://api.telegram.org/bot{token}/sendMessage",
                                {"chat_id": chat, "text": "\n".join(lines)}))
            if result.get("ok") is not True:
                raise SourceError("delivery rejected")
        except (SourceError, ValueError):
            print("Telegram: delivery failed")
            return False
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--probe", action="store_true", help="read live feeds without writing state")
    mode.add_argument("--notify", action="store_true", help="notify from the current run's local signal file")
    mode.add_argument("--notify-source-health", action="store_true", help="send pending source outage alerts")
    mode.add_argument("--test-discord", nargs="?", const="source", choices=("source", "market"),
                      help="send a labeled source-outage or market-alert simulation")
    parser.add_argument("--state", type=Path, default=ROOT / "state.json")
    args = parser.parse_args()
    client = Client()
    if args.test_discord == "market":
        now = dt.datetime.now(UTC)
        example = Event("IR", 22, "simulation", "Announces strategic partnership", "", "", now)
        signal = {"ticker": "FIKTIV", **assess(example, {}, now)}
        webhook = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
        delivered = notify_discord(client, webhook, [signal_line(signal)],
                                   title="**Fast Radar · PROBE-TREFFER (FIKTIV)**")
        return 0 if delivered else 1
    if args.test_discord == "source":
        now = dt.datetime.now(UTC)
        last_success = (now - dt.timedelta(hours=3)).isoformat()
        simulated = {"source_health": {"TESTQUELLE (simulierter Ausfall)": {
            "monitoring_since_utc": last_success,
            "last_success_utc": last_success,
            "outage_alerted": False,
        }}}
        delivered = notify_source_health(
            client, {}, simulated, now, title="**Fast Radar · PROBE-QUELLENALARM**"
        )
        return 0 if delivered else 1
    if args.notify:
        return 0 if notify(client, json.loads((ROOT / "new_signals.json").read_text(encoding="utf-8"))) else 1
    config = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    state = json.loads(args.state.read_text(encoding="utf-8")) if args.state.exists() and not args.probe else {}
    if state.get("initialized") is True:
        # Legacy checkpoints used unscoped IDs and a global baseline flag.
        state = {}
    now = dt.datetime.now(UTC)
    if args.notify_source_health:
        if not notify_source_health(client, config, state, now):
            return 1
        save(args.state, state)
        return 0
    results, errors = scan(client, config, state, now, args.probe)
    if not args.probe:
        save(args.state, state)
        save(ROOT / "new_signals.json", results)
        for signal in results:
            message = "- " + signal_line(signal)
            print(message)
            if os.environ.get("GITHUB_STEP_SUMMARY"):
                with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as summary:
                    summary.write(message + "\n")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
