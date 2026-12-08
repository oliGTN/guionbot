import json
import os
import tempfile
import unittest
from unittest.mock import patch

import importlib.util

SCRIPT = os.path.join(os.path.dirname(os.path.dirname(__file__)), "scripts", "service_watchdog.py")
SPEC = importlib.util.spec_from_file_location("service_watchdog", SCRIPT)
watchdog = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(watchdog)


class ServiceWatchdogTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.status_path = os.path.join(self.tempdir.name, "bot.json")
        self.config = {
            "heartbeat_timeout_seconds": 180,
            "startup_grace_seconds": 600,
            "discord_disconnect_timeout_seconds": 180,
            "alert_repeat_seconds": 21600,
            "targets": {
                "guionbot": {
                    "unit": "guionbot.service",
                    "status_path": self.status_path,
                }
            },
        }
        self.state = {"active_alerts": {}}

    def tearDown(self):
        self.tempdir.cleanup()

    def write_status(self, data):
        with open(self.status_path, "w", encoding="utf-8") as stream:
            json.dump(data, stream)

    @patch.object(watchdog, "service_is_active", return_value=True)
    def test_stale_heartbeat_alerts_once_and_recovers(self, _active):
        self.write_status({
            "started_at": 1000,
            "heartbeat": 1000,
            "pid": 123,
            "discord_connected": True,
        })
        events, active = watchdog.evaluate(self.config, self.state, 2000)
        self.assertIn(("guionbot:heartbeat", "alert"), [(e[0], e[1]) for e in events])
        self.state["active_alerts"] = active
        events, active = watchdog.evaluate(self.config, self.state, 2001)
        self.assertFalse(events)
        self.write_status({
            "started_at": 1000,
            "heartbeat": 2001,
            "pid": 123,
            "discord_connected": True,
        })
        events, _ = watchdog.evaluate(self.config, self.state, 2002)
        self.assertIn(("guionbot:heartbeat", "recovered"), [(e[0], e[1]) for e in events])

    @patch.object(watchdog, "service_is_active", return_value=True)
    def test_admin_alert_failure_and_recovery(self, _active):
        self.write_status({
            "started_at": 1000,
            "heartbeat": 1900,
            "discord_connected": True,
            "alert_calls": 4,
            "alert_failures": 1,
            "last_alert_failure": 1800,
            "last_alert_success": 1700,
            "last_alert_error": "Forbidden",
            "last_alert_message": "test alert",
        })
        events, active = watchdog.evaluate(self.config, self.state, 1900)
        self.assertIn(("guionbot:admin_alert_delivery", "alert"), [(e[0], e[1]) for e in events])
        self.state["active_alerts"] = active
        self.write_status({
            "started_at": 1000,
            "heartbeat": 2000,
            "discord_connected": True,
            "last_alert_failure": 1800,
            "last_alert_success": 2000,
        })
        events, _ = watchdog.evaluate(self.config, self.state, 2001)
        self.assertIn(("guionbot:admin_alert_delivery", "recovered"), [(e[0], e[1]) for e in events])

    @patch.object(watchdog, "service_is_active", return_value=True)
    def test_missing_heartbeat_alerts_after_startup_grace(self, _active):
        events, active = watchdog.evaluate(self.config, self.state, 1000)
        self.assertFalse(events)
        self.state["active_alerts"] = active
        events, _ = watchdog.evaluate(self.config, self.state, 1601)
        self.assertIn(("guionbot:heartbeat", "alert"), [(e[0], e[1]) for e in events])

    @patch.object(watchdog, "service_is_active", return_value=False)
    def test_inactive_systemd_service_alerts(self, _inactive):
        self.write_status({"started_at": 1000, "heartbeat": 1900, "discord_connected": True})
        events, _ = watchdog.evaluate(self.config, self.state, 1900)
        self.assertIn(("guionbot:systemd", "alert"), [(e[0], e[1]) for e in events])

    @patch.object(watchdog, "service_is_active", return_value=True)
    def test_discord_disconnect_alerts_after_grace(self, _active):
        self.write_status({
            "started_at": 1000,
            "heartbeat": 1900,
            "discord_connected": False,
            "discord_disconnected_at": 1700,
        })
        events, _ = watchdog.evaluate(self.config, self.state, 1900)
        self.assertIn(("guionbot:discord", "alert"), [(e[0], e[1]) for e in events])


if __name__ == "__main__":
    unittest.main()
