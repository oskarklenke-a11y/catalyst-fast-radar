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
from html.parser import HTMLParser
from pathlib import Path

from coverage_audit import ACCESSION, record_hour, reconcile
from sources import audit_directory, clean, Client, Event, FEEDS, SourceError, UTC, feed_events, insider_purchase, load_awards, timestamp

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


# 8-K metadata often contains only generic item codes. A completed customer
# acceptance is a lead for independent review, never a new order or a fill.
_ACCEPTED = re.compile(
    r"\b(?:successful(?:ly)? (?:installation and )?customer acceptance"
    r"|(?:completed|achieved|received|obtained|secured) (?:final |formal )?customer acceptance"
    r"|customer acceptance (?:is |has been |was )?(?:complete|completed|achieved|obtained|received)"
    r"|customer (?:has )?(?:formally )?accepted (?:the|its|our))\b", re.I)
_CONDITIONAL = re.compile(
    r"\b(?:not|no|never|without|pending|if|unless|subject to|upon|assum\w*|expect\w*"
    r"|anticipat\w*|will|would|may|could|seeks?|plans?|aims?|delay\w*|fail\w*"
    r"|previously|prior|contingent|depend\w*|await\w*|risk\w*|potential|target\w*"
    r"|reject\w*|revok\w*|withdraw\w*|revers\w*|cancel\w*|terminat\w*)\b", re.I)
_INDEX = re.compile(
    r"https://www\.sec\.gov/Archives/edgar/data/([0-9]+)/([0-9]{18})/"
    r"([0-9]{10}-[0-9]{2}-[0-9]{6})-index\.html?")


def acceptance_lead(text):
    # Evaluate the claim, not forward-looking boilerplate later in a release.
    lead = " ".join(text[:12000].split())[:4000]
    for sentence in re.split(r"(?<=[.!?])\s+", lead):
        for match in _ACCEPTED.finditer(sentence):
            before = sentence[:match.start()]
            after = sentence[match.end():]
            if _CONDITIONAL.search(before):
                continue
            if re.match(r"[\s,:-]+(?:tests?|testing|criteria|process|trials?|phase|deadline)\b", after, re.I):
                continue
            if re.search(r"\b(?:not|pending|anticipated|subject to|fail\w*|planned|remain\w*|"
                         r"revers\w*|revok\w*|withdraw\w*|cancel\w*|delay\w*|reject\w*)\b", after, re.I):
                continue
            if re.match(r"\s+(?:is |was )?(?:expected|will|could|may)\b", after, re.I):
                continue
            if (re.search(r"\b(?:announced|announces|reports?|confirmed|confirms|today|now|successfully|has been|was|is)\b",
                          sentence, re.I)
                    or re.match(r"with customer acceptance complete,", sentence, re.I)):
                return True
    return False


def filing_id(event, company):
    if event.source != "SEC" or event.kind not in ("8-K", "6-K", "4"):
        return None
    match = _INDEX.fullmatch(event.url)
    if (match and int(match[1]) == int(company["cik"])
            and match[2] == match[3].replace("-", "")):
        return match[3]
    return None


class FilingTable(HTMLParser):
    """Collect exhibit links only from a document row labelled EX-99.1."""
    def __init__(self):
        super().__init__()
        self.links = []
        self.row = None
        self.types = []

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
            self.types = []
        elif tag == "a" and self.row is not None:
            self.row.append(dict(attrs).get("href") or "")

    def handle_data(self, data):
        if self.row is not None:
            self.types.append(data.strip().upper())

    def handle_endtag(self, tag):
        if tag == "tr" and self.row is not None:
            if "EX-99.1" in self.types:
                self.links.extend(self.row)
            self.row = None


def acceptance_exhibit(client, index_url):
    table = FilingTable()
    index = client.get(index_url, max_bytes=600_000).decode("utf-8", "replace")
    table.feed(index)
    table.close()
    if not table.links:
        if not re.search(r"\b8-K\b", index, re.I) or "EX-99.1" in index.upper():
            raise SourceError("unreadable filing table")
        return False
    directory = index_url.rsplit("/", 1)[0] + "/"
    urls = {urllib.parse.urljoin(index_url, link) for link in table.links}
    allowed = [url for url in urls if url.startswith(directory)
               and re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]*\.(?:html?|txt)", url[len(directory):], re.I)]
    if len(allowed) != 1:
        raise SourceError("ambiguous exhibit")
    body = client.get(allowed[0], max_bytes=2_000_000).decode("utf-8", "replace")
    body = re.sub(r"<(script|style|head)\b[^>]*>.*?</\1\s*>", " ", body, flags=re.I | re.S)
    plain = clean(body)
    if not plain or "Request Rate Threshold Exceeded" in plain:
        raise SourceError("unreadable exhibit")
    return acceptance_lead(plain)


def assess(event, company, now, *, acceptance=False):
    text = event.title + " " + event.description
    age = max(0, (now - event.published).total_seconds() / 3600)
    uncertain = bool(re.search(UNCERTAIN, text, re.I))
    matches = [(label, impact, risk) for label, rule, impact, risk in RULES
               if re.search(rule, text, re.I)]
    if re.search(NEGATED, text, re.I):
        matches = [match for match in matches if match[0] not in ("clinical", "fda_approval")]
    if acceptance or (not matches and event.source in ("IR", "Newswire") and acceptance_lead(text)):
        matches.append(("customer_acceptance", 40, False))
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
              if event.source in ("IR", "SEC") and not (uncertain or item_only or label == "customer_acceptance")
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


def retry_entries(retries, feed, companies, events, now, max_age):
    """Recover dropped detail reads only from previously validated filing IDs."""
    present = {identity(e) for e in events}
    for key, row in list(retries.items()):
        if key in present or row.get("feed") != feed or feed not in ("SEC_8-K", "SEC_4"):
            continue
        ticker, acc = row.get("ticker"), row.get("accession", "")
        if ticker not in companies or not ACCESSION.fullmatch(acc) or digest(f"SEC:{acc}") != key:
            continue
        published = timestamp(row["published"])
        if not 0 <= (now - published).total_seconds() <= 3600 * max_age:
            continue
        cik = int(companies[ticker]["cik"])
        if cik != row.get("cik"):
            continue
        url = f"https://www.sec.gov/Archives/edgar/data/{cik}/{acc.replace('-', '')}/{acc}-index.htm"
        desc = " ".join("Item " + item for item in row.get("items", []))
        yield Event("SEC", 22, acc, "", desc, url, published, kind=feed[4:])


def scan(client, config, state, now, probe=False):
    settings = config.get("universe", {})
    audit = state.get("universe", {})
    paused = audit.get("paused", []) if settings and audit.get("revision") == settings["revision"] else []
    companies = {ticker: co for ticker, co in config["companies"].items() if ticker not in paused}
    existing = set(settings.get("existing", []))
    enabled_from = timestamp(settings["enabled_from"]) if settings else None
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
    form_budget = 4
    detail_budget = 3  # at most three filing pairs per run
    if not probe:
        retries = state.setdefault("detail_retries", {})
        for old in list(retries):
            entry = retries[old]
            if old in seen or timestamp(entry.get("published", entry["last"])) < now - dt.timedelta(hours=config["max_age_hours"]):
                if old not in seen:
                    rejected.append(dict(id=old, ticker=entry["ticker"], reason="detail_expired",
                                         score=None, feed=entry.get("feed", "SEC_8-K"),
                                         utc=now.isoformat(), accession=entry["accession"]))
                    del rejected[:-500]
                del retries[old]
    for name, load in feeds:
        if not probe:
            counts = stats.setdefault(day, {}).setdefault(name, {})
            def count(reason):
                counts[reason] = counts.get(reason, 0) + 1
            def reject(reason, score=None):
                count(reason)
                rejected.append(dict(id=key, ticker=ticker, reason=reason,
                                     score=score, feed=name, utc=now.isoformat(), **references))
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
        if not is_first and name in ("SEC_8-K", "SEC_4"):
            recovered = list(retry_entries(retries, name, companies, events, now, config["max_age_hours"]))
            if recovered:
                for _ in recovered:
                    count("detail_replayed")
                events.extend(recovered)
            # Oldest deferred filings get priority over a constantly rolling feed.
            if retries:
                events.sort(key=lambda e: retries.get(identity(e), {}).get("last", "~"))
        for event in events:
            key = identity(event)
            ticker = ticker_for(event, companies)
            age = (now - event.published).total_seconds() / 3600
            count("entries")
            if not ticker:
                count("unmatched")
                continue
            if enabled_from and ticker not in existing and event.published < enabled_from:
                count("pre_activation")
                continue
            if key in seen:
                count("repeat")
                continue
            if not -0.25 <= age <= config["max_age_hours"]:
                retries.pop(key, None)
                count("outside_window")
                continue
            accession = filing_id(event, companies[ticker])
            references = {"accession": accession} if accession else {}
            if accession and event.kind == "8-K":
                # Public item codes aid review of rejected filings. Never score or
                # publish a lead solely because its item codes were retained here.
                items = sorted(set(re.findall(r"\bItem\s+([1-9]\.[0-9]{2})\b",
                                              event.description, re.I)))
                if items:
                    references["items"] = items[:24]
            def wait_for_detail(failed):
                if not accession:
                    return
                tries = retries.get(key, {}).get("tries", 0) + int(failed)
                if tries >= 3:
                    reject("detail_unavailable")
                    seen[key] = now.isoformat()
                    retries.pop(key, None)
                    return
                retries[key] = dict(tries=tries, last=now.isoformat(), ticker=ticker, feed=name,
                                    cik=int(companies[ticker]["cik"]), published=event.published.isoformat(),
                                    **references)

            if event.kind == "4" and not is_first:
                if not form_budget:
                    count("detail_deferred")
                    wait_for_detail(False)
                    continue
                form_budget -= 1
                try:
                    purchase = insider_purchase(client, event)
                    retries.pop(key, None)
                    if not purchase:
                        reject("not_purchase")
                        seen[key] = now.isoformat()
                        continue
                    if event.ticker != ticker:
                        reject("ticker_mismatch")
                        seen[key] = now.isoformat()
                        continue
                except (SourceError, ValueError, ET.ParseError):
                    count("detail_error")
                    wait_for_detail(True)
                    if name not in errors:
                        errors.append(name)
                    continue
            result = assess(event, companies[ticker], now)
            if accession and event.kind == "8-K" and not is_first and result is None:
                if not detail_budget:
                    count("detail_deferred")
                    # Provide a reference for hourly review even if the feed rolls over.
                    wait_for_detail(False)
                    continue
                detail_budget -= 1
                try:
                    if acceptance_exhibit(client, event.url):
                        result = assess(event, companies[ticker], now, acceptance=True)
                    count("detail_checked")
                except (SourceError, ValueError, AssertionError):
                    count("detail_error")
                    wait_for_detail(True)
                    continue
                retries.pop(key, None)
            seen[key] = now.isoformat()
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
                       detected_utc=now.isoformat(), **references, **result)
            if event.kind == "purchase" and event.ownership:
                row["ownership"] = event.ownership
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


def index_sample(raw, day, companies):
    """Fixed sample independent of the live feed, detections and returns."""
    known = {str(int(row["cik"])): t for t, row in companies.items()}
    groups = {"listed": {}, "other": {}}
    header = False
    valid = False
    for line in raw.decode("latin-1").splitlines():
        if line.startswith("CIK|Company Name|Form Type|Date Filed|"):
            header = True
            continue
        fields = line.rstrip().split("|")
        if not header or len(fields) != 5:
            continue
        cik, _, form, date, path = (s.strip() for s in fields)
        if not re.fullmatch(r"[0-9]{1,10}", cik) or date.replace("-", "") != day.strftime("%Y%m%d"):
            continue
        match = re.fullmatch(r"edgar/data/([0-9]{1,10})/([0-9]{10}-[0-9]{2}-[0-9]{6})\.txt", path)
        if not match or int(cik) != int(match[1]) or not int(cik):
            continue
        valid = True
        if form not in ("8-K", "6-K"):
            continue
        accession = match[2]
        cik = str(int(cik))
        ticker = known.get(cik)
        group = groups["listed" if ticker else "other"]
        group[(cik, accession)] = dict(cik=cik, accession=accession, form=form, ticker=ticker)
    if not valid:
        raise ValueError("unverified daily index")
    result = {"status": "ok"}
    for label, rows in groups.items():
        result[label + "_count"] = len(rows)
        if rows:
            key = min(rows, key=lambda x: digest(f"{day}:{x[0]}:{x[1]}"))
            result[label] = rows[key]
    return result


def review_index(client, config, state, now):
    """One historical SEC daily index per weekday, never a recovered alert."""
    if not config.get("universe") or now.hour < 12:
        return
    day = now.date() - dt.timedelta(days=7)
    if day.weekday() >= 5:
        return
    samples = state.setdefault("review_samples", {})
    key = day.isoformat()
    if key in samples:
        return
    quarter = (day.month - 1) // 3 + 1
    url = f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/QTR{quarter}/master.{day:%Y%m%d}.idx"
    try:
        raw = client.get(url, max_bytes=8_000_000)
        sample = index_sample(raw, day, config["companies"])
    except (SourceError, ValueError, TypeError, KeyError) as exc:
        # SEC holidays and an unavailable index are not zero-event observations.
        sample = {"status": "unavailable", "reason": str(exc) if isinstance(exc, SourceError) else "invalid_index"}
    sample.update(checked_utc=now.isoformat(), revision=config["universe"].get("revision"))
    samples[key] = sample
    for old in sorted(samples)[:-30]:
        del samples[old]
    print(f"Review sample {day}: {sample['status']}")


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
        audit_directory(client, config, state, now)
        review_index(client, config, state, now)
        record_hour(state, now, results)
        try:
            reconcile(client, config, state, now, lambda a: digest(f"SEC:{a}"))
        except Exception as exc:
            # An optional diagnostic must not swallow a qualified live result.
            state.setdefault("filing_audit", {}).update(status="error", error_utc=now.isoformat())
            print("Filing audit failed:", type(exc).__name__)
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
