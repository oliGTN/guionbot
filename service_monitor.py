"""Small, local runtime status writer used by the independent service watchdog."""
import json
import os
import tempfile
import threading
import time

STATUS_PATH = "/var/lib/guionbot-watchdog/bot.json"
_lock = threading.Lock()
_status = {
    "started_at": time.time(),
    "pid": os.getpid(),
    "alert_calls": 0,
    "alert_delivered": 0,
    "alert_failures": 0,
    "last_alert_attempt": None,
    "last_alert_success": None,
    "last_alert_failure": None,
    "last_alert_error": None,
    "last_alert_message": None,
}

# Preserve alert delivery history across bot restarts.
try:
    with open(STATUS_PATH, "r", encoding="utf-8") as _stream:
        _previous_status = json.load(_stream)
    if isinstance(_previous_status, dict):
        for _key in (
            "alert_calls", "alert_delivered", "alert_failures",
            "last_alert_attempt", "last_alert_success",
            "last_alert_failure", "last_alert_error", "last_alert_message",
        ):
            if _key in _previous_status:
                _status[_key] = _previous_status[_key]
except (OSError, ValueError, TypeError):
    pass



def update(**values):
    """Update and atomically persist the bot status without touching application data."""
    with _lock:
        _status.update(values)
        _persist_locked()


def record_alert_call(message):
    with _lock:
        _status["alert_calls"] = int(_status.get("alert_calls", 0)) + 1
        _status["last_alert_attempt"] = time.time()
        _status["last_alert_message"] = str(message)[:300]
        _persist_locked()


def record_alert_success():
    with _lock:
        _status["alert_delivered"] = int(_status.get("alert_delivered", 0)) + 1
        _status["last_alert_success"] = time.time()
        _persist_locked()


def record_alert_failure(error):
    with _lock:
        _status["alert_failures"] = int(_status.get("alert_failures", 0)) + 1
        _status["last_alert_failure"] = time.time()
        _status["last_alert_error"] = str(error)[:1000]
        _persist_locked()


def _persist_locked():
    """Best-effort persistence: monitoring must never prevent bot operation."""
    temporary = None
    try:
        directory = os.path.dirname(STATUS_PATH)
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="bot-status.", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(_status, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, STATUS_PATH)
        temporary = None
    except OSError as error:
        print("GuionBot watchdog status write failed: " + repr(error), flush=True)
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


async def heartbeat_loop(interval=30):
    """Heartbeat runs on the bot event loop: a blocked loop becomes a stale heartbeat."""
    while True:
        update(heartbeat=time.time(), pid=os.getpid())
        import asyncio
        await asyncio.sleep(interval)
