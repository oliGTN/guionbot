#!/usr/bin/env python3
"""Independent watchdog for update_cache.py.

Run from a systemd timer. It reads the heartbeat written by update_cache.py,
then sends deduplicated Discord alerts for repeated refresh failures or a
stalled/dead process. No database access is performed here.
"""
import argparse
import datetime as dt
import fcntl
import json
import os
import tempfile
import time
import urllib.request
from pathlib import Path

CONFIG_PATH = Path("/home/pi/GuionBot/SERVER_SECRETS/update_cache_monitor.json")
DEFAULT_STATUS = Path("/var/lib/guionbot-update-cache/status.json")
DEFAULT_STATE = Path("/var/lib/guionbot-update-cache/monitor-state.json")


def read_json(path, default):
    try:
        with path.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError, TypeError):
        return default


def atomic_write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def utc_timestamp(value):
    if not value:
        return "unknown"
    return dt.datetime.fromtimestamp(float(value), dt.timezone.utc).astimezone().strftime(
        "%Y-%m-%d %H:%M:%S %Z"
    )


def evaluate(status, monitor_state, now, config):
    """Return alert transitions without mutating the supplied state."""
    alerts = dict(monitor_state.get("active_alerts", {}))
    failure_threshold = int(config.get("failure_threshold", 3))
    heartbeat_timeout = int(config.get("heartbeat_timeout_seconds", 180))
    startup_grace = int(config.get("startup_grace_seconds", 600))
    heartbeat = float(status.get("heartbeat", 0) or 0)
    started = float(status.get("started_at", 0) or 0)
    failures = int(status.get("consecutive_failures", 0) or 0)
    events = []

    if not heartbeat:
        # A first installation has no status file yet. Do not alert until a
        # service has had time to create its first heartbeat.
        return events, alerts

    if failures >= failure_threshold:
        if not alerts.get("refresh_failure"):
            events.append(("refresh_failure", "alert"))
            alerts["refresh_failure"] = True
        elif now - float(monitor_state.get("last_failure_alert", 0) or 0) >= int(
            config.get("alert_repeat_seconds", 21600)
        ):
            events.append(("refresh_failure", "reminder"))
        if events and events[-1][0] == "refresh_failure":
            pass
    elif alerts.get("refresh_failure"):
        events.append(("refresh_failure", "recovered"))
        alerts["refresh_failure"] = False

    age = now - heartbeat
    if age > heartbeat_timeout and now - started > startup_grace:
        if not alerts.get("heartbeat_stale"):
            events.append(("heartbeat_stale", "alert"))
            alerts["heartbeat_stale"] = True
        elif now - float(monitor_state.get("last_heartbeat_alert", 0) or 0) >= int(
            config.get("alert_repeat_seconds", 21600)
        ):
            events.append(("heartbeat_stale", "reminder"))
    elif alerts.get("heartbeat_stale"):
        events.append(("heartbeat_stale", "recovered"))
        alerts["heartbeat_stale"] = False

    return events, alerts


def format_message(kind, action, status, now):
    if action == "recovered":
        return (
            "✅ **GUIONBOT — update_cache.py RECOVERED**\n"
            "The cache refresh process is responding normally again.\n"
            "Last successful refresh: " + utc_timestamp(status.get("last_success")) +
            "\nPrevious error: " + str(status.get("last_error") or "unknown")[:700]
        )
    if kind == "refresh_failure":
        return (
            "🚨 **GUIONBOT — update_cache.py REFRESH FAILURES**\n"
            "Consecutive failures: " + str(status.get("consecutive_failures", 0)) +
            "\nLast successful refresh: " + utc_timestamp(status.get("last_success")) +
            "\nLast failure: " + utc_timestamp(status.get("last_failure")) +
            "\nError:\n\u0060\u0060\u0060\n" + str(status.get("last_error") or "unknown")[:900] +
            "\n\u0060\u0060\u0060"
        )
    return (
        "🚨 **GUIONBOT — update_cache.py HEARTBEAT LOST**\n"
        "No heartbeat received for " + str(max(0, int(now - float(status.get("heartbeat", 0) or 0)))) +
        " seconds. The process may be stopped or stuck.\n"
        "Last heartbeat: " + utc_timestamp(status.get("heartbeat")) +
        "\nLast successful refresh: " + utc_timestamp(status.get("last_success")) +
        "\nPID at last heartbeat: " + str(status.get("pid", "unknown"))
    )


def send_discord(webhook, message, timeout=15):
    body = json.dumps({
        "content": message[:1900],
        "allowed_mentions": {"parse": []}
    }).encode("utf-8")
    request = urllib.request.Request(
        webhook,
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": "GuionBot-monitor/1.0"}
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status not in (200, 204):
            raise RuntimeError("Discord webhook returned HTTP " + str(response.status))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="evaluate watchdog state and send alerts")
    parser.add_argument("--test", action="store_true", help="send a test notification")
    args = parser.parse_args()
    if not (args.check or args.test):
        parser.error("choose --check or --test")

    config = read_json(CONFIG_PATH, {})
    webhook = config.get("discord_webhook", "").strip()
    if not webhook:
        raise RuntimeError("Missing discord_webhook in " + str(CONFIG_PATH))

    status_path = Path(config.get("status_path", str(DEFAULT_STATUS)))
    state_path = Path(config.get("state_path", str(DEFAULT_STATE)))
    state_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = state_path.with_suffix(state_path.suffix + ".lock")
    with lock_path.open("w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return

        if args.test:
            send_discord(webhook, "✅ **GUIONBOT — update_cache.py monitoring test**\nDiscord notifications are configured.")
            print("Test notification sent.")
            return

        status = read_json(status_path, {})
        monitor_state = read_json(state_path, {"active_alerts": {}})
        events, active_alerts = evaluate(status, monitor_state, time.time(), config)
        monitor_state["active_alerts"] = active_alerts
        for kind, action in events:
            send_discord(webhook, format_message(kind, action, status, time.time()))
            if kind == "refresh_failure":
                monitor_state["last_failure_alert"] = time.time()
            elif kind == "heartbeat_stale":
                monitor_state["last_heartbeat_alert"] = time.time()
            print("Sent", action, "notification for", kind)

        atomic_write_json(state_path, monitor_state)


if __name__ == "__main__":
    main()
