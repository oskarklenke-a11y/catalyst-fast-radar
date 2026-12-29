import datetime as dt
import json
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

from paper import simulate
from radar import assess, classify, notify, notify_discord, scan, ticker_for
from sources import Client, Event, SourceError, UTC, feed_events, insider_purchase, load_awards

NOW = dt.datetime(2026, 12, 9, 12, tzinfo=UTC)
CONFIG = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))
URL = "https://example.com/nvda/example"


class Fake:
    def __init__(self, data):
        self.data = data

    def get(self, url, body=None, max_bytes=None):
        data = self.data[url]
        if isinstance(data, Exception):
            raise data
        return data


def rss(title):
    return f"""<rss><channel><item><title>{title}</title><link>{URL}</link>
    <pubDate>Wed, 09 Dec 2026 11:00:00 GMT</pubDate></item></channel></rss>""".encode()


class RadarTest(unittest.TestCase):
    def event(self, title="", source="IR", amount=0, kind=""):
        return Event(source, 22, "test-1", title, "", URL, NOW, "NVDA", amount, kind)

    def test_atom_and_item_codes_from_original(self):
        xml = b'''<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>test-1</id>
        <title>8-K Test Company</title><link href="https://www.sec.gov/Archives/test"/>
        <updated>2026-12-09T12:00:00Z</updated><summary>Item 1.01 and Item 3.01</summary>
        </entry></feed>'''
        entry, = feed_events(xml, "SEC", 22)
        self.assertEqual(len(classify({"summary": entry.description})), 2)
        self.assertEqual(assess(entry, {}, NOW)["status"], "Risikowarnung")

    def test_no_signal(self):
        self.assertEqual(classify({"summary": "Item 9.01 only"}), [])

    def test_bad_feed(self):
        for body in (b"<html/>", b"<!DOCTYPE rss><rss/>"):
            with self.assertRaises(ValueError):
                list(feed_events(body, "IR", 22))

    def test_event_classes(self):
        for title, category in [
            ("NVIDIA signs definitive merger agreement", "merger"),
            ("NVIDIA awarded government contract", "award"),
            ("FDA approves treatment", "fda_approval"),
            ("NVIDIA enters strategic partnership", "partnership"),
            ("NVIDIA secures new financing", "financing"),
            ("NVIDIA announces restructuring plan", "restructuring"),
            ("Trial meets its primary endpoint", "clinical"),
            ("NVIDIA announces public offering", "dilution"),
            ("NVIDIA files for chapter 11", "insolvency"),
        ]:
            with self.subTest(category=category):
                found = assess(self.event(title), {}, NOW)
                self.assertEqual(found["category"], category)
                self.assertTrue(0 <= found["score"] <= 100)

    def test_score_explanation(self):
        event = self.event(amount=50_000_000, kind="award", source="USAspending")
        found = assess(event, {"market_cap_usd": 1_000_000_000}, NOW)
        self.assertEqual(found["amount_to_market_cap"], 0.05)
        self.assertEqual(found["components"]["materiality"], 15)
        self.assertEqual(found["status"], "Frühindikator")
        self.assertIsNone(assess(event, {}, NOW)["amount_to_market_cap"])

    def test_negation_and_stale_news(self):
        self.assertIsNone(assess(self.event("Positive phase 3 trial failed to meet primary endpoint"), {}, NOW))
        event = self.event("NVIDIA previously announced definitive merger agreement")
        assessment = assess(event, {}, NOW + dt.timedelta(hours=24))
        self.assertEqual(assessment["priced_in"], "hoch")
        self.assertEqual(assessment["status"], "Frühindikator")
        self.assertLess(assessment["score"], 75)

    def test_ambiguous_company(self):
        event = self.event("NVIDIA and Moderna partnership", "Newswire")
        event.ticker = ""
        self.assertEqual(ticker_for(event, CONFIG["companies"]), "")

    def test_baseline_dedup_and_partial_failure(self):
        config = {**CONFIG, "feeds": [{"id": "test", "source": "IR", "ticker": "NVDA", "url": URL}]}
        fake = Fake({URL: rss("NVIDIA announces strategic partnership")})
        state = {}
        with patch("radar.FEEDS", {}), patch("radar.load_awards", side_effect=SourceError("HTTP 429")):
            signals, errors = scan(fake, config, state, NOW)
            self.assertEqual(signals, [])
            self.assertEqual(errors, ["USAspending"])
            self.assertEqual(len(state["seen"]), 1)
            state["seen"].clear()
            first, _ = scan(fake, config, state, NOW)
            second, _ = scan(fake, config, state, NOW)
        self.assertEqual(len(first), 1)
        self.assertEqual(second, [])
        self.assertNotIn("title", first[0])
        self.assertNotIn("url", first[0])

    def test_sec_requires_contact(self):
        with patch.dict("os.environ", {"SEC_USER_AGENT": ""}):
            with self.assertRaisesRegex(SourceError, "SEC_USER_AGENT"):
                Client().get("https://www.sec.gov/test")

    def test_form4_requires_purchase_code_and_acquisition(self):
        event = self.event(source="SEC", kind="4")
        event.url = "https://www.sec.gov/Archives/index.htm"
        xml_url = "https://www.sec.gov/Archives/ownership.xml"
        xml = b"""<ownershipDocument><issuer><issuerTradingSymbol>NVDA</issuerTradingSymbol></issuer>
        <nonDerivativeTable><nonDerivativeTransaction>
        <transactionCoding><transactionCode>P</transactionCode></transactionCoding>
        <transactionAmounts><transactionAcquiredDisposedCode><value>A</value></transactionAcquiredDisposedCode></transactionAmounts>
        </nonDerivativeTransaction></nonDerivativeTable></ownershipDocument>"""
        fake = Fake({event.url: b'<a href="ownership.xml">file</a>', xml_url: xml})
        self.assertTrue(insider_purchase(fake, event))
        self.assertEqual(event.kind, "purchase")
        self.assertEqual(assess(event, {}, NOW)["category"], "insider_purchase")
        fake.data[xml_url] = xml.replace(b"<value>A", b"<value>D")
        self.assertFalse(insider_purchase(fake, event))

    def test_award_recipient_mapping(self):
        sample = {"results": [
            {"Recipient Name": "LOCKHEED MARTIN CORPORATION", "generated_internal_id": "award",
             "Start Date": "2026-12-09", "Award Amount": 99_000_000},
            {"Recipient Name": "Person Example", "generated_internal_id": "private",
             "Start Date": "2026-12-09", "Award Amount": 99_000_000},
        ]}
        from sources import AWARDS
        event, = load_awards(Fake({AWARDS: json.dumps(sample).encode()}), NOW, CONFIG["companies"])
        self.assertEqual(event.ticker, "LMT")

    def test_paper_fills_and_costs(self):
        signal = {"id": "s1", "ticker": "NVDA", "status": "Bestätigter Katalysator", "detected_utc": NOW.isoformat()}
        def quote(hours, bid, ask):
            return (NOW + dt.timedelta(hours=hours), Decimal(bid), Decimal(ask), "https://example.com/quote")
        tape = {"NVDA": [quote(0, 1, 2), quote(1, 98, 100), quote(25, 110, 115)]}
        result = simulate([signal], tape, NOW + dt.timedelta(hours=2))
        self.assertEqual(result["trades"][0]["status"], "waiting_for_exit_quote")
        result = simulate([signal], tape, NOW + dt.timedelta(hours=25))
        trade, = result["trades"]
        self.assertEqual(trade["shares"], 9)
        self.assertEqual(trade["entry_fill"], "100.0500")
        self.assertEqual(trade["exit_fill"], "109.9450")
        self.assertEqual(trade["net_pnl_usd"], "87.06")


class DiscordTest(unittest.TestCase):
    webhook = "https://discord.com/api/webhooks/123/example-test-token"

    def test_sends_relevant_signals_to_discord_without_mentions(self):
        client = Mock()
        client.get.return_value = b'{"id":"456"}'
        signal = {"ticker": "NVDA", "category": "partnership", "score": 82, "status": "Frühindikator"}
        with patch.dict("os.environ", {"DISCORD_WEBHOOK_URL": self.webhook}):
            self.assertTrue(notify(client, [signal]))
        (url, body), _ = client.get.call_args
        self.assertEqual(url, self.webhook + "?wait=true")
        self.assertIn("NVDA | partnership | 82 | Frühindikator", body["content"])
        self.assertEqual(body["allowed_mentions"], {"parse": []})

    def test_empty_scan_makes_no_request(self):
        client = Mock()
        with patch.dict("os.environ", {"DISCORD_WEBHOOK_URL": self.webhook}):
            self.assertTrue(notify(client, []))
        client.get.assert_not_called()

    def test_batches_messages_below_discord_limit(self):
        client = Mock()
        client.get.return_value = b'{"id":"456"}'
        self.assertTrue(notify_discord(client, self.webhook, ["X" * 115] * 16))
        self.assertEqual(client.get.call_count, 2)
        for args, _ in client.get.call_args_list:
            self.assertLessEqual(len(args[1]["content"]), 2000)

    def test_invalid_or_unconfirmed_webhook_fails_without_exposing_url(self):
        client = Mock()
        with patch("builtins.print") as output:
            self.assertFalse(notify_discord(client, "https://example.com/hidden-url", ["Test"]))
            client.get.assert_not_called()
            for response in (b'{}', b'not JSON'):
                client.get.return_value = response
                self.assertFalse(notify_discord(client, self.webhook, ["Test"]))
        self.assertNotIn("hidden-url", str(output.mock_calls))
        self.assertNotIn(self.webhook, str(output.mock_calls))


import unittest,json
from unittest.mock import patch,Mock
from sources import Client,SourceError,Event,UTC
from radar import scan
import datetime as dt
from pathlib import Path
class Checks(unittest.TestCase):
 def test_retry(self):
  c=Client()
  with patch("sources.time.sleep"),patch.object(c,"_request",side_effect=[SourceError("connection failed"),b"ok"]) as m:
   self.assertEqual(c.get("https://www.sec.gov/test"),b"ok")
   self.assertEqual(m.call_count,2)
  with patch.object(c,"_request",side_effect=SourceError("HTTP 429")) as m:
   with self.assertRaises(SourceError): c.get("https://www.sec.gov/test")
   self.assertEqual(m.call_count,1)
 def test_record(self):
  now=dt.datetime.now(UTC)
  config=json.loads(Path("config.json").read_text())
  config["feeds"]=[]
  state={"initialized":["SEC_8-K"]}
  ev=Event("SEC",22,"x","private text","","https://www.sec.gov/Archives/edgar/data/748268/x",now)
  with patch("radar.FEEDS",{"8-K":"test"}),patch("radar.feed_events",return_value=[ev]),patch("radar.load_awards",return_value=[]):
   for _ in range(2): scan(Mock(),config,state,now)
   self.assertEqual(len(state["rejections"]),1)
   self.assertEqual(state["rejections"][0]["ticker"],"RCAT")
   self.assertNotIn("private text",json.dumps(state))
   self.assertEqual(state["daily_counts"][now.date().isoformat()]["SEC_8-K"]["repeat"],1)

class AcceptanceTest(unittest.TestCase):
    accession = "0001104659-26-141165"
    directory = "https://www.sec.gov/Archives/edgar/data/1838359/000110465926141165/"
    index = directory + accession + "-index.htm"
    exhibit = directory + "release.htm"
    feed = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
          <title>8-K - Rigetti Computing</title><link href="{index}"/>
          <updated>2026-12-09T11:55:00Z</updated>
          <summary>Item 7.01, Item 8.01 and Item 9.01</summary>
          </entry></feed>""".encode()
    table = b'<table><tr><td>8-K</td></tr><tr><td><a href="release.htm">release.htm</a></td><td>EX-99.1</td></tr></table>'

    def setUp(self):
        self.state = {"initialized": ["SEC_8-K"]}
        self.client = Fake({"feed": self.feed, self.index: self.table, self.exhibit:
                            b"<p>Today we announced the successful installation and "
                            b"<b>customer acceptance</b> of a test system.</p>"})
        self.client.get = Mock(wraps=self.client.get)

    def poll(self):
        with patch("radar.FEEDS", {"8-K": "feed"}), patch("radar.load_awards", return_value=[]):
            return scan(self.client, dict(CONFIG, feeds=[]), self.state, NOW)[0]

    def test_financial_obligation_is_review_only(self):
        self.client.data["feed"] = self.feed.replace(b"Item 8.01", b"Item 2.03")
        self.client.data[self.exhibit] = b"Company reported a financing update."
        self.assertEqual(self.poll(), [])
        reject, = self.state["rejections"]
        self.assertEqual(reject["items"], ["2.03", "7.01", "9.01"])
        self.assertEqual(reject["accession"], self.accession)
        self.assertEqual(reject["reason"], "no_rule")

    def test_six_k_reference_without_further_reads(self):
        self.client.data["feed"] = self.feed.replace(b"8-K -", b"6-K -")
        self.state["initialized"] = ["SEC_6-K"]
        with patch("radar.FEEDS", {"6-K": "feed"}), patch("radar.load_awards", return_value=[]):
            results, errors = scan(self.client, dict(CONFIG, feeds=[]), self.state, NOW)
        self.assertEqual((results, errors), ([], []))
        self.assertEqual(self.client.get.call_count, 1)
        reject, = self.state["rejections"]
        self.assertEqual(reject["accession"], self.accession)
        self.assertNotIn("items", reject)

    def test_release_and_marker(self):
        from handoff import build_marker
        hit, = self.poll()
        self.assertEqual(hit["id"], "a8a877ee09bc7b4374cd09d51184e21730150594861cdecfc2e08f93cb6a5996")
        self.assertEqual(hit["accession"], self.accession)
        self.assertEqual(hit["category"], "customer_acceptance")
        self.assertEqual(hit["status"], "Frühindikator")
        self.assertEqual(hit["ticker"], "RGTI")
        self.assertEqual(self.poll(), [])
        self.assertEqual(self.client.get.call_count, 4)
        marker = build_marker(self.state, {"schema": 1, "signals": []}, "a"*40)
        self.assertEqual(marker["signals"], [hit["id"]])
        self.assertIsNone(build_marker(self.state, marker, "b"*40))
        self.assertNotIn("test system", json.dumps(self.state))
        self.assertNotIn(self.directory, json.dumps(self.state))

    def test_ordinary_or_conditional(self):
        for phrase in ("Today we expect successful customer acceptance in Q4",
                       "Customer acceptance is not complete",
                       "The company has not received customer acceptance",
                       "Customer acceptance was delayed",
                       "Today we announced successful customer acceptance is pending",
                       "Today we announced successful customer acceptance was revoked",
                       "Revenue guidance was reaffirmed", "Item 8.01 only",
                       "Today we announced successful customer acceptance tests are planned"):
            with self.subTest(phrase=phrase):
                self.state = {"initialized": ["SEC_8-K"]}
                self.client.data[self.exhibit] = phrase.encode()
                self.assertFalse(self.poll())
                self.assertEqual(self.state["rejections"][0]["reason"], "no_rule")

    def test_protect_domain_and_retry(self):
        for url in (b"https://example.org/release.htm", b"../other.htm"):
            self.client.data[self.index] = self.table.replace(b"release.htm", url)
            self.assertFalse(self.poll())
            self.assertFalse(self.state["seen"])
        self.assertEqual(self.client.get.call_count, 4)
        self.client.data[self.index] = self.table
        self.assertEqual(len(self.poll()), 1)
        self.assertFalse(self.state["detail_retries"])

    def test_temporary_and_permanent_failure(self):
        self.client.data[self.exhibit] = SourceError("HTTP 429")
        for _ in range(4):
            self.assertFalse(self.poll())
        rejection, = self.state["rejections"]
        self.assertEqual(rejection["reason"], "detail_unavailable")
        self.assertEqual(rejection["accession"], self.accession)
        self.assertEqual(self.client.get.call_count, 10)

    def test_baseline_and_risk(self):
        self.state = {}
        self.assertFalse(self.poll())
        self.assertEqual(self.client.get.call_count, 1)
        self.state = {"initialized": ["SEC_8-K"]}
        self.client.data["feed"] = self.feed.replace(b"7.01", b"3.01")
        self.assertEqual(self.poll()[0]["status"], "Risikowarnung")
        self.assertEqual(self.client.get.call_count, 2)

    def test_no_exhibit(self):
        self.client.data[self.index] = b"<tr><td>8-K</td></tr>"
        self.assertFalse(self.poll())
        self.assertEqual(self.client.get.call_count, 2)
        self.assertEqual(self.state["rejections"][0]["accession"], self.accession)


class UniverseTests(unittest.TestCase):
    def test_independent_issuers(self):
        from collections import Counter
        companies = CONFIG["companies"]
        self.assertEqual(len(companies), 125)
        self.assertEqual(len({co["cik"] for co in companies.values()}), 125)
        self.assertEqual(Counter(co["group"] for co in companies.values()),
                         dict(defense=25, ai=20, biotech=20, energy=15,
                              quantum=10, space=10, minerals=10, turnaround=15))
        for t, co in companies.items():
            self.assertTrue(co["aliases"])
            self.assertEqual(co["quote_symbol"].split(":")[-1], t)
            entry = Event("SEC", 22, "key", "", "", "https://www.sec.gov/Archives/edgar/data/"
                          + co["cik"] + "/fixture", NOW)
            self.assertEqual(ticker_for(entry, companies), t)
        self.assertEqual(CONFIG["threshold"], 62)

    def test_drift_and_missing_directory(self):
        from sources import audit_directory, SEC_DIRECTORY
        rows = [[t, v["cik"], v["exchange"]] for t, v in CONFIG["companies"].items()]
        data = {"fields": ["ticker", "cik", "exchange"], "data": rows}
        state = {}
        def audit(days):
            audit_directory(Fake({SEC_DIRECTORY: json.dumps(data).encode()}), CONFIG,
                            state, NOW + dt.timedelta(days=days))
        audit(0)
        self.assertEqual(state["universe"]["verified"], 125)
        rows[0][1] = "123"
        audit(1)
        self.assertEqual(state["universe"]["paused"], [rows[0][0]])
        data["data"] = []
        audit(2)
        self.assertEqual(state["universe"]["status"], "unavailable")
        self.assertEqual(state["universe"]["paused"], [rows[0][0]])

    def test_cutover(self):
        from sources import timestamp
        cut = timestamp(CONFIG["universe"]["enabled_from"])
        first = Event("Newswire", 14, "x", "Intuitive Machines awarded contract",
                      "", "https://example.com/a", cut - dt.timedelta(minutes=1))
        second = Event("Newswire", 14, "y", "Intuitive Machines awarded contract",
                       "", "https://example.com/b", cut)
        with patch("radar.FEEDS", {}), patch("radar.load_awards", return_value=[]), \
                patch("radar.feed_events", return_value=[first, second]):
            cfg = dict(CONFIG, feeds=[dict(id="sample", source="Newswire", url=URL)])
            state = {"initialized":["sample"]}
            hits, _ = scan(Mock(), cfg, state, cut)
            self.assertEqual([x["ticker"] for x in hits], ["LUNR"])
            self.assertEqual(hits[0]["published"], cut.isoformat())

    def test_ownership_context(self):
        from sources import position_change
        import xml.etree.ElementTree as ET
        xml = """<ownershipDocument><reportingOwner/><nonDerivativeTransaction>
        <transactionAmounts><transactionShares><value>100</value></transactionShares></transactionAmounts>
        <postTransactionAmounts><sharesOwnedFollowingTransaction><value>500</value>
        </sharesOwnedFollowingTransaction></postTransactionAmounts>
        <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
        </nonDerivativeTransaction></ownershipDocument>"""
        def evaluate(body):
            root = ET.fromstring(body)
            return position_change(root, root.find("nonDerivativeTransaction"))
        self.assertEqual(evaluate(xml)["increase_pct"], 25)
        self.assertEqual(evaluate(xml.replace("500", "100"))["basis"], "zero_prior_direct")
        for changed in [xml.replace("500", "10"), xml.replace("500", "NaN"),
                        xml.replace(">D<", ">I<"), xml.replace("500", "500<footnoteId/>"),
                        xml.replace("<reportingOwner/>", "<reportingOwner/>"*2)]:
            # SEC footnoteId is a sibling of value.
            changed = changed.replace("500<footnoteId/></value>", "500</value><footnoteId/>")
            self.assertEqual(evaluate(changed), {"basis":"unknown"})

    def test_recipient_not_substring(self):
        from sources import AWARDS
        rows = [{"Recipient Name": n, "generated_internal_id": str(i),
                 "Start Date":"2026-12-29", "Award Amount":10000000}
                for i,n in enumerate(["Unusual Machines Inc", "Unusual Machines Inc Partners LLC"])]
        result = load_awards(Fake({AWARDS: json.dumps({"results":rows}).encode()}), NOW, CONFIG["companies"])
        self.assertEqual([row.ticker for row in result], ["UMAC"])


    def test_independent_sample(self):
        from radar import index_sample
        day = dt.date(2026, 12, 22)
        header = "CIK|Company Name|Form Type|Date Filed|Filename\n"
        rows = [
            "748268|A|8-K|20261222|edgar/data/748268/0000000001-26-000001.txt",
            "9|B|6-K|2026-12-22|edgar/data/9/0000000002-26-000002.txt",
            "8|C|8-K|2026-12-22|edgar/data/8/0000000003-26-000003.txt",
            "9|D|8-K/A|20261222|edgar/data/9/0000000004-26-000004.txt",
            "9|D|6-K|20261223|edgar/data/9/0000000004-26-000005.txt",
            "9|D|8-K|20261222|edgar/data/1/0000000004-26-000006.txt",
        ]
        def sample(lines):
            return index_sample((header + "\n".join(lines)).encode(), day, CONFIG["companies"])
        a = sample(rows)
        self.assertEqual(a, sample(list(reversed(rows)) + rows))
        self.assertEqual((a["listed_count"], a["other_count"], a["listed"]["ticker"]), (1, 2, "RCAT"))
        self.assertIsNone(a["other"]["ticker"])
        with self.assertRaises(ValueError):
            sample(["<html>no data</html>"])

    def test_review_isolated(self):
        from radar import review_index
        now = dt.datetime(2027, 1, 5, 13, tzinfo=UTC)
        state = {"signals": [], "seen": {}, "rejections": []}
        client = Mock()
        client.get.side_effect = SourceError("HTTP 404")
        for t in (now.replace(hour=1), now.replace(day=3), now, now):
            review_index(client, CONFIG, state, t)
        client.get.assert_called_once_with(
            "https://www.sec.gov/Archives/edgar/daily-index/2026/QTR4/master.20261229.idx", max_bytes=8_000_000)
        self.assertEqual(state.pop("review_samples")["2026-12-29"]["status"], "unavailable")
        self.assertEqual(state, {"signals": [], "seen": {}, "rejections": []})


if __name__ == "__main__":
    unittest.main()
