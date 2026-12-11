"""scraper_monitor — health checks for the DGX county-ingest scraper.

Watches the DGX-Scrapers ingest pipeline (property-intel → county_listings)
from the DGX host itself and queues an inbox note when something is broken.
Three layers, cheapest first:

  1. db_freshness — MAX(loaded_at) in county_listings must be younger than
     SCRAPER_MONITOR_STALE_HOURS (default 30h). Catches "the pipeline
     silently stopped producing" — the most common real-world failure.
     Canary writes are EXCLUDED via the source_file pattern (the canary
     would otherwise refresh MAX(loaded_at) itself and mask a dead
     production pipeline). Don't put SCRAPER_MONITOR_CANARY_QUERY in your
     production markets list, or its production rows are ignored here too.
  2. canary       — every SCRAPER_MONITOR_CANARY_HOURS (default 12h), run a
     tiny live scrape (`scrape-batchdata --limit 2`) and require a parseable
     status=ok envelope. Catches selector drift / provider API changes even
     when the schedule is firing normally. Costs ~2 BatchData credits per
     run (~4 credits/day at the default cadence) and UPSERTs up to 2 real
     listings into county_listings — the same rows the production scrape
     would write, so it's not pollution.
  3. provider probes — unauthenticated TCP/HTTP reachability checks on
     api.batchdata.com / mcp.brightdata.com / www.zillow.com. Not findings
     on their own; the results are embedded in every note so the advisor
     can tell "upstream is down" (→ notify_human) apart from "our code is
     broken" (→ pr_open).

Dedup: each finding has a stable `target:` frontmatter key so the
attempted_fixes memory suppresses re-queuing after 2 failed fix attempts.
A finding is also not re-noted within 24h even if no fix was attempted
(e.g. the advisor pool has no API keys yet) — otherwise a persistent
outage would spam a note every 30 minutes. Backpressure: skips entirely
when the inbox already has ≥8 pending notes.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from relay_drones import attempted_fixes
from relay_drones.config import INBOX
from relay_drones.ingestors._lib import load_state, save_state, write_note

INGESTOR = "scraper_monitor"
TARGET_PREFIX = "dgx-scrapers"
INBOX_BACKPRESSURE = 8

REPO = Path(os.environ.get(
    "SCRAPER_MONITOR_REPO", str(Path.home() / "DGX-Scrapers")))
DB = Path(os.environ.get(
    "SCRAPER_MONITOR_DB",
    str(Path.home() / "property-intel" / "properties.db")))
PI_BIN = os.environ.get(
    "SCRAPER_MONITOR_PROPERTY_INTEL",
    str(Path.home() / ".local/share/property-intel-venv/bin/property-intel"))
STALE_HOURS = float(os.environ.get("SCRAPER_MONITOR_STALE_HOURS", "30"))
CANARY_EVERY_HOURS = float(os.environ.get("SCRAPER_MONITOR_CANARY_HOURS", "12"))
CANARY_QUERY = os.environ.get("SCRAPER_MONITOR_CANARY_QUERY", "Cleveland, OH")
CANARY_TIMEOUT = int(os.environ.get("SCRAPER_MONITOR_CANARY_TIMEOUT", "300"))

PROBES = (
    "https://api.batchdata.com/",
    "https://mcp.brightdata.com/",
    "https://www.zillow.com/",
)


def _pending_inbox_count() -> int:
    return sum(1 for p in INBOX.glob("*.md") if p.parent == INBOX)


def _probe(url: str) -> str:
    """Any HTTP response (even 4xx) means reachable; only transport errors fail."""
    req = urllib.request.Request(url, method="HEAD")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return f"{url} -> reachable (HTTP {resp.status})"
    except urllib.error.HTTPError as e:
        return f"{url} -> reachable (HTTP {e.code})"
    except Exception as e:
        return f"{url} -> UNREACHABLE ({type(e).__name__}: {e})"


def _check_db_freshness() -> dict | None:
    if not DB.exists():
        return {"check": "db_freshness", "target": f"{TARGET_PREFIX}:db-missing",
                "evidence": f"Database not found at {DB}. The ingest pipeline "
                            "has never written here, or the path moved."}
    canary_pat = f"%batchdata:search:{CANARY_QUERY}%"
    try:
        conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True)
        total, max_loaded, last_day = conn.execute(
            "SELECT COUNT(*), MAX(loaded_at), "
            "SUM(CASE WHEN loaded_at >= datetime('now', '-1 day') "
            "THEN 1 ELSE 0 END) FROM county_listings "
            "WHERE source_file NOT LIKE ?",
            (canary_pat,),
        ).fetchone()
        conn.close()
    except sqlite3.Error as e:
        return {"check": "db_freshness", "target": f"{TARGET_PREFIX}:db-unreadable",
                "evidence": f"sqlite3 error reading {DB}: {e}"}

    if not max_loaded:
        return {"check": "db_freshness", "target": f"{TARGET_PREFIX}:db-empty",
                "evidence": f"county_listings has no production rows in {DB} "
                            f"(canary writes for {CANARY_QUERY!r} excluded)."}
    try:
        newest = datetime.strptime(max_loaded, "%Y-%m-%d %H:%M:%S").replace(
            tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return {"check": "db_freshness", "target": f"{TARGET_PREFIX}:db-unreadable",
                "evidence": f"unparseable MAX(loaded_at)={max_loaded!r} in {DB}."}
    age_h = (datetime.now(timezone.utc) - newest).total_seconds() / 3600
    if age_h <= STALE_HOURS:
        return None
    return {"check": "db_freshness", "target": f"{TARGET_PREFIX}:db-stale",
            "evidence": (
                f"county_listings has {total} rows but the newest is "
                f"{age_h:.0f}h old (MAX(loaded_at)={max_loaded} UTC, threshold "
                f"{STALE_HOURS}h). Rows written in last 24h: {last_day or 0}. "
                "The ingest pipeline is not producing. Check whether the "
                "scheduled runs (cron on the orchestrator host) are firing, "
                "and whether they error.")}


def _check_canary(state: dict) -> tuple[dict | None, dict]:
    """Run a tiny live scrape on cadence. Returns (finding, updated state)."""
    last_raw = state.get("last_canary")
    if last_raw:
        try:
            last = datetime.fromisoformat(last_raw)
            if datetime.now(timezone.utc) - last < timedelta(
                    hours=CANARY_EVERY_HOURS):
                return None, state
        except ValueError:
            pass

    state["last_canary"] = datetime.now(timezone.utc).isoformat()
    if not Path(PI_BIN).exists():
        return {"check": "canary", "target": f"{TARGET_PREFIX}:canary-failed",
                "evidence": f"property-intel binary not found at {PI_BIN}. "
                            "The canary venv is missing or the package was "
                            "uninstalled."}, state

    cmd = [PI_BIN, "--agent", "scrape-batchdata", "--query", CANARY_QUERY,
           "--quick-lists", "vacant", "--limit", "2"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              timeout=CANARY_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"check": "canary", "target": f"{TARGET_PREFIX}:canary-failed",
                "evidence": f"canary scrape timed out after {CANARY_TIMEOUT}s "
                            f"({' '.join(cmd)})"}, state

    tail = (proc.stdout.strip().splitlines() or [""])[-1]
    try:
        envelope = json.loads(tail)
    except json.JSONDecodeError:
        envelope = None
    state["last_canary_result"] = {
        "exit": proc.returncode, "ok": bool(
            envelope and envelope.get("status") == "ok"),
        "tail": tail[:300], "stderr": proc.stderr[-300:],
    }
    if proc.returncode == 0 and envelope and envelope.get("status") == "ok":
        return None, state
    return {"check": "canary", "target": f"{TARGET_PREFIX}:canary-failed",
            "evidence": (
                f"canary scrape failed: exit={proc.returncode}, "
                f"last stdout line: {tail[:400]!r}, "
                f"stderr tail: {proc.stderr[-400:]!r}. Command: {' '.join(cmd)}"
            )}, state


def _playbook(finding: dict, probes: list[str], state: dict) -> str:
    probe_lines = "\n".join(f"- {p}" for p in probes)
    last_canary = json.dumps(state.get("last_canary_result") or {}, indent=2)
    return f"""## Evidence

Check: `{finding['check']}`
{finding['evidence']}

Provider reachability from this host right now:
{probe_lines}

Last canary result (state file):
```json
{last_canary}
```

## How to decide the action_kind

- If a provider probe shows UNREACHABLE, or the evidence shows 401/403/auth/
  credit errors from BatchData or BrightData → this is NOT a code bug. Use
  `action_kind: "notify_human"` with a brief saying which provider is down.
- If the evidence shows a Python traceback, schema drift, a renamed field in
  the BatchData/Zillow payload, or a broken CLI invocation → our code. Use
  `action_kind: "pr_open"` with `repo_root: "{REPO}"` and the SOP below as
  the action_brief.
- If the DB is simply stale but canary passes → the schedule/orchestrator is
  the problem, not this repo's code. Use `notify_human` (the fix is
  operational: re-arm the cron on the orchestrator host).

## SOP for a pr_open fix (put this in action_brief)

1. Work in {REPO} (already cloned; run `git pull --ff-only origin main` first).
2. Create branch `fix/relay-<slug>`.
3. Make the SMALLEST change that fixes the evidence. Only touch files under
   mesh/**, orchestrator/**, or photo-enrichment/** — NEVER .github/** (the
   repo's paths-guard blocks auto-merge otherwise).
4. Test locally:
   `~/.local/bin/uv venv /tmp/relay-fix-venv && \\
    ~/.local/bin/uv pip install --python /tmp/relay-fix-venv/bin/python \\
      -e ./photo-enrichment pytest && \\
    ~/.local/bin/uv pip install --python /tmp/relay-fix-venv/bin/python \\
      -e ./mesh --no-deps && \\
    /tmp/relay-fix-venv/bin/python -m pytest mesh/tests photo-enrichment/tests -q`
5. Push, then open the PR as a draft:
   `gh pr create --draft --label autofix --title "fix: <what broke>" --body "..."`
   Do NOT merge it yourself. A local merger daemon (autofix-merger.sh) polls
   every 5 min and merges autofix PRs once all three required checks report
   SUCCESS: unit tests, paths-guard, and a live canary scrape of your branch
   on the self-hosted runner. If a check fails on your PR, read the failure
   and push a follow-up commit to the same branch.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="bypass attempted_fixes suppression")
    parser.add_argument("--canary-now", action="store_true",
                        help="run the live canary regardless of cadence")
    args = parser.parse_args(argv)

    if _pending_inbox_count() >= INBOX_BACKPRESSURE:
        print(f"[scraper_monitor] inbox has "
              f"{_pending_inbox_count()} pending — skip")
        return 0

    state = load_state(INGESTOR)
    if args.canary_now:
        state.pop("last_canary", None)

    findings = []
    freshness = _check_db_freshness()
    if freshness:
        findings.append(freshness)
    canary, state = _check_canary(state)
    if canary:
        findings.append(canary)

    if not findings:
        print("[scraper_monitor] healthy")
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        if not args.dry_run:
            save_state(INGESTOR, state)
        return 0

    probes = [_probe(u) for u in PROBES]
    noted: dict = state.get("noted") or {}
    now = datetime.now(timezone.utc)
    written = 0
    for finding in findings:
        target = finding["target"]
        skip, why = attempted_fixes.should_skip(target, since_hours=24)
        if skip and not args.force:
            print(f"  suppress {target} — {why}")
            continue
        last_noted = noted.get(target)
        if last_noted and not args.force:
            try:
                if now - datetime.fromisoformat(last_noted) < timedelta(hours=24):
                    print(f"  suppress {target} — already noted "
                          f"{(now - datetime.fromisoformat(last_noted)).total_seconds() / 3600:.0f}h ago")
                    continue
            except ValueError:
                pass
        title = f"County ingest scraper: {finding['check']} failing"
        if args.dry_run:
            print(f"  [dry-run] would write: {title} ({target})")
            continue
        p = write_note(title, _playbook(finding, probes, state),
                       priority=2, source=INGESTOR,
                       extra_frontmatter={"target": target})
        print(f"  wrote {p.name} ({target})")
        noted[target] = now.isoformat()
        written += 1

    state["noted"] = noted

    state["last_run"] = datetime.now(timezone.utc).isoformat()
    if not args.dry_run:
        save_state(INGESTOR, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
