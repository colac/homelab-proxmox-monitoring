# homelab-agent: unattended investigations

When a Kibana alert fires, the agent runs Claude Code headless to
investigate it, under limits, and leaves an incident note for a human to
review. It never changes anything: that is L1. The design, the identities
and the reasons are in [docs/ai-ops/architecture.md](../docs/ai-ops/architecture.md);
deploying it in [docs/ai-ops/deployment.md](../docs/ai-ops/deployment.md).
This file is the runner's own manual.

It runs on any Linux machine with systemd and Claude Code: today the
laptop. Everything it uses lives in three folders of its own, so moving it
is a short procedure ([below](#move-it-to-another-machine)).

| Folder | Holds | Move it? |
|---|---|---|
| `~/.config/homelab-agent/` | `agent.env` (settings, tokens), `claude-settings.json` (rendered), `ca.crt`, `es-readonly.key`, `ssh/` (the agent's read and act keys; `config` and `known_hosts` written by the agent-access plays), `claude/` (Claude config, token mode only) | Yes: this is the machine's identity |
| `~/.local/share/homelab-agent/` | `bin/` (a copy of `agentctl.py`, the hook, this file), `repos/` (the agent's own clones of the three repos) | No: `install` recreates it |
| `~/.local/state/homelab-agent/` | `runs.jsonl` (one line per run), `seen.json` (alerts already handled), `incidents/` (the notes), `runs/`, `logs/` | Optional: keeps history and avoids re-investigating old alerts |

The paths follow `XDG_CONFIG_HOME`, `XDG_DATA_HOME` and `XDG_STATE_HOME`
when they are set.

## Commands

From this repo, `mise run agent <command>`; on a machine without the repo's
tooling, `python3 ~/.local/share/homelab-agent/bin/agentctl.py <command>`.

| Command | Does |
|---|---|
| `install [--enable]` | Creates the folders and `agent.env`, copies the program, renders the Claude settings, clones the repos, writes the systemd user units. Safe to re-run: it never overwrites `agent.env`. `--enable` also starts the timer |
| `status` | Readiness for a rehearsal and for real alerts, timer state, last runs |
| `rehearse` | One short, harmless run that exercises the whole mechanism (below) |
| `enable` / `disable` | Start or stop the 5-minute timer |
| `tick` | What the timer runs: find one new alert and investigate it |
| `run <alert-id> [--rule r] [--host h]` | Investigate one alert now, bypassing the daily cap and cooldown |
| `stop <run-id>` | Stop a running investigation (the runner acts within 5 seconds) |
| `sync` | Update the agent's clones |
| `export <file>` / `import <file> [--force]` | Move config and history between machines |
| `uninstall` | Remove the timer; keeps the three folders |

## Install on the laptop

```bash
mise run agent install        # then read what `status` prints at the end
mise run agent rehearse       # one short run; a notification at start and end
```

For real alerts, in this order:

1. Core's `mise run secrets:generate` and `mise run dns:play:ntfy` (the
   private ntfy), then this repo's
   `60-alerting.yml` and `65-notifier.yml` (RUNBOOK.md § Alerting).
2. `scripts/obs.py` and `.claude/skills/investigate/` on `main` on GitHub:
   the runner works in its own clones of `main`, not in this checkout.
3. `mise run agent install` again. It copies the read-only key and the CA
   from this checkout, decrypts the `runner` and `actions` tokens from
   core's `dns/secrets.yaml` (your age key), finds the ntfy address in the
   laptop's `tailscale status`, and switches `AGENT_NOTIFY` to `ntfy` the
   first time it has them. It prints which keys it set, never their
   values. The laptop must be on the tailnet.
4. `status` must say "ready for alerts: yes"; then `mise run agent enable`.

Authentication: on the laptop the runs use your own `claude` login, with
your user and project settings, plugins and MCP servers excluded
(`--setting-sources project --strict-mcp-config`). For full separation, or
on a machine nobody logs in to, run `claude setup-token` and put the token in
`agent.env` as `CLAUDE_CODE_OAUTH_TOKEN`: runs then use their own Claude
config folder. The token lasts a year and can only make model requests.

## How a run works

1. The timer runs `tick` every 5 minutes. It takes a lock (one run at a time
   per machine), checks readiness, pulls the clones, and reads what arrived
   on the private ntfy since its last message: the notifier's alerts on
   `homelab-alerts`, and the phone's `investigate <alert-id>` on
   `homelab-control` (the Investigate button on every alert). The server
   keeps 72 hours, so a laptop that slept catches up. With
   `AGENT_ALERT_SOURCE=obs` it polls `scripts/obs.py alerts --json` instead.
2. Choice: an alert the phone asked for goes first, whatever its severity,
   and is not limited by the cooldown or the daily cap. Otherwise only
   alerts at or above `AGENT_AUTO_SEVERITY` (critical) start on their own:
   the most severe first, one rule per `AGENT_RULE_COOLDOWN_HOURS`, at most
   `AGENT_MAX_RUNS_PER_DAY` a day. A warning waits a day for the button;
   an alert that recovers first is dropped.
3. It looks the alert up in Elasticsearch (`obs.py alert <id>`), the source
   of truth: an id that is not a real alert never reaches a prompt.
4. It notifies "Investigation started" on `homelab-agent` (with a Stop
   button; the Pi rings the doorbell), then starts Claude Code in the
   monitoring clone:
   `claude -p "/investigate <alert-id> note=<outbox path>"` with
   `--permission-mode dontAsk --permission-prompts none`, the rendered
   settings, the other two clones as extra directories, and the outbox as
   the only writable place.
5. It reads the output stream and keeps the run's usage in
   `~/.local/state/homelab-agent/runs/<run-id>.json`. The budget hook reads
   that file after every tool call.
6. At the end it makes sure the note exists and has a Handoff section if the
   run did not complete, appends a line to `runs.jsonl`, and notifies the
   outcome with turns, tokens and duration.

## Limits

Set in `agent.env`; any one value crossing its threshold counts.

| | Context tokens | Output tokens | Minutes | Turns | Effect |
|---|---|---|---|---|---|
| Soft | 100 000 | 15 000 | 8 | 25 | The hook tells the model once that the budget is reached and the note has no Handoff yet; the skill makes it write one and stop |
| Hard | 150 000 | 25 000 | 15 | 40 | The hook returns `continue: false`; after 60 s, or at the time limit straight away, the runner sends SIGINT, then SIGTERM. The runner writes the Handoff if the model did not |

Backstops: `--max-budget-usd` (a client-side estimate at API prices), the
systemd unit's 30-minute timeout, and `stop <run-id>`. When Claude Code
reports the subscription's rate limit, the run stops and `tick` pauses for
five hours.

A rehearsal uses tighter limits (soft 3 turns, hard 6 turns or 5 minutes)
and a prompt that reads three files and writes a summary, so one run shows
both limits and the Handoff working.

### What a run costs

Signed in with a Claude plan, runs draw from the plan's 5-hour and weekly
limits, the same ones claude.ai and interactive Claude Code use. Nothing
is billed per token. The USD in notifications and `runs.jsonl` is Claude
Code's estimate at list API prices, a yardstick only. The rehearsal's
0.13 USD moved the Pro plan's 5-hour window by about one point. Only an
API key would bill the API: the runner removes `ANTHROPIC_API_KEY` from
the environment of every run.

## What the agent can and cannot do

- **Its own clones.** Claude works in `~/.local/share/homelab-agent/repos/`,
  cloned over https from GitHub. Your checkouts, with their `.secrets-cache`,
  `.certs`, `mise.local.toml` and decrypted state, are not working
  directories of a run, and `blockReadsOutsideWorkingDirectories` refuses
  reads outside them.
- **Allowed:** reading files, `python3 scripts/obs.py …` (read-only key),
  `python3 scripts/hostctl.py <host> <verb>` (the hosts' AI account, read
  key: fixed diagnostic verbs, no shell), `git log` and `git show`, writing
  in the outbox. The act key is never available to the model.
- **Denied** in `claude-settings.json.in`, whatever the project settings
  allow: secrets and keys by path and by command text, `mise`, Ansible,
  Terraform, Packer, SSH, curl, wget, git writes, `env`, web access.
- **Everything else is refused** without asking (`dontAsk`, no prompts).
- **Notes are an outbox**, not a commit: copy the ones worth keeping into
  `docs/incidents/` and fill in the Verdict there.

## Contracts

What the runner relies on; change both sides together.

- **The notifier's messages** on `homelab-alerts`
  (`ansible/roles/alert_notifier/files/notifier.py`) carry the tags
  `alert:<kibana.alert.uuid>`, `sev:<info|warning|critical>`,
  `rule:<slug>` and `state:<fired|recovered>`. A message without an
  `alert:` tag (Elasticsearch unreachable) is not investigated.
- **The control topic** carries `investigate <alert-id>` and
  `stop <run-id>`, sent by the phone's buttons with the `actions` token.
- **`scripts/obs.py alerts --json`** and **`alert <id> --json`** print
  `{"id", "rule", "severity", "host", "start", "end", "status", "reason",
  "rule_name", "rule_id"}` (a list for `alerts`): `id` is
  `kibana.alert.uuid`, `rule` the slug from the `rule:<slug>` tag,
  `severity` from `severity:<level>`, `host` the alert's instance id. It
  reads `OBS_ES_URL`, `OBS_CA_FILE` and `OBS_KEY_FILE`, never prints the
  key, and exits 1 for no such alert, 2 when Elasticsearch is unreachable.
- **`/investigate <alert-id> note=<path>`**
  (`.claude/skills/investigate/SKILL.md`) writes its note to exactly that
  path. When a message says the soft limit is reached and the note has no
  Handoff section, it writes one, then stops:

  ```markdown
  ## Handoff
  status: incomplete (soft limit)
  checked: <what was queried and what it showed>
  not checked: <what remains>
  next step: <the one query or command to run next>
  resume: claude --resume <session id>
  ```

## Move it to another machine

On the old machine:

```bash
mise run agent disable
mise run agent export ~/homelab-agent.tgz     # config, tokens, history: treat as a secret
```

On the new one (Linux, systemd, Python 3.10+, git, Claude Code):

1. Clone this repo, then `mise run agent import ~/homelab-agent.tgz`, and
   delete the archive.
2. Claude: either log in with `claude` as that user, or keep the
   `CLAUDE_CODE_OAUTH_TOKEN` that came in `agent.env`.
3. `mise run agent install`, `mise run agent rehearse`, then
   `mise run agent enable`.
4. A machine nobody logs in to: `loginctl enable-linger $USER`, so the user
   timer runs without a session. With `AGENT_NOTIFY=desktop` nobody sees the
   notifications there: switch to `ntfy`.
5. Only one machine may have the timer enabled: two would investigate the
   same alerts. `uninstall` on the old one when the new one works.

The ES key and CA travel in the export. To re-issue instead, run the
alerting play on the new machine's checkout and `install` copies them.

## Verified, and not yet

Verified on the laptop on 2026-11-18 (Claude Code 2.1.325):

- **A real rehearsal**: the soft limit fired after 3 turns, the hook's
  message reached the model through `--settings`, the model wrote its own
  Handoff and stopped; 5 turns, 13 seconds, no permission denials, about
  0.13 USD at API prices (estimate). `--setting-sources project` still
  loaded the project's `CLAUDE.md` and `AGENTS.md`.
- **With a scripted stand-in for Claude**: the hard limit (`continue:
  false`, then SIGINT after 60 s), `stop <run-id>`, the runner-written
  Handoff, the single-instance lock, `tick` when not ready, and
  `export`/`import` into a fresh set of folders.

Verified on 2026-11-19 with a fake ntfy, `obs.py` and `claude`: a requested
warning goes first, a critical alert starts on its own, an "Elasticsearch
unreachable" message and a malformed `investigate` request are ignored, the
start and end messages reach `homelab-agent` with a Stop button, and
`install` sets the ntfy keys once and keeps every other line.

Not yet verified:

- That `--setting-sources project` loads the project's *skills*: the first
  real `/investigate` run shows it.
- `--max-budget-usd` stopping a run under a subscription login.
- Desktop notifications from the systemd service (the rehearsal ran from a
  terminal).
