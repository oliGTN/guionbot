# GuionBot production services — architecture

> **Scope:** Raspberry Pi systemd units listed in `/etc/systemd/system`. This document describes the corresponding unit definitions and application code in the `chatgpt` branch, plus the RPC server in `oliGTN/swgoh_rpc_server`. Paths are production paths from the unit files, not paths relative to this repository.
>
> **Important:** systemd unit files in the repository are deployment templates. The live files under `/etc/systemd/system` are authoritative if they differ. Re-check them after deployment.

## 1. Service inventory

There are **7 long-running/one-shot services and 2 timers**:

| Unit | Kind | Main role |
|---|---|---|
| `guionbot.service` | Long-running | Discord bot and GuionBot application |
| `guionbot-rpc.service` | Long-running | HTTP RPC server used by GuionBot to communicate with SWGOH |
| `guionbot-stats.service` | Long-running | Node.js SWGOH statistics/calculation web application |
| `guionbot-update.service` | Long-running | Periodic SWGOH cache refresh and daily database cleanup |
| `guionbot-webcommands.service` | Long-running | Local HTTP service for privileged web/API-triggered commands and data operations |
| `guionbot-service-watchdog.service` | One-shot | Checks GuionBot and RPC service/process health and sends Discord alerts |
| `guionbot-service-watchdog.timer` | Timer | Starts the service watchdog periodically (nominally every minute) |
| `guionbot-update-cache-monitor.service` | One-shot | Checks the update-cache heartbeat/failure state and sends Discord alerts |
| `guionbot-update-cache-monitor.timer` | Timer | Starts the update-cache monitor periodically (nominally every minute) |

The two timers are independent of the services they monitor. Neither watchdog restarts the monitored process; systemd's `Restart=` policy handles process restarts where configured.

## 2. Runtime layout and shared locations

| Path | Purpose |
|---|---|
| `/home/pi/GuionBot/guionbot-master/` | Production GuionBot checkout used by the bot, updater, general watchdog, and web-command service |
| `/home/pi/GuionBot/guionbot-dev/` | Development checkout; the update-cache monitor unit currently runs its script from here |
| `/home/pi/GuionBot/warstats/` | RPC server checkout and working directory |
| `/home/pi/GuionBot/swgoh-stat-calc/swgoh-stats/` | Node.js statistics application working directory |
| `/home/pi/GuionBot/SERVER_SECRETS/` | Private configuration/secrets outside Git checkouts |
| `/var/lib/guionbot-watchdog/` | General watchdog heartbeats, alert state, and lock files |
| `/var/lib/guionbot-update-cache/` | Cache-updater heartbeat/status and monitor state |
| systemd journal | Standard output/error and service logs unless an application separately writes its own log files |

## 3. Per-unit details

### 3.1 `guionbot.service` — Discord bot

**Execution**
- Working directory: `/home/pi/GuionBot/guionbot-master`
- Command: `/usr/bin/python guionbot_discord.py`
- Main code: `/home/pi/GuionBot/guionbot-master/guionbot_discord.py`
- Runtime: Python; imports the application modules from the same checkout.

**Configuration**
- Application configuration module: `/home/pi/GuionBot/guionbot-master/config.py` (deployment/runtime file; may be generated or supplied locally and is not necessarily tracked).
- Private deployment configuration and credentials are under `/home/pi/GuionBot/SERVER_SECRETS/`; individual modules may read their own JSON files there.
- The general watchdog's webhook configuration is specifically `/home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json`.

**State / temporary files**
- Heartbeat/status: `/var/lib/guionbot-watchdog/bot.json` (written by `service_monitor.py`; heartbeat is driven by the bot event loop).
- Application alert state: `/var/lib/guionbot-watchdog/application-alerts.json` (used by `monitoring_alerts.py` to update an existing Discord alert and mark recovery).
- Atomic-write temporary files are created in the same `/var/lib/guionbot-watchdog/` directory and renamed into place.
- Additional transient data is held in process memory; there is no separate service-specific temp directory declared in the unit.

**Responsibilities**
- Runs the Discord bot, prefix commands and slash commands.
- Coordinates guild/player operations, SWGOH workflows, mods, TB/TW features, scheduled/background tasks, and database/RPC integrations.
- Emits application-level error notifications through the monitoring-alert helper.
- Reports process/event-loop and Discord connectivity state for the independent watchdog.

**Systemd relationship:** `Wants=guionbot-stats.service` requests the stats service when GuionBot starts; it does not make the stats service a strict runtime dependency.

### 3.2 `guionbot-rpc.service` — SWGOH RPC server

**Execution**
- Working directory: `/home/pi/GuionBot/warstats`
- Command: `/usr/bin/python rpc_server.py`
- Main code: `/home/pi/GuionBot/warstats/rpc_server.py`
- Source repository: `oliGTN/swgoh_rpc_server` (deployed into the `warstats` checkout).

**Configuration**
- RPC configuration is loaded by the RPC application and its imported modules from the deployed checkout/local secret configuration. The unit itself declares no `EnvironmentFile` or explicit configuration-file path.
- Do not put credentials in this architecture document; keep them in the private deployment configuration.

**State / temporary files**
- The general watchdog expects the RPC heartbeat at `/var/lib/guionbot-watchdog/rpc.json`.
- Watchdog configuration: `/home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json`.
- RPC request/cache data is managed by the RPC application under its configured runtime/cache locations; the unit file does not declare a dedicated temporary directory.
- Logs are available through `journalctl -u guionbot-rpc.service` and the RPC application's configured log files (for example, the deployed `rpc.log`, where configured).

**Responsibilities**
- Exposes the HTTP RPC interface consumed by GuionBot.
- Handles upstream SWGOH requests, authentication, protobuf decoding/encoding, guild/player data retrieval, and command operations.
- Uses workflow/category-specific payloads and caching to avoid retrieving/processing unnecessary data.
- The watchdog checks both systemd active state and the RPC heartbeat; it does not restart the RPC process.

### 3.3 `guionbot-stats.service` — SWGOH statistics application

**Execution**
- Working directory: `/home/pi/GuionBot/swgoh-stat-calc/swgoh-stats`
- Command: `/usr/bin/node app.js`
- Main code: `/home/pi/GuionBot/swgoh-stat-calc/swgoh-stats/app.js`
- Runtime: Node.js.

**Configuration**
- The unit file contains no `EnvironmentFile` and does not identify a separate configuration file. Application-specific configuration must be checked in the deployed `swgoh-stats` directory.

**State / temporary files**
- No service-specific state or temporary path is declared in the unit file. Any files used by the Node application are application-defined and should be documented alongside that application.

**Responsibilities**
- Runs the SWGOH statistics/calculation application as a separate Node.js process.
- It is started as a wanted companion of `guionbot.service` and `guionbot-update.service`.

### 3.4 `guionbot-update.service` — cache updater and database maintenance

**Execution**
- Working directory: `/home/pi/GuionBot/guionbot-master`
- Command: `/usr/bin/python update_cache.py`
- Main code: `/home/pi/GuionBot/guionbot-master/update_cache.py`

**Configuration**
- Uses the GuionBot Python configuration module: `/home/pi/GuionBot/guionbot-master/config.py`.
- The update-cache monitor's separate webhook/configuration file is `/home/pi/GuionBot/SERVER_SECRETS/update_cache_monitor.json`.

**State / temporary files**
- Updater heartbeat/status: `/var/lib/guionbot-update-cache/status.json`.
  - Includes PID, start/heartbeat timestamps, consecutive failure count, last success/failure, and last error.
  - Written atomically; temporary files are created in the same directory and renamed.
- Monitor alert state: `/var/lib/guionbot-update-cache/monitor-state.json`.
- Monitor lock: `/var/lib/guionbot-update-cache/monitor-state.json.lock`.
- These files are outside the Git checkout and survive service restarts.

**Responsibilities**
- Runs continuously and calls `go.refresh_cache()` on its loop (nominally every 60 seconds).
- Runs database cleanup every 24 hours: deletes players inactive for more than six months, then deletes guilds with no remaining players.
- Writes a heartbeat independently of refresh progress so a stuck refresh can be detected.
- The monitor service observes this state; it does not perform refreshes or database cleanup.

**Systemd relationship:** `Wants=guionbot-stats.service` requests the stats service when the updater starts.

### 3.5 `guionbot-webcommands.service` — local web-command/API worker

**Execution**
- Working directory: `/home/pi/GuionBot/guionbot-master`
- Command: `/usr/bin/python3 /home/pi/GuionBot/guionbot-master/web_commands_server.py`
- Main code: `/home/pi/GuionBot/guionbot-master/web_commands_server.py`
- Related command handlers: `web_commands.py` and the imported GuionBot modules.

**Configuration**
- Environment file: `/home/pi/GuionBot/web_commands.env`.
- Reads `GUIONBOT_WEB_COMMANDS_TOKEN` from the environment.
- Binds to `127.0.0.1:9000` in the current code; it is intended to be called locally/reverse-proxy-side, not exposed directly on all interfaces.

**State / temporary files**
- Guild/API snapshots and TB-event snapshots are held in in-memory dictionaries with a 15-minute TTL; they disappear when the process restarts.
- No persistent application state or dedicated temp directory is declared in the service unit.
- Logs go to the systemd journal/application logger.

**Responsibilities**
- Provides authenticated local HTTP endpoints for web-triggered GuionBot operations (including TB-zone order processing and guild/TB data operations).
- Calls shared GuionBot logic and the RPC server where required.
- Uses a bearer token; rejects requests when the token is missing or invalid.
- Maintains short-lived in-memory guild/event caches to avoid repeated upstream/RPC retrievals.

### 3.6 `guionbot-service-watchdog.service` and `.timer` — bot/RPC watchdog

**Execution**
- Service working directory: `/home/pi/GuionBot/guionbot-master`
- Command: `/usr/bin/python3 /home/pi/GuionBot/guionbot-master/scripts/service_watchdog.py --check`
- Script: `scripts/service_watchdog.py`
- One-shot service, started by `guionbot-service-watchdog.timer`.

**Configuration**
- `/home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json`
- Tracked template: `docs/service-watchdog.example.json`
- Configuration identifies the two monitored units and heartbeat paths, webhook, timeout and repeat-alert settings.

**State / temporary files**
- Bot heartbeat: `/var/lib/guionbot-watchdog/bot.json`.
- RPC heartbeat: `/var/lib/guionbot-watchdog/rpc.json`.
- General alert state: `/var/lib/guionbot-watchdog/monitor-state.json`.
- Lock: `/var/lib/guionbot-watchdog/monitor-state.json.lock`.
- Atomic-write temporary files are created in the same directory.
- Timer schedule: first run about two minutes after boot, then every minute (with up to 15 seconds accuracy window).

**Responsibilities**
- Checks `systemctl is-active` for `guionbot.service` and `guionbot-rpc.service`.
- Checks their heartbeat files to detect dead or stalled processes/event loops.
- Checks Discord connectivity for the bot.
- Sends deduplicated Discord webhook alerts, reminders, and recovery notifications.
- Does **not** restart services, query MySQL, or depend on the monitored Discord/RPC processes to send alerts.

### 3.7 `guionbot-update-cache-monitor.service` and `.timer` — updater watchdog

**Execution**
- Service working directory: `/home/pi/GuionBot/guionbot-dev`
- Command: `/usr/bin/python3 /home/pi/GuionBot/guionbot-dev/scripts/update_cache_monitor.py --check`
- Script: `scripts/update_cache_monitor.py`
- One-shot service, started by `guionbot-update-cache-monitor.timer`.

**Configuration**
- `/home/pi/GuionBot/SERVER_SECRETS/update_cache_monitor.json`
- Tracked template: `docs/update-cache-monitor.example.json`
- Configurable failure threshold, heartbeat timeout, startup grace period, repeat interval, status/state paths, and Discord webhook.

**State / temporary files**
- Reads updater heartbeat: `/var/lib/guionbot-update-cache/status.json`.
- Writes alert state: `/var/lib/guionbot-update-cache/monitor-state.json`.
- Lock: `/var/lib/guionbot-update-cache/monitor-state.json.lock`.
- Atomic-write temporary files are created in the same directory.
- Timer schedule: first run about two minutes after boot, then every minute (with up to 15 seconds accuracy window).

**Responsibilities**
- Detects three consecutive refresh/cleanup failures and a heartbeat older than the configured timeout (default 180 seconds, after startup grace).
- Sends deduplicated Discord webhook alerts and recovery notifications.
- Does not access MariaDB, refresh caches, or restart the updater.

## 4. Important operational relationships

```text
                         +----------------------+
                         |   Discord / users    |
                         +----------+-----------+
                                    |
                                    v
                         +----------------------+
                         |   guionbot.service   |
                         | guionbot_discord.py  |
                         +----+------------+----+
                              |            |
                      HTTP RPC|            |local web/API calls
                              v            v
                    +----------------+  +----------------------+
                    | guionbot-rpc   |  | guionbot-webcommands |
                    | rpc_server.py  |  | web_commands_server |
                    +----------------+  +----------------------+

                    +----------------+       +------------------+
                    | guionbot-update |------>| SWGOH/API + DB   |
                    | update_cache.py |       | cache/cleanup    |
                    +----------------+       +------------------+

                    +----------------+
                    | guionbot-stats |
                    | Node app.js    |
                    +----------------+

       guionbot-service-watchdog.timer
                    |
                    v
       service-watchdog.service ---> checks bot + RPC heartbeats/systemd
                    |
                    +--------------------------> Discord webhook

       guionbot-update-cache-monitor.timer
                    |
                    v
       update-cache-monitor.service -> checks updater status/heartbeat
                    |
                    +--------------------------> Discord webhook
```

The diagram is conceptual: the exact set of HTTP endpoints and consumers is defined by the application code and reverse-proxy configuration.

## 5. Logs and diagnostics

Use systemd as the first point of inspection:

```sh
systemctl status guionbot.service guionbot-rpc.service guionbot-stats.service
systemctl status guionbot-update.service guionbot-webcommands.service
systemctl status guionbot-service-watchdog.timer guionbot-update-cache-monitor.timer

journalctl -u guionbot.service -n 100 --no-pager
journalctl -u guionbot-rpc.service -n 100 --no-pager
journalctl -u guionbot-update.service -n 100 --no-pager
journalctl -u guionbot-webcommands.service -n 100 --no-pager
journalctl -u guionbot-service-watchdog.service -n 100 --no-pager
journalctl -u guionbot-update-cache-monitor.service -n 100 --no-pager
```

Inspect watchdog state:

```sh
cat /var/lib/guionbot-watchdog/bot.json
cat /var/lib/guionbot-watchdog/rpc.json
cat /var/lib/guionbot-watchdog/monitor-state.json
cat /var/lib/guionbot-update-cache/status.json
cat /var/lib/guionbot-update-cache/monitor-state.json
```

## 6. Deployment/version caveats to verify on the Raspberry Pi

The checked-in unit definitions are not all pointed at the same checkout:

- `guionbot.service`, `guionbot-rpc.service`, `guionbot-stats.service`, `guionbot-update.service`, and `guionbot-webcommands.service` use the production `guionbot-master` / `warstats` / stats paths.
- `guionbot-service-watchdog.service` uses `guionbot-master`.
- **`guionbot-update-cache-monitor.service` currently uses `guionbot-dev`**, even though it monitors the updater status file produced by the production updater. This may be intentional during rollout, but should be checked against the live unit before deployment.
- The watchdog deployment guide refers to the RPC heartbeat implementation in `oliGTN/swgoh_rpc_server`, branch `chatgpt`; ensure that version is deployed to `/home/pi/GuionBot/warstats`.
- The unit files shown in Git do not prove that the installed `/etc/systemd/system/*.service` files are identical. Compare the live files with the intended branch before changing or restarting services.

To capture the actual live configuration:

```sh
for unit in \
  guionbot-rpc.service guionbot.service guionbot-service-watchdog.service \
  guionbot-service-watchdog.timer guionbot-stats.service \
  guionbot-update-cache-monitor.service guionbot-update-cache-monitor.timer \
  guionbot-update.service guionbot-webcommands.service
do
  echo "===== $unit ====="
  systemctl cat "$unit"
done
```

## 7. Source files in Git

- Unit definitions: `systemd/guionbot*.service`, `systemd/guionbot*.timer`
- Main bot: `guionbot_discord.py`, `service_monitor.py`, `monitoring_alerts.py`
- RPC client integration: `connect_rpc.py`; RPC server source is maintained separately in `oliGTN/swgoh_rpc_server`
- Cache updater: `update_cache.py`
- Web command server: `web_commands_server.py`, `web_commands.py`
- Watchdog scripts: `scripts/service_watchdog.py`, `scripts/update_cache_monitor.py`
- Example watchdog configurations: `docs/service-watchdog.example.json`, `docs/update-cache-monitor.example.json`
- Watchdog setup guides: `docs/service-watchdog.md`, `docs/update-cache-monitor.md`
