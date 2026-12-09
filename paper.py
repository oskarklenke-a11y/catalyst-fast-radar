"""Simulate independent USD positions from timestamped, auditable market quotes."""
import argparse
import csv
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

from radar import save
from sources import timestamp


def read_quotes(path):
    quotes = {}
    with path.open(newline="", encoding="utf-8") as source:
        for row in csv.DictReader(source):
            when = timestamp(row["timestamp"])
            bid, ask = Decimal(row["bid"]), Decimal(row["ask"])
            origin = urlsplit(row["source"])
            if (not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask
                    or origin.scheme != "https" or not origin.hostname or origin.username
                    or origin.password or row["currency"] != "USD"):
                raise ValueError("Invalid USD quote or missing HTTPS provenance")
            ticker = row["ticker"].upper()
            book = quotes.setdefault(ticker, {})
            quote = (when, bid, ask, row["source"])
            if when in book and book[when] != quote:
                raise ValueError("Conflicting quotes for the same ticker and timestamp")
            book[when] = quote
    return {ticker: sorted(book.values()) for ticker, book in quotes.items()}


def simulate(signals, quotes, now, hold_hours=24, notional=Decimal("1000"),
             slippage_bps=Decimal("5"), fee=Decimal("1")):
    slip = slippage_bps / 10_000
    ledger = []
    for signal in signals:
        if signal["status"] != "Bestätigter Katalysator":
            continue
        detected = timestamp(signal["detected_utc"])
        row = dict(signal_id=signal["id"], ticker=signal["ticker"], detected_utc=detected.isoformat())
        tape = [q for q in quotes.get(signal["ticker"], []) if detected < q[0] <= now]
        entry = next((q for q in tape if q[0] <= detected + dt.timedelta(days=5)), None)
        if not entry:
            ledger.append(dict(row, status="waiting_for_entry_quote"))
            continue
        entry_price = entry[2] * (1 + slip)
        shares = int((notional - fee) / entry_price) if notional > fee else 0
        if not shares:
            ledger.append(dict(row, status="insufficient_paper_capital"))
            continue
        cost = shares * entry_price + fee
        row.update(entry_at=entry[0].isoformat(), entry_bid=str(entry[1]), entry_ask=str(entry[2]),
                   entry_fill=str(entry_price), entry_source=entry[3], shares=shares, entry_cost_usd=str(cost))
        exit_date = entry[0] + dt.timedelta(hours=hold_hours)
        exit_quote = next((q for q in tape if exit_date <= q[0] <= exit_date + dt.timedelta(days=5)), None)
        if exit_quote is None:
            ledger.append(dict(row, status="waiting_for_exit_quote"))
            continue
        exit_price = exit_quote[1] * (1 - slip)
        net = shares * exit_price - fee - cost
        ledger.append(dict(row, status="closed", exit_at=exit_quote[0].isoformat(),
                           exit_bid=str(exit_quote[1]), exit_ask=str(exit_quote[2]), exit_fill=str(exit_price),
                           exit_source=exit_quote[3], net_pnl_usd=str(round(net, 2)),
                           return_pct=str(round(net / cost * 100, 4))))
    closed = [row for row in ledger if row["status"] == "closed"]
    return dict(model=dict(hold_hours=hold_hours, budget_usd=str(notional), commission_per_side_usd=str(fee),
                           slippage_bps_per_side=str(slippage_bps)), trades=ledger,
                performance=dict(closed=len(closed), winners=sum(Decimal(r["net_pnl_usd"]) > 0 for r in closed),
                                 net_pnl_usd=str(sum(Decimal(r["net_pnl_usd"]) for r in closed))))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("quotes", type=Path)
    parser.add_argument("--state", type=Path, default=Path("state.json"))
    parser.add_argument("--output", type=Path, default=Path("performance.json"))
    args = parser.parse_args()
    state = json.loads(args.state.read_text(encoding="utf-8"))
    result = simulate(state["signals"], read_quotes(args.quotes), dt.datetime.now(dt.timezone.utc))
    save(args.output, result)
    print(json.dumps(result["performance"]))


if __name__ == "__main__":
    main()

