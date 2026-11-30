"""Lightweight in-process performance metrics for GuionBot.

Metrics are bounded by metric name; callers must not use user/guild IDs as names.
This module is intentionally independent of DB/logging to avoid instrumentation
creating additional load or circular imports.
"""
import asyncio
import os
import time
from collections import defaultdict, deque

MAX_SAMPLES_PER_METRIC = 512
_metrics = defaultdict(lambda: {"count": 0, "errors": 0, "total": 0.0, "max": 0.0, "samples": deque(maxlen=MAX_SAMPLES_PER_METRIC)})
_gauges = {}
_event_loop_lag = deque(maxlen=MAX_SAMPLES_PER_METRIC)
_monitor_task = None
_monitor_started = False


def record_duration(name, seconds, error=False):
    if not isinstance(name, str) or len(name) > 80:
        return
    m = _metrics[name]
    seconds = max(0.0, float(seconds))
    m["count"] += 1
    m["total"] += seconds
    m["max"] = max(m["max"], seconds)
    m["samples"].append(seconds)
    if error:
        m["errors"] += 1


def record_mod_application(seconds, modified_units, simulation=False):
    """Record mod application duration and actual modified-unit volume."""
    prefix = "mods.applique-conf.application"
    mode = "simulation" if simulation else "real"
    record_duration(prefix + "." + mode, seconds)
    bucket = (0 if modified_units == 0 else 1 if modified_units <= 5 else
              6 if modified_units <= 20 else 21 if modified_units <= 50 else
              51 if modified_units <= 100 else 101)
    record_duration(prefix + "." + mode + ".units_" + str(bucket), seconds)
    if modified_units > 0:
        record_duration(prefix + "." + mode + ".seconds_per_unit", seconds / modified_units)


def set_gauge(name, value):
    if isinstance(name, str) and len(name) <= 80:
        _gauges[name] = value


def get_snapshot():
    result = {}
    for name, m in _metrics.items():
        s = sorted(m["samples"])
        def percentile(p):
            if not s:
                return 0.0
            return s[min(len(s)-1, int((len(s)-1)*p))]
        result[name] = {
            "count": m["count"], "errors": m["errors"],
            "total_seconds": round(m["total"], 3),
            "max_seconds": round(m["max"], 3),
            "p50_seconds": round(percentile(.50), 3),
            "p95_seconds": round(percentile(.95), 3),
            "p99_seconds": round(percentile(.99), 3),
        }
    return {"metrics": result, "gauges": dict(_gauges),
            "event_loop_lag_ms": _lag_snapshot()}


def _lag_snapshot():
    s = sorted(_event_loop_lag)
    if not s:
        return {"count": 0, "max_ms": 0, "p95_ms": 0}
    return {"count": len(s), "max_ms": round(max(s)*1000, 2),
            "p95_ms": round(s[min(len(s)-1, int((len(s)-1)*.95))]*1000, 2)}


async def _event_loop_watch(interval=0.25):
    loop = asyncio.get_running_loop()
    expected = loop.time() + interval
    while True:
        await asyncio.sleep(interval)
        now = loop.time()
        lag = max(0.0, now - expected)
        set_gauge('asyncio_task_count', len(asyncio.all_tasks()))
        _event_loop_lag.append(lag)
        set_gauge("event_loop_lag_ms", round(lag*1000, 2))
        expected = now + interval


async def _system_watch(interval=30):
    try:
        import psutil
    except ImportError:
        psutil = None
    while True:
        if psutil is not None:
            try:
                set_gauge("process_rss_mb", round(psutil.Process(os.getpid()).memory_info().rss / 1024**2, 1))
                set_gauge("system_cpu_percent", psutil.cpu_percent(interval=None))
                set_gauge("system_memory_percent", psutil.virtual_memory().percent)
                set_gauge("disk_root_percent", psutil.disk_usage("/").percent)
            except Exception:
                pass
        await asyncio.sleep(interval)


def start_monitoring():
    """Start watchers once, from the bot's running asyncio loop."""
    global _monitor_task, _monitor_started
    if _monitor_started:
        return False
    _monitor_started = True
    loop = asyncio.get_running_loop()
    loop.create_task(_event_loop_watch(), name="guionbot-performance-event-loop")
    loop.create_task(_system_watch(), name="guionbot-performance-system")
    return True


def reset_for_tests():
    _metrics.clear()
    _gauges.clear()
    _event_loop_lag.clear()
    global _monitor_started
    _monitor_started = False
