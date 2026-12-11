"""receive — accept monitoring signals pushed by remote agents (e.g. Hermes).

Remote watchers that can reach this box over SSH feed relay-drones by piping
a note into this command; it lands in the inbox exactly like a local ingestor
note (triage → queue → worker → gated handoff):

    ssh spark-ce3d '/home/mxrcmunoz/.local/bin/relay-drones receive \
        --source hermes --target tranchi-deal-intake --priority 2 \
        --title "Deal intake stalled: no successful Tranchi upload"' <<'EOF'
    Evidence: what the remote watcher saw (timestamps, counts, check output).
    EOF

Why not the Agent Memory Bus: the bus (127.0.0.1:8100) is localhost-only and
currently not running here; the SSH note-drop works today with zero new
daemons. If the bus comes back, bus_worker can adopt this same cooldown.

Flood control: a per-(source, target) cooldown suppresses repeat signals for
a persistent condition (remote check fires every interval). Suppressed calls
exit 0 and print "suppressed ..." so the sender can log it. Downstream, the
worker's attempted_fixes dedup on `target` is the second gate.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import datetime, timezone

from relay_drones.ingestors._lib import load_state, save_state, write_note

STATE_NAME = "receive"
DEFAULT_COOLDOWN_H = float(os.environ.get("RELAY_DRONES_RECEIVE_COOLDOWN_H", "6"))

# Known targets get an investigation footer appended so every pushed signal is
# self-contained for the executor that picks it up.
PLAYBOOKS: dict[str, str] = {
    "tranchi-deal-intake": """\
## Local investigation context (auto-appended by `relay-drones receive`)

Verify on this box:
- Recent upload receipts: `python3 ~/internet-agents-api/dashboard/collect_spark.py | jq '.uploads[:5]'` — each has ok / imported / batch_id / mtime
- Raw receipts: `~/.internet-agents-api/ingest/*_upload.json`
- Upload pipeline: `property-intel push-to-tranchi` (repo ~/property-intel, wrapper ~/property-intel/scripts/push-to-tranchi.sh); Tranchi auth at ~/.config/tranchi-pp-cli/config.toml
- Ingest services: `systemctl --user list-units 'internet-agents-api*'`

Routing:
- Code fix in the upload/ingest path → pr_open against property-intel (remote: SQLite-CLI-propertydb-mesh) or internet-agents-api
- Dead/degraded service → restart_user_service
- Tranchi API rejecting payloads, expired auth, or upstream outage → notify_human""",
}


def _cooldown_remaining(state: dict, key: str, cooldown_h: float) -> float:
    """Seconds left on the cooldown for key; 0 if expired or never seen."""
    last = (state.get(key) or {}).get("last_received_epoch")
    if not last:
        return 0.0
    remaining = (float(last) + cooldown_h * 3600) - time.time()
    return max(0.0, remaining)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        prog="relay-drones receive",
        description="Write an inbox note from a remote agent's pushed signal (stdin = body).",
    )
    p.add_argument("--title", required=True)
    p.add_argument("--source", default="hermes",
                   help="remote agent id (default: hermes); used in the inbox filename")
    p.add_argument("--target", default="",
                   help="dedup/cooldown key, e.g. tranchi-deal-intake; also feeds "
                        "attempted_fixes memory downstream")
    p.add_argument("--priority", type=int, default=2)
    p.add_argument("--cooldown-hours", type=float, default=DEFAULT_COOLDOWN_H,
                   help="suppress repeat signals for the same source+target "
                        f"(default: {DEFAULT_COOLDOWN_H}h, env RELAY_DRONES_RECEIVE_COOLDOWN_H)")
    p.add_argument("--no-playbook", action="store_true",
                   help="don't append the known-target investigation footer")
    args = p.parse_args(argv)

    body = sys.stdin.read().strip() or "(signal fired with an empty body — no evidence supplied)"

    if args.target:
        state = load_state(STATE_NAME)
        key = f"{args.source}:{args.target}"
        remaining = _cooldown_remaining(state, key, args.cooldown_hours)
        if remaining > 0:
            print(f"suppressed — {key} signaled "
                  f"{args.cooldown_hours - remaining / 3600:.1f}h ago, "
                  f"cooldown {args.cooldown_hours}h ({remaining / 3600:.1f}h left)")
            return 0
        state[key] = {
            "last_received_epoch": time.time(),
            "last_received": datetime.now(timezone.utc).isoformat(),
            "title": args.title,
        }
        save_state(STATE_NAME, state)

    if args.target and not args.no_playbook and args.target in PLAYBOOKS:
        body = f"{body}\n\n{PLAYBOOKS[args.target]}"

    path = write_note(
        args.title,
        body,
        priority=args.priority,
        source=args.source,
        extra_frontmatter={"target": args.target} if args.target else None,
    )
    print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
