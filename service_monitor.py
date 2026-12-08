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


def update(**values):
    """Update and atomically persist the bot status without touching application data."""
    with _lock:
        _status.update(values)
        directory = os.path.dirname(STATUS_PATH)
        os.makedirs(directory, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix="bot-status.", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(_status, stream, indent=2, sort_keys=True)
                stream.write("\\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, STATUS_PATH)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


async def heartbeat_loop(interval=30):
    """Heartbeat runs on the bot event loop: a blocked loop becomes a stale heartbeat."""
    while True:
        update(heartbeat=time.time(), pid=os.getpid())
        import asyncio
        await asyncio.sleep(interval)
