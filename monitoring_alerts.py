"""Discord webhook alerts with in-place updates and automatic recovery."""
import asyncio
import json
import os
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

import aiohttp

CONFIG_PATH = Path("/home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json")
STATE_PATH = Path("/var/lib/guionbot-watchdog/application-alerts.json")
RECOVERY_AFTER_SECONDS = 600
# Alerts can be emitted from more than one asyncio event loop in the bot.
# A module-level asyncio.Lock is bound to the first loop that uses it and
# cannot safely be awaited from another loop. Use a process-wide thread lock,
# acquired without blocking the event loop.
_lock = threading.Lock()


@asynccontextmanager
async def _locked():
    while not _lock.acquire(blocking=False):
        await asyncio.sleep(0.01)
    try:
        yield
    finally:
        _lock.release()


def _read_state():
    try:
        with STATE_PATH.open("r", encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write_state(state):
    temporary = None
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="application-alerts.", dir=str(STATE_PATH.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, str(STATE_PATH))
        temporary = None
    finally:
        if temporary:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _webhook_url():
    with CONFIG_PATH.open("r", encoding="utf-8") as stream:
        config = json.load(stream)
    url = config.get("discord_webhook", "").strip()
    if not url or "REPLACE_WITH" in url:
        raise RuntimeError("Discord webhook is not configured in " + str(CONFIG_PATH))
    return url


def _format_message(title, detail, count, first_at, last_at, severity, recovered=False):
    import datetime
    def stamp(value):
        return datetime.datetime.fromtimestamp(value).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    if recovered:
        return "✅ **GUIONBOT — RECOVERED**\n**" + title + "**\n" + detail + "\nOccurrences: " + str(count) + "\nLast occurrence: " + stamp(last_at) + "\nNo recurrence for 10 minutes."
    emoji = "🚨" if severity == "critical" else "⚠️"
    return (
        emoji + " **GUIONBOT — " + severity.upper() + "**\n"
        "**" + title + "**\n" + detail + "\n"
        "**Occurrences:** " + str(count) + "\n"
        "**First occurrence:** " + stamp(first_at) + "\n"
        "**Latest occurrence:** " + stamp(last_at)
    )[:1900]


async def notify(event_key, title, detail, severity="warning", threshold=1):
    """Send an alert, or emit a standalone informational event."""
    now = time.time()
    if severity == "info":
        # Informational events are independent notifications, not alert lifecycles.
        # Do not persist them, count them, edit prior messages, or recover them.
        content = "ℹ️ **GUIONBOT — INFO**\n**" + title + "**\n" + detail
        try:
            url = _webhook_url()
            separator = "&" if "?" in url else "?"
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    url + separator + "wait=true",
                    json={"content": content[:1900], "allowed_mentions": {"parse": []}}
                ) as response:
                    if response.status not in (200, 204):
                        raise RuntimeError("Discord information event send failed: HTTP " + str(response.status))
        except Exception as error:
            print("GuionBot information event delivery failed: " + repr(error), flush=True)
        return

    async with _locked():
        state = _read_state()
        entry = state.get(event_key, {})
        same_window = bool(entry) and now - float(entry.get("last_at", 0)) < RECOVERY_AFTER_SECONDS
        active = bool(entry.get("active")) and same_window
        count = int(entry.get("count", 0)) + 1 if same_window else 1
        first_at = float(entry.get("first_at", now)) if same_window else now
        state[event_key] = {
            "active": active, "message_id": entry.get("message_id"),
            "title": title, "detail": detail, "severity": severity,
            "count": count, "first_at": first_at, "last_at": now,
        }
        if count < max(1, int(threshold)):
            _write_state(state)
            return
        try:
            url = _webhook_url()
            content = _format_message(title, detail, count, first_at, now, severity)
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                if active and entry.get("message_id"):
                    endpoint = url.split("?", 1)[0] + "/messages/" + str(entry["message_id"])
                    async with session.patch(endpoint, json={"content": content, "allowed_mentions": {"parse": []}}) as response:
                        if response.status not in (200, 204):
                            raise RuntimeError("Discord webhook edit failed: HTTP " + str(response.status))
                    message_id = entry["message_id"]
                else:
                    separator = "&" if "?" in url else "?"
                    async with session.post(url + separator + "wait=true", json={"content": content, "allowed_mentions": {"parse": []}}) as response:
                        if response.status not in (200, 204):
                            raise RuntimeError("Discord webhook send failed: HTTP " + str(response.status))
                        result = await response.json()
                        message_id = result["id"]
            state[event_key]["active"] = True
            state[event_key]["message_id"] = str(message_id)
            _write_state(state)
        except Exception as error:
            print("GuionBot application alert delivery failed: " + repr(error), flush=True)
            _write_state(state)


async def recovery_loop(interval=60):
    """Edit active alert messages to RECOVERED after ten quiet minutes."""
    while True:
        await asyncio.sleep(interval)
        now = time.time()
        async with _locked():
            state = _read_state()
            changed = False
            url = None
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                for key, entry in state.items():
                    if not entry.get("active") or now - float(entry.get("last_at", 0)) < RECOVERY_AFTER_SECONDS:
                        continue
                    if not entry.get("message_id"):
                        entry["active"] = False
                        changed = True
                        continue
                    if url is None:
                        try:
                            url = _webhook_url().split("?", 1)[0]
                        except Exception as error:
                            print("GuionBot alert recovery check failed: " + repr(error), flush=True)
                            break
                    content = _format_message(
                        entry.get("title", key), entry.get("detail", ""),
                        int(entry.get("count", 1)), float(entry.get("first_at", now)),
                        float(entry.get("last_at", now)), entry.get("severity", "warning"),
                        recovered=True,
                    )
                    endpoint = url + "/messages/" + str(entry["message_id"])
                    try:
                        async with session.patch(endpoint, json={"content": content, "allowed_mentions": {"parse": []}}) as response:
                            if response.status in (200, 204, 404):
                                entry["active"] = False
                                changed = True
                    except (aiohttp.ClientError, asyncio.TimeoutError):
                        pass
            if changed:
                _write_state(state)
