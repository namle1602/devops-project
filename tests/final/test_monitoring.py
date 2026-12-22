import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.final.monitoring_delivery import Watcher
from tools.final.monitoring_http import Ledger
from tools.final.monitoring_state import Track, evaluator_metrics
from tools.final.semantic_probe import measure, validate_info


def sample(at, ok):
    return {"at": at, "ok": ok, "reason": "healthy" if ok else "http_503"}


class MonitorTests(unittest.TestCase):
    def test_heartbeat_metric_requires_real_ack(self):
        before = evaluator_metrics("production-first", None, {"production": Track()})
        self.assertIn('uc02_session_info{session="production-first"} 1', before)
        self.assertNotIn("uc02_heartbeat_timestamp_seconds", before)
        after = evaluator_metrics("production-first", 1700000000.5, {})
        self.assertIn('uc02_heartbeat_timestamp_seconds{session="production-first"} 1700000000.5', after)

    def test_incident_metrics_keep_alert_types_and_sessions_distinct(self):
        track = Track()
        track.fire("NO_DATA", 1)
        metrics = evaluator_metrics("production-first", None, {"production": track})
        self.assertIn('alert="NO_DATA",session="production-first"} 1', metrics)
        self.assertIn('alert="SERVICE_FAILURE",session="production-first"} 0', metrics)
        new_session = evaluator_metrics("production-next", None, {"production": Track()})
        self.assertIn('alert="NO_DATA",session="production-next"} 0', new_session)

    def test_single_failure_never_fires(self):
        track = Track()
        for now, ok in [(0, True), (15, False), (30, True), (45, True), (60, True), (75, True)]:
            self.assertEqual(track.evaluate(now, sample(now, ok), 0), [])

    def test_no_data_does_not_resolve_open_incident(self):
        track = Track()
        for now in [0, 15, 30, 45]:
            events = track.evaluate(now, sample(now, False), 0)
        self.assertEqual(events[0][0:3:2], ("SERVICE_FAILURE", "firing"))
        self.assertEqual(track.evaluate(75, sample(45, True), 0)[0][0:3:2], ("NO_DATA", "firing"))
        self.assertIsNone(track.up)
        for now in [90, 105, 120]:
            self.assertEqual(track.evaluate(now, sample(now, True), 0), [])
        events = track.evaluate(135, sample(135, True), 0)
        self.assertEqual({(x[0], x[2], x[3]) for x in events},
                         {("SERVICE_FAILURE", "resolved", 4), ("NO_DATA", "resolved", 4)})

    def test_noncontiguous_healthy_samples_cannot_resolve(self):
        track = Track()
        track.fire("SERVICE_FAILURE", 1)
        for now in (15, 30, 60, 75, 90):
            self.assertFalse(any(x[2] == "resolved" for x in track.evaluate(now, sample(now, True), 0)))
        self.assertEqual(track.evaluate(105, sample(105, True), 0)[0][2], "resolved")

    def test_marker_and_body_semantics(self):
        info = {"application": "devops-release-tracker", "environment": "lab",
                "version": "fixture", "commit": "a" * 40}
        self.assertTrue(validate_info(info, "lab", "a" * 40))
        self.assertFalse(validate_info(info, "lab", "b" * 40))
        self.assertFalse(validate_info(info, "production"))
        with patch("tools.final.semantic_probe.call", return_value=(200, b'{"message":"ok"}')):
            outcome = measure("target", "https://target", "lab", "a" * 40)
        self.assertEqual((outcome["code"], outcome["tls"], outcome["ok"], outcome["reason"]),
                         (200, 1, False, "invalid_body"))
        with patch("tools.final.semantic_probe.call", side_effect=[(200, json.dumps(info).encode()),
                                                                  (503, b"{}")]):
            self.assertEqual(measure("target", "https://target", "lab")["reason"], "health_contract")

    def test_delivery_dedup_is_durable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.sqlite"
            Ledger(path).event(1, {"kind": "firing"}, "test")
            Ledger(path).event(2, {"kind": "firing"}, "test")
            self.assertEqual(len(Ledger(path).rows()), 1)
            self.assertEqual(len(Ledger(path).rows(audit=True)), 2)

    def test_watchdog_recovery_and_planned_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            watcher = Watcher(Path(tmp))
            sid = {"session": "lab-test", "primary_ok": True}
            with patch("tools.final.monitoring_delivery.time.time", return_value=0):
                watcher.route("/start", sid)
                watcher.route("/heartbeat", sid)
            watcher.tick(59)
            self.assertFalse(watcher.ledger.rows())
            watcher.tick(60)
            self.assertEqual(watcher.ledger.rows()[0]["alert"], "MONITOR_LOSS")
            for now in (61, 76, 91, 106):
                with patch("tools.final.monitoring_delivery.time.time", return_value=now):
                    self.assertEqual(watcher.route("/heartbeat", sid)[0], 200)
            self.assertEqual([x["status"] for x in watcher.ledger.rows()], ["firing", "resolved"])
            with patch("tools.final.monitoring_delivery.time.time", return_value=110):
                self.assertEqual(watcher.route("/end", sid)[0], 200)
            watcher.tick(300)
            self.assertEqual(len(watcher.ledger.rows()), 2)
            self.assertFalse(Watcher(Path(tmp)).state["active"])


if __name__ == "__main__":
    unittest.main()
