# TODO / Roadmap

The single place this repo's status lives. When something lands, check it off
here — `README.md` and `AGENTS.md` point at this file rather than duplicating
status inline. Homelab-wide and template items are tracked in the core repo's
`TODO.md`; Nextcloud and k3s in the workloads repo's.

Roughly in dependency order within each section.

## Monitoring

The Elastic Stack, with the six-VM topology from `homelab-proxmox-elastic`
collapsed onto one VM. See [RUNBOOK.md](RUNBOOK.md) for why, and for what was
given up (APM, tracing, the OTel demo).

- [x] Elasticsearch OS prerequisites baked into the core template
      (`vm.max_map_count`, memlock/nofile, `/opt/elastic`), and Grafana Alloy
      replaced by the Elastic Agent package, pre-installed but left disabled
- [x] Terraform → one 8 GB VM, TFC workspace `Monitoring`, generating
      `ansible/inventory/monitoring.yml` with the host in the `monitoring`,
      `elasticsearch` and `kibana` groups at once
- [x] `ansible/inventory/` as a directory inventory, so Terraform's fragment
      and the hand-authored agent targets never clobber each other
- [x] `es_certs`, `elasticsearch`, `es_security_bootstrap`, `kibana`,
      `fleet_bootstrap`, `fleet_server` and `elastic_agent` ported from the
      six-VM repo and simplified to single-node
- [x] Single-node zero-replica override on the `logs@custom`/`metrics@custom`
      component templates, so cluster health can actually reach green
- [x] Nextcloud and TrueNAS metrics via Prometheus exporters, scraped by the
      agent's Prometheus integration in collector mode — Elastic ships no
      integration for either
- [x] **A real certificate for Kibana.** `kibana_tls` ported from the six-VM
      repo: certbot + Cloudflare DNS-01 for `kibana.<zone>`, served on 443
- [x] **Run it live.** Elasticsearch, Kibana, Fleet Server and the exporters
      run on the VM at 9.5.6; agents on the Nextcloud VM and `pihole-ct` are
      healthy. `es_bootstrap_cluster` is off since 2026-11-10, so
      `cluster.initial_master_nodes` is no longer set
- [ ] **Proxmox host metrics.** `prometheus-pve-exporter` is in the exporters
      role but `exporters_pve_enabled` is `false`. Needs a read-only
      `PVEAuditor` token, *and* its own Prometheus package policy — it is a
      multi-target exporter scraped at `/pve?target=…`, so the shared
      `/metrics` package policy does not cover it. The Prometheus integration
      exposes a `query` var for this; the serialisation it expects was not
      verified against a live API and is deliberately not guessed at. See
      RUNBOOK.md's "Proxmox host" section
- [ ] **A TrueNAS dashboard.** NAS metrics arrive under
      `prometheus.collector` with no dashboard built for them. The upstream
      [Supporterino/truenas-graphite-to-prometheus](https://github.com/Supporterino/truenas-graphite-to-prometheus)
      dashboards are Grafana JSON and do not import into Kibana, so this one
      has to be built by hand
- [ ] **Uptime and TLS-expiry probes.** The Prometheus design used
      `blackbox_exporter`; the Elastic equivalent is Synthetics, which is the
      better tool (real browser checks) but needs a private location backed by
      a Fleet agent policy. Dropped rather than half-ported — nothing
      currently watches whether Nextcloud's certificate is about to expire
- [ ] **ILM retention.** The Fleet integrations ship ILM policies that roll
      over but never delete, so the 100 GB data disk (`data_disk_size`, not
      `disk0_size`) fills eventually. Needs a delete phase sized against real
      ingest, which means measuring first
- [ ] **Alerting rules.** Written 2026-11-19; `--check` clean against live
      data 2026-11-22, not applied yet: eight ES|QL rules in
      `roles/kibana_alerting`, a notifier on the Pi that
      publishes them to core's private ntfy, and a test rule. Steps in
      [docs/ai-ops/deployment.md](docs/ai-ops/deployment.md). Tick once a
      real run creates the rules and the test alert reaches the phone.
      Three more are parked (`state: absent`), next item
- [ ] **TrueNAS pool, space and disk-temperature alerts.** The rules
      `zfs-pool-unhealthy`, `truenas-space` and `disk-temperature` are
      written but parked: TrueNAS's Graphite export sends no pool state,
      dataset space or disk temperature (checked 2026-11-21, 30 days of
      metrics). Needs another source, such as TrueNAS's API through an
      exporter, or TrueNAS's own alerts forwarded to the private ntfy.
      Meanwhile TrueNAS's own alerts cover them
- [ ] **Watch DNS and the Proxmox node.** Both Pi-holes are agent targets,
      healthy on `dns-agents-policy` (`pihole-ct` 2026-10-08, `pihole-pi`
      2026-11-18); the `pihole-silent` rule covers DNS. The Proxmox node
      remains. Steps,
      with the Proxmox node: [docs/rollout-pve-and-pihole.md](docs/rollout-pve-and-pihole.md)
- [ ] **OSQuery, Elastic Defend, Elastic Security.** The reason for choosing
      Elastic over Prometheus in the first place. All need Fleet working first

## Repo / tooling

- [x] **Split out of the homelab monorepo.** History for these paths kept via
      `git filter-repo`; the shared roles and module now come from core at a
      pinned tag; mise replaces the Makefile and direnv; `elastic_preflight`
      split from the old `common` role
- [x] **On core v2.0.1, plan clean.** Applied once: the inventory fragment is
      now written to `ansible/inventory/monitoring.yml` from `terraform/`, and
      the VM's CPU moved from the deprecated `cores` into the `cpu { }` block
      (same 4 cores, `host` type — no reboot). Plans say "No changes"
- [x] **Docs:** `AGENTS.md` imported by a one-line `CLAUDE.md`; credentials
      and development docs centralised in core's `docs/`; `mise run
      deps:dev` also points Terraform at the sibling core through a
      git-ignored `dev_override.tf`
- [x] **Decommission the six-VM Elastic cluster.** `192.168.1.230`–`.235` no
      longer exist on the node (checked 2026-11-10). If the elastic repo's
      Terraform workspace still lists them, `terraform state list` there shows
      what to remove
- [ ] **A dedicated Proxmox token for this repo** (`terraform@pve!terraform-monitoring`)
      so revoking the workloads one cannot break this one
- [ ] **AI agent identities.** Written (2026-11-20, not applied): the
      `homelab-agent-readonly` API key and `scripts/obs.py`; core's
      `colac.homelab.agent_access` on every Linux host with
      `scripts/hostctl.py`; `homelab-agent@pve` on Proxmox. Steps 3 to 5 of
      [docs/ai-ops/deployment.md](docs/ai-ops/deployment.md). Next: the L2
      approval flow in the runner
- [ ] **Enable the commented-out pre-commit hooks.** `ansible-lint`,
      `yamllint` and `gitleaks` are configured but disabled in
      `.pre-commit-config.yaml`; `ansible-lint` passes at the production
      profile, so it can be turned on now
