# GuionBot and RPC service watchdog

This watchdog complements the existing `update_cache.py` watchdog. It independently checks:

- `guionbot.service`: systemd state and an asyncio heartbeat (a blocked event loop stops the heartbeat).
- `guionbot-rpc.service`: systemd state and a heartbeat emitted by the HTTP server's main `serve_forever` loop.
- Discord connectivity for GuionBot.
- Every call to `send_alert_to_admins`: call count, successful deliveries, failures, last message, and last exception.

The watchdog itself runs from a systemd timer and sends Discord webhook messages directly. It does not depend on either monitored process, MySQL, or the Discord bot. It does not restart services; the existing systemd restart policy remains responsible for process restarts.

## Deployment

Deploy the GuionBot branch changes to the production `guionbot-master` checkout and the RPC change to the `warstats` checkout before enabling the timer. The RPC heartbeat change is in the `oliGTN/swgoh_rpc_server` repository, branch `chatgpt`.

Create the shared status directory:

```sh
sudo install -d -o pi -g pi -m 0750 /var/lib/guionbot-watchdog
```

Create the private configuration and enter the Discord webhook URL:

```sh
cp /home/pi/GuionBot/guionbot-master/docs/service-watchdog.example.json \
  /home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json
nano /home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json
sudo chown pi:pi /home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json
sudo chmod 0600 /home/pi/GuionBot/SERVER_SECRETS/service_watchdog.json
```

Install and enable the timer:

```sh
sudo cp /home/pi/GuionBot/guionbot-master/systemd/guionbot-service-watchdog.service /etc/systemd/system/
sudo cp /home/pi/GuionBot/guionbot-master/systemd/guionbot-service-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now guionbot-service-watchdog.timer
```

Restart the monitored services after deploying their code so both heartbeat files are created:

```sh
sudo systemctl restart guionbot-rpc.service
sudo systemctl restart guionbot.service
```

Test the webhook and inspect the status:

```sh
/usr/bin/python3 /home/pi/GuionBot/guionbot-master/scripts/service_watchdog.py --test
systemctl status guionbot-service-watchdog.timer
journalctl -u guionbot-service-watchdog.service -n 50 --no-pager
cat /var/lib/guionbot-watchdog/bot.json
cat /var/lib/guionbot-watchdog/rpc.json
```

## Alert behavior

- Heartbeat timeout: 180 seconds.
- Discord disconnect timeout: 180 seconds, with a 10-minute startup grace period.
- Repeated reminders for an ongoing issue: every 6 hours.
- Recovery notifications are sent when a monitored condition clears.
- Admin alert delivery is considered successful only after DMs have been sent to all configured admin IDs. A failure is retained in the bot status file and reported by the independent webhook watchdog.
- Duplicate admin alerts remain deduplicated as before; the call is still counted, but it is not counted as a new delivery.

The watchdog state and heartbeat files live under `/var/lib/guionbot-watchdog`, outside the Git checkout. The existing `update_cache.py` watchdog remains separate and unchanged.
