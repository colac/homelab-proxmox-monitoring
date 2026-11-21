#!/usr/bin/env python3
"""PostToolUse hook for homelab-agent runs (agent/README.md, "Limits").

agentctl writes the run's usage and phase to the file named by
HOMELAB_AGENT_STATE after every model message. After each tool call this
hook reads it and:

  phase "soft": once, tells the model the budget is reached and the note
                has no Handoff section yet (additionalContext). The skill or
                prompt says what to do with that fact: write the Handoff.
  phase "hard": stops the run ({"continue": false}).

Outside an agent run (no HOMELAB_AGENT_STATE) it does nothing, so it is
harmless if it is ever loaded in an interactive session.
"""
import json
import os
import sys
from pathlib import Path


def main() -> int:
    with __import__("contextlib").suppress(ValueError, OSError):
        json.load(sys.stdin)  # the hook input; not needed, but drain it
    state_path = os.environ.get("HOMELAB_AGENT_STATE")
    if not state_path:
        return 0
    try:
        st = json.loads(Path(state_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    lim, phase = st.get("limits", {}), st.get("phase", "ok")
    usage = (f"{st.get('turns', 0)} turns, {st.get('output_tokens', 0)} output tokens, "
             f"context {st.get('context_tokens', 0)} tokens, {st.get('elapsed_s', 0) // 60} min")
    if phase == "hard":
        print(json.dumps({"continue": False,
                          "stopReason": f"homelab-agent: hard limit reached ({usage})"}))
        return 0
    if phase == "soft":
        marker = Path(state_path + ".soft-sent")
        note = Path(st.get("note", ""))
        has_handoff = note.is_file() and "## Handoff" in note.read_text(encoding="utf-8")
        if marker.exists() or has_handoff:
            return 0
        marker.touch()
        hard = (f"{int(lim.get('hard_turns', 0))} turns or {int(lim.get('hard_minutes', 0))} min")
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": (
                f"Budget status for unattended run {st.get('run_id')}: the soft limit is "
                f"reached ({usage}). The note at {note} has no Handoff section yet. "
                f"The run is stopped at the hard limit ({hard})."),
        }}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
