import importlib.util
import pathlib
import unittest

SCRIPT = pathlib.Path(__file__).resolve().parents[1] / "scripts" / "update_cache_monitor.py"
SPEC = importlib.util.spec_from_file_location("update_cache_monitor", SCRIPT)
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


class UpdateCacheMonitorTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "failure_threshold": 3,
            "heartbeat_timeout_seconds": 180,
            "startup_grace_seconds": 600,
            "alert_repeat_seconds": 21600,
        }

    def test_repeated_failures_raise_one_alert(self):
        status = {
            "heartbeat": 990,
            "started_at": 900,
            "consecutive_failures": 3,
            "last_success": 800,
        }
        events, active = monitor.evaluate(status, {}, 1000, self.config)
        self.assertEqual(events, [("refresh_failure", "alert")])
        events, _ = monitor.evaluate(status, {"active_alerts": active}, 1100, self.config)
        self.assertEqual(events, [])

    def test_recovery_is_reported_after_success(self):
        status = {"heartbeat": 990, "started_at": 900, "consecutive_failures": 0}
        previous = {"active_alerts": {"refresh_failure": True}}
        events, active = monitor.evaluate(status, previous, 1000, self.config)
        self.assertIn(("refresh_failure", "recovered"), events)
        self.assertFalse(active["refresh_failure"])

    def test_stale_heartbeat_is_detected(self):
        status = {"heartbeat": 700, "started_at": 100, "consecutive_failures": 0}
        events, _ = monitor.evaluate(status, {}, 1000, self.config)
        self.assertIn(("heartbeat_stale", "alert"), events)

    def test_startup_grace_prevents_false_positive(self):
        status = {"heartbeat": 700, "started_at": 950, "consecutive_failures": 0}
        events, _ = monitor.evaluate(status, {}, 1000, self.config)
        self.assertEqual(events, [])


if __name__ == "__main__":
    unittest.main()
