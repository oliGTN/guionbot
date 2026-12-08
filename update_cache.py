import os
import json
import tempfile
import time
from pathlib import Path
import config
import sys
import asyncio
import traceback

import go
import golog
import connect_mysql

STATUS_PATH = Path("/var/lib/guionbot-update-cache/status.json")
HEARTBEAT_INTERVAL = 30


def read_monitor_status():
    try:
        with STATUS_PATH.open("r", encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError, TypeError):
        return {}


def write_monitor_status(status):
    """Atomically persist watchdog state; this performs no database/cache writes."""
    STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=STATUS_PATH.name + ".", dir=str(STATUS_PATH.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(status, stream, indent=2, sort_keys=True)
            stream.write("\\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, STATUS_PATH)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


async def heartbeat_loop(status):
    """Refresh heartbeat independently of refresh_cache() progress."""
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL)
        status["heartbeat"] = time.time()
        try:
            write_monitor_status(status)
        except Exception as error:
            golog.log("ERR", "Unable to write update_cache heartbeat: " + repr(error))


async def clean_old_data():
    """
    Delete players inactive for more than 6 months,
    then delete guilds with no remaining members.
    """

    golog.log("INFO", "Starting periodic database cleanup")

    # Delete players inactive for more than 6 months.
    query = """
        DELETE FROM players
        WHERE lastActivity < DATE_SUB(CURRENT_TIMESTAMP(), INTERVAL 6 MONTH)
    """

    deleted_players = await connect_mysql.simple_execute_async(query)

    golog.log(
        "INFO",
        f"Database cleanup: deleted {deleted_players} inactive players"
    )

    # Delete guilds that no longer have any players.
    query = """
        DELETE g
        FROM guilds g
        LEFT JOIN players p ON p.guildId = g.id
        WHERE p.allyCode IS NULL
    """

    deleted_guilds = await connect_mysql.simple_execute_async(query)

    golog.log(
        "INFO",
        f"Database cleanup: deleted {deleted_guilds} empty guilds"
    )

    golog.log("INFO", "Database cleanup completed")


##############################################################
# MAIN EXECUTION
##############################################################
async def main():
    status = read_monitor_status()
    status.update({
        "pid": os.getpid(),
        "started_at": time.time(),
        "heartbeat": time.time(),
    })
    status.setdefault("consecutive_failures", 0)
    status.setdefault("last_success", None)
    status.setdefault("last_failure", None)
    status.setdefault("last_error", None)
    write_monitor_status(status)

    heartbeat_task = asyncio.create_task(heartbeat_loop(status))
    last_cleanup = 0

    try:
        while True:
            try:
                # Run database cleanup every 24 hours.
                current_time = asyncio.get_running_loop().time()

                if current_time - last_cleanup >= 86400:
                    await clean_old_data()
                    last_cleanup = current_time

                # Refresh and clean cache data from SWGOH API.
                await go.refresh_cache()

                status["consecutive_failures"] = 0
                status["last_success"] = time.time()
                status["last_error"] = None
                write_monitor_status(status)

            except Exception:
                error_text = traceback.format_exc()
                status["consecutive_failures"] = int(
                    status.get("consecutive_failures", 0)
                ) + 1
                status["last_failure"] = time.time()
                status["last_error"] = error_text[-5000:]
                try:
                    write_monitor_status(status)
                except Exception as write_error:
                    golog.log(
                        "ERR",
                        "Unable to persist update_cache failure state: " + repr(write_error)
                    )
                golog.log("ERR", error_text)

            await asyncio.sleep(60)
    finally:
        heartbeat_task.cancel()
        try:
            await heartbeat_task
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    asyncio.run(main())
