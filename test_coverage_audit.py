"""Offline regression tests for recovery, feed status and issuer reconciliation."""
import datetime as dt
import json
import unittest
from unittest.mock import Mock, patch

import radar
from sources import Client, SourceError, UTC
from coverage_audit import reconcile, recent_filings, record_hour

NOW = dt.datetime(2027, 1, 2, 14, 30, tzinfo=UTC)
ACC = "0001234567-26-123456"
CO = {"XYZ": {"cik": "1234567", "aliases": ["Sample"]}}
CFG = dict(companies=CO, feeds=[], threshold=62, max_age_hours=36)
URL = "https://www.sec.gov/Archives/edgar/data/1234567/000123456726123456/" + ACC + "-index.htm"


def ident(acc):
    return radar.digest("SEC:" + acc)


def payload():
    return dict(cik="0001234567", tickers=["XYZ"], filings={"recent": {
        "form": ["8-K"], "acceptanceDateTime": ["2026-12-31T12:06:44.000Z"],
        "accessionNumber": [ACC], "primaryDocument": ["DO_NOT_PUBLISH"]}})


class AuditTest(unittest.TestCase):
    def setUp(self):
        self.config = dict(CFG, universe={"revision": "sample"})
        self.state = {"universe": dict(status="ok", checked_utc=NOW.isoformat(), revision="sample")}
        self.client = Mock(blocked=set())
        self.client.get.return_value = json.dumps(payload())

    def check(self, now=NOW):
        reconcile(self.client, self.config, self.state, now, ident)

    def test_isolated_review_and_dedupe(self):
        self.check()
        self.client.get.assert_called_once_with("https://data.sec.gov/submissions/CIK0001234567.json")
        self.assertNotIn("signals", self.state)
        self.assertNotIn("DO_NOT_PUBLISH", json.dumps(self.state))
        self.assertEqual(list(self.state["filing_audit"]["review"]), [ACC])
        self.state["seen"] = {ident(ACC): NOW.isoformat()}
        self.check()
        self.assertFalse(self.state["filing_audit"]["review"])
        self.assertEqual(self.client.get.call_count, 1)

    def test_time_and_identity(self):
        bad = payload()
        bad["filings"]["recent"]["accessionNumber"] = ["../other"]
        for data in [bad, dict(payload(), cik=0), dict(payload(), tickers=["ABC"])]:
            with self.assertRaises(ValueError):
                recent_filings(data, 1234567, "XYZ", NOW)
        for days in [-4, 8]:
            self.assertFalse(recent_filings(payload(), 1234567, "XYZ", NOW+dt.timedelta(days=days)))

    def test_access_denial_backs_off(self):
        self.client.get.side_effect = SourceError("HTTP 403")
        self.check()
        self.check(NOW + dt.timedelta(hours=1))
        self.assertFalse(self.state["filing_audit"]["checked"])
        self.assertEqual(self.client.get.call_count, 1)

    def test_do_not_retry_another_sec_host(self):
        self.client.blocked.add("www.sec.gov")
        self.check()
        self.client.get.assert_not_called()

    def test_contact_and_timeout(self):
        client = Client()
        with patch.dict("os.environ", {}, clear=True), patch.object(client.opener, "open") as f:
            with self.assertRaisesRegex(SourceError, "SEC_USER_AGENT"):
                client.get("https://data.sec.gov/submissions/CIK0001234567.json")
            client.deadline = 0
            with self.assertRaisesRegex(SourceError, "budget"):
                client.get(URL)
            f.assert_not_called()

    def test_hourly_counts_only_current_attempts(self):
        state = {"source_health": {"A": dict(last_attempt_utc=NOW.isoformat(), last_attempt_ok=True),
                 "B": dict(last_attempt_utc=NOW.isoformat(), last_attempt_ok=False),
                 "C": dict(last_attempt_utc="yesterday", last_attempt_ok=True)}}
        record_hour(state, NOW, [1])
        record_hour(state, NOW + dt.timedelta(minutes=5), [])
        h = state["feed_hours"]["20270102T14"]
        self.assertEqual((h["runs"], h["signals"], h["ok"], h["failed"]), (2, 1, {"A": 1}, {"B": 1}))
        record_hour(state, NOW + dt.timedelta(days=8), [])
        self.assertEqual(len(state["feed_hours"]), 1)


class DetailTest(unittest.TestCase):
    def run_feed(self, form, lookup, outcome, age=5):
        state = {"initialized": ["SEC_" + form]}
        item = radar.Event("SEC", 22, ACC, "Issuer", "Item 8.01", URL, NOW, kind=form)
        with patch("radar.FEEDS", {form: "feed"}), patch("radar.load_awards", return_value=[]), \
                patch("radar.feed_events", side_effect=[[item], [], []]), \
                patch("radar." + lookup, side_effect=[SourceError("HTTP 503"), outcome]) as detail:
            for offset in (0, age, age+1):
                radar.scan(Mock(), CFG, state, NOW + dt.timedelta(minutes=offset))
        return state, detail

    def test_dropped_form4(self):
        state, detail = self.run_feed("4", "insider_purchase", False)
        self.assertEqual(detail.call_count, 2)
        self.assertEqual(state["rejections"][0]["reason"], "not_purchase")
        self.assertFalse(state["detail_retries"])

    def test_dropped_8k(self):
        state, detail = self.run_feed("8-K", "acceptance_exhibit", True)
        self.assertEqual(detail.call_args.args[-1], URL)
        self.assertEqual(len(state["signals"]), 1)
        self.assertEqual(state["signals"][0]["published"], NOW.isoformat())
        self.assertEqual(state["signals"][0]["detected_utc"], (NOW+dt.timedelta(minutes=5)).isoformat())

    def test_expired_is_never_an_alert(self):
        state, detail = self.run_feed("8-K", "acceptance_exhibit", True, 60*38)
        self.assertEqual(detail.call_count, 1)
        self.assertEqual(state["rejections"][0]["reason"], "detail_expired")
        self.assertFalse(state["signals"])
