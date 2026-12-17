"""
Builds monitoring/grafana/dashboards/homelab.json, the Grafana dashboard. Writing it from Python
keeps the panels readable and consistent; run it again after changing a panel.

    python scripts/build_dashboard.py
"""
import json
import os

DS = {"type": "prometheus", "uid": "prometheus"}
GREEN, RED, AMBER, BLUE, ORANGE = "#34d399", "#f43f5e", "#facc15", "#338ced", "#e76624"
DOWN_UP = [{"color": RED, "value": None}, {"color": GREEN, "value": 1}]  # red below 1, green at 1
panels = []


def place(panel, x, y, w, h):
    panel["gridPos"] = {"x": x, "y": y, "w": w, "h": h}
    panel["id"] = len(panels) + 1
    panel.setdefault("datasource", DS)
    panels.append(panel)


def target(expr, legend="", instant=False, ref="A"):
    return {"refId": ref, "datasource": DS, "expr": expr, "legendFormat": legend, "instant": instant,
            "range": not instant}


def stat(title, expr, unit="none", thresholds=None, description="", decimals=None, mappings=None,
         color_mode="background"):
    return {
        "type": "stat", "title": title, "description": description,
        "targets": [target(expr, instant=True)],
        "options": {"reduceOptions": {"calcs": ["lastNotNull"], "fields": "", "values": False},
                    "colorMode": color_mode, "graphMode": "none", "textMode": "value", "justifyMode": "center"},
        "fieldConfig": {"defaults": {
            "unit": unit, "decimals": decimals, "mappings": mappings or [],
            "color": {"mode": "thresholds"},
            "thresholds": {"mode": "absolute", "steps": thresholds or [{"color": BLUE, "value": None}]}},
            "overrides": []},
    }


def row(title, y):
    place({"type": "row", "title": title, "collapsed": False, "panels": []}, 0, y, 24, 1)


def timeseries(title, targets, unit="none", description="", overrides=None, stack=False, max_=None):
    return {
        "type": "timeseries", "title": title, "description": description, "targets": targets,
        "options": {"legend": {"displayMode": "list", "placement": "bottom", "showLegend": True},
                    "tooltip": {"mode": "multi", "sort": "desc"}},
        "fieldConfig": {"defaults": {
            "unit": unit, "max": max_, "min": 0,
            "custom": {"lineWidth": 2, "fillOpacity": 12, "gradientMode": "opacity", "showPoints": "never",
                       "stacking": {"mode": "normal" if stack else "none"}, "spanNulls": True},
            "color": {"mode": "palette-classic"}}, "overrides": overrides or []},
    }


def color_override(name, color):
    return {"matcher": {"id": "byName", "options": name},
            "properties": [{"id": "color", "value": {"mode": "fixed", "fixedColor": color}}]}


UPDOWN = [{"type": "value", "options": {"0": {"text": "DOWN", "color": RED}, "1": {"text": "UP", "color": GREEN}}}]

# ---------------------------------------------------------------- the headline
row("Right now", 0)
place(stat("Services up", 'sum(probe_success) / count(probe_success)', "percentunit",
           [{"color": RED, "value": None}, {"color": AMBER, "value": 0.8}, {"color": GREEN, "value": 1}],
           "Share of services answering their health check.", 0), 0, 1, 4, 4)
place(stat("Alerts firing", 'count(ALERTS{alertstate="firing"}) or vector(0)', "none",
           [{"color": GREEN, "value": None}, {"color": RED, "value": 1}],
           "Alerts emailed to the IT team. Details: Alerting > Alert rules, or http://localhost:9093."), 4, 1, 4, 4)
place(stat("Sign-ins today", 'sum(increase(homelab_fileserver_logins_total{result="success"}[24h]))',
           "none", [{"color": BLUE, "value": None}], "Successful sign-ins with a directory account.", 0), 8, 1, 4, 4)
place(stat("Failed sign-ins (1h)",
           'sum(increase(homelab_fileserver_logins_total{result=~"bad_password|unknown_user"}[1h]))', "none",
           [{"color": GREEN, "value": None}, {"color": AMBER, "value": 3}, {"color": RED, "value": 10}],
           "Wrong password or unknown account. Over 10 in 5 minutes raises an alert.", 0), 12, 1, 4, 4)
place(stat("Disk free", 'node_filesystem_avail_bytes{mountpoint="/"} / node_filesystem_size_bytes{mountpoint="/"}',
           "percentunit", [{"color": RED, "value": None}, {"color": AMBER, "value": 0.1},
                           {"color": GREEN, "value": 0.2}],
           "Free space on the disk that holds the homelab.", 0), 16, 1, 4, 4)
place(stat("Host up for", 'time() - node_boot_time_seconds', "dtdurations", [{"color": BLUE, "value": None}],
           "Time since the host last restarted.", color_mode="none"), 20, 1, 4, 4)

# ---------------------------------------------------------------- each service
row("Services", 5)
status = stat("Service status", 'probe_success', "none", [{"color": RED, "value": None}, {"color": GREEN, "value": 1}],
              "Each service is checked every 15 seconds, the way a person would use it.", mappings=UPDOWN)
status["targets"] = [target("probe_success", "{{service}}", instant=True)]
status["options"]["textMode"] = "value_and_name"
status["options"]["orientation"] = "horizontal"
status["options"]["wideLayout"] = True
place(status, 0, 6, 8, 11)
history = {
    "type": "state-timeline", "title": "Up and down over time",
    "description": "Green is up, red is down. A gap in green is an outage you can point to.",
    "targets": [target("probe_success", "{{service}}")],
    "options": {"showValue": "never", "rowHeight": 0.8, "mergeValues": True, "alignValue": "left",
                "legend": {"showLegend": False}},
    "fieldConfig": {"defaults": {"mappings": UPDOWN, "color": {"mode": "thresholds"},
                                 "thresholds": {"mode": "absolute", "steps": DOWN_UP},
                                 "custom": {"lineWidth": 0, "fillOpacity": 85}}, "overrides": []},
}
place(history, 8, 6, 16, 11)

# ---------------------------------------------------------------- people and security
row("Sign-ins and security", 17)
place(timeseries("File server sign-ins", [
    target('sum(increase(homelab_fileserver_logins_total{result="success"}[5m]))', "Signed in"),
    target('sum(increase(homelab_fileserver_logins_total{result=~"bad_password|unknown_user"}[5m]))', "Failed",
           ref="B"),
], description="Per 5 minutes. A spike in failed sign-ins is someone guessing passwords.",
    overrides=[color_override("Signed in", BLUE), color_override("Failed", ORANGE)]), 0, 18, 12, 8)
place(timeseries("Response time", [target('probe_duration_seconds', "{{service}}")], "s",
                 "How long each health check took. Slower than 2 seconds for 5 minutes raises an alert."),
      12, 18, 12, 8)

# ---------------------------------------------------------------- backups
row("Backups", 26)
place(stat("Last verified backup", 'time() - homelab_backup_last_success_timestamp_seconds', "dtdurations",
           [{"color": GREEN, "value": None}, {"color": AMBER, "value": 25 * 3600}, {"color": RED, "value": 26 * 3600}],
           "How long ago the newest backup finished and passed its test restore. Over 26 hours raises BackupMissing."),
      0, 27, 6, 5)
place(stat("Last run", 'homelab_backup_last_run_ok', "none", DOWN_UP,
           "Whether the most recent backup run passed verification.",
           mappings=[{"type": "value", "options": {"0": {"text": "FAILED", "color": RED},
                                                   "1": {"text": "VERIFIED", "color": GREEN}}}]), 6, 27, 4, 5)
place(stat("Test restore", 'homelab_backup_restore_check_people', "suffix: accounts", [{"color": BLUE, "value": None}],
           "Every backup is restored to a scratch folder and the directory database is opened and counted.",
           color_mode="none"), 10, 27, 4, 5)
place(stat("Backups kept", 'homelab_backup_archives', "none", [{"color": BLUE, "value": None}],
           "Older ones are deleted automatically (BACKUP_KEEP).", color_mode="none"), 14, 27, 4, 5)
place(stat("Newest backup size", 'homelab_backup_last_size_bytes', "bytes", [{"color": BLUE, "value": None}],
           "Compressed size of the newest archive.", color_mode="none"), 18, 27, 6, 5)

# ---------------------------------------------------------------- the host
row("Host", 32)
place(timeseries("CPU used", [target('1 - avg(rate(node_cpu_seconds_total{mode="idle"}[2m]))', "CPU")],
                 "percentunit", max_=1, overrides=[color_override("CPU", BLUE)]), 0, 33, 8, 7)
place(timeseries("Memory used", [target('1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes', "Memory")],
                 "percentunit", max_=1, overrides=[color_override("Memory", BLUE)]), 8, 33, 8, 7)
place(timeseries("Network", [
    target('sum(rate(node_network_receive_bytes_total{device!~"lo|veth.*|docker.*|br-.*"}[2m]))', "Received"),
    target('sum(rate(node_network_transmit_bytes_total{device!~"lo|veth.*|docker.*|br-.*"}[2m]))', "Sent", ref="B"),
], "Bps", overrides=[color_override("Received", BLUE), color_override("Sent", ORANGE)]), 16, 33, 8, 7)

dashboard = {
    "uid": "riverbend-homelab", "title": "Riverbend homelab", "tags": ["homelab"],
    "timezone": "browser", "refresh": "15s", "schemaVersion": 41, "version": 1, "editable": True,
    "time": {"from": "now-3h", "to": "now"}, "graphTooltip": 1, "panels": panels,
    "links": [
        {"title": "Start page", "type": "link", "url": "http://localhost:8080", "targetBlank": True,
         "icon": "dashboard"},
        {"title": "Alert inbox", "type": "link", "url": "http://localhost:8025", "targetBlank": True, "icon": "bolt"},
    ],
}
out = os.path.join(os.path.dirname(__file__), "..", "monitoring", "grafana", "dashboards", "homelab.json")
with open(out, "w", encoding="utf-8") as f:
    json.dump(dashboard, f, indent=2)
print(f"Wrote {len(panels)} panels to {os.path.normpath(out)}")
