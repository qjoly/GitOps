#!/usr/bin/env python3
"""One Discord alert when a trainer does nothing for 20 min: idle, asleep, off or cut off.

Runs as a CronJob on mocha (qjoly/gitops: mocha/apps/smash-stats/manifests), next to the data, so a silent machine is seen too.
Each alert is stored in smash.bot_logs (type "alert"): that record makes it once per episode.
Env: CLICKHOUSE_URL, CLICKHOUSE_PASSWORD, DISCORD_WEBHOOK.
"""
import json
import os
import sys
import time
import urllib.parse
import urllib.request

IDLE_S, SILENT_S = 1200, 300
DASHBOARD = "https://grafana.mocha.thoughtless.eu/d/smash-bot-live/smash-bot-live"
# last_ok: last report of a busy machine, or of one with a valid reason (ACE Music, a player, a PAUSE marker).
QUERY = """
SELECT host, toUnixTimestamp(max(ts)) AS last_report, toUnixTimestamp(maxIf(ts, busy OR why != '')) AS last_ok,
       argMax(JSONExtractString(b, 'reason'), ts) AS reason, argMax(JSONExtractString(b, 'job'), ts) AS job,
       argMax(JSONExtractInt(b, 'queue_left'), ts) AS queue_left,
       (SELECT groupArray((LogAttributes['bot.host'], toUnixTimestamp(Timestamp))) FROM smash.bot_logs
        WHERE ServiceName = 'smash-bot' AND LogAttributes['bot.type'] = 'alert' AND Timestamp > now() - INTERVAL 7 DAY) AS alerts
FROM (SELECT Timestamp AS ts, Body AS b, LogAttributes['bot.host'] AS host, JSONExtractString(b, 'idle_reason') AS why,
             ifNull(JSONExtract(b, 'busy', 'Nullable(UInt8)'), JSONExtractInt(b, 'games') > 0) = 1 AS busy
      FROM smash.bot_logs WHERE ServiceName = 'smash-bot' AND LogAttributes['bot.type'] = 'status'
        AND Timestamp > now() - INTERVAL 7 DAY AND Timestamp <= toDateTime({now}))
GROUP BY host FORMAT JSONEachRow"""


def clickhouse(sql, body=b""):
    req = urllib.request.Request(os.environ["CLICKHOUSE_URL"] + "/?" + urllib.parse.urlencode({"query": sql, "output_format_json_quote_64bit_integers": 0}),
                                 data=body, method="POST", headers={"X-ClickHouse-User": "admin", "X-ClickHouse-Key": os.environ["CLICKHOUSE_PASSWORD"]})
    with urllib.request.urlopen(req, timeout=20) as f:
        return f.read().decode()


def due(row, now):
    """True when the episode has lasted 20 min and no alert was sent since the machine last worked."""
    last_alert = max([int(t) for host, t in row["alerts"] if host == row["host"]], default=0)
    return bool(row["last_ok"]) and now - row["last_ok"] >= IDLE_S and last_alert <= row["last_ok"]


def message(row, now):
    idle, silent = (now - row["last_ok"]) // 60, (now - row["last_report"]) // 60
    down = now - row["last_report"] >= SILENT_S
    title = "%s ne répond plus depuis %d min" % (row["host"], silent) if down else "%s ne fait rien depuis %d min" % (row["host"], idle)
    cause = ("Plus aucun relevé : machine éteinte, en veille, ou collecteur coupé. Dernière activité il y a %d min." % idle
             if down else "Aucun jeu ni calcul en cours.")
    return {"username": "Smash Bot Live", "allowed_mentions": {"parse": []}, "embeds": [{
        "title": title, "url": DASHBOARD, "color": 0xE74C3C, "description": cause, "footer": {"text": "smash-bot"},
        "fields": [{"name": "Dernier état", "value": (row["reason"] or "-")[:1000]}, {"name": "Job", "value": (row["job"] or "aucun")[:1000]},
                   {"name": "Jobs en attente", "value": str(row["queue_left"])}]}]}


def post(body):
    # Discord rejects urllib's default User-Agent.
    req = urllib.request.Request(os.environ["DISCORD_WEBHOOK"].strip(), data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "smash-bot-alert"})
    urllib.request.urlopen(req, timeout=15).close()


def record(row, title, now):
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now))
    body = {"type": "alert", "host": row["host"], "title": title, "idle_s": now - row["last_ok"], "silent_s": now - row["last_report"]}
    line = {"Timestamp": stamp, "ServiceName": "smash-bot", "Body": json.dumps(body, ensure_ascii=False),
            "LogAttributes": {"bot.type": "alert", "bot.host": row["host"]}}
    clickhouse("INSERT INTO smash.bot_logs (Timestamp, ServiceName, Body, LogAttributes) FORMAT JSONEachRow", json.dumps(line).encode())


def main():
    now, failed = int(time.time()), False
    for line in clickhouse(QUERY.replace("{now}", str(now))).splitlines():
        row = json.loads(line)
        send = due(row, now)
        print("%s: last busy or excused %d s ago, last report %d s ago%s" % (
            row["host"], now - row["last_ok"], now - row["last_report"], ", alerting" if send else ""))
        if not send:
            continue
        body = message(row, now)
        try:
            post(body)
        except Exception as e:  # (only the type: the error may hold the webhook URL)
            print("discord: " + type(e).__name__, file=sys.stderr)
            failed = True
            continue
        record(row, body["embeds"][0]["title"], now)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
