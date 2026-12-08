# update_cache.py monitoring

## What it detects

The cache updater writes a small status file under /var/lib/guionbot-update-cache/.
It contains only process/refresh timestamps, PID, consecutive failure count and
the most recent exception text; it does not write to MariaDB or the player/guild
cache.

A separate systemd timer runs the watchdog once per minute. It sends Discord
webhook notifications when:
- refresh_cache() or the daily database cleanup fails three times in a row;
- the updater heartbeat has not advanced for more than 180 seconds (process stopped,
  blocked, or event loop unable to make progress).

Notifications are deduplicated. Further reminders are sent at most every six
hours while a condition remains active. A recovery notification is sent after
the next successful refresh or when the heartbeat resumes. The watchdog itself
is a separate process, so it can detect an updater that has exited or become
stuck. Failure to send an alert is logged by the watchdog and retried on its
next run; it never interrupts the updater.

## Configure Discord

Create a private Discord channel for infrastructure alerts and create a webhook
for that channel (Server Settings → Integrations → Webhooks → New Webhook).
Keep the webhook URL secret.

On the Raspberry Pi, after deploying the chatgpt branch:

```bash
cd /home/pi/GuionBot/guionbot-dev
sudo install -d -o pi -g pi -m 0750 /var/lib/guionbot-update-cache
cp docs/update-cache-monitor.example.json /home/pi/GuionBot/SERVER_SECRETS/update_cache_monitor.json
nano /home/pi/GuionBot/SERVER_SECRETS/update_cache_monitor.json
```

Replace discord_webhook with the private webhook URL. Keep the remaining
defaults initially. Protect the secret:

```bash
sudo chown pi:pi /home/pi/GuionBot/SERVER_SECRETS/update_cache_monitor.json
sudo chmod 0600 /home/pi/GuionBot/SERVER_SECRETS/update_cache_monitor.json
```

## Install the independent watchdog timer

```bash
sudo cp /home/pi/GuionBot/guionbot-dev/systemd/guionbot-update-cache-monitor.service /etc/systemd/system/
sudo cp /home/pi/GuionBot/guionbot-dev/systemd/guionbot-update-cache-monitor.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now guionbot-update-cache-monitor.timer
```

The updater itself must be running the updated update_cache.py so it creates
the heartbeat. Restart its existing systemd service after deploying the branch.
The watchdog timer is independent and does not restart or otherwise modify the
updater.

## Test and inspect

Send a test Discord message:

```bash
/usr/bin/python3 /home/pi/GuionBot/guionbot-dev/scripts/update_cache_monitor.py --test
```

Inspect watchdog executions and timer status:

```bash
systemctl status guionbot-update-cache-monitor.timer
journalctl -u guionbot-update-cache-monitor.service -n 50 --no-pager
cat /var/lib/guionbot-update-cache/status.json
```

The initial failure threshold is three consecutive failed loop iterations.
The heartbeat timeout is three minutes; the startup grace period is ten
minutes. These values can be adjusted in the JSON configuration.

## Notes

- The status file survives updater restarts, so a restart does not erase an
  unresolved failure streak.
- A successful go.refresh_cache() resets the failure streak and records recovery.
- A watchdog state file prevents repeated alerts on every one-minute timer run.
- This monitors the updater's application-level success, not just whether
  systemd considers its process active.
