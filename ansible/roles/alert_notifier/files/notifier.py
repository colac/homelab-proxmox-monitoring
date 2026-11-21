#!/usr/bin/env python3
"""homelab-notifier: Kibana alerts to the private ntfy, once a minute.

Kibana's Basic licence has no connectors, so it cannot push. This reads the
alerts-as-data index with a read-only API key and publishes each change of
state to the private ntfy server (core's dns/NTFY.md):

- an alert becomes active   -> "fired", priority 5 critical, 4 warning, 2 info
- an active one ends        -> "recovered" (or "untracked"), priority 2
- Elasticsearch unreachable -> priority 5 after two failed polls in a row,
                               and priority 2 when it answers again

Each message carries tags the investigation runner reads (the contract with
agent/agentctl.py): sev:<level>, rule:<slug>, alert:<kibana.alert.uuid>,
state:fired|recovered. Fired alerts get two buttons: the rule in Kibana,
and Investigate, which asks the runner to investigate it.

After every successful poll it pings a healthchecks.io URL, if one is set:
that is the dead-man's switch for this script, this host and its uplink.

Runs from a systemd timer (DynamicUser). Configuration: environment
variables NOTIFIER_*, and credentials from LoadCredential: es-key,
ntfy-token, actions-token, healthchecks-url (may be empty). Standard
library only. `--dry-run` prints what it would publish and changes nothing.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

FIELDS = ["kibana.alert.uuid", "kibana.alert.status", "kibana.alert.rule.name",
          "kibana.alert.rule.uuid", "kibana.alert.rule.tags", "kibana.alert.reason",
          "kibana.alert.start", "kibana.alert.end", "kibana.alert.instance.id"]
PRIORITY = {"critical": 5, "warning": 4, "info": 2}
EMOJI = {"critical": "rotating_light", "warning": "warning", "info": "information_source"}
KEEP_DAYS = 7


def log(message: str) -> None:
    print(message, flush=True)


def credential(name: str) -> str:
    path = Path(os.environ.get("CREDENTIALS_DIRECTORY", "/nonexistent")) / name
    try:
        return path.read_text().strip()
    except OSError:
        return ""


class Unreachable(Exception):
    pass


def es_alerts(cfg: dict) -> list[dict]:
    """Active alerts, and those that ended in the last two hours."""
    body = {
        "size": 500,
        "_source": False,
        "fields": FIELDS,
        "sort": [{"kibana.alert.start": "desc"}],
        "query": {"bool": {"minimum_should_match": 1, "should": [
            {"term": {"kibana.alert.status": "active"}},
            {"range": {"kibana.alert.end": {"gte": "now-2h"}}}]}},
    }
    req = urllib.request.Request(
        f"{cfg['es_url']}/{cfg['index']}/_search", data=json.dumps(body).encode(),
        method="POST", headers={"Authorization": f"ApiKey {cfg['es_key']}",
                                "Content-Type": "application/json"})
    ctx = ssl.create_default_context(cafile=cfg["ca_file"])
    try:
        with urllib.request.urlopen(req, timeout=20, context=ctx) as resp:
            hits = json.load(resp)["hits"]["hits"]
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return []  # no alert has ever fired: the index does not exist yet
        if exc.code >= 500:
            raise Unreachable(f"HTTP {exc.code}") from exc
        raise
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise Unreachable(str(exc)) from exc
    alerts = []
    for hit in hits:
        f = hit.get("fields", {})
        one = {k: (f.get(k) or [None])[0] for k in FIELDS}
        one["kibana.alert.rule.tags"] = f.get("kibana.alert.rule.tags") or []
        if one["kibana.alert.uuid"]:
            alerts.append(one)
    return alerts


def tag_value(tags: list[str], prefix: str, default: str = "") -> str:
    for tag in tags:
        if tag.startswith(prefix + ":"):
            return tag.split(":", 1)[1]
    return default


def local_time(iso: str | None) -> str:
    if not iso:
        return "?"
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%H:%M %d %b")
    except ValueError:
        return iso


def message_for(cfg: dict, alert: dict, state: str) -> dict:
    tags = alert["kibana.alert.rule.tags"]
    severity = tag_value(tags, "severity", "warning")
    slug = tag_value(tags, "rule", "unknown")
    instance = alert["kibana.alert.instance.id"] or ""
    name = alert["kibana.alert.rule.name"] or slug
    where = f" on {instance}" if instance else ""
    if state == "fired":
        title = f"{severity.upper()}: {name}{where}"
        body = (alert["kibana.alert.reason"] or "")[:600]
        body += f"\nSince {local_time(alert['kibana.alert.start'])}."
        priority = PRIORITY.get(severity, 4)
        emoji = EMOJI.get(severity, "warning")
    else:
        title = f"Recovered: {name}{where}"
        body = f"Ended {local_time(alert['kibana.alert.end'])} ({state})."
        priority = 2
        emoji = "white_check_mark"
    msg = {
        "topic": cfg["topic"], "title": title, "message": body, "priority": priority,
        "tags": [emoji, f"sev:{severity}", f"rule:{slug}",
                 f"alert:{alert['kibana.alert.uuid']}", f"state:{'fired' if state == 'fired' else 'recovered'}"],
    }
    if state == "fired":
        actions = []
        if cfg["kibana_url"] and alert["kibana.alert.rule.uuid"]:
            actions.append({"action": "view", "label": "Rule in Kibana",
                            "url": f"{cfg['kibana_url']}/app/management/insightsAndAlerting/"
                                   f"triggersActions/rule/{alert['kibana.alert.rule.uuid']}"})
        if cfg["public_url"] and cfg["actions_token"]:
            actions.append({"action": "http", "label": "Investigate", "method": "POST",
                            "url": f"{cfg['public_url']}/{cfg['control_topic']}",
                            "body": f"investigate {alert['kibana.alert.uuid']}",
                            "headers": {"Authorization": f"Bearer {cfg['actions_token']}"},
                            "clear": True})
        msg["actions"] = actions
    return msg


def publish(cfg: dict, msg: dict) -> None:
    if cfg["dry_run"]:
        shown = json.dumps(msg, ensure_ascii=False).replace(cfg["actions_token"] or "\0", "<actions token>")
        log(f"would publish: {shown}")
        return
    req = urllib.request.Request(
        cfg["ntfy_url"], data=json.dumps(msg).encode(), method="POST",
        headers={"Authorization": f"Bearer {cfg['ntfy_token']}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        resp.read()


def ping(cfg: dict) -> None:
    if not cfg["healthchecks_url"] or cfg["dry_run"]:
        return
    try:
        with urllib.request.urlopen(cfg["healthchecks_url"], timeout=10) as resp:
            resp.read()
    except (urllib.error.URLError, OSError) as exc:
        log(f"healthchecks ping failed: {exc}")


def poll(cfg: dict, state: dict) -> None:
    now = time.time()
    known = state.setdefault("alerts", {})
    try:
        alerts = es_alerts(cfg)
    except Unreachable as exc:
        state["es_failures"] = state.get("es_failures", 0) + 1
        log(f"Elasticsearch unreachable ({exc}), {state['es_failures']} poll(s) in a row")
        if state["es_failures"] >= 2 and not state.get("es_down_notified"):
            publish(cfg, {"topic": cfg["topic"], "priority": 5,
                          "title": "CRITICAL: Elasticsearch unreachable",
                          "message": f"The notifier cannot reach Elasticsearch ({exc}). "
                                     "No alert can fire until it answers again.",
                          "tags": ["rotating_light", "sev:critical", "rule:es-unreachable", "state:fired"]})
            state["es_down_notified"] = True
        return
    if state.get("es_down_notified"):
        publish(cfg, {"topic": cfg["topic"], "priority": 2,
                      "title": "Recovered: Elasticsearch reachable again",
                      "message": "Alerts fire again. Any that started meanwhile follow.",
                      "tags": ["white_check_mark", "sev:critical", "rule:es-unreachable", "state:recovered"]})
    state["es_failures"] = 0
    state["es_down_notified"] = False

    for alert in alerts:
        uuid, status = alert["kibana.alert.uuid"], alert["kibana.alert.status"]
        before = known.get(uuid, {}).get("status")
        if status == "active" and before != "active":
            publish(cfg, message_for(cfg, alert, "fired"))
            log(f"fired: {alert['kibana.alert.rule.name']} {alert['kibana.alert.instance.id']} ({uuid})")
        elif status in ("recovered", "untracked") and before == "active":
            publish(cfg, message_for(cfg, alert, status))
            log(f"{status}: {alert['kibana.alert.rule.name']} {alert['kibana.alert.instance.id']} ({uuid})")
        known[uuid] = {"status": status, "seen": now}

    for uuid in [u for u, v in known.items()
                 if v["status"] != "active" and now - v["seen"] > KEEP_DAYS * 86400]:
        del known[uuid]
    ping(cfg)


def main() -> int:
    env = os.environ
    public_url = env.get("NOTIFIER_PUBLIC_URL", "")
    url_file = env.get("NOTIFIER_PUBLIC_URL_FILE", "")
    if not public_url and url_file and Path(url_file).exists():
        public_url = Path(url_file).read_text().strip()
    cfg = {
        "es_url": env["NOTIFIER_ES_URL"].rstrip("/"),
        "ca_file": env["NOTIFIER_CA_FILE"],
        "index": env.get("NOTIFIER_INDEX", ".alerts-stack.alerts-default"),
        "ntfy_url": env.get("NOTIFIER_NTFY_URL", "http://127.0.0.1:2586").rstrip("/") + "/",
        "public_url": public_url.rstrip("/"),
        "topic": env.get("NOTIFIER_TOPIC", "homelab-alerts"),
        "control_topic": env.get("NOTIFIER_CONTROL_TOPIC", "homelab-control"),
        "kibana_url": env.get("NOTIFIER_KIBANA_URL", "").rstrip("/"),
        "es_key": credential("es-key"),
        "ntfy_token": credential("ntfy-token"),
        "actions_token": credential("actions-token"),
        "healthchecks_url": credential("healthchecks-url"),
        "dry_run": "--dry-run" in sys.argv,
    }
    state_file = Path(env.get("STATE_DIRECTORY", ".")) / "state.json"
    try:
        state = json.loads(state_file.read_text())
    except (OSError, ValueError):
        state = {}
    try:
        poll(cfg, state)
    finally:
        if not cfg["dry_run"]:
            tmp = state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(state))
            tmp.replace(state_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
