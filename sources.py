"""Adapters for public feeds. Never persist raw feed text."""
import datetime as dt
from decimal import Decimal, InvalidOperation
import email.utils
import html
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass

UTC = dt.timezone.utc
SEC = "www.sec.gov"
FEEDS = {
    form: f"https://{SEC}/cgi-bin/browse-edgar?action=getcurrent&type={form}&owner=include&count=100&output=atom"
    for form in ("8-K", "6-K", "4")
}
AWARDS = "https://api.usaspending.gov/api/v2/search/spending_by_award/"


@dataclass
class Event:
    source: str
    trust: int
    key: str
    title: str
    description: str
    url: str
    published: dt.datetime
    ticker: str = ""
    amount: float = 0
    kind: str = ""
    ownership: dict = None


def timestamp(value):
    try:
        instant = dt.datetime.fromisoformat(value.removesuffix("Z") + "+00:00" if value.endswith("Z") else value)
    except ValueError:
        instant = email.utils.parsedate_to_datetime(value)
    return instant.astimezone(UTC) if instant.tzinfo else instant.replace(tzinfo=UTC)


def clean(value):
    return " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value or "")).split())


class SourceError(Exception):
    pass


class SameHost(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old = urllib.parse.urlsplit(req.full_url)
        new = urllib.parse.urlsplit(newurl)
        if new.scheme != "https" or new.netloc != old.netloc:
            raise SourceError("cross-origin redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class Client:
    def __init__(self):
        self.opener = urllib.request.build_opener(SameHost())
        self.next_request = {}
        self.blocked = set()
        self.deadline = time.monotonic() + 205

    def get(self, url, body=None, max_bytes=4_000_000):
        try:
            return self._request(url, body, max_bytes)
        except SourceError as exc:
            # Retry a transient SEC read once, never a POST or HTTP rejection.
            if (str(exc) != "connection failed" or body is not None
                    or urllib.parse.urlsplit(url).hostname != SEC):
                raise
            time.sleep(2)
            return self._request(url, body, max_bytes)

    def _request(self, url, body, max_bytes):
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname
        if parsed.scheme != "https" or not host or parsed.username or parsed.password:
            raise SourceError("invalid HTTPS endpoint")
        if time.monotonic() > self.deadline:
            raise SourceError("request budget reached")
        if host in self.blocked:
            raise SourceError("host suspended for this run")
        agent = "CatalystFastRadar/1.0"
        if host in {SEC, "data.sec.gov"}:
            agent = os.environ.get("SEC_USER_AGENT", "").strip()
            if not re.fullmatch(r".+ [^\s@]+@[^\s@]+\.[^\s@]+", agent) or not agent.isascii():
                raise SourceError("SEC_USER_AGENT missing or invalid")
        bucket = SEC if host == "data.sec.gov" else host
        time.sleep(max(0, self.next_request.get(bucket, 0) - time.monotonic()))
        self.next_request[bucket] = time.monotonic() + 1
        data = json.dumps(body).encode() if body is not None else None
        headers = {"User-Agent": agent, "Accept-Encoding": "identity"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        try:
            with self.opener.open(urllib.request.Request(url, data, headers), timeout=12) as result:
                data = result.read(max_bytes + 1)
        except urllib.error.HTTPError as error:
            if error.code in (403, 429, 503) or error.headers.get("Retry-After"):
                self.blocked.add(host)
            raise SourceError(f"HTTP {error.code}") from None
        except (OSError, ValueError):
            raise SourceError("connection failed") from None
        if len(data) > max_bytes:
            raise SourceError("response exceeds limit")
        return data


def feed_events(data, source, trust, ticker="", kind=""):
    if b"<!DOCTYPE" in data.upper() or b"<!ENTITY" in data.upper():
        raise ValueError("unexpected XML declaration")
    root = ET.fromstring(data)
    for element in root.iter():
        element.tag = element.tag.rsplit("}", 1)[-1]
    if root.tag not in ("rss", "feed"):
        raise ValueError("expected RSS or Atom")
    found = root.findall("entry") if root.tag == "feed" else root.findall("channel/item")
    for row in found:
        date = row.findtext("published") or row.findtext("pubDate") or row.findtext("updated") or row.findtext("date")
        links = row.findall("link")
        link = next((e.get("href", e.text or "") for e in links if e.get("rel", "alternate") == "alternate"), "")
        parsed = urllib.parse.urlsplit(link)
        if not date or parsed.scheme not in ("https", "http") or not parsed.hostname:
            continue
        if source == "SEC" and (parsed.scheme != "https" or parsed.hostname != SEC
                                or not parsed.path.startswith("/Archives/")):
            continue
        try:
            published = timestamp(date)
        except (TypeError, ValueError, OverflowError):
            continue
        yield Event(source, trust, row.findtext("id") or row.findtext("guid") or link,
                    clean(row.findtext("title")), clean(row.findtext("summary") or row.findtext("description")),
                    link, published, ticker, kind=kind)


def _recipient(value):
    # Keep legal suffixes. Punctuation alone should not hide an exact match.
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def load_awards(client, now, companies):
    # Award-level totals can include modifications. Treat these rows as leads.
    start = (now - dt.timedelta(days=45)).date().isoformat()
    query = {
        "filters": {
            "time_period": [{"start_date": start, "end_date": now.date().isoformat()}],
            "award_type_codes": ["A", "B", "C", "D"],
            "award_amounts": [{"lower_bound": 10_000_000}],
        },
        "fields": ["Award ID", "Recipient Name", "Start Date", "Award Amount"],
        "sort": "Start Date", "order": "desc", "page": 1, "limit": 100,
    }
    awards = json.loads(client.get(AWARDS, query))
    if not isinstance(awards.get("results"), list):
        raise ValueError("unexpected award payload")
    for row in awards["results"]:
        recipient = _recipient(row.get("Recipient Name") or "")
        matches = [symbol for symbol, company in companies.items()
                   if recipient and any(_recipient(alias) == recipient for alias in company.get("award_names", []))]
        ticker = matches[0] if len(matches) == 1 else ""
        key = row.get("generated_internal_id")
        if not ticker or not key or not row.get("Start Date") or not row.get("Award Amount"):
            continue
        url = "https://www.usaspending.gov/award/" + urllib.parse.quote(key, safe="")
        yield Event("USAspending", 20, key, "", "", url, timestamp(row["Start Date"]), ticker,
                    float(row["Award Amount"]), "award")


def position_change(root, tx):
    """Describe only a single direct purchase in the reported share class."""
    unknown = {"basis": "unknown"}
    if (len(root.findall(".//nonDerivativeTransaction")) != 1
            or len(root.findall(".//reportingOwner")) != 1
            or root.find(".//derivativeTransaction") is not None
            or tx.findtext("ownershipNature/directOrIndirectOwnership/value") != "D"):
        return unknown
    paths = ("transactionAmounts/transactionShares",
             "postTransactionAmounts/sharesOwnedFollowingTransaction")
    try:
        if any(tx.find(path + "/footnoteId") is not None for path in paths):
            return unknown
        bought, after = [Decimal(tx.findtext(path + "/value", "")) for path in paths]
        if not (bought.is_finite() and after.is_finite() and 0 < bought <= after <= 10**15):
            return unknown
        before = after - bought
        if before == 0:
            return {"basis": "zero_prior_direct"}
        pct = 100 * bought / before
        if not 0 < pct <= 10**12:
            return unknown
        return {"basis": "single_direct", "increase_pct": float(round(pct, 4))}
    except (InvalidOperation, ValueError, ArithmeticError):
        return unknown


def insider_purchase(client, event):
    """Read the explicit Form 4 transaction code and direction, not the title."""
    index = client.get(event.url, max_bytes=600_000).decode("utf-8", "replace")
    matches = re.findall(r'href="([^"]+\.xml)"', index, re.I)
    for link in matches:
        url = urllib.parse.urljoin(event.url, html.unescape(link))
        parsed = urllib.parse.urlsplit(url)
        if parsed.netloc != SEC or not parsed.path.startswith("/Archives/") or "/xsl" in parsed.path:
            continue
        data = client.get(url, max_bytes=600_000)
        if b"<!DOCTYPE" in data.upper():
            raise ValueError("unexpected Form 4 XML")
        root = ET.fromstring(data)
        for element in root.iter():
            element.tag = element.tag.rsplit("}", 1)[-1]
        ticker = (root.findtext("issuer/issuerTradingSymbol") or "").strip().upper()
        for tx in root.findall(".//nonDerivativeTransaction"):
            code = tx.findtext("transactionCoding/transactionCode")
            direction = tx.findtext("transactionAmounts/transactionAcquiredDisposedCode/value")
            if code == "P" and direction == "A":
                event.ticker = ticker
                event.kind = "purchase"
                event.ownership = position_change(root, tx)
                return True
        return False
    raise SourceError("Form 4 XML unavailable")


SEC_DIRECTORY = "https://www.sec.gov/files/company_tickers_exchange.json"


def audit_directory(client, config, state, now):
    """Check ticker/CIK pairs after feed processing. Never auto-reassign tickers."""
    settings = config.get("universe")
    if not settings:
        return
    companies = config["companies"]
    audit = state.setdefault("universe", {})
    if audit.get("revision") != settings["revision"]:
        audit.clear()
        audit.update(revision=settings["revision"], configured=len(companies), paused=[])
    if audit.get("checked_utc", "")[:10] == now.date().isoformat():
        return
    if audit.get("attempt_utc", "")[:13] == now.isoformat()[:13]:
        return
    audit["attempt_utc"] = now.isoformat()
    try:
        data = json.loads(client.get(SEC_DIRECTORY, max_bytes=3_000_000))
        fields = data["fields"]
        ti, ci, ei = (fields.index(x) for x in ("ticker", "cik", "exchange"))
        by_ticker = {}
        for row in data["data"]:
            if row[ti] in companies:
                by_ticker.setdefault(row[ti], set()).add((str(row[ci]), row[ei]))
        if len(by_ticker) < 0.9 * len(companies):
            raise ValueError("directory incomplete")
        paused = sorted(t for t, co in companies.items()
                        if by_ticker.get(t) != {(co["cik"], co["exchange"])})
    except (SourceError, KeyError, TypeError, IndexError, ValueError, AttributeError):
        audit["status"] = "unavailable"
        print("SEC directory unavailable; retaining last verified mapping")
        return
    audit.update(checked_utc=now.isoformat(), paused=paused, verified=len(companies)-len(paused),
                 status="mismatch" if paused else "ok")
    print("SEC directory:", audit["verified"], "verified,", len(paused), "paused")
