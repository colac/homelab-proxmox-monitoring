#!/usr/bin/env python3
"""hostctl.py: run a diagnostic on a homelab host as the AI agent's account.

  hostctl.py <host> <verb> [args...]    e.g. hostctl.py pihole-pi journal pihole-FTL --since 2h
  hostctl.py <host> help                the verbs and this host's policy
  hostctl.py --hosts                    the hosts set up for the agent

It connects as `homelab-agent` with the agent's READ key, which each host
locks to its dispatcher (core's colac.homelab.agent_access): fixed verbs, no
shell, nothing that changes the host. Mitigations use the separate act key,
only through the runner's approval flow; this script refuses those hosts.

The ssh config and known_hosts are written by the agent-access plays into
~/.config/homelab-agent/ssh/ (HOSTCTL_SSH_CONFIG overrides it). Host-key
checking stays on. Standard library only. Exit status: the remote verb's,
77 when the host refused the request, 255 when SSH failed.
"""
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path


def ssh_config() -> Path:
    if os.environ.get("HOSTCTL_SSH_CONFIG"):
        return Path(os.environ["HOSTCTL_SSH_CONFIG"]).expanduser()
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "homelab-agent/ssh/config"


def hosts(cfg: Path) -> list[str]:
    try:
        lines = cfg.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    return [line.split()[1] for line in lines
            if line.startswith("Host ") and not line.split()[1].endswith("-act")]


def main(argv: list[str]) -> int:
    cfg = ssh_config()
    if len(argv) == 1 and argv[0] == "--hosts":
        print("\n".join(hosts(cfg)) or f"no hosts yet in {cfg}: run the agent-access plays")
        return 0
    if len(argv) < 2 or argv[0].startswith("-"):
        print(__doc__.split("\n\n")[1], file=sys.stderr)
        return 2
    host, words = argv[0], argv[1:]
    if host.endswith("-act"):
        print("hostctl.py uses the read key only; mitigations go through the runner's "
              "approval flow", file=sys.stderr)
        return 2
    if host not in hosts(cfg):
        print(f"unknown host {host!r}; known: {', '.join(hosts(cfg)) or 'none'} ({cfg})",
              file=sys.stderr)
        return 2
    # One string: sshd hands it to the dispatcher as SSH_ORIGINAL_COMMAND,
    # which splits it with shlex. No shell on either side.
    return subprocess.run(["ssh", "-F", str(cfg), host, shlex.join(words)],
                          stdin=subprocess.DEVNULL, check=False).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
