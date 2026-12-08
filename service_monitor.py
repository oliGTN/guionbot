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
}



def update(**values):
    """Update and atomically persist the bot status without touching application data."""
    with _lock:
        _status.update(values)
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
