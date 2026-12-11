"""county_ingest_watch — semantic health for the internet-agents-api pipeline.

Complements systemd_watch (which catches hard unit failures) with the
signals the Render dashboard (county-ingest-monitor.onrender.com) surfaces:
API health, disabled timers, failing jobs, failing Tranchi uploads, stalled
ingest outputs, and a stale 5k cascade. Reuses the dashboard's own
collector — dashboard/collect_spark.py — so "what the monitor checks" and
"what the human sees" can never drift apart.

Checks (each finding has a stable target for attempted_fixes dedup):
  api-down          — 127.0.0.1:8099 healthz unreachable or not ok
  timer-disabled    — an *ingest.timer exists but is not enabled
  job-failed:<rcp>  — a recent job for the recipe ended in error/failed
  upload-failing:<r>— latest *_upload.json for the recipe has ok=false
  output-stalled    — no new ingest .jsonl in STALL_DAYS (weekly cadence +1)
  cascade-stale     — 5k cascade summary older than CASCADE_STALE_HOURS
  dashboard-down    — the public Render URL doesn't answer (priority 4)

Unit-failure signals (service inactive, ingest service failed) are left to
systemd_watch on purpose — one failure, one target, one note.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from relay_drones import attempted_fixes
from relay_drones.config import INBOX
from relay_drones.ingestors._lib import load_state, save_state, write_note

INGESTOR = "county_ingest_watch"
TARGET_PREFIX = "county-ingest"
INBOX_BACKPRESSURE = 8

DASH_DIR = Path(os.environ.get(
    "COUNTY_INGEST_DASH_DIR",
    str(Path.home() / "internet-agents-api" / "dashboard")))
REPO = os.environ.get(
    "COUNTY_INGEST_REPO", str(Path.home() / "internet-agents-api"))
STALL_DAYS = float(os.environ.get("COUNTY_INGEST_STALL_DAYS", "8"))
CASCADE_STALE_HOURS = float(os.environ.get(
    "COUNTY_INGEST_CASCADE_STALE_HOURS", "96"))
JOB_LOOKBACK = int(os.environ.get("COUNTY_INGEST_JOB_LOOKBACK", "25"))
DASHBOARD_URL = os.environ.get(
    "COUNTY_INGEST_DASHBOARD_URL", "https://county-ingest-monitor.onrender.com/")


def _pending_inbox_count() -> int:
    return sum(1 for p in INBOX.glob("*.md") if p.parent == INBOX)


def _collect() -> dict:
    sys.path.insert(0, str(DASH_DIR))
    import collect_spark  # type: ignore
    return collect_spark.collect()


def _age_hours(ts) -> float | None:
    """Parse ISO or epoch timestamps into age-in-hours (None if unparseable)."""
    try:
        if isinstance(ts, (int, float)):
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(str(ts))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - dt).total_seconds() / 3600
    except (ValueError, OSError, OverflowError):
        return None


def _findings(data: dict) -> list[dict]:
    out: list[dict] = []

    health_err = (data.get("api") or {}).get("health_error")
    health_ok = bool((data.get("api") or {}).get("health", {}).get("ok"))
    if health_err or not health_ok:
        out.append({"check": "api-down", "target": f"{TARGET_PREFIX}:api-down",
                    "evidence": f"internet-agents API healthz failed: "
                                f"{health_err or 'response not ok'}. The whole "
                                "recipe pipeline depends on this service."})

    cron = data.get("cron") or {}
    enabled, total = cron.get("timers_enabled", 0), cron.get("timer_count", 0)
    if total and enabled < total:
        bad = [t["unit"] for t in data.get("timers", [])
               if t.get("enabled") != "enabled"]
        out.append({"check": "timer-disabled",
                    "target": f"{TARGET_PREFIX}:timer-disabled",
                    "evidence": f"{enabled}/{total} ingest timers enabled. "
                                f"Not enabled: {', '.join(bad)}. Counties on "
                                "disabled timers silently stop ingesting."})

    for j in (data.get("jobs") or [])[:JOB_LOOKBACK]:
        status = (j.get("status") or "").lower()
        if status not in ("error", "failed"):
            continue
        recipe = j.get("recipe") or "unknown"
        out.append({"check": "job-failed",
                    "target": f"{TARGET_PREFIX}:job-failed:{recipe}",
                    "evidence": f"recent job for recipe {recipe!r} ended "
                                f"status={status}: {str(j.get('error'))[:400]}. "
                                f"params={json.dumps(j.get('params'))[:200]}"})

    latest_upload: dict[str, dict] = {}
    for u in data.get("uploads") or []:
        latest_upload.setdefault(u.get("recipe") or "?", u)
    for recipe, u in latest_upload.items():
        if u.get("ok") is False:
            out.append({"check": "upload-failing",
                        "target": f"{TARGET_PREFIX}:upload-failing:{recipe}",
                        "evidence": f"latest Tranchi upload for {recipe!r} "
                                    f"({u.get('name')}) has ok=false. Leads are "
                                    "scraped but not reaching Tranchi."})

    jsonl = [f for f in data.get("ingest_files") or []
             if f.get("name", "").endswith(".jsonl")
             and "reject" not in f["name"] and "progress" not in f["name"]]
    if jsonl:
        newest = max(f.get("mtime", 0) for f in jsonl)
        age_h = _age_hours(newest)
        if age_h is not None and age_h > STALL_DAYS * 24:
            out.append({"check": "output-stalled",
                        "target": f"{TARGET_PREFIX}:output-stalled",
                        "evidence": f"newest ingest .jsonl is {age_h / 24:.1f} "
                                    f"days old (threshold {STALL_DAYS}d). Weekly "
                                    "recipes are enabled but nothing is landing "
                                    "in ~/.internet-agents-api/ingest/."})

    cascade = data.get("cascade") or {}
    last = (cascade.get("last") or {}).get("ts")
    if last:
        age_h = _age_hours(last)
        if age_h is not None and age_h > CASCADE_STALE_HOURS:
            out.append({"check": "cascade-stale",
                        "target": f"{TARGET_PREFIX}:cascade-stale",
                        "evidence": f"5k cascade last completed market was "
                                    f"{age_h:.0f}h ago (threshold "
                                    f"{CASCADE_STALE_HOURS}h). Check the "
                                    "county-ingest-5k-cadence timer and "
                                    "run_5k_now.log."})
    return out


def _dashboard_finding() -> dict | None:
    try:
        with urllib.request.urlopen(DASHBOARD_URL, timeout=45) as r:
            if r.status < 400:
                return None
            code = r.status
    except Exception as e:
        code = f"{type(e).__name__}: {e}"
    return {"check": "dashboard-down", "target": f"{TARGET_PREFIX}:dashboard-down",
            "priority": 4,
            "evidence": f"{DASHBOARD_URL} returned {code}. Data pipeline may be "
                        "fine — this is the Render dashboard / Tailscale Funnel "
                        "/ status_gateway chain."}


def _playbook(finding: dict) -> str:
    return f"""## Evidence

Check: `{finding['check']}`
{finding['evidence']}

Dashboard: {DASHBOARD_URL} (same data this finding was derived from)

## How to decide the action_kind

- Transient service/API issue (service inactive, connection refused, a wedged
  chrome) → `action_kind: "restart_user_service"`: read
  `journalctl --user -u <unit> -n 80`, then `systemctl --user reset-failed
  <unit> && systemctl --user start <unit>`. Don't restart when the journal
  shows a deterministic code error.
- Code bug (traceback in a recipe, schema drift in a county payload, upload
  client error) → `action_kind: "pr_open"` with `repo_root: "{REPO}"`.
  Tests: `cd {REPO} && .venv/bin/python -m pytest tests -q`. Open the PR as
  a draft with `--label autofix`. This repo auto-merges through the same
  gate chain as DGX-Scrapers: unit tests + paths-guard (autofix PRs may only
  touch internet_agents_api/, scripts/, dashboard/, tests/) + a live canary
  that boots the PR's API on a scratch port and runs a real recipe job.
  The autofix-merger daemon merges when all three are green. NEVER touch
  .github/** in an autofix PR — paths-guard blocks the merge.
- County site redesign / login wall / Tranchi API change / credentials →
  `action_kind: "notify_human"`.
"""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)

    if _pending_inbox_count() >= INBOX_BACKPRESSURE:
        print(f"[county_ingest_watch] inbox has "
              f"{_pending_inbox_count()} pending — skip")
        return 0

    state = load_state(INGESTOR)
    noted: dict = state.get("noted") or {}
    now = datetime.now(timezone.utc)

    try:
        data = _collect()
    except Exception as e:
        findings = [{"check": "collector-broken",
                     "target": f"{TARGET_PREFIX}:collector-broken",
                     "evidence": f"collect_spark.collect() raised "
                                 f"{type(e).__name__}: {e}. The dashboard "
                                 "collector itself is broken."}]
    else:
        findings = _findings(data)
        dash = _dashboard_finding()
        if dash:
            findings.append(dash)

    if not findings:
        print("[county_ingest_watch] healthy")
        state["last_run"] = now.isoformat()
        if not args.dry_run:
            save_state(INGESTOR, state)
        return 0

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
                    print(f"  suppress {target} — already noted recently")
                    continue
            except ValueError:
                pass
        title = f"County ingest pipeline: {finding['check']}"
        if args.dry_run:
            print(f"  [dry-run] would write: {title} ({target})")
            continue
        p = write_note(title, _playbook(finding),
                       priority=finding.get("priority", 2), source=INGESTOR,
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
