# AI-assisted operations: deployment

The steps, in order, to deploy what [architecture.md](architecture.md)
describes. Each step names the repo to run it from and how to check it
worked; tick the boxes as you go. Every play checks that the one before it
ran, so a step done out of order stops with the command to run first.

Status on 2026-11-20: the code is written and tested offline (fake servers,
lint); nothing below has run yet. Repos: core is `homelab-proxmox`,
monitoring is `homelab-proxmox-monitoring`, workloads is
`homelab-proxmox-workloads`, all under `~/git-repos/`.

## 0. Before you start

- [ ] Commit both repos' changes on branches (Claude can do it when you
  ask). The plays below run from your checkouts, so they work before the
  merge; steps 6 and 7 need it merged.
- [ ] On the laptop: `sudo tailscale serve --https=8443 off` (the old trial).
- [ ] In the phone's ntfy app: remove the trial server's subscriptions and
  user.

## 1. The private ntfy on the Pi (core)

```bash
cd ~/git-repos/homelab-proxmox
mise run dns:inventory                  # pihole-pi under both pihole and ntfy
mise run dns:play:ntfy --check --diff
mise run dns:play:ntfy
```

- [ ] The play stops once, asking you to log the Pi in to the tailnet:
  `ssh <user>@192.168.1.53 sudo tailscale up --hostname=pihole-pi --accept-dns=false`,
  open the URL it prints, then in the Tailscale admin console disable key
  expiry for `pihole-pi`. Re-run the play.
- [ ] If it stops again about HTTPS: admin console → DNS → enable MagicDNS
  and "HTTPS Certificates". Re-run.
- [ ] Set up the phone: [core's dns/NTFY.md](https://github.com/colac/homelab-proxmox/blob/main/dns/NTFY.md#set-up-the-phone-android)
  (doorbell topic, the `phone` user, two subscriptions). The values are in
  `dns/ansible/.secrets-cache/`: `ntfy-doorbell-topic`, `ntfy-base-url`,
  `ntfy-phone.password`.
- [ ] **Check:** the test `curl` in that runbook reaches the phone; with the
  phone on Proton, the doorbell rings within seconds.

## 2. Alerts to the phone (monitoring)

```bash
cd ~/git-repos/homelab-proxmox-monitoring
mise run play playbooks/60-alerting.yml --check
```

- [ ] The check runs every rule's query against the live data. Field names
  come from the integrations' documentation, so a rule may fail here: send
  the output to Claude to fix. It also prints how many rows each query
  returns now; any non-zero rule fires as soon as it exists (`host-silent`
  for a host silent in the last 7 days, for example).
- [ ] `mise run play playbooks/60-alerting.yml`. **Check:** Kibana → Stack
  Management → Rules shows eleven rules tagged `managed-by:ansible`; a
  second run reports every rule "unchanged".
- [ ] Optional, recommended: a free check on healthchecks.io (period 1 min,
  grace 10 min), its ping URL as `healthchecks_ping_url` in
  `mise run secrets:edit`.
- [ ] `mise run play playbooks/65-notifier.yml`. **Check:** on the Pi,
  `journalctl -u homelab-notifier` shows a poll a minute; healthchecks.io
  turns green.
- [ ] Test alert: `mise run play playbooks/60-alerting.yml -e kibana_alerting_test=present`.
  **Check:** within two minutes the phone gets "WARNING: Test alert" with
  the buttons Rule in Kibana and Investigate (and the doorbell if the phone
  is on Proton). Leave it on for step 7.

## 3. The agent's keys (monitoring, on the laptop)

```bash
mise run agent install
```

- [ ] **Check:** it says it created the `read` and `act` keys in
  `~/.config/homelab-agent/ssh/`, set `AGENT_NTFY_URL`, `AGENT_NTFY_TOKEN`,
  `AGENT_NTFY_ACTION_TOKEN` and `AGENT_NOTIFY`, and copied the read-only
  Elasticsearch key. `mise run obs alerts` lists the test alert.

## 4. The AI account on every Linux host

The role is in core's collection. The Pi-holes use it from your core
checkout; the two VMs need either core's next release (v2.6.0, after the
merge) with the pin bumped in each repo's `ansible/requirements.yml`
(workloads: `nextcloud/ansible/requirements.yml`) and `mise run deps`, or,
before that, `mise run deps:dev` in each repo.

```bash
cd ~/git-repos/homelab-proxmox            # both Pi-holes, one at a time
mise run dns:play playbooks/20-agent-access.yml --limit pihole-ct
mise run dns:play playbooks/20-agent-access.yml --limit pihole-pi
cd ~/git-repos/homelab-proxmox-monitoring # the monitoring VM
mise run play playbooks/05-agent-access.yml
cd ~/git-repos/homelab-proxmox-workloads  # the Nextcloud VM
mise run play nextcloud playbooks/05-agent-access.yml
```

- [ ] Each play ends by connecting from the laptop with the read key and
  running `help`; it fails if that does not work.
- [ ] **Check**, from monitoring: `mise run hostctl --hosts` lists the four
  hosts; `mise run hostctl pihole-pi failed` answers;
  `mise run hostctl pihole-pi restart-unit ntfy` is refused ("this key may
  only read"). On a host: `sudo -l -U homelab-agent` shows one command.
  In Kibana → Discover, searching `homelab-agent-ctl` in the hosts' system
  logs shows each call, including the refused one.

## 5. The AI identity on Proxmox (core, on the node)

```bash
cd ~/git-repos/homelab-proxmox
scp -r proxmox root@192.168.1.169:/root/homelab-proxmox-host
ssh root@192.168.1.169 /root/homelab-proxmox-host/configure.sh --check
ssh root@192.168.1.169 /root/homelab-proxmox-host/configure.sh
```

- [ ] It creates `homelab-agent@pve` with tokens `mcp`, `runner` and
  `power`, and prints each secret **once**. Store: `mcp` in the Proxmox MCP
  client's configuration on the laptop (replacing the `mcp@pve!mcp` token);
  `runner` and `power` in `~/.config/homelab-agent/agent.env` as
  `AGENT_PVE_READ_TOKEN` and `AGENT_PVE_POWER_TOKEN` (the runner does not
  use them yet; L2 will).
- [ ] **Check:** on the node, `pveum user token permissions homelab-agent@pve power`
  shows only `VM.Audit` and `VM.PowerMgmt` on the two VMs.
- [ ] Once the MCP client works with the new token: on the node,
  `pveum user delete mcp@pve && pveum role delete McpReadOnlyRole`
  (the script never deletes; it reminds you).

## 6. Merge and release

- [ ] Merge both branches to `main` and push (you push). Core's release
  workflow tags v2.6.0 (`feat`); bump the core pin in monitoring and
  workloads to it, run `mise run deps`, merge those too.
- [ ] **Check:** `mise run agent sync` shows the runner's clones at the
  merge commits (the runner works from `main` on GitHub, not your checkout).

## 7. Claude investigates (monitoring, on the laptop)

```bash
mise run agent install     # again: refreshes everything from the checkouts
mise run agent status      # must say "ready for alerts: yes"
```

- [ ] Press **Investigate** on the test alert on the phone, then
  `mise run agent tick`. **Check:** the phone gets "Investigation started"
  with a Stop button, then the end message; the note is in
  `~/.local/state/homelab-agent/incidents/` and says the test alert is
  harmless.
- [ ] `mise run agent enable` (the 5-minute timer).
- [ ] Remove the test rule: `mise run play playbooks/60-alerting.yml -e kibana_alerting_test=absent`.
  **Check:** "Recovered: Test alert" on the phone.

## 8. Outside the repos

- [ ] Router: reserve 192.168.1.53 for `pihole-pi`; DHCP DNS server 1 =
  192.168.1.53, server 2 = 192.168.1.153; check what it hands out for IPv6
  DNS.
- [ ] Tailscale admin console → DNS: add 192.168.1.53 to the split-DNS
  nameservers for the private zone.
- [ ] TrueNAS (core, already in code): `mise run truenas:play playbooks/site.yml --check --diff`
  shows its nameservers becoming 192.168.1.53, then 192.168.1.153; apply it.
- [ ] Phone: Tailscale shows "DNS Unavailable": enable "Use Tailscale
  subnets", then check `kibana.<zone>` opens with Tailscale on.

## Later, not part of this deployment

- The L2 approval flow in the runner, then `agent_access_act_enabled: true`
  host by host, after three accepted verdicts per mitigation
  ([architecture.md](architecture.md#mitigation-l2-when-it-is-enabled)).
- The Pi as a second Tailscale subnet router (core `dns/`; set
  `pihole_listening_mode: ALL` for `pihole-pi` first).
- Core's update procedure for the Pi (today: `apt` by hand).
