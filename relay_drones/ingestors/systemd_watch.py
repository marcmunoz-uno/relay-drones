"""systemd_watch — queue failed user units into the repair loop.

Linux counterpart to the macOS system_monitor ingestor. Polls
`systemctl --user --failed`, and for each failed unit matching
SYSTEMD_WATCH_PATTERN (default: the internet-agents-api / county-ingest
family) drops an inbox note with the last journal lines attached so the
advisor can diagnose without shell access.

Dedup: target = `systemd-failed:<unit>`; a failing unit is re-noted at most
once per 24h, and attempted_fixes suppression applies on top. The unit is
NOT reset-failed here — the failed state stays visible to the human and to
`systemctl --user --failed` until the repair loop (or the human) acts.

Trust gradient encoded in the playbook: code fixes for DGX-Scrapers get the
full auto-merge gate chain; fixes for other repos (e.g. internet-agents-api)
open PRs that wait for human review — no merger daemon watches those.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

from relay_drones import attempted_fixes
from relay_drones.config import INBOX
from relay_drones.ingestors._lib import load_state, save_state, write_note

INGESTOR = "systemd_watch"
INBOX_BACKPRESSURE = 8
JOURNAL_LINES = 50

WATCH_PATTERN = os.environ.get(
    "SYSTEMD_WATCH_PATTERN",
    r"^(internet-agents-api|internet-agents-chrome|county-ingest)(-.*)?\.service$",
)
DGX_REPO = os.environ.get(
    "SYSTEMD_WATCH_DGX_REPO", "/home/mxrcmunoz/DGX-Scrapers")


def _pending_inbox_count() -> int:
    return sum(1 for p in INBOX.glob("*.md") if p.parent == INBOX)


def _failed_units() -> list[str]:
    proc = subprocess.run(
        ["systemctl", "--user", "--failed", "--no-legend", "--plain",
         "--output", "json"],
        capture_output=True, text=True, timeout=30)
    names: list[str] = []
    if proc.returncode == 0 and proc.stdout.strip():
        import json
        try:
            for entry in json.loads(proc.stdout):
                name = entry.get("unit") or ""
                if name:
                    names.append(name)
        except json.JSONDecodeError:
            pass
    if not names:  # older systemctl without --output=json, or parse hiccup
        proc = subprocess.run(
            ["systemctl", "--user", "--failed", "--no-legend", "--plain"],
            capture_output=True, text=True, timeout=30)
        for line in proc.stdout.splitlines():
            parts = line.split()
            if parts and parts[0].endswith(".service"):
                names.append(parts[0])
    pat = re.compile(WATCH_PATTERN)
    return [n for n in names if pat.match(n)]


def _journal_tail(unit: str) -> str:
    proc = subprocess.run(
        ["journalctl", "--user", "-u", unit, "-n", str(JOURNAL_LINES),
         "--no-pager", "-o", "short-iso"],
        capture_output=True, text=True, timeout=30)
    out = (proc.stdout or proc.stderr or "").strip()
    return out[-3000:] if out else "(no journal output captured)"


def _playbook(unit: str, journal: str) -> str:
    return f"""## Evidence

Failed user unit: `{unit}`

Last {JOURNAL_LINES} journal lines:
```text
{journal}
```

## How to decide the action_kind

- Journal shows a transient cause (network timeout, DNS, rate limit,
  provider 5xx, another process holding a lock) →
  `action_kind: "restart_user_service"`: inspect with
  `journalctl --user -u {unit}`, then `systemctl --user reset-failed {unit}`
  and `systemctl --user start {unit}`. Do NOT restart if the journal shows
  a deterministic code/data error — that just re-fails.
- Journal shows a Python traceback or parse error in repo code →
  `action_kind: "pr_open"`. If the code lives in {DGX_REPO} set repo_root
  there (autofix gates + auto-merge apply). If it lives in another repo
  (e.g. ~/internet-agents-api), set repo_root there instead — but note those
  PRs get NO auto-merge (no gate chain there yet); a human reviews them.
- Journal shows upstream breakage (site redesign, login wall, 403 robots
  change, expired credentials) or is ambiguous → `action_kind: "notify_human"`.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="bypass attempted_fixes + 24h noted suppression")
    args = parser.parse_args(argv)

    if _pending_inbox_count() >= INBOX_BACKPRESSURE:
        print(f"[systemd_watch] inbox has {_pending_inbox_count()} pending — skip")
        return 0

    state = load_state(INGESTOR)
    noted: dict = state.get("noted") or {}
    now = datetime.now(timezone.utc)

    units = _failed_units()
    if not units:
        print("[systemd_watch] no failed units matching pattern")
        state["last_run"] = now.isoformat()
        if not args.dry_run:
            save_state(INGESTOR, state)
        return 0

    written = 0
    for unit in units:
        target = f"systemd-failed:{unit}"
        skip, why = attempted_fixes.should_skip(target, since_hours=24)
        if skip and not args.force:
            print(f"  suppress {target} — {why}")
            continue
        last_noted = noted.get(target)
        if last_noted and not args.force:
            try:
                if now - datetime.fromisoformat(last_noted) < timedelta(hours=24):
                    print(f"  suppress {target} — already noted recently")
                    continue
            except ValueError:
                pass

        title = f"Failed ingest service: {unit}"
        if args.dry_run:
            print(f"  [dry-run] would write: {title} ({target})")
            continue
        p = write_note(title, _playbook(unit, _journal_tail(unit)),
                       priority=2, source=INGESTOR,
                       extra_frontmatter={"target": target})
        print(f"  wrote {p.name} ({target})")
        noted[target] = now.isoformat()
        written += 1

    state["noted"] = noted
    state["last_run"] = now.isoformat()
    if not args.dry_run:
        save_state(INGESTOR, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
