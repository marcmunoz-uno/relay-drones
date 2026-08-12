"""fixloop_bridge — turn a detected signal into a fix-loop ticket.

The detectors find problems; `fixloop.py` in hermes-tranchi-watcher authors
and adversarially verifies patches. Nothing connected the two, so every
finding terminated in an advisory. This is the connector.

## Why a predicate is mandatory

A fix loop needs a stopping condition, and "the verifier approved" is the
wrong one. The watcher's own history is the argument: dozens of correct,
tested, approved, pushed fixes, and 43 hours of a dark check, because
approval was never the same thing as the problem being gone.

So every ticket must carry a `predicate` — a machine-checkable statement of
what "fixed" means, evaluated against production. Unlike a test suite, an
agent cannot weaken it: `off_market_properties` gaining rows is a fact about
the world. A signal with no predicate is refused rather than enqueued
without an oracle.

The bridge is also the last gate before an autonomous patcher touches a
repository, so it enforces:

  * an explicit repo allowlist — anything unlisted is refused, not guessed
  * the target must be a real git work tree, which structurally excludes
    edited-in-place deployments where a merge cannot reach production
  * the predicate must not already be satisfied — nothing is queued for a
    problem that has resolved itself
  * `attempted_fixes` caps retries, so a problem the loop cannot solve
    escalates to a human instead of looping forever

Config:

  RELAY_DRONES_FIXLOOP_QUEUE   default ~/.hermes-tranchi-watcher/fixloop/pending
  RELAY_DRONES_FIXLOOP_REPOS   comma-separated allowlist override
"""
from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path

try:  # live layout
    import attempted_fixes  # type: ignore
except ImportError:  # packaged layout
    from relay_drones import attempted_fixes

# Deliberately NOT the support-ticket queue at
# ~/.hermes-tranchi-watcher/fixloop/pending.
#
# `fixloop_runner.process_pending` takes its repository from the
# FIXLOOP_TARGET_REPO environment variable and ignores any per-ticket field,
# so a drone ticket landing in that queue would be attempted against
# manus-tranchi-production regardless of which repo it names -- an author
# agent editing the prod site to fix an upload pipeline. Until the runner
# honours `ticket["repo"]`, these tickets live in a queue only a
# repo-aware runner reads.
QUEUE = Path(
    os.environ.get(
        "RELAY_DRONES_FIXLOOP_QUEUE",
        str(Path.home() / ".relay-drones" / "fixloop" / "pending"),
    )
).expanduser()

# Repositories an autonomous patcher may touch. Membership is a deliberate
# decision per repo, not a default.
_DEFAULT_REPOS = ",".join([
    str(Path.home() / "government-seized-scraper"),   # the upload pipelines
    str(Path.home() / "Developer" / "relay-drones"),  # the drones themselves
    str(Path.home() / "county_portal_browser_agent_autoskill"),
])

REPO_ALLOWLIST = {
    str(Path(p.strip()).expanduser())
    for p in os.environ.get("RELAY_DRONES_FIXLOOP_REPOS", _DEFAULT_REPOS).split(",")
    if p.strip()
}

# Targets deliberately excluded, with the reason surfaced on refusal so the
# exclusion is legible rather than looking like an oversight.
REPO_DENY_REASONS = {
    "blooio_agent": (
        "the live file is edited in place on the DGX Spark and is not a git "
        "checkout; its GitHub repo trails production by ~2,000 lines, so a "
        "merge reaches nothing and a deploy-by-overwrite would roll production "
        "back weeks"
    ),
}

# Which repository owns each signal kind.
SIGNAL_ROUTES = {
    "silent_noop": Path.home() / "government-seized-scraper",
    "stale_photo_gate": Path.home() / "government-seized-scraper",
    "no_new_off_market": Path.home() / "government-seized-scraper",
    "no_new_on_market": Path.home() / "government-seized-scraper",
    "ingest_stalled": Path.home() / "government-seized-scraper",
    "pipeline_stale": Path.home() / "government-seized-scraper",
    "blackout": Path.home() / "county_portal_browser_agent_autoskill",
    "regression": Path.home() / "county_portal_browser_agent_autoskill",
    "error": Path.home() / "county_portal_browser_agent_autoskill",
}


class Refused(Exception):
    """A ticket was not enqueued. The message is the reason, for a human."""


def _is_git_worktree(repo: Path) -> bool:
    """A merge can only reach production through a real checkout.

    This is the structural form of the blooio exclusion: a deployment that
    is edited in place has no work tree, so the fix loop's entire model --
    branch, verify, merge -- cannot apply to it.
    """
    if not repo.is_dir():
        return False
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
            capture_output=True, text=True, timeout=15,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return out.returncode == 0 and out.stdout.strip() == "true"


def route(signal: dict) -> Path | None:
    return SIGNAL_ROUTES.get(signal.get("kind"))


def build_ticket(signal: dict, repo: Path, *, now: datetime | None = None) -> dict:
    """Shape a signal into the flat schema fixloop_runner reads.

    `evidence` is labelled untrusted downstream, so detector prose stays in
    it rather than in fields the author agent reads as instruction.
    """
    now = now or datetime.now(timezone.utc)
    return {
        "ticket_id": f"drone-{signal['target'].replace(':', '-')}-{now.strftime('%Y%m%d')}",
        "reporter": "relay-drones",
        "title": signal["title"],
        "surface": signal.get("kind", "unknown"),
        "repro": [
            "Run the detector that produced this ticket",
            f"Evaluate the predicate: {json.dumps(signal.get('predicate'))}",
            "Observe that it evaluates false",
        ],
        "expected": "the predicate evaluates true against production",
        "actual": "the predicate evaluates false",
        "severity": "high" if signal.get("priority", 3) <= 1 else "medium",
        "evidence": signal.get("body", ""),
        "source": "relay-drones",
        # Extensions beyond the support-ticket schema.
        "repo": str(repo),
        "predicate": signal["predicate"],
        "target": signal["target"],
        "created_at": now.isoformat(),
    }


def enqueue(signal: dict, *, evaluator=None, now: datetime | None = None,
            dry_run: bool = False) -> Path:
    """Validate a signal and queue it for the fix loop.

    Raises Refused with a human-readable reason rather than silently
    dropping, so a refusal is reportable instead of invisible.
    """
    kind = signal.get("kind", "?")

    predicate = signal.get("predicate")
    if not predicate:
        raise Refused(
            f"signal '{kind}' carries no predicate — refusing to start a fix "
            "loop with no way to tell when it is done"
        )

    repo = route(signal)
    if repo is None:
        raise Refused(f"signal '{kind}' has no repository route")

    for marker, why in REPO_DENY_REASONS.items():
        if marker in str(repo):
            raise Refused(f"'{marker}' is excluded: {why}")

    if str(repo) not in REPO_ALLOWLIST:
        raise Refused(f"{repo} is not in the fix-loop repo allowlist")

    if not _is_git_worktree(repo):
        raise Refused(
            f"{repo} is not a git work tree — a branch-and-merge fix loop "
            "cannot deliver a change to it"
        )

    # Already resolved? Nothing to fix. None (undeterminable) is NOT success.
    if evaluator is not None:
        state = evaluator(predicate)
        if state is True:
            raise Refused(f"predicate for '{kind}' already satisfied — nothing to fix")

    skip, why = attempted_fixes.should_skip(signal["target"], since_hours=24)
    if skip:
        raise Refused(f"attempted_fixes: {why}")

    ticket = build_ticket(signal, repo, now=now)
    path = QUEUE / f"{(now or datetime.now(timezone.utc)).strftime('%Y%m%dT%H%M%SZ')}-{ticket['ticket_id']}.json"
    if not dry_run:
        QUEUE.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(ticket, indent=2))
    return path


def enqueue_all(signals: list[dict], *, evaluator=None, dry_run: bool = False) -> dict:
    """Enqueue what qualifies; report why the rest did not."""
    queued: list[str] = []
    refused: list[tuple[str, str]] = []
    for sig in signals:
        try:
            p = enqueue(sig, evaluator=evaluator, dry_run=dry_run)
            queued.append(p.name)
        except Refused as e:
            refused.append((sig.get("kind", "?"), str(e)))
    return {"queued": queued, "refused": refused}
