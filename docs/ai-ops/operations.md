# AI-assisted operations: day to day

How to use and look after the alerting path, the investigations and the AI
account. What it is: [architecture.md](architecture.md); first deployment:
[deployment.md](deployment.md); the runner's own manual:
[agent/README.md](../../agent/README.md).

## On the phone

| You see | It means | Do |
|---|---|---|
| Doorbell "Homelab needs you. Open Tailscale." (ntfy.sh) | A private message at priority 3 or more; 5 is critical | Switch Proton → Tailscale; the private messages arrive |
| `CRITICAL: <rule> on <host>` | An alert fired; critical ones are investigated automatically | Read it; wait for "Investigation completed", or act |
| `WARNING: <rule> on <host>` | An alert fired; not investigated unless you ask | **Investigate** asks Claude (within a day) |
| `Recovered: …` | The alert ended | Nothing |
| `Investigation started: …` | Claude is working, with limits | **Stop** ends it within seconds |
| `Investigation completed` / `soft limit, handed off` / `hard limit` | The note is ready, complete or with a Handoff | Read the note on the laptop |
| `CRITICAL: Elasticsearch unreachable` | The notifier cannot read alerts: nothing else can fire | Check the monitoring VM |

Silence is also a signal: healthchecks.io emails when the notifier stops
pinging (the Pi, its uplink, the notifier or Elasticsearch is down).

## Investigations

- **Automatic:** the runner on the laptop (timer every 5 minutes) takes
  critical alerts and every Investigate press. `mise run agent status`
  shows readiness, the timer and the last runs; `mise run agent stop <run-id>`
  stops one from the laptop.
- **By hand:** open Claude Code in the monitoring repo and type
  `/investigate <alert-id>` (or just `/investigate`). Same procedure, same
  read-only tools, the note goes to `docs/incidents/`.
- **Notes:** the runner writes to `~/.local/state/homelab-agent/incidents/`.
  Copy the ones worth keeping to `docs/incidents/` and fill in the
  **Verdict** (accepted, modified or rejected; the actual cause; what you
  did; time to mitigate). Verdicts are what later investigations learn from
  and what gates L2.

## Looking at a host as the AI account

```bash
mise run hostctl --hosts
mise run hostctl <host> help                      # verbs, and this host's policy
mise run hostctl pihole-pi journal pihole-FTL --since 2h
mise run hostctl monitoring-vm docker-logs kibana --since 30m
mise run hostctl nextcloud-vm actions             # mitigations done, cooldowns
```

This is also how Claude sessions reach hosts: `ssh`, `scp`, `rsync`,
`ansible` and plays are denied to Claude in every repo's settings. Your
deploy key and `mise run play` remain yours.

## Mitigation

Today the act tier is off on every host: the AI proposes, you act. When L2
is enabled (architecture.md), a proposal arrives with Approve and Reject
buttons; approving runs it once. Either way the hosts enforce:

- only the listed targets (`agent_access_restart_units`,
  `agent_access_restart_containers`, `agent_access_free_disk` in each
  repo's inventory);
- one action per target per 6 hours, three per host per day. A refusal
  saying "escalate to the human" is the design working: a second restart
  that soon means the cause is elsewhere;
- never data: no volumes, databases, snapshots or rollbacks.

To change what may be restarted on a host, edit those lists and re-run that
repo's agent-access play.

## Health checks

| What | Where |
|---|---|
| Rules | Kibana → Stack Management → Rules (tag `managed-by:ansible`); `mise run obs alerts` |
| Notifier | Pi: `journalctl -u homelab-notifier`; healthchecks.io |
| ntfy, doorbell | Pi: `journalctl -u ntfy`, `journalctl -u ntfy-doorbell` (says why each message rang or not) |
| Runner | `mise run agent status`; `~/.local/state/homelab-agent/logs/` |
| AI account | `mise run hostctl <host> help`; the hosts' system logs in Kibana, `homelab-agent-ctl` |

The test alert proves the whole path at any time:
`mise run play playbooks/60-alerting.yml -e kibana_alerting_test=present`,
then `=absent`.

## Rotating credentials

| Credential | Where it lives | Rotate |
|---|---|---|
| ntfy phone password, tokens, doorbell topic | core `dns/secrets.yaml` (`ntfy_*`) | `mise run secrets:generate <key>` (core), commit, `mise run dns:play:ntfy`, then `mise run agent install` here and the phone's settings ([dns/NTFY.md](https://github.com/colac/homelab-proxmox/blob/main/dns/NTFY.md#rotate-a-credential)) |
| Elasticsearch keys (`notifier`, `agent-readonly`) | `ansible/.secrets-cache/` | Delete the file, `60-alerting.yml`, then `65-notifier.yml` or `mise run agent install`; invalidate the old key in Kibana → API keys |
| The agent's SSH keys | `~/.config/homelab-agent/ssh/` | Delete `read_ed25519*` (or `act_…`), `mise run agent install`, re-run the four agent-access plays |
| Proxmox tokens (expire after a year) | the MCP client; `agent.env` | On the node: `pveum user token remove homelab-agent@pve <token>`, re-run `configure.sh` |
| healthchecks.io URL | `secrets.yaml` | `mise run secrets:edit`, `65-notifier.yml` |
| Claude login | the laptop's `claude` login | `claude` (or `setup-token` on a headless machine) |

## Moving the runner to another machine

[agent/README.md § Move it to another machine](../../agent/README.md#move-it-to-another-machine).
The SSH keys travel in the export; the hosts' `from=` allows the whole LAN,
so the new machine works without re-running the plays.

## Costs

Investigations use the Claude Pro plan's limits (5-hour and weekly, shared
with your own use); nothing is billed per token, and with usage credits off
nothing can be. The runner's caps (3 automatic runs a day, limits per run)
keep it to a few points of a window per run.
