#!/usr/bin/env python3
"""homelab-agent: the unattended investigation runner.

Design: docs/ai-ops/architecture.md. Operating guide: agent/README.md.

Everything the agent uses lives in three folders of its own, never in a
human's checkout, so moving it to another machine is: install, copy the
config folder (or `export`/`import`), log in.

  config  $XDG_CONFIG_HOME/homelab-agent   agent.env, claude-settings.json, ES key and CA
  data    $XDG_DATA_HOME/homelab-agent     bin/ (a copy of this program), repos/ (read-only clones)
  state   $XDG_STATE_HOME/homelab-agent    runs.jsonl, seen.json, runs/, incidents/ (outbox), logs/

Standard library only. Any setting in agent.env can be overridden for one
command by exporting it in the environment.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

APP = "homelab-agent"
HOME = Path.home()
XDG_CONFIG = Path(os.environ.get("XDG_CONFIG_HOME") or HOME / ".config")
CONFIG = XDG_CONFIG / APP
DATA = Path(os.environ.get("XDG_DATA_HOME") or HOME / ".local/share") / APP
STATE = Path(os.environ.get("XDG_STATE_HOME") or HOME / ".local/state") / APP
ENV_FILE = CONFIG / "agent.env"
# The agent's SSH identities (colac.homelab.agent_access on each host): read
# for diagnostics, act for approved mitigations. The play writes `config`
# and `known_hosts` next to them.
SSH_DIR = CONFIG / "ssh"
SETTINGS_FILE = CONFIG / "claude-settings.json"
CLAUDE_CONFIG_DIR = CONFIG / "claude"
BIN = DATA / "bin"
REPOS = DATA / "repos"
OUTBOX = STATE / "incidents"
RUNS_DIR = STATE / "runs"
STOP_DIR = STATE / "stop"
LOGS = STATE / "logs"
UNIT_DIR = XDG_CONFIG / "systemd/user"
HERE = Path(__file__).resolve().parent

REPO_KEYS = {
    "monitoring": ("AGENT_REPO_MONITORING", "homelab-proxmox-monitoring"),
    "core": ("AGENT_REPO_CORE", "homelab-proxmox"),
    "workloads": ("AGENT_REPO_WORKLOADS", "homelab-proxmox-workloads"),
}
SEVERITY = {"info": 0, "warning": 1, "critical": 2}
# The private ntfy (core's dns/NTFY.md, "What other repos rely on"): the
# Pi's tailnet host name and the port `tailscale serve` publishes, and the
# keys of the runner's and the buttons' tokens in core's dns/secrets.yaml.
NTFY_TAILNET_HOST = "pihole-pi"
NTFY_HTTPS_PORT = 8443
NTFY_SECRETS = (("AGENT_NTFY_TOKEN", "ntfy_runner_token"),
                ("AGENT_NTFY_ACTION_TOKEN", "ntfy_actions_token"))

DEFAULTS = {
    "AGENT_BRANCH": "main",
    "AGENT_CLAUDE_BIN": "claude",
    "AGENT_MODEL": "sonnet",
    "AGENT_MAX_BUDGET_USD": "1.50",
    "AGENT_MAX_RUNS_PER_DAY": "3",
    "AGENT_RULE_COOLDOWN_HOURS": "6",
    "AGENT_MIN_SEVERITY": "warning",
    "AGENT_SOFT_CONTEXT_TOKENS": "100000",
    "AGENT_SOFT_OUTPUT_TOKENS": "15000",
    "AGENT_SOFT_MINUTES": "8",
    "AGENT_SOFT_TURNS": "25",
    "AGENT_HARD_CONTEXT_TOKENS": "150000",
    "AGENT_HARD_OUTPUT_TOKENS": "25000",
    "AGENT_HARD_MINUTES": "15",
    "AGENT_HARD_TURNS": "40",
    "AGENT_NOTIFY": "desktop",
    "AGENT_ALERT_SOURCE": "ntfy",
    "AGENT_AUTO_SEVERITY": "critical",
}

# Topics on the private ntfy: a contract with core's
# dns/ansible/inventory/group_vars/ntfy.yml
# and with the notifier (ansible/roles/alert_notifier).
TOPIC_ALERTS = "homelab-alerts"
TOPIC_AGENT = "homelab-agent"
TOPIC_CONTROL = "homelab-control"
# What an alert id may look like before it goes anywhere near a prompt.
ALERT_ID = re.compile(r"[A-Za-z0-9-]{8,64}")


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime | None = None) -> str:
    return (t or now()).isoformat(timespec="seconds")


def log(msg: str) -> None:
    line = f"{iso()} {msg}"
    print(line, file=sys.stderr)
    with contextlib.suppress(OSError):
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOGS / "agent.log", "a", encoding="utf-8") as f:
            f.write(line + "\n")


def write_json(path: Path, data) -> None:
    """Atomic write: the budget hook may read the file at any moment."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "unknown").lower()).strip("-")[:40] or "unknown"


def ensure_dirs() -> None:
    for d in (CONFIG, DATA, STATE):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    for d in (BIN, REPOS, OUTBOX, RUNS_DIR, STOP_DIR, LOGS):
        d.mkdir(parents=True, exist_ok=True)


@contextlib.contextmanager
def single_instance():
    """One run at a time on this machine; a second caller exits quietly."""
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "lock", "w") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another run holds the lock; nothing to do")
            yield False
            return
        yield True


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------
def parse_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def load_config() -> dict[str, str]:
    cfg = dict(DEFAULTS)
    cfg.update(parse_env_file(ENV_FILE))
    for key in list(cfg) + [k for k in os.environ if k.startswith(("AGENT_", "OBS_"))]:
        if key in os.environ:
            cfg[key] = os.environ[key]
    for key in ("OBS_CA_FILE", "OBS_KEY_FILE"):
        if cfg.get(key):
            cfg[key] = str(Path(cfg[key]).expanduser())
    cfg.setdefault("OBS_CA_FILE", str(CONFIG / "ca.crt"))
    cfg.setdefault("OBS_KEY_FILE", str(CONFIG / "es-readonly.key"))
    return cfg


def limits(cfg: dict[str, str], rehearsal: bool = False) -> dict[str, float]:
    lim = {
        f"{level}_{kind}": float(cfg[f"AGENT_{level.upper()}_{kind.upper()}"])
        for level in ("soft", "hard")
        for kind in ("context_tokens", "output_tokens", "minutes", "turns")
    }
    lim["budget_usd"] = float(cfg["AGENT_MAX_BUDGET_USD"])
    if rehearsal:  # small enough that both limits are exercised in a few turns
        lim.update(soft_turns=3, hard_turns=6, soft_minutes=3, hard_minutes=5,
                   budget_usd=min(lim["budget_usd"], 0.50))
    return lim


def repo_path(name: str) -> Path:
    return REPOS / REPO_KEYS[name][1]


# --------------------------------------------------------------------------
# ntfy: the private server on the Pi, reached over the tailnet (core's
# dns/NTFY.md). The doorbell is the Pi's job, not the runner's: every
# message here that needs the human rings it there.
# --------------------------------------------------------------------------
def ntfy_ready(cfg) -> bool:
    return bool(cfg.get("AGENT_NTFY_URL") and cfg.get("AGENT_NTFY_TOKEN"))


def ntfy_publish(cfg, topic: str, title: str, body: str, priority: int,
                 tags: list[str] | None = None, actions: list[dict] | None = None) -> None:
    msg: dict = {"topic": topic, "title": title, "message": body, "priority": priority,
                 "tags": tags or []}
    if actions:
        msg["actions"] = actions
    req = urllib.request.Request(
        cfg["AGENT_NTFY_URL"].rstrip("/") + "/", data=json.dumps(msg).encode(), method="POST",
        headers={"Authorization": f"Bearer {cfg['AGENT_NTFY_TOKEN']}",
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 (URL from config)
        resp.read()


def ntfy_poll(cfg, topics: list[str], since: str) -> list[dict]:
    """The cached messages on these topics after `since` (a message id, a
    unix time or a duration such as 1h)."""
    url = (f"{cfg['AGENT_NTFY_URL'].rstrip('/')}/{','.join(topics)}/json"
           f"?poll=1&since={urllib.parse.quote(str(since))}")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {cfg['AGENT_NTFY_TOKEN']}"})
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310
        lines = resp.read().decode().splitlines()
    events = []
    for line in lines:
        with contextlib.suppress(ValueError):
            event = json.loads(line)
            if event.get("event") == "message":
                events.append(event)
    return events


def notify(cfg, title: str, body: str, priority: int = 3, run_id: str | None = None) -> None:
    backend = cfg.get("AGENT_NOTIFY", "desktop")
    try:
        if backend == "desktop" and shutil.which("notify-send"):
            urgency = "critical" if priority >= 5 else "normal" if priority >= 3 else "low"
            subprocess.run(["notify-send", "-a", APP, "-u", urgency, title, body],
                           timeout=10, check=False)
        elif backend == "ntfy":
            actions = []
            if run_id and cfg.get("AGENT_NTFY_ACTION_TOKEN"):
                actions.append({
                    "action": "http", "label": "Stop", "method": "POST",
                    "url": f"{cfg['AGENT_NTFY_URL'].rstrip('/')}/{TOPIC_CONTROL}",
                    "body": f"stop {run_id}", "clear": True,
                    "headers": {"Authorization": f"Bearer {cfg['AGENT_NTFY_ACTION_TOKEN']}"}})
            ntfy_publish(cfg, TOPIC_AGENT, title, body, priority,
                         tags=["robot"] + ([f"run:{run_id}"] if run_id else []), actions=actions)
    except (OSError, urllib.error.URLError, subprocess.SubprocessError, KeyError) as exc:
        log(f"notify ({backend}) failed: {exc}")


def stop_requested(cfg, run_id: str, since: float) -> bool:
    if (STOP_DIR / run_id).exists():
        return True
    if not ntfy_ready(cfg):
        return False
    try:
        return any((m.get("message") or "").strip() == f"stop {run_id}"
                   for m in ntfy_poll(cfg, [TOPIC_CONTROL], str(int(since))))
    except (OSError, urllib.error.URLError):
        return False


# --------------------------------------------------------------------------
# Workspace: the agent's own read-only clones
# --------------------------------------------------------------------------
def sync_repos(cfg, quiet: bool = False) -> list[str]:
    problems = []
    for name, (key, dirname) in REPO_KEYS.items():
        url, dest = cfg.get(key, ""), REPOS / dirname
        if not url:
            problems.append(f"{key} is not set in {ENV_FILE}")
            continue
        branch = cfg["AGENT_BRANCH"]
        if (dest / ".git").exists():
            cmd = ["git", "-C", str(dest), "pull", "--ff-only", "--quiet", "origin", branch]
        else:
            cmd = ["git", "clone", "--quiet", "--branch", branch, url, str(dest)]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
        if res.returncode:
            problems.append(f"{name}: {' '.join(cmd[:3])} failed: {res.stderr.strip()[:200]}")
        elif not quiet:
            head = subprocess.run(["git", "-C", str(dest), "log", "-1", "--format=%h %s"],
                                  capture_output=True, text=True, check=False).stdout.strip()
            print(f"  {dirname}: {head}")
    for p in problems:
        log(p)
    return problems


def readiness(cfg, for_alerts: bool) -> list[str]:
    missing = []
    claude = shutil.which(cfg["AGENT_CLAUDE_BIN"]) or (
        cfg["AGENT_CLAUDE_BIN"] if Path(cfg["AGENT_CLAUDE_BIN"]).is_file() else None)
    if not claude:
        missing.append(f"Claude Code not found ({cfg['AGENT_CLAUDE_BIN']})")
    if not cfg.get("CLAUDE_CODE_OAUTH_TOKEN") and not (HOME / ".claude/.credentials.json").exists():
        missing.append("no Claude login: run `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN")
    if not SETTINGS_FILE.exists():
        missing.append("claude-settings.json not rendered: run `agentctl install`")
    for name in REPO_KEYS:
        if not (repo_path(name) / ".git").exists():
            missing.append(f"clone of {REPO_KEYS[name][1]} missing: run `agentctl sync`")
    if for_alerts:
        mon = repo_path("monitoring")
        if not (mon / ".claude/skills/investigate/SKILL.md").exists():
            missing.append("the /investigate skill is not on the branch yet (plan, Phase 2c)")
        if not (mon / "scripts/obs.py").exists():
            missing.append("scripts/obs.py is not on the branch yet (plan, Phase 2b)")
        if not cfg.get("OBS_ES_URL"):
            missing.append("OBS_ES_URL is not set")
        for key in ("OBS_KEY_FILE", "OBS_CA_FILE"):
            if not Path(cfg[key]).exists():
                missing.append(f"{key} ({cfg[key]}) does not exist")
        if cfg.get("AGENT_ALERT_SOURCE") == "ntfy" and not ntfy_ready(cfg):
            missing.append("AGENT_NTFY_URL and AGENT_NTFY_TOKEN are not set: run core's "
                           "`mise run secrets:generate` and `mise run dns:play:ntfy`, then "
                           "`mise run agent install` again with Tailscale on")
    return missing


# --------------------------------------------------------------------------
# One investigation: run Claude Code headless, meter it, stop it, hand off
# --------------------------------------------------------------------------
class Run:
    def __init__(self, cfg, *, kind, prompt_for, alert, lim):
        ensure_dirs()
        self.cfg, self.kind, self.alert, self.lim = cfg, kind, alert, lim
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        self.run_id = f"{stamp}-{uuid.uuid4().hex[:4]}"
        self.session = str(uuid.uuid4())
        self.note = OUTBOX / f"{dt.date.today():%Y-%m-%d}-{slug(alert['rule'])}-{self.run_id[-4:]}.md"
        self.prompt = prompt_for(self.note)
        self.state_file = RUNS_DIR / f"{self.run_id}.json"
        self.started = time.time()
        self.lock = threading.Lock()
        self.proc: subprocess.Popen | None = None
        self.result: dict = {}
        self.last_text = ""
        self.out_by_msg: dict[str, int] = {}
        self.main_msgs: set[str] = set()
        self.interrupted = False
        self.st = {
            "run_id": self.run_id, "session": self.session, "kind": kind,
            "alert": alert, "note": str(self.note), "limits": lim, "phase": "ok",
            "turns": 0, "output_tokens": 0, "context_tokens": 0, "context_peak": 0,
            "elapsed_s": 0, "stop_reason": "", "rate_limited": False,
        }

    # -- state and limits --------------------------------------------------
    def _phase(self) -> str:
        st, lim = self.st, self.lim
        minutes = st["elapsed_s"] / 60

        def over(level):
            return (st["context_tokens"] >= lim[f"{level}_context_tokens"]
                    or st["output_tokens"] >= lim[f"{level}_output_tokens"]
                    or minutes >= lim[f"{level}_minutes"]
                    or st["turns"] >= lim[f"{level}_turns"])
        return "hard" if over("hard") else "soft" if over("soft") else "ok"

    def _save(self) -> None:
        with self.lock:
            self.st["elapsed_s"] = int(time.time() - self.started)
            new = self._phase()
            order = {"ok": 0, "soft": 1, "hard": 2}
            if order[new] > order[self.st["phase"]]:
                self.st["phase"] = new
                log(f"{self.run_id}: {new} limit reached ({self._usage()})")
            write_json(self.state_file, self.st)

    def _usage(self) -> str:
        st = self.st
        return (f"{st['turns']} turns, {st['output_tokens']} output tokens, "
                f"context {st['context_tokens']}, {st['elapsed_s'] // 60} min")

    # -- the child process -------------------------------------------------
    def _command(self) -> list[str]:
        cfg = self.cfg
        return [
            cfg["AGENT_CLAUDE_BIN"], "-p", self.prompt,
            "--session-id", self.session,
            "--model", cfg["AGENT_MODEL"],
            "--output-format", "stream-json", "--verbose",
            "--permission-mode", "dontAsk", "--permission-prompts", "none",
            "--settings", str(SETTINGS_FILE),
            "--setting-sources", "project",
            "--strict-mcp-config",
            "--max-budget-usd", f"{self.lim['budget_usd']:.2f}",
            "--add-dir", str(repo_path("core")), str(repo_path("workloads")), str(OUTBOX),
        ]

    def _env(self) -> dict[str, str]:
        cfg, env = self.cfg, dict(os.environ)
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDECODE",
                    "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT"):
            env.pop(key, None)  # never bill an API key; never look nested
        env.update(HOMELAB_AGENT_STATE=str(self.state_file), HOMELAB_AGENT_NOTE=str(self.note),
                   HOSTCTL_SSH_CONFIG=str(SSH_DIR / "config"))
        for key in ("OBS_ES_URL", "OBS_CA_FILE", "OBS_KEY_FILE"):
            if cfg.get(key):
                env[key] = cfg[key]
        if cfg.get("CLAUDE_CODE_OAUTH_TOKEN"):
            # Its own Claude config folder: no user settings, plugins, MCP
            # servers or history of the human's are visible to the agent.
            CLAUDE_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            env["CLAUDE_CONFIG_DIR"] = str(CLAUDE_CONFIG_DIR)
            env["CLAUDE_CODE_OAUTH_TOKEN"] = cfg["CLAUDE_CODE_OAUTH_TOKEN"]
        return env

    def _interrupt(self, reason: str) -> None:
        with self.lock:
            if self.interrupted or not self.proc or self.proc.poll() is not None:
                return
            self.interrupted = True
            self.st["stop_reason"] = self.st["stop_reason"] or reason
        log(f"{self.run_id}: stopping ({reason})")
        for sig, wait in ((signal.SIGINT, 10), (signal.SIGTERM, 10), (signal.SIGKILL, 5)):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self.proc.pid, sig)
            try:
                self.proc.wait(timeout=wait)
                return
            except subprocess.TimeoutExpired:
                continue

    def _watchdog(self) -> None:
        hard_since, last_poll = None, 0.0
        while self.proc and self.proc.poll() is None:
            time.sleep(5)
            self._save()
            st = self.st
            if st["rate_limited"]:
                self._interrupt("subscription rate limit")
            elif st["elapsed_s"] / 60 >= self.lim["hard_minutes"]:
                self._interrupt("hard limit (time)")
            elif st["phase"] == "hard":
                hard_since = hard_since or time.time()
                if time.time() - hard_since > 60:  # the hook should have stopped it by now
                    self._interrupt("hard limit")
            if time.time() - last_poll >= 15:
                last_poll = time.time()
                if stop_requested(self.cfg, self.run_id, self.started):
                    self._interrupt("stopped by user")

    def _consume(self, ev: dict) -> None:
        etype = ev.get("type")
        if etype == "assistant":
            msg = ev.get("message") or {}
            mid = msg.get("id") or str(len(self.out_by_msg))
            usage = msg.get("usage") or {}
            with self.lock:
                self.out_by_msg[mid] = int(usage.get("output_tokens") or 0)
                self.st["output_tokens"] = sum(self.out_by_msg.values())
                if ev.get("parent_tool_use_id") is None:
                    self.main_msgs.add(mid)
                    self.st["turns"] = len(self.main_msgs)
                    ctx = sum(int(usage.get(k) or 0) for k in (
                        "input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))
                    if ctx:
                        self.st["context_tokens"] = ctx
                        self.st["context_peak"] = max(self.st["context_peak"], ctx)
                    text = "\n".join(c.get("text", "") for c in msg.get("content") or []
                                     if c.get("type") == "text").strip()
                    if text:
                        self.last_text = text
            self._save()
        elif etype == "system" and ev.get("subtype") == "api_retry" and ev.get("error") == "rate_limit":
            self.st["rate_limited"] = True
        elif etype == "result":
            self.result = ev

    def execute(self) -> dict:
        cfg, alert = self.cfg, self.alert
        self._save()
        title = f"{alert['rule']} on {alert.get('host') or '?'}"
        lim = self.lim
        notify(cfg, f"Investigation started: {title}",
               f"Run {self.run_id}. Limits: soft {int(lim['soft_turns'])} turns or "
               f"{int(lim['soft_minutes'])} min, hard {int(lim['hard_turns'])} turns or "
               f"{int(lim['hard_minutes'])} min. Stop: agentctl stop {self.run_id}",
               priority=3, run_id=self.run_id)
        log(f"{self.run_id}: start ({self.kind}, {title}, session {self.session})")
        with open(LOGS / f"{self.run_id}.stderr.log", "w", encoding="utf-8") as errlog:
            self.proc = subprocess.Popen(
                self._command(), cwd=repo_path("monitoring"), env=self._env(),
                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=errlog,
                text=True, start_new_session=True)
            watchdog = threading.Thread(target=self._watchdog, daemon=True)
            watchdog.start()
            assert self.proc.stdout
            with open(LOGS / f"{self.run_id}.stream.jsonl", "w", encoding="utf-8") as stream:
                for line in self.proc.stdout:
                    stream.write(line)
                    with contextlib.suppress(ValueError):
                        self._consume(json.loads(line))
            rc = self.proc.wait()
        self._save()
        return self._finish(rc, title)

    def _finish(self, rc: int, title: str) -> dict:
        st, res = self.st, self.result
        if st["stop_reason"]:
            outcome = st["stop_reason"]
        elif st["phase"] == "hard":
            outcome = "hard limit"
        elif res.get("subtype") == "success" and not res.get("is_error"):
            outcome = "completed" if st["phase"] == "ok" else "soft limit, handed off"
        else:
            outcome = f"error ({res.get('subtype') or f'exit {rc}'})"
        self._ensure_note(outcome)
        record = {
            "run_id": self.run_id, "session": self.session, "kind": self.kind,
            "machine": socket.gethostname(), "alert": self.alert,
            "start": iso(dt.datetime.fromtimestamp(self.started, dt.timezone.utc)),
            "end": iso(), "outcome": outcome, "exit": rc, "turns": st["turns"],
            "output_tokens": st["output_tokens"], "context_peak": st["context_peak"],
            "cost_usd_estimate": res.get("total_cost_usd"),
            "permission_denials": len(res.get("permission_denials") or []),
            "note": str(self.note),
        }
        with open(STATE / "runs.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        cost = record["cost_usd_estimate"]
        notify(self.cfg, f"Investigation {outcome}: {title}",
               f"{st['turns']} turns, {st['output_tokens']} output tokens"
               + (f", about {cost:.2f} USD at API prices" if isinstance(cost, (int, float)) else "")
               + f", {st['elapsed_s'] // 60} min. Note: {self.note}",
               priority=3 if outcome == "completed" else 4)
        log(f"{self.run_id}: {outcome} ({self._usage()}, denials {record['permission_denials']})")
        with contextlib.suppress(OSError):
            (STOP_DIR / self.run_id).unlink()
        return record

    def _ensure_note(self, outcome: str) -> None:
        text = self.note.read_text(encoding="utf-8") if self.note.exists() else ""
        if not text:
            a = self.alert
            text = (f"# {dt.date.today():%Y-%m-%d} {a['rule']} on {a.get('host') or '?'}\n\n"
                    f"Written by the runner: the model wrote no note.\n\n"
                    f"- alert: {a.get('id')}\n- run: {self.run_id}\n- session: {self.session}\n")
        if outcome != "completed" and "## Handoff" not in text:
            quoted = "\n".join(f"> {line}" for line in (self.last_text or "(none)").splitlines()[-30:])
            text += (f"\n## Handoff\n\nstatus: incomplete ({outcome}); written by the runner, "
                     f"not the model\nchecked: see the last model output below\n"
                     f"not checked: unknown\nnext step: resume the session and continue\n"
                     f"resume: claude --resume {self.session}\n\nLast model output:\n\n{quoted}\n")
        self.note.write_text(text, encoding="utf-8")


# --------------------------------------------------------------------------
# Alerts. Two sources (AGENT_ALERT_SOURCE):
#   ntfy  the notifier's messages on homelab-alerts, and the phone's
#         "investigate <id>" on homelab-control (the default);
#   obs   scripts/obs.py polling Elasticsearch directly (no ntfy needed).
# Either way, Elasticsearch is the source of truth: an alert is looked up
# with obs.py before a run starts. Contracts in README.md.
# --------------------------------------------------------------------------
def obs(cfg, *args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ, **{k: cfg[k] for k in ("OBS_ES_URL", "OBS_CA_FILE", "OBS_KEY_FILE")
                              if cfg.get(k)})
    return subprocess.run([sys.executable, "scripts/obs.py", *args], cwd=repo_path("monitoring"),
                          env=env, capture_output=True, text=True, timeout=60, check=False)


def normalise(alert: dict) -> dict:
    alert.setdefault("rule", "unknown")
    alert["severity"] = str(alert.get("severity") or "warning").lower()
    return alert


def fetch_alerts(cfg) -> list[dict]:
    res = obs(cfg, "alerts", "--json")
    if res.returncode:
        raise RuntimeError(f"obs.py alerts exited {res.returncode}: {res.stderr.strip()[:200]}")
    return [normalise(a) for a in json.loads(res.stdout or "[]")]


def lookup_alert(cfg, alert_id: str) -> dict | None:
    """The alert as Elasticsearch has it; None if there is no such alert."""
    res = obs(cfg, "alert", alert_id, "--json")
    if res.returncode == 1:
        return None
    if res.returncode:
        raise RuntimeError(f"obs.py alert exited {res.returncode}: {res.stderr.strip()[:200]}")
    return normalise(json.loads(res.stdout))


def tags_of(message: dict) -> dict[str, str]:
    out = {}
    for tag in message.get("tags") or []:
        key, sep, value = tag.partition(":")
        if sep:
            out[key] = value
    return out


def read_ntfy(cfg, seen: dict) -> None:
    """Move new alerts and investigate requests from ntfy into seen["pending"],
    and advance the cursor. Missed nothing while the laptop slept: the server
    keeps 72 hours."""
    pending = seen.setdefault("pending", {})
    for msg in ntfy_poll(cfg, [TOPIC_ALERTS, TOPIC_CONTROL], seen.get("ntfy_cursor") or "1h"):
        seen["ntfy_cursor"] = msg["id"]
        if msg.get("topic") == TOPIC_ALERTS:
            tags = tags_of(msg)
            alert_id = tags.get("alert", "")
            if not ALERT_ID.fullmatch(alert_id):
                continue  # e.g. "Elasticsearch unreachable": nothing to investigate
            if tags.get("state") == "fired":
                entry = pending.setdefault(alert_id, {"requested": False})
                entry.update(severity=tags.get("sev", "warning"), rule=tags.get("rule", "unknown"),
                             time=msg.get("time", time.time()))
            elif tags.get("state") == "recovered" and not pending.get(alert_id, {}).get("requested"):
                pending.pop(alert_id, None)
        elif msg.get("topic") == TOPIC_CONTROL:
            words = (msg.get("message") or "").split()
            if len(words) == 2 and words[0] == "investigate" and ALERT_ID.fullmatch(words[1]):
                entry = pending.setdefault(words[1], {"severity": "warning", "rule": "unknown",
                                                      "time": msg.get("time", time.time())})
                entry["requested"] = True
                log(f"investigation requested from the phone for {words[1]}")


def next_from_ntfy(cfg, seen: dict) -> dict | None:
    """Pick the next alert to investigate: one the human asked for first,
    then the most severe automatic one. Automatic: severity at or above
    AGENT_AUTO_SEVERITY, within the cooldown and the daily cap. A request
    from the phone skips the cooldown and the cap."""
    read_ntfy(cfg, seen)
    pending = seen["pending"]
    auto = SEVERITY.get(cfg["AGENT_AUTO_SEVERITY"], 2)
    min_sev = SEVERITY.get(cfg["AGENT_MIN_SEVERITY"], 1)
    cooldown = dt.timedelta(hours=float(cfg["AGENT_RULE_COOLDOWN_HOURS"]))
    requested, automatic = [], []
    for alert_id, p in list(pending.items()):
        sev = SEVERITY.get(p.get("severity"), 1)
        if alert_id in seen["alerts"]:
            if p.get("requested"):
                notify(cfg, "Already investigated", f"Alert {alert_id} was investigated on "
                       f"{seen['alerts'][alert_id][:16]}: see the outbox note.", priority=2)
            pending.pop(alert_id)
        elif p.get("requested"):
            requested.append(alert_id)
        elif sev < min_sev or time.time() - float(p.get("time", 0)) > 86400:
            pending.pop(alert_id)  # never investigated, or nobody asked within a day
        elif sev >= auto:
            last = seen["rules"].get(p.get("rule"))
            if not (last and now() - dt.datetime.fromisoformat(last) < cooldown):
                automatic.append(alert_id)
        # below AGENT_AUTO_SEVERITY: waits for the phone's Investigate button
    if requested:
        alert_id, asked = min(requested, key=lambda a: float(pending[a].get("time", 0))), True
    elif automatic:
        if runs_today() >= int(cfg["AGENT_MAX_RUNS_PER_DAY"]):
            log(f"daily cap reached; {len(automatic)} alert(s) wait for tomorrow")
            return None
        alert_id = max(automatic, key=lambda a: (SEVERITY.get(pending[a].get("severity"), 1),
                                                 float(pending[a].get("time", 0))))
        asked = False
    else:
        return None
    alert = lookup_alert(cfg, alert_id)  # RuntimeError (unreachable) keeps it pending
    pending.pop(alert_id)
    if alert is None:
        log(f"alert {alert_id} is not in Elasticsearch; dropped")
        return None
    if alert.get("status") != "active" and not asked:
        log(f"alert {alert_id} ({alert['rule']}) ended before it was investigated; dropped")
        seen["alerts"][alert_id] = iso()
        return None
    alert["requested"] = asked
    return alert


def next_from_obs(cfg, seen: dict) -> dict | None:
    alerts = fetch_alerts(cfg)
    min_sev = SEVERITY.get(cfg["AGENT_MIN_SEVERITY"], 1)
    cooldown = dt.timedelta(hours=float(cfg["AGENT_RULE_COOLDOWN_HOURS"]))
    candidates = []
    for a in alerts:
        if a["id"] in seen["alerts"]:
            continue
        if SEVERITY.get(a["severity"], 1) < min_sev:
            seen["alerts"][a["id"]] = iso()  # never investigated
            continue
        last = seen["rules"].get(a["rule"])
        if last and now() - dt.datetime.fromisoformat(last) < cooldown:
            continue  # stays a candidate until the cooldown ends
        candidates.append(a)
    if not candidates:
        return None
    if runs_today() >= int(cfg["AGENT_MAX_RUNS_PER_DAY"]):
        log(f"daily cap reached; {len(candidates)} alert(s) wait for tomorrow")
        return None
    return max(candidates, key=lambda a: (SEVERITY.get(a["severity"], 1), a.get("start", "")))


def runs_today() -> int:
    today, count = dt.date.today().isoformat(), 0
    with contextlib.suppress(OSError):
        for line in (STATE / "runs.jsonl").read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                r = json.loads(line)
                if r.get("kind") == "alert" and r.get("start", "")[:10] == today:
                    count += 1
    return count


def investigate_prompt(alert_id: str):
    return lambda note: f"/investigate {alert_id} note={note}"


def cmd_tick(args) -> int:
    cfg = load_config()
    with single_instance() as ok:
        if not ok:
            return 0
        missing = readiness(cfg, for_alerts=True)
        if missing:
            log("not ready: " + "; ".join(missing))
            return 0
        sync_repos(cfg, quiet=True)
        seen = read_json(STATE / "seen.json", {})
        seen.setdefault("alerts", {})
        seen.setdefault("rules", {})
        until = seen.get("rate_limited_until")
        if until and dt.datetime.fromisoformat(until) > now():
            log(f"subscription rate-limited until {until}; skipping")
            return 0
        try:
            if cfg["AGENT_ALERT_SOURCE"] == "ntfy":
                alert = next_from_ntfy(cfg, seen)
            else:
                alert = next_from_obs(cfg, seen)
        except (RuntimeError, ValueError, OSError, urllib.error.URLError,
                subprocess.SubprocessError) as exc:
            # The notifier reports an unreachable stack; ntfy keeps the queue.
            log(f"cannot read alerts: {exc}")
            alert = None
        cutoff = now() - dt.timedelta(days=30)
        seen["alerts"] = {k: v for k, v in seen["alerts"].items()
                          if dt.datetime.fromisoformat(v) > cutoff}
        write_json(STATE / "seen.json", seen)
        if not alert:
            return 0
        seen["alerts"][alert["id"]] = iso()
        seen["rules"][alert["rule"]] = iso()
        write_json(STATE / "seen.json", seen)
        record = Run(cfg, kind="alert", prompt_for=investigate_prompt(alert["id"]),
                     alert=alert, lim=limits(cfg)).execute()
        if record["outcome"] == "subscription rate limit":
            seen["rate_limited_until"] = iso(now() + dt.timedelta(hours=5))
            write_json(STATE / "seen.json", seen)
            notify(cfg, "Investigations paused", "Claude subscription limit reached; "
                   "the agent retries after the 5-hour window.", priority=4)
    return 0


def cmd_run(args) -> int:
    cfg = load_config()
    with single_instance() as ok:
        if not ok:
            return 1
        missing = readiness(cfg, for_alerts=True)
        if missing:
            print("not ready:\n  - " + "\n  - ".join(missing))
            return 1
        alert = {"id": args.alert_id, "rule": args.rule or "manual", "host": args.host,
                 "severity": "warning"}
        rec = Run(cfg, kind="alert", prompt_for=investigate_prompt(args.alert_id),
                  alert=alert, lim=limits(cfg)).execute()
        print(json.dumps(rec, indent=1))
    return 0


REHEARSAL_PROMPT = """This is a rehearsal of the homelab's unattended investigation runner. \
No alert is involved and nothing needs fixing.
1. Read README.md, then RUNBOOK.md, then TODO.md in this repository, one file per step.
2. Write {note} with a one-paragraph summary of what this repository does.
If a message says the budget for this run is reached, add a section headed "## Handoff" \
to {note} that lists the files you read and the ones you did not, then stop.
Do not run shell commands."""


def cmd_rehearse(args) -> int:
    cfg = load_config()
    with single_instance() as ok:
        if not ok:
            return 1
        missing = readiness(cfg, for_alerts=False)
        if missing:
            print("not ready:\n  - " + "\n  - ".join(missing))
            return 1
        alert = {"id": "rehearsal", "rule": "rehearsal", "host": socket.gethostname(),
                 "severity": "info"}
        rec = Run(cfg, kind="rehearsal", prompt_for=lambda n: REHEARSAL_PROMPT.format(note=n),
                  alert=alert, lim=limits(cfg, rehearsal=True)).execute()
        print(json.dumps(rec, indent=1))
        note = Path(rec["note"])
        if note.exists():
            print(f"\n--- {note} ---\n{note.read_text(encoding='utf-8')}")
    return 0


def cmd_stop(args) -> int:
    STOP_DIR.mkdir(parents=True, exist_ok=True)
    (STOP_DIR / args.run_id).touch()
    print(f"stop requested for {args.run_id}; the runner acts within 5 seconds")
    return 0


# --------------------------------------------------------------------------
# Install, status, migration
# --------------------------------------------------------------------------
def https_remote(url: str) -> str:
    m = re.match(r"git@github\.com:(.+)$", url)
    return f"https://github.com/{m.group(1)}" if m else url


def derive_values(source: Path) -> dict[str, str]:
    """Values an install can work out from the checkout it runs from."""
    out = {}
    for key, dirname in REPO_KEYS.values():
        repo = source.parent / dirname
        res = subprocess.run(["git", "-C", str(repo), "remote", "get-url", "origin"],
                             capture_output=True, text=True, check=False)
        if res.returncode == 0:
            out[key] = https_remote(res.stdout.strip())
    inv = source / "ansible/inventory/monitoring.yml"
    with contextlib.suppress(OSError):
        m = re.search(r"ansible_host:\s*([0-9.]+)", inv.read_text(encoding="utf-8"))
        if m:
            out["OBS_ES_URL"] = f"https://{m.group(1)}:9200"
    # The private ntfy (core's dns/NTFY.md): its address as this machine's
    # Tailscale knows the Pi, and the runner's token and the token the Stop
    # button sends, from core's dns/secrets.yaml.
    url = ntfy_url_from_tailscale()
    if url:
        out["AGENT_NTFY_URL"] = url
    secrets = source.parent / REPO_KEYS["core"][1] / "dns/secrets.yaml"
    for key, name in NTFY_SECRETS:
        value = sops_value(secrets, name)
        if value:
            out[key] = value
    return out


def ntfy_url_from_tailscale() -> str:
    """https://<the Pi's tailnet name>:8443, or "" (with the reason) when this
    machine's Tailscale is off or does not see the Pi."""
    try:
        res = subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                             text=True, check=False, timeout=15)
        peers = (json.loads(res.stdout or "{}").get("Peer") or {}).values()
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        print(f"ntfy address: cannot read `tailscale status` ({e})", file=sys.stderr)
        return ""
    for peer in peers:
        if peer.get("HostName") == NTFY_TAILNET_HOST and peer.get("DNSName"):
            return f"https://{peer['DNSName'].rstrip('.')}:{NTFY_HTTPS_PORT}"
    print(f"ntfy address: {NTFY_TAILNET_HOST} is not among this machine's tailnet peers "
          "(Tailscale off here, or core's dns:play:ntfy not run yet)", file=sys.stderr)
    return ""


def sops_value(path: Path, key: str) -> str:
    """One value of a sops file, decrypted with your age key into this process
    only; never printed. "" (with the reason) when it cannot be read."""
    if not path.exists():
        print(f"{key}: {path} does not exist", file=sys.stderr)
        return ""
    try:
        res = subprocess.run(["sops", "--decrypt", "--extract", f'["{key}"]', str(path)],
                             capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"{key}: cannot run sops ({e})", file=sys.stderr)
        return ""
    if res.returncode != 0:
        reason = (res.stderr.strip().splitlines() or [f"exit {res.returncode}"])[-1]
        print(f"{key}: not read from {path} ({reason}); core's `mise run "
              "secrets:generate` creates it", file=sys.stderr)
        return ""
    value = res.stdout.strip()
    return "" if value == "CHANGE_ME" else value


def ensure_ssh_keys() -> None:
    """The agent's two key pairs, made once. Their public halves are what
    colac.homelab.agent_access authorises on each host; the private halves
    never leave this folder (export/import moves them with the config)."""
    SSH_DIR.mkdir(parents=True, exist_ok=True)
    SSH_DIR.chmod(0o700)
    for tier in ("read", "act"):
        key = SSH_DIR / f"{tier}_ed25519"
        if key.exists():
            continue
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key),
                        "-C", f"homelab-agent-{tier}@{socket.gethostname()}"], check=True)
        print(f"created the agent's {tier} key: {key}.pub")


def update_env_file(values: dict[str, str]) -> list[str]:
    """Set these keys in agent.env, keeping every other line. Returns the
    names of the keys that changed (never their values)."""
    text = ENV_FILE.read_text(encoding="utf-8")
    current = parse_env_file(ENV_FILE)
    changed = []
    for key, value in values.items():
        if current.get(key) == value:
            continue
        pattern = re.compile(rf"^{re.escape(key)}=.*$", re.M)
        line = f"{key}={value}"
        if pattern.search(text):
            text = pattern.sub(lambda _m, line=line: line, text, count=1)
        else:
            text = text.rstrip("\n") + f"\n{line}\n"
        changed.append(key)
    if changed:
        ENV_FILE.write_text(text, encoding="utf-8")
    return changed


def render_settings() -> None:
    template = (HERE / "claude-settings.json.in").read_text(encoding="utf-8")
    hook = f"{python_for_units()} {BIN / 'budget_hook.py'}"
    text = template.replace("@HOOK_COMMAND@", hook).replace("@OUTBOX@", str(OUTBOX).lstrip("/"))
    json.loads(text)  # refuse to write invalid JSON
    SETTINGS_FILE.write_text(text, encoding="utf-8")


def python_for_units() -> str:
    return shutil.which("python3", path="/usr/bin:/bin:/usr/local/bin") or sys.executable


def write_units() -> None:
    UNIT_DIR.mkdir(parents=True, exist_ok=True)
    py = python_for_units()
    (UNIT_DIR / f"{APP}.service").write_text(f"""# Generated by agentctl install; re-run it to change this file.
[Unit]
Description=homelab-agent: investigate new homelab alerts with Claude Code
Documentation=file://{BIN / 'README.md'}
After=network-online.target

[Service]
Type=oneshot
ExecStart={py} {BIN / 'agentctl.py'} tick
Nice=10
IOSchedulingClass=idle
MemoryMax=2G
TimeoutStartSec=30min
KillMode=mixed
""", encoding="utf-8")
    (UNIT_DIR / f"{APP}.timer").write_text(f"""# Generated by agentctl install; re-run it to change this file.
[Unit]
Description=homelab-agent: look for new alerts every 5 minutes

[Timer]
OnBootSec=5min
OnUnitInactiveSec=5min
RandomizedDelaySec=30s

[Install]
WantedBy=timers.target
""", encoding="utf-8")
    systemctl("daemon-reload")


def systemctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True, check=check)


def cmd_install(args) -> int:
    source = HERE.parent
    ensure_dirs()
    derived = derive_values(source)
    if not ENV_FILE.exists():
        old = os.umask(0o077)
        try:
            shutil.copyfile(HERE / "agent.env.example", ENV_FILE)
        finally:
            os.umask(old)
        print(f"created {ENV_FILE} (from agent.env.example)")
    ENV_FILE.chmod(0o600)
    before = parse_env_file(ENV_FILE)
    # Machine-derived values follow their source (a rotated token, a new
    # address); what a human chose is never touched.
    changed = update_env_file(derived)
    if (not (before.get("AGENT_NTFY_URL") and before.get("AGENT_NTFY_TOKEN"))
            and derived.get("AGENT_NTFY_URL") and derived.get("AGENT_NTFY_TOKEN")
            and before.get("AGENT_NOTIFY", "desktop") == "desktop"):
        changed += update_env_file({"AGENT_NOTIFY": "ntfy"})  # ntfy just became available
    print(f"{ENV_FILE}: " + (f"set {', '.join(changed)}" if changed else "unchanged"))
    for src, dest, mode in ((source / "ansible/.certs/ca.crt", CONFIG / "ca.crt", 0o644),
                            (source / "ansible/.secrets-cache/agent_readonly_api_key.txt",
                             CONFIG / "es-readonly.key", 0o600)):
        if src.exists() and (not dest.exists() or src.read_bytes() != dest.read_bytes()):
            shutil.copyfile(src, dest)
            dest.chmod(mode)
            print(f"copied {src.name} -> {dest}")
    ensure_ssh_keys()
    for name in ("agentctl.py", "budget_hook.py", "README.md"):
        shutil.copyfile(HERE / name, BIN / name)
    (BIN / "agentctl.py").chmod(0o755)
    render_settings()
    print(f"installed the program in {BIN} and rendered {SETTINGS_FILE}")
    cfg = load_config()
    print("syncing the agent's clones:")
    sync_repos(cfg)
    write_units()
    print(f"wrote {UNIT_DIR / (APP + '.service')} and .timer")
    if args.enable:
        cmd_enable(args)
    print()
    return cmd_status(args)


def cmd_enable(args) -> int:
    res = systemctl("enable", "--now", f"{APP}.timer")
    print(res.stdout or res.stderr or f"{APP}.timer enabled")
    return res.returncode


def cmd_disable(args) -> int:
    res = systemctl("disable", "--now", f"{APP}.timer")
    print(res.stdout or res.stderr or f"{APP}.timer disabled")
    return res.returncode


def cmd_uninstall(args) -> int:
    cmd_disable(args)
    for unit in (f"{APP}.service", f"{APP}.timer"):
        with contextlib.suppress(FileNotFoundError):
            (UNIT_DIR / unit).unlink()
    systemctl("daemon-reload")
    print("Removed the systemd units. Kept, for a reinstall or an export:")
    for d in (CONFIG, DATA, STATE):
        print(f"  {d}")
    return 0


def cmd_status(args) -> int:
    cfg = load_config()
    print(f"config  {CONFIG}\ndata    {DATA}\nstate   {STATE}")
    claude = shutil.which(cfg["AGENT_CLAUDE_BIN"])
    version = subprocess.run([claude, "--version"], capture_output=True, text=True,
                             check=False).stdout.strip() if claude else "not found"
    auth = ("setup-token (own config folder)" if cfg.get("CLAUDE_CODE_OAUTH_TOKEN")
            else "the user's own Claude login")
    print(f"claude  {version}; auth: {auth}; model {cfg['AGENT_MODEL']}")
    print(f"notify  {cfg['AGENT_NOTIFY']}; alerts from {cfg['AGENT_ALERT_SOURCE']}"
          f" (ntfy {'configured' if ntfy_ready(cfg) else 'not configured'}); "
          f"automatic from {cfg['AGENT_AUTO_SEVERITY']}, the rest on the phone's Investigate button")
    keys = [t for t in ("read", "act") if (SSH_DIR / f"{t}_ed25519").exists()]
    hosts = []
    with contextlib.suppress(OSError):
        hosts = [line.split()[1] for line in (SSH_DIR / "config").read_text().splitlines()
                 if line.startswith("Host ") and not line.split()[1].endswith("-act")]
    print(f"hosts   keys: {', '.join(keys) or 'none (run install)'}; reachable through "
          f"colac.homelab.agent_access: {', '.join(hosts) or 'none yet (run the agent-access plays)'}")
    enabled = systemctl("is-enabled", f"{APP}.timer").stdout.strip() or "not installed"
    nxt = systemctl("show", f"{APP}.timer", "-p", "NextElapseUSecRealtime", "--value").stdout.strip()
    print(f"timer   {enabled}" + (f", next {nxt}" if nxt and enabled == "enabled" else ""))
    for label, alerts in (("rehearsal", False), ("alerts", True)):
        missing = readiness(cfg, for_alerts=alerts)
        print(f"ready for {label}: " + ("yes" if not missing else "no"))
        for m in missing:
            print(f"  - {m}")
    print(f"runs today: {runs_today()} of {cfg['AGENT_MAX_RUNS_PER_DAY']}")
    with contextlib.suppress(OSError):
        lines = (STATE / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-5:]
        if lines:
            print("last runs:")
        for line in lines:
            r = json.loads(line)
            print(f"  {r['start'][:16]}  {r['kind']:9}  {r['alert'].get('rule', '?'):20}  "
                  f"{r['outcome']:24}  {r['turns']} turns  {r['output_tokens']} out")
    return 0


def cmd_sync(args) -> int:
    return 1 if sync_repos(load_config()) else 0


def cmd_export(args) -> int:
    dest = Path(args.file).expanduser()
    old = os.umask(0o077)
    try:
        with tarfile.open(dest, "w:gz") as tar:
            tar.add(CONFIG, arcname="config")
            for name in ("runs.jsonl", "seen.json", "incidents"):
                if (STATE / name).exists():
                    tar.add(STATE / name, arcname=f"state/{name}")
    finally:
        os.umask(old)
    dest.chmod(0o600)
    print(f"wrote {dest}: it holds the agent's credentials. Move it, import it, then delete it.")
    return 0


def cmd_import(args) -> int:
    src = Path(args.file).expanduser()
    if ENV_FILE.exists() and not args.force:
        print(f"{ENV_FILE} exists; use --force to replace this machine's config")
        return 1
    ensure_dirs()
    with tarfile.open(src, "r:gz") as tar:
        for member in tar.getmembers():
            if member.name.startswith(("/", "..")) or ".." in Path(member.name).parts:
                raise SystemExit(f"refusing unsafe path in archive: {member.name}")
            top, _, rest = member.name.partition("/")
            base = {"config": CONFIG, "state": STATE}.get(top)
            if base is None or not rest:
                continue
            target = base / rest
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tar.extractfile(member)
                assert extracted
                target.write_bytes(extracted.read())
                target.chmod(0o600 if top == "config" else 0o644)
    ENV_FILE.chmod(0o600)
    print(f"imported into {CONFIG} and {STATE}. Now run: agentctl install [--enable]")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="agentctl", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("install", help="install or update on this machine (idempotent)")
    s.add_argument("--enable", action="store_true", help="also start the 5-minute timer")
    s.set_defaults(func=cmd_install)
    sub.add_parser("enable", help="start the timer").set_defaults(func=cmd_enable)
    sub.add_parser("disable", help="stop the timer").set_defaults(func=cmd_disable)
    sub.add_parser("uninstall", help="remove the timer; keep config and state").set_defaults(func=cmd_uninstall)
    sub.add_parser("status", help="readiness, timer and recent runs").set_defaults(func=cmd_status)
    sub.add_parser("sync", help="update the agent's clones").set_defaults(func=cmd_sync)
    sub.add_parser("tick", help="what the timer runs: investigate one new alert").set_defaults(func=cmd_tick)
    s = sub.add_parser("run", help="investigate one alert now, bypassing the gates")
    s.add_argument("alert_id")
    s.add_argument("--rule")
    s.add_argument("--host")
    s.set_defaults(func=cmd_run)
    sub.add_parser("rehearse", help="a short harmless run that exercises every limit").set_defaults(func=cmd_rehearse)
    s = sub.add_parser("stop", help="stop a running investigation")
    s.add_argument("run_id")
    s.set_defaults(func=cmd_stop)
    s = sub.add_parser("export", help="pack config and history for another machine")
    s.add_argument("file")
    s.set_defaults(func=cmd_export)
    s = sub.add_parser("import", help="unpack an export on this machine")
    s.add_argument("file")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_import)
    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
