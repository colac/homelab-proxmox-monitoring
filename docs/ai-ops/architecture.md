# AI-assisted operations: architecture

How alerts reach the human and an AI agent, what the agent may touch, and
why. Deploying it: [deployment.md](deployment.md). Living with it:
[operations.md](operations.md). Last reviewed 2026-11-20.

## Goal and levels

Google's maturity model for AI in operations
([AI engineering for reliable operations](https://sre.google/resources/practices-and-processes/ai-engineering-reliable-operations/)):

| Level | Monitor | Investigate | Approve | Actuate | Here |
|---|---|---|---|---|---|
| L0 Manual | human | human | human | human | before 2026-11 |
| **L1 Assisted** | automation | automation | human | human | being deployed |
| **L2 Partial** | automation | automation | human | automation | designed; gated (below) |

L3 (no human approval) is out of scope.

## The flow

```text
Kibana rules (60-alerting.yml) ──▶ .alerts-stack.alerts-default
                                        │ read-only key, every minute
                                        ▼
                     notifier (Raspberry Pi) ──▶ healthchecks.io ping (dead-man's switch)
                                        │
                                        ▼
            private ntfy (Raspberry Pi, tailnet only, HTTPS on :8443)
        homelab-alerts ─┬─▶ phone, when on Tailscale (buttons: Kibana, Investigate)
                        ├─▶ doorbell service ──▶ ntfy.sh topic: "Open Tailscale." (no content)
                        └─▶ runner (laptop) ── critical, or the Investigate button
                                 │
                                 ▼
                 claude -p "/investigate <id>"  (limits, Stop button, Handoff)
                    reads: obs.py (Elasticsearch, read-only key)
                           hostctl.py (hosts, AI account, read tier)
                           the three repos' history (own clones)
                    writes: one incident note in the runner's outbox
```

## Components

| Component | Runs on | Repo, path | Does |
|---|---|---|---|
| Alert rules | Kibana | monitoring `roles/kibana_alerting` | Eight live ES\|QL rules (three more parked until TrueNAS sends their data), validated against live data before any change; a test rule on demand |
| Notifier | Pi, systemd timer | monitoring `roles/alert_notifier` | Alerts-as-data → private ntfy, once per change of state; "Elasticsearch unreachable"; healthchecks.io ping |
| Private ntfy | Pi | core `dns/` (role `ntfy`) | Deny-all access rules, five users, 72 h cache, loopback only |
| Tailscale serve | Pi | core `dns/` (role `tailscale`) | HTTPS to the tailnet only; never Funnel; `--accept-dns=false` |
| Doorbell | Pi | core `dns/` (role `ntfy_doorbell`) | Fixed text to ntfy.sh at priority ≥ 3; throttled; quiet while the phone is on the tailnet, except priority 5 |
| Runner | laptop, systemd user timer | monitoring `agent/` | Reads ntfy, picks an alert, runs Claude Code headless under limits, notifies start and end |
| `/investigate` | Claude Code | monitoring `.claude/skills/investigate/` | The procedure: evidence, one hypothesis, a proposed mitigation, the note |
| `obs.py` | laptop | monitoring `scripts/` | Read-only telemetry: alerts, ES\|QL, health |
| `hostctl.py` | laptop | monitoring `scripts/` | A host's diagnostics, as the AI account, read key only |
| AI account on hosts | every Linux host | core `colac.homelab.agent_access` | The forced-command account below |

## Identities and permissions

The agent never uses a human's credentials. Each system gives it its own
identity, with the least it needs; the identity's limits, not the model's
instructions, are the guarantee.

| System | Identity | Can | Cannot |
|---|---|---|---|
| Elasticsearch | API key `homelab-agent-readonly` (laptop) | Read `metrics-*`, `logs-*`, alerts; cluster `monitor` | Write, read other indices, manage anything |
| Elasticsearch | API key `homelab-notifier` (Pi) | Read the alerts indices | Anything else |
| Linux hosts (both VMs, both Pi-holes) | `homelab-agent`, two SSH keys | **Read key**: fixed diagnostic verbs (`failed`, `journal`, `status`, `docker-logs`, `df`, `du` on listed paths, …). **Act key** (off until L2): restart a listed unit or container, free disk (journal, apt cache, dangling images) | Open a shell, transfer files, read files other than listed logs, `docker exec`, see container environments, install packages, delete data or volumes, act on an unlisted target, repeat an action within its cooldown |
| Proxmox | `homelab-agent@pve`, tokens `mcp`, `runner`, `power` (privilege separation, expire after a year) | Read nodes, VMs, storage and the node's journal; `power` only: start/shutdown/reboot the VMs named in `AGENT_POWER_VMS` | Snapshots, rollback, backups, allocation, the node itself, TrueNAS's VM |
| TrueNAS | none (decided 2026-11-20) | — | Everything: it holds the data. Investigations use its metrics in Elasticsearch |
| ntfy | `runner` token; `actions` token in buttons | Read alerts and control, write investigation updates; buttons write control only | Read other topics, administer |
| GitHub | none | The runner's clones are anonymous https | Push, read private repos |
| Claude Code (laptop) | your login (Pro plan); its settings | What each settings file allows | `ssh`, `scp`, `rsync`, `ansible`, reading `~/.ssh` or the agent's keys, any play or apply |

### The host account in detail

The pattern is Red Hat's for AI troubleshooting on RHEL (the MCP server for
RHEL, `linux-mcp-server`): a dedicated non-root account, key-only SSH with
host-key checking, a fixed set of pre-vetted commands rather than a shell,
logs through the `adm` and `systemd-journal` groups, and credentials
redacted from output. This design goes one step further than Red Hat's
read-only mode by making it impossible to bypass:

- `authorized_keys` is root-owned and each key carries `restrict`,
  `from="192.168.1.0/24"` and `command="homelab-agent-ctl --tier read|act"`.
  Whatever the client asks for, sshd runs only the dispatcher.
- The dispatcher parses the request with `shlex` (never a shell), checks
  each argument against a pattern or the policy's list, runs a fixed
  command line, redacts the output, and logs every call to syslog
  (`homelab-agent-ctl`), which the Elastic Agent ships to Kibana.
- One sudo rule: the dispatcher itself, which re-validates as root.
- Mitigations need the act key (the runner's wrapper holds it, never the
  model) and `agent_access_act_enabled` on that host. The host enforces a
  cooldown per target (6 h) and a daily cap (3): a second restart that
  soon means a bigger problem, and the dispatcher answers "escalate to the
  human".

Red Hat's own mitigation mode ("guarded command execution", experimental,
2026-08) lets a model write scripts, checked by a second "gatekeeper" model,
with human approval for changes. Not used here: a fixed catalogue with a
host-enforced allowlist is narrower and does not depend on a model's
judgement.

### Guardrails, by risk

| Risk | Guardrail |
|---|---|
| Crashing a system | Read tier changes nothing. Act tier: listed targets only, host-enforced cooldown and daily cap, one mitigation per alert, never the Proxmox node or TrueNAS. Single-node Elasticsearch and the AIO database are not on any restart list |
| Deleting data | No verb deletes anything but the journal's old files, the apt cache, dangling images and build cache. No volumes, no `image prune -a`, no snapshot rollback, no Proxmox snapshot or backup rights |
| Leaking secrets | No file reads beyond listed logs; `docker-state` shows State, never the environment; output redaction; Claude settings deny secrets files, `~/.ssh`, the agent's keys, `env`; repos' gitleaks and sops pre-commit hooks; the runner's clones have no push credentials |
| Compromised packages | No install verb anywhere; the runner, hook, notifier, doorbell, dispatcher, `obs.py` and `hostctl.py` use Python's standard library only; ntfy pinned by version and sha256; Claude settings deny `pip`, `npm`, `npx`, `uv`, `apt`, `curl`, `wget` |
| Runaway agent | Soft and hard limits per run, the Stop button, 3 automatic runs a day, a 6 h cooldown per rule, the subscription's own limit |
| Prompt injection from logs or alerts | Alert ids are pattern-checked and looked up in Elasticsearch before they reach a prompt; ntfy message text never becomes an instruction; the identities above bound what any injected instruction could do |

## Notifications

The phone normally runs another VPN (Proton), and Android allows one VPN at
a time, so it is usually off the tailnet. Hence two channels:

- **A doorbell on ntfy.sh** with a fixed text and a priority, nothing else:
  it arrives through Firebase while Proton is on. Anyone who learns the
  32-character topic can ring it; the cost is a wasted VPN switch.
- **The details on the private ntfy**, reachable only from the tailnet, with
  the buttons. The server keeps 72 hours, so nothing is lost while
  Tailscale is off.

The private server runs on the Pi because it is the only hardware that does
not share a failure with the Proxmox node. Rejected: Funnel or a Cloudflare
tunnel (they put the control topic on the internet), Telegram (alert text
through a third party; kept as the fallback), Pushover (not free).

## The runner

- **On the laptop**, not the Pi: Claude Code needs 4 GB and the Pi 3 B+ has
  1 GB. Not a cloud routine: it cannot reach the LAN.
- **Billing:** the laptop's Claude login (Pro plan). Headless `claude -p`
  draws from the plan's 5-hour and weekly limits, shared with interactive
  use; it is not billed per token. The USD figure Claude Code reports is a
  list-price estimate.
- **Limits:** soft (context 100k, output 15k, 8 min, 25 turns) asks the
  model for a Handoff; hard (150k, 25k, 15 min, 40 turns) stops it and the
  runner writes the Handoff. Details: [agent/README.md](../../agent/README.md).
- **Portable:** three folders of its own; `export`/`import` moves it,
  SSH keys included.

## Mitigation (L2), when it is enabled

The model never actuates. It ends its note with
`mitigation: <host> <verb> <target>`. The runner, which is ordinary code:

1. drops anything outside the catalogue (the act verbs, or a Proxmox
   reboot of a VM in `AGENT_POWER_VMS`);
2. publishes it with **Approve** and **Reject** buttons and a one-time nonce;
3. on approval within 30 minutes, runs it once with the act key (or the
   `power` token), re-runs the alert's query, and records command, approval,
   output and result in the note.

Not built yet. The gate, from Google's model: a mitigation joins the
catalogue only after three incident notes in which the agent proposed it
and the human's verdict was "accepted". Until then every host has
`agent_access_act_enabled: false` and the act key is not authorised.

## Decisions

| # | Decision | When |
|---|---|---|
| D1 | ntfy in two parts: content-free doorbell on ntfy.sh, details on a private server; healthchecks.io dead-man's switch | 2026-11-17, after a trial with the phone |
| D2 | The private ntfy on the Pi, native package, tailnet only via `tailscale serve`; credentials generated, never typed, kept encrypted in core's `dns/secrets.yaml` (until 2026-11-21: a plaintext cache) | 2026-11-15; built 2026-11-19; credentials into sops 2026-11-21 |
| D3 | The Pi as the independent ops host: DNS, ntfy, doorbell, notifier; later a second Tailscale subnet router | 2026-11-15 |
| D4 | The Pi built from cloud-init files on its boot partition, then Ansible | 2026-11-18 |
| D5 | Unattended investigations allowed, behind the runner's limits, notifications and Handoff; on the laptop | 2026-11-15; built 2026-11-18 |
| D6 | One AI identity per system, Red Hat's pattern on hosts, read and act tiers, TrueNAS excluded | 2026-11-20 |
| D7 | Alerts reach the runner through ntfy (the same messages as the phone); Elasticsearch stays the source of truth | 2026-11-19 |

Still open: the second subnet router on the Pi (Pi-hole's listening mode
must accept tailnet clients first), and the L2 approval flow.

## Sources

- Google SRE, *AI engineering for reliable operations* (maturity levels).
- Red Hat: RHEL 10 docs, "Using the MCP server for RHEL"; blog posts
  "Smarter troubleshooting with the new MCP server for RHEL" (2026-01-08)
  and "Dynamic troubleshooting with guarded command execution" (2026-08-03);
  `github.com/rhel-lightspeed/linux-mcp-server` docs (`security.md`,
  `ssh.md`, `redaction.md`, `guarded-command-execution.md`); RHEL "Managing
  sudo access" (drop-ins, no negative rules).
- OpenSSH `sshd(8)`, AUTHORIZED_KEYS FILE FORMAT (`restrict`, `command=`,
  `from=`).
- Proxmox VE wiki, User Management (roles, privileges, token privilege
  separation and expiry).
- ntfy docs (`docs.ntfy.sh/config/`: access control, provisioned users and
  tokens, cache); Tailscale docs (`tailscale serve`, Funnel, subnet router
  high availability).
- Claude Code docs (headless, hooks, settings, `setup-token`); Anthropic
  support, "Use the Claude Agent SDK with your Claude plan" (2026-10-07).
