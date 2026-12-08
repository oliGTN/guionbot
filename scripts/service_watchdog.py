#!/usr/bin/env python3
"""Independent watchdog for GuionBot and its RPC service."""
import argparse
import fcntl
import json
import os
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path

CONFIG_PATH = Path("/home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json")
DEFAULT_STATE = Path("/var/lib/guionbot-watchdog/monitor-state.json")
DEFAULT_TARGETS = {
    "guionbot": {
        "unit": "guionbot.service",
        "status_path": "/var/lib/guionbot-watchdog/bot.json",
    },
    "rpc": {
        "unit": "guionbot-rpc.service",
        "status_path": "/var/lib/guionbot-watchdog/rpc.json",
    },
}


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError, TypeError):
        return default


def atomic_write_json(path, data):
    path = str(path)
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=os.path.basename(path) + ".", dir=directory)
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


def service_is_active(unit):
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "--quiet", unit],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
        return result.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def add_transition(events, active, key, message, condition, now, repeat_seconds):
    was_active = bool(active.get(key, False))
    if condition and not was_active:
        events.append((key, "alert", message))
        active[key] = True
        active[key + "_last_alert"] = now
    elif condition and was_active:
        last_alert = float(active.get(key + "_last_alert", 0) or 0)
        if now - last_alert >= repeat_seconds:
            events.append((key, "reminder", message))
            active[key + "_last_alert"] = now
    elif not condition and was_active:
        events.append((key, "recovered", "Condition cleared: " + key))
        active[key] = False


def evaluate(config, state, now):
    active = dict(state.get("active_alerts", {}))
    events = []
    timeout = int(config.get("heartbeat_timeout_seconds", 180))
    repeat = int(config.get("alert_repeat_seconds", 21600))
    targets = config.get("targets", DEFAULT_TARGETS)

    for name, target in targets.items():
        unit = target["unit"]
        status_path = target["status_path"]
        service_ok = service_is_active(unit)
        add_transition(
            events, active, name + ":systemd",
            "systemd reports " + unit + " is not active.",
            not service_ok, now, repeat,
        )

        status = read_json(status_path, {})
        heartbeat = float(status.get("heartbeat", 0) or 0)
        started = float(status.get("started_at", 0) or 0)
        startup_grace = int(config.get("startup_grace_seconds", 600))
        if heartbeat:
            active.pop(name + ":missing_since", None)
            stale = service_ok and now - heartbeat > timeout and now - started > startup_grace
            heartbeat_message = (
                unit + " heartbeat is stale (" +
                str(max(0, int(now - heartbeat))) + " seconds old). "
                "PID: " + str(status.get("pid", "unknown"))
            )
        else:
            missing_since = float(active.get(name + ":missing_since", 0) or 0)
            if service_ok and not missing_since:
                missing_since = now
                active[name + ":missing_since"] = missing_since
            stale = (
                service_ok
                and bool(missing_since)
                and now - missing_since > startup_grace
            )
            heartbeat_message = unit + " is active but its heartbeat file is missing or unreadable."

        add_transition(
            events, active, name + ":heartbeat",
            heartbeat_message, stale, now, repeat,
        )

        if name == "guionbot" and status:
            connected = bool(status.get("discord_connected", False))
            disconnected_at = float(status.get("discord_disconnected_at", 0) or started or now)
            disconnected = (
                service_ok
                and not connected
                and now - started > int(config.get("startup_grace_seconds", 600))
                and now - disconnected_at > int(config.get("discord_disconnect_timeout_seconds", 180))
            )
            add_transition(
                events, active, "guionbot:discord",
                "GuionBot process is alive but has been disconnected from Discord for " +
                str(max(0, int(now - disconnected_at))) + " seconds.",
                disconnected, now, repeat,
            )

            failure_at = float(status.get("last_alert_failure", 0) or 0)
            success_at = float(status.get("last_alert_success", 0) or 0)
            delivery_failed = failure_at > success_at
            failure_detail = str(status.get("last_alert_error") or "unknown")[:700]
            add_transition(
                events, active, "guionbot:admin_alert_delivery",
                "send_alert_to_admins failed (" + str(status.get("alert_failures", 1)) + " recorded failure(s), " + str(status.get("alert_calls", 0)) + " call(s)). Last message: " + str(status.get("last_alert_message") or "unknown")[:250] + "\nLast error: " + failure_detail,
                delivery_failed, now, repeat,
            )

    return events, active


def send_discord(webhook, message, timeout=15):
    body = json.dumps({
        "content": message[:1900],
        "allowed_mentions": {"parse": []},
    }).encode("utf-8")
    request = urllib.request.Request(
        webhook,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "GuionBot-service-watchdog/1.0",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        if response.status not in (200, 204):
            raise RuntimeError("Discord webhook returned HTTP " + str(response.status))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="evaluate services and send alerts")
    parser.add_argument("--test", action="store_true", help="send a test notification")
    args = parser.parse_args()
    if not (args.check or args.test):
        parser.error("choose --check or --test")

    config = read_json(CONFIG_PATH, {})
    webhook = config.get("discord_webhook", "").strip()
    if not webhook:
        raise RuntimeError("Missing discord_webhook in " + str(CONFIG_PATH))

    state_path = config.get("state_path", str(DEFAULT_STATE))
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    lock_path = state_path + ".lock"
    with open(lock_path, "w") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return

        if args.test:
            send_discord(webhook, "✅ **GUIONBOT — service watchdog test**\nDiscord notifications are configured.")
            print("Test notification sent.")
            return

        state = read_json(state_path, {"active_alerts": {}})
        events, active = evaluate(config, state, time.time())
        state["active_alerts"] = active
        for key, action, detail in events:
            if action == "recovered":
                message = "✅ **GUIONBOT — MONITORING RECOVERED**\n" + detail
            else:
                message = "🚨 **GUIONBOT — MONITORING ALERT**\n" + detail
            send_discord(webhook, message)
            print("Sent", action, "notification for", key)

        atomic_write_json(state_path, state)


if __name__ == "__main__":
    main()
