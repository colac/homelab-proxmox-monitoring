---
name: investigate
description: Investigate a homelab alert read-only — gather evidence from Elasticsearch with scripts/obs.py and from the repos' history, form one hypothesis, propose a mitigation for a human, and write an incident note. Use when asked to investigate an alert, when an alert id is given, or when the unattended runner calls /investigate <alert-id> note=<path>.
---

# Investigate an alert (L1: look, never touch)

Arguments: `/investigate [<alert-id>] [note=<path>]`. Without an id, take the
newest active critical alert, else the newest active one. Without `note=`,
write `docs/incidents/<YYYY-MM-DD>-<rule>-<host>.md`.

The design is docs/ai-ops/architecture.md. Often nobody is watching: the unattended runner (agent/) starts this
skill with limits and reads the note afterwards.

## Hard rules

- **Read-only.** The only commands are `python3 scripts/obs.py …`,
  `python3 scripts/hostctl.py <host> <verb>` (the hosts' AI account: fixed
  read verbs, `help` lists them), `git log`, `git show`, and reading files.
  No `ssh`, no `mise`, no Ansible, no `curl`, no package or service
  commands, even to "just check". Anything else goes in the note as a
  command for the human.
- **Never** read secrets: `secrets.yaml`, `mise.local.toml`, `.secrets-cache/`,
  `.certs/`, keys, `agent.env`. Never print the API key.
- **Never run the mitigation.** Propose it; a human decides (that is L2,
  not now).
- Facts carry their source (the query or file); guesses are labelled as
  guesses. Keep real domain names out of the note: write `<zone>`.

## Steps

1. **The alert.** `python3 scripts/obs.py alert <id>` (or `alerts`). Note
   the rule slug, severity, host (the instance id), start and status. Find
   the rule in `ansible/roles/kibana_alerting/defaults/main.yml`: its `why`,
   its `start` (where to begin) and its `esql`. The rule `test-alert` is a
   test: say so, confirm CPU metrics flow, propose deleting the rule
   (`-e kibana_alerting_test=absent`) and stop.
2. **Evidence**, each item with the command that produced it:
   - the rule's own query without its final `WHERE`, to see the values:
     `python3 scripts/obs.py esql '<query>' --since 1h`;
   - the host's CPU, memory, load and disk around the start, e.g.
     `FROM metrics-system.memory-* | WHERE host.name == "<host>" | STATS AVG(system.memory.actual.used.pct) BY BUCKET(@timestamp, 5 minutes)`
     with `--since 2h`;
   - logs around the start: `logs-system.syslog-*`, `logs-system.auth-*`,
     `logs-docker.*`, `logs-pihole-*`, filtered on `host.name`;
   - other alerts in the same 30 minutes: `python3 scripts/obs.py alerts --all --since 2h`;
   - **on the host itself**, when Elasticsearch is not enough (the host is
     the alert's, or `python3 scripts/hostctl.py --hosts`): `failed`,
     `journal <unit> --since 2h`, `status <unit>`, `docker-ps`,
     `docker-logs <container> --since 2h`, `df`, `du <path>`, `top`, and
     `actions` (mitigations already done there, and their cooldown);
   - **what changed**: `git log --since=<two days before the start> --oneline`
     here and in `../homelab-proxmox` and `../homelab-proxmox-workloads`;
     `git show` on anything suspicious.
   ES|QL rejects unknown fields: if a query fails, find the field with
   `FROM <index> | LIMIT 1` and adjust; do not guess repeatedly.
3. **RUNBOOK.md**: read the section for the component involved.
4. **Decide**: one lead hypothesis with its evidence, what would disprove
   it, two or three commands the human can run to verify it, and the
   mitigation with its risk and its rollback. Prefer a mitigation the AI
   account's act tier can do after approval, written as
   `mitigation: <host> <verb> <target>` (`restart-unit`, `restart-container`,
   `free-disk journal|apt|docker-images`, or `vm-reboot <vm>` on Proxmox).
   If `actions` shows the same target was mitigated within its cooldown,
   do not propose it again: say that a repeat means a bigger problem and
   escalate to the human. Never propose deleting data, volumes or
   databases, or rolling back a snapshot.
5. **Write the note** (below), then stop. Do not commit.

## The note

```markdown
# <date> <rule> on <host>

## Alert
rule, severity, start, status, reason, alert id

## Evidence
- <fact> — `<command or query>` → <result>

## Hypothesis
<lead cause>. Would be disproved by: <…>

## Verify
`<command>` — what it should show

## Proposed
`<exact command>` — risk: <…> — rollback: `<…>`

## Verdict
(for the human) accepted | modified | rejected; actual cause; what was
done; time to mitigate
```

## When the budget is reached

An unattended run is metered. If a message says the soft limit is reached
and the note has no Handoff section, write what you have into the note now,
add this section at its end, and stop at once:

```markdown
## Handoff
status: incomplete (soft limit)
checked: <what was queried and what it showed>
not checked: <what remains>
next step: <the one query or command to run next>
resume: claude --resume <session id>
```
