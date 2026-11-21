# Homelab Proxmox — Monitoring

The **observability layer** of the homelab: the Elastic Stack on one Proxmox
VM (single-node Elasticsearch, Kibana and Fleet Server), a Fleet-managed
Elastic Agent on every host, and Prometheus exporters for what Elastic has no
integration for (TrueNAS, Nextcloud's application metrics).

One of three repos, each owning one layer:

| Repo | Layer | Owns |
|---|---|---|
| [homelab-proxmox](https://github.com/colac/homelab-proxmox) | **core** | Packer templates, the `base-vm` Terraform module, the `colac.homelab` Ansible collection, homelab-wide architecture |
| **homelab-proxmox-monitoring** (this) | **monitoring** | The monitoring VM, the Elastic Stack, agent enrollment on every host |
| [homelab-proxmox-workloads](https://github.com/colac/homelab-proxmox-workloads) | **workloads** | The apps: Nextcloud now, k3s next |

The homelab-wide picture — how the layers fit, what each publishes and
consumes — is in the core repo's
[docs/ARCHITECTURE.md](https://github.com/colac/homelab-proxmox/blob/main/docs/ARCHITECTURE.md).

- **Deploying it from zero?** [RUNBOOK.md](RUNBOOK.md).
- **Working on the roles?** [ansible/README.md](ansible/README.md).
- **Resizing the VM?** [terraform/README.md](terraform/README.md).
- **What is done and what is not?** [TODO.md](TODO.md).

## Architecture

```mermaid
flowchart LR
  subgraph core["core repo (pinned tags)"]
    tpl["Packer template<br/>ubuntu-26.04-template"]
    mod["base-vm module"]
    col["colac.homelab<br/>common · docker_data · agent_access · update"]
  end

  subgraph mon["monitoring VM — this repo"]
    es[("Elasticsearch<br/>1 node :9200")]
    kb["Kibana :443<br/>Let's Encrypt"]
    fs["Fleet Server :8220"]
    ex["exporters (loopback)<br/>graphite · nextcloud · pve(off)"]
    ag0["Elastic Agent<br/>monitoring policy"]
  end

  subgraph wl["owned by the workloads repo"]
    nc["Nextcloud VM<br/>Elastic Agent<br/>homelab policy"]
  end

  nas["TrueNAS<br/>netdata"]
  you(["you"])

  tpl -. cloned by .-> mon
  mod -. terraform/ .-> mon
  col -. 00-bootstrap .-> mon

  nc -- "enroll · metrics · logs" --> fs
  ag0 --> fs
  fs --> es
  kb --> es
  ag0 -- scrape --> ex
  ex -- serverinfo API --> nc
  nas -- "graphite :9109" --> ex
  you -- "https://kibana.&lt;zone&gt;" --> kb
```

| Path | How | Why |
|---|---|---|
| Every VM | Elastic Agent, Fleet-managed, System + Docker integrations | Policy is pushed from Kibana, so adding an integration is not a playbook change |
| TrueNAS | Reporting Exporter → Graphite → `graphite_exporter` → agent's Prometheus integration | Cannot take an agent; the exporter is declared in core's TrueNAS Ansible |
| Nextcloud app metrics | `nextcloud-exporter` → Prometheus integration | Elastic ships no integration for it |
| Proxmox host | `prometheus-pve-exporter` | Scaffolded, off — see [TODO.md](TODO.md) |

**Why one VM:** the six-VM version lives in `homelab-proxmox-elastic`; that
topology is more than the 32 GB mini-PC has spare alongside Nextcloud. APM,
tracing and the OTel demo were given up to fit — full-text log search,
Fleet-managed agents and the path to OSQuery/Elastic Security were not.
**If a change needs a second monitoring VM, it belongs in that repo.**

### What this repo consumes, and what consumes it

| Contract | Direction | Where it is pinned |
|---|---|---|
| Template `ubuntu-26.04-template`, with the ES prerequisites baked in | core → here | `terraform/variables.tf` `template_name` |
| `base-vm` module | core → here | `terraform/main.tf` `?ref=v2.3.0` |
| `colac.homelab` collection | core → here | `ansible/requirements.yml` `version: v2.3.0` |
| Agent targets (the hosts to enroll) | core, workloads → here | `ansible/inventory/hosts.yml` (hand-authored) |
| Update procedure (`colac.homelab.update`): this VM's targets, components and checks | core → here | `ansible/playbooks/90-update.yml`, `ansible/inventory/group_vars/update_targets.yml` |
| The Proxmox node, for this VM's pre-update snapshots | core → here | `ansible/update/proxmox.yml` (hand-authored, git-ignored) |
| VM name, as a guest covered by an update procedure | here → core | `update_guests_elsewhere` in core's `updates/inventory/group_vars/all.yml` |
| `nextcloud_serverinfo_token` minted on the Nextcloud VM | workloads → here | this repo's `secrets.yaml` |
| DNS: `kibana.<zone>` → this VM | here → core | `pihole_local_records` in core's [`dns/`](https://github.com/colac/homelab-proxmox/blob/main/dns/README.md) — a PR to core |

## Alerting and AI-assisted operations

Kibana alert rules as code, a notifier on core's Raspberry Pi that sends them
to a private ntfy (the phone, over Tailscale) and to an investigation runner
that starts Claude Code under limits, and a limited AI account on every
host. [docs/ai-ops/architecture.md](docs/ai-ops/architecture.md) (what and
why), [deployment.md](docs/ai-ops/deployment.md) (the steps),
[operations.md](docs/ai-ops/operations.md) (day to day).

## Quick start

```bash
mise trust && mise install        # pinned tools (Terraform, sops, Python, …)
mise run setup                    # venv deps, collections, hooks
mise run secrets:edit             # fill secrets.yaml — keys in secrets.yaml.example
mise run secrets:check            # every key present? (prints names, never values)

mise run tf:plan && mise run tf:apply
cp ansible/inventory/hosts.yml.example ansible/inventory/hosts.yml   # agent targets
mise run play playbooks/site.yml
mise run play playbooks/99-healthcheck.yml
```

`mise tasks` lists everything. Arguments after a task name go straight to the
tool: `mise run play playbooks/35-kibana.yml --check --diff`.

## Secrets

All in `secrets.yaml` (SOPS-encrypted, committed as ciphertext; keys in
`secrets.yaml.example`). Nothing is exported into your shell —
`.mise/sops-exec` decrypts it for one command:

| Profile | Used by | Gets |
|---|---|---|
| `terraform` | `mise run tf…` | the Proxmox and Terraform Cloud tokens |
| `ansible` | `mise run play` | the Elastic passwords and key, Kibana's Cloudflare token, the exporter tokens |

How to issue and rotate each one: core's
[CREDENTIALS.md](https://github.com/colac/homelab-proxmox/blob/main/docs/CREDENTIALS.md). Fleet's tokens and the internal CA
are generated by the roles and cached in `ansible/.secrets-cache/` and
`ansible/.certs/` — git-ignored machine state, not credentials you issue.

## Development

Tools, tasks, conventions and how to roll out a new core version are shared
by all three repos: core's [DEVELOPMENT.md](https://github.com/colac/homelab-proxmox/blob/main/docs/DEVELOPMENT.md).
AI agents: [AGENTS.md](AGENTS.md).
