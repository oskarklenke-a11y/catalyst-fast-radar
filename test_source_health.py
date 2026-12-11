import datetime as dt
import json
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from radar import notify_source_health, scan
from sources import Event, SourceError, UTC


NOW = dt.datetime(2026, 12, 11, 12, tzinfo=UTC)
CONFIG = json.loads(Path(__file__).with_name("config.json").read_text(encoding="utf-8"))
FEED = "https://example.com/ir.rss"
WITH_TEST_FEED = {**CONFIG, "feeds": [{"id": "test-ir", "source": "IR", "ticker": "NVDA", "url": FEED}]}
WEBHOOK = "https://discord.com/api/webhooks/123/example-test-token"


class SourceHeartbeatTest(unittest.TestCase):
    def test_empty_feed_counts_and_a_failed_feed_does_not_move_heartbeat(self):
        client = Mock()
        client.get.return_value = b"<rss><channel/></rss>"
        state = {}
        later = NOW + dt.timedelta(minutes=5)
        with patch("radar.FEEDS", {}), patch("radar.load_awards", return_value=[]) as awards:
            signals, errors = scan(client, WITH_TEST_FEED, state, NOW)
            self.assertEqual((signals, errors), ([], []))
            client.get.side_effect = SourceError("HTTP 503")
            _, errors = scan(client, WITH_TEST_FEED, state, later)
        health = state["source_health"]
        self.assertEqual(errors, ["test-ir"])
        self.assertEqual(health["test-ir"]["last_success_utc"], NOW.isoformat())
        self.assertEqual(health["test-ir"]["last_attempt_utc"], later.isoformat())
        self.assertFalse(health["test-ir"]["last_attempt_ok"])
        self.assertEqual(health["USAspending"]["last_attempt_utc"], NOW.isoformat())
        self.assertTrue(health["USAspending"]["last_attempt_ok"])
        awards.assert_called_once()

    def test_legacy_daily_flag_does_not_skip_first_measured_awards_fetch(self):
        state = {"awards_checked": NOW.date().isoformat()}
        with patch("radar.FEEDS", {}), patch("radar.load_awards", return_value=[]) as awards:
            scan(Mock(), {**CONFIG, "feeds": []}, state, NOW)
        awards.assert_called_once()
        self.assertEqual(state["source_health"]["USAspending"]["last_success_utc"], NOW.isoformat())

    def test_probe_does_not_update_heartbeats(self):
        with patch("radar.FEEDS", {}), patch("radar.load_awards", return_value=[]):
            state = {}
            scan(Mock(), {**CONFIG, "feeds": []}, state, NOW, probe=True)
        self.assertNotIn("source_health", state)

    def test_form4_detail_failure_is_not_a_full_source_success(self):
        event = Event("SEC", 22, "key", "", "", "https://www.sec.gov/Archives/edgar/data/1045810/filing",
                      NOW, kind="4")
        state = {"initialized": ["SEC_4"]}
        with patch("radar.FEEDS", {"4": FEED}), patch("radar.feed_events", return_value=[event]), \
                patch("radar.insider_purchase", side_effect=SourceError("HTTP 403")), \
                patch("radar.load_awards", return_value=[]):
            _, errors = scan(Mock(), {**CONFIG, "feeds": []}, state, NOW)
        self.assertEqual(errors, ["SEC_4"])
        status = state["source_health"]["SEC_4"]
        self.assertIsNone(status["last_success_utc"])
        self.assertFalse(status["last_attempt_ok"])

    def test_a_success_after_an_outage_rearms_the_alert(self):
        old = NOW - dt.timedelta(hours=3)
        state = {"source_health": {"test-ir": {
            "monitoring_since_utc": old.isoformat(),
            "last_success_utc": old.isoformat(),
            "outage_alerted": True,
        }}}
        client = Mock()
        client.get.return_value = b"<rss><channel/></rss>"
        with patch("radar.FEEDS", {}), patch("radar.load_awards", return_value=[]):
            scan(client, WITH_TEST_FEED, state, NOW)
        status = state["source_health"]["test-ir"]
        self.assertEqual(status["last_success_utc"], NOW.isoformat())
        self.assertFalse(status["outage_alerted"])


class SourceOutageTest(unittest.TestCase):
    def make_source(self, hours, succeeded=True):
        started = (NOW - dt.timedelta(hours=hours)).isoformat()
        return dict(monitoring_since_utc=started, last_success_utc=started if succeeded else None,
                    outage_alerted=False)

    def test_only_overdue_sources_are_alerted_and_awards_has_daily_grace(self):
        state = {"source_health": {
            "test-ir": self.make_source(1),
            "SEC_8-K": self.make_source(2),
            "BusinessWire": self.make_source(3, succeeded=False),
            "USAspending": self.make_source(25),
        }}
        client = Mock()
        client.get.return_value = b'{"id":"456"}'
        with patch.dict("os.environ", {"DISCORD_WEBHOOK_URL": WEBHOOK}):
            self.assertTrue(notify_source_health(client, CONFIG, state, NOW))
            self.assertTrue(notify_source_health(client, CONFIG, state, NOW))
        client.get.assert_called_once()
        message = client.get.call_args.args[1]["content"]
        self.assertIn("Quellenalarm", message)
        self.assertIn("SEC_8-K", message)
        self.assertIn("BusinessWire", message)
        self.assertNotIn("test-ir", message)
        self.assertNotIn("USAspending", message)

    def test_failed_alarm_is_retried_and_only_delivery_closes_it(self):
        awards = self.make_source(27)
        state = {"source_health": {"USAspending": awards}}
        client = Mock()
        client.get.side_effect = [SourceError("HTTP 503"), b'{"id":"456"}']
        with patch.dict("os.environ", {"DISCORD_WEBHOOK_URL": WEBHOOK}):
            self.assertFalse(notify_source_health(client, CONFIG, state, NOW))
            self.assertFalse(awards["outage_alerted"])
            self.assertTrue(notify_source_health(client, CONFIG, state, NOW))
        self.assertTrue(awards["outage_alerted"])
        self.assertEqual(client.get.call_count, 2)


if __name__ == "__main__":
    unittest.main()
