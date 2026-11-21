#!/usr/bin/env python3
"""obs.py: read-only access to the homelab's telemetry, for humans and agents.

  obs.py alerts [--all] [--since 24h] [--json]   active alerts (--all: ended ones too)
  obs.py alert <id> [--json]                     one alert, by kibana.alert.uuid
  obs.py esql '<query>' [--since 1h] [--json]    any ES|QL query, as a table
  obs.py health                                  cluster health

It talks to Elasticsearch with the read-only API key `homelab-agent-readonly`
(ansible/roles/kibana_alerting), which can read metrics-*, logs-* and the
alert indices and nothing else: it cannot write, and it cannot see secrets.

Where it finds things (environment first, then this checkout):
  OBS_ES_URL    https://<monitoring VM>:9200   (ansible/inventory/monitoring.yml)
  OBS_CA_FILE   ansible/.certs/ca.crt
  OBS_KEY_FILE  ansible/.secrets-cache/agent_readonly_api_key.txt
The key is read here and never printed.

Exit status: 0 ok; 1 error (bad query, alert not found); 2 Elasticsearch
unreachable. Standard library only.

The JSON of `alerts` and `alert` is a contract with agent/agentctl.py:
{"id", "rule", "severity", "host", "start", "end", "status", "reason",
 "rule_name", "rule_id"}; rule and severity come from the rule's tags
rule:<slug> and severity:<level>, host is the alert's instance id.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ALERTS_INDEX = ".alerts-stack.alerts-default"
FIELDS = ["kibana.alert.uuid", "kibana.alert.status", "kibana.alert.rule.name",
          "kibana.alert.rule.uuid", "kibana.alert.rule.tags", "kibana.alert.reason",
          "kibana.alert.start", "kibana.alert.end", "kibana.alert.instance.id"]


class Unreachable(Exception):
    pass


class ObsError(Exception):
    pass


def config() -> tuple[str, str, str]:
    url = os.environ.get("OBS_ES_URL", "")
    if not url:
        inv = ROOT / "ansible/inventory/monitoring.yml"
        try:
            m = re.search(r"ansible_host:\s*([0-9.]+)", inv.read_text(encoding="utf-8"))
        except OSError:
            m = None
        if not m:
            raise ObsError(f"set OBS_ES_URL, or generate {inv} (mise run tf:apply)")
        url = f"https://{m.group(1)}:9200"
    ca = os.environ.get("OBS_CA_FILE") or str(ROOT / "ansible/.certs/ca.crt")
    key_file = os.environ.get("OBS_KEY_FILE") or str(ROOT / "ansible/.secrets-cache/agent_readonly_api_key.txt")
    try:
        key = Path(key_file).expanduser().read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ObsError(f"cannot read the API key file {key_file}: run playbooks/60-alerting.yml "
                       f"or set OBS_KEY_FILE ({exc.strerror})") from exc
    return url.rstrip("/"), str(Path(ca).expanduser()), key


def call(method: str, path: str, body: dict | None = None) -> dict:
    url, ca, key = config()
    req = urllib.request.Request(
        url + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"ApiKey {key}", "Content-Type": "application/json"})
    try:
        ctx = ssl.create_default_context(cafile=ca)
    except (OSError, ssl.SSLError) as exc:
        raise ObsError(f"cannot load the CA {ca}: {exc}") from exc
    try:
        with urllib.request.urlopen(req, timeout=60, context=ctx) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            err = json.load(exc)
            reason = err.get("error", {}).get("reason") or json.dumps(err)[:300]
            kind = err.get("error", {}).get("type", "")
        except ValueError:
            reason, kind = exc.reason, ""
        if exc.code >= 500:
            raise Unreachable(f"HTTP {exc.code}: {reason}") from exc
        raise ObsError(f"HTTP {exc.code} {kind}: {reason}") from exc
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        raise Unreachable(str(getattr(exc, "reason", exc))) from exc


# --------------------------------------------------------------------------
# Alerts
# --------------------------------------------------------------------------
def tag(tags: list[str], prefix: str, default: str) -> str:
    for t in tags:
        if t.startswith(prefix + ":"):
            return t.split(":", 1)[1]
    return default


def shape(hit: dict) -> dict:
    f = hit.get("fields", {})
    first = {k: (f.get(k) or [None])[0] for k in FIELDS}
    tags = f.get("kibana.alert.rule.tags") or []
    return {
        "id": first["kibana.alert.uuid"],
        "rule": tag(tags, "rule", "unknown"),
        "severity": tag(tags, "severity", "warning"),
        "host": first["kibana.alert.instance.id"],
        "start": first["kibana.alert.start"],
        "end": first["kibana.alert.end"],
        "status": first["kibana.alert.status"],
        "reason": first["kibana.alert.reason"],
        "rule_name": first["kibana.alert.rule.name"],
        "rule_id": first["kibana.alert.rule.uuid"],
    }


def search_alerts(query: dict, size: int = 200) -> list[dict]:
    body = {"size": size, "_source": False, "fields": FIELDS, "query": query,
            "sort": [{"kibana.alert.start": "desc"}]}
    try:
        res = call("POST", f"/{ALERTS_INDEX}/_search", body)
    except ObsError as exc:
        if "index_not_found" in str(exc):
            return []  # no alert has ever fired
        raise
    return [shape(h) for h in res["hits"]["hits"]]


def cmd_alerts(args) -> int:
    if args.all:
        query = {"bool": {"minimum_should_match": 1, "should": [
            {"term": {"kibana.alert.status": "active"}},
            {"range": {"kibana.alert.start": {"gte": f"now-{args.since}"}}}]}}
    else:
        query = {"term": {"kibana.alert.status": "active"}}
    alerts = search_alerts(query)
    if args.json:
        print(json.dumps(alerts, indent=1))
    elif not alerts:
        print("no active alerts" if not args.all else f"no alerts in the last {args.since}")
    else:
        table(["severity", "rule", "host", "status", "start", "id"],
              [[a["severity"], a["rule"], a["host"], a["status"], a["start"], a["id"]] for a in alerts])
    return 0


def cmd_alert(args) -> int:
    alerts = search_alerts({"term": {"kibana.alert.uuid": args.id}}, size=1)
    if not alerts:
        print(f"no alert with id {args.id}", file=sys.stderr)
        return 1
    a = alerts[0]
    if args.json:
        print(json.dumps(a, indent=1))
    else:
        for k, v in a.items():
            print(f"{k:10} {v}")
    return 0


# --------------------------------------------------------------------------
# ES|QL and health
# --------------------------------------------------------------------------
def cmd_esql(args) -> int:
    body: dict = {"query": args.query}
    if args.since:
        body["filter"] = {"range": {"@timestamp": {"gte": f"now-{args.since}"}}}
    res = call("POST", "/_query", body)
    cols = [c["name"] for c in res.get("columns", [])]
    rows = res.get("values", [])
    if args.json:
        print(json.dumps([dict(zip(cols, r)) for r in rows], indent=1))
    else:
        table(cols, rows)
        print(f"({len(rows)} row{'s' if len(rows) != 1 else ''})")
    return 0


def cmd_health(args) -> int:
    res = call("GET", "/_cluster/health")
    print(json.dumps({k: res.get(k) for k in (
        "cluster_name", "status", "number_of_nodes", "active_shards",
        "unassigned_shards", "active_shards_percent_as_number")}, indent=1))
    return 0


def table(cols: list[str], rows: list[list]) -> None:
    cells = [[("" if v is None else str(v)).replace("\n", " ")[:80] for v in r] for r in rows]
    widths = [max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(cols)]
    print("  ".join(c.ljust(w) for c, w in zip(cols, widths)))
    for r in cells:
        print("  ".join(v.ljust(w) for v, w in zip(r, widths)))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="obs.py", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("alerts", help="active alerts")
    a.add_argument("--all", action="store_true", help="also alerts that ended")
    a.add_argument("--since", default="24h", help="with --all: how far back (default 24h)")
    a.add_argument("--json", action="store_true")
    a.set_defaults(func=cmd_alerts)
    one = sub.add_parser("alert", help="one alert by id")
    one.add_argument("id")
    one.add_argument("--json", action="store_true")
    one.set_defaults(func=cmd_alert)
    q = sub.add_parser("esql", help="an ES|QL query")
    q.add_argument("query")
    q.add_argument("--since", help="only documents newer than this (1h, 30m, 2d)")
    q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_esql)
    h = sub.add_parser("health", help="cluster health")
    h.set_defaults(func=cmd_health)
    args = p.parse_args(argv)
    try:
        return args.func(args)
    except Unreachable as exc:
        print(f"obs.py: Elasticsearch unreachable: {exc}", file=sys.stderr)
        return 2
    except ObsError as exc:
        print(f"obs.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
