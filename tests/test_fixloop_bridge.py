"""Tests for the fix-loop bridge.

These are gate tests. Each one asserts that a specific way of starting an
unsafe or unterminating fix loop is refused, and that the refusal carries a
reason a human can act on.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

NOW = datetime(2026, 8, 12, 9, 0, tzinfo=timezone.utc)


def make_repo(path: Path, git: bool = True) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if git:
        subprocess.run(["git", "init", "-q", str(path)], check=True,
                       capture_output=True)
    return path


@pytest.fixture
def fb(monkeypatch, tmp_path: Path):
    repo = make_repo(tmp_path / "government-seized-scraper")
    monkeypatch.setenv("RELAY_DRONES_FIXLOOP_QUEUE", str(tmp_path / "pending"))
    monkeypatch.setenv("RELAY_DRONES_FIXLOOP_REPOS", str(repo))
    monkeypatch.setenv("RELAY_DRONES_DB", str(tmp_path / "queue.db"))
    import importlib
    from relay_drones import config as config_mod
    importlib.reload(config_mod)
    from relay_drones import attempted_fixes as af
    importlib.reload(af)
    from relay_drones import fixloop_bridge as mod
    importlib.reload(mod)
    mod.SIGNAL_ROUTES = dict(mod.SIGNAL_ROUTES, silent_noop=repo, no_new_off_market=repo)
    mod._repo = repo
    return mod


# Sentinel so `predicate=None` means "explicitly absent" rather than
# "unspecified, use the default" — the no-predicate gate is exactly what
# several of these tests need to exercise.
_UNSET = object()


def signal(kind="silent_noop", predicate=_UNSET, target=None, **kw):
    s = {
        "kind": kind,
        "title": "Pipeline selected 21 properties and uploaded 0",
        "body": "detector prose",
        "priority": 1,
        "target": target or f"tranchi-upload:{kind}",
        "predicate": {"kind": "log_uploaded_min", "pipeline": "motivated_seller", "min": 1}
        if predicate is _UNSET else predicate,
    }
    s.update(kw)
    return s


# ------------------------------------------------------------ happy path


def test_valid_signal_is_queued(fb):
    p = fb.enqueue(signal(), now=NOW)
    assert p.exists()
    t = json.loads(p.read_text())
    assert t["repo"] == str(fb._repo)
    assert t["predicate"]["kind"] == "log_uploaded_min"
    assert t["source"] == "relay-drones"


def test_ticket_puts_detector_prose_in_evidence(fb):
    """Downstream labels `evidence` untrusted; prose must not land in fields
    the author agent reads as instruction."""
    t = json.loads(fb.enqueue(signal(), now=NOW).read_text())
    assert t["evidence"] == "detector prose"
    assert "detector prose" not in t["expected"]


def test_priority_maps_to_severity(fb):
    assert json.loads(fb.enqueue(signal(), now=NOW).read_text())["severity"] == "high"
    t = fb.build_ticket(signal(priority=2), fb._repo, now=NOW)
    assert t["severity"] == "medium"


def test_dry_run_writes_nothing(fb):
    p = fb.enqueue(signal(), now=NOW, dry_run=True)
    assert not p.exists()


# ---------------------------------------------------------------- gates


def test_signal_without_predicate_is_refused(fb):
    """No oracle means no stopping condition. This is the core gate."""
    with pytest.raises(fb.Refused, match="no predicate"):
        fb.enqueue(signal(predicate=None), now=NOW)


def test_unrouted_signal_is_refused(fb):
    with pytest.raises(fb.Refused, match="no repository route"):
        fb.enqueue(signal(kind="totally_unknown"), now=NOW)


def test_repo_outside_allowlist_is_refused(fb, tmp_path):
    other = make_repo(tmp_path / "some-other-repo")
    fb.SIGNAL_ROUTES = dict(fb.SIGNAL_ROUTES, silent_noop=other)
    with pytest.raises(fb.Refused, match="allowlist"):
        fb.enqueue(signal(), now=NOW)


def test_non_git_target_is_refused(fb, tmp_path, monkeypatch):
    """The structural form of the edited-in-place exclusion."""
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    fb.SIGNAL_ROUTES = dict(fb.SIGNAL_ROUTES, silent_noop=plain)
    fb.REPO_ALLOWLIST = fb.REPO_ALLOWLIST | {str(plain)}
    with pytest.raises(fb.Refused, match="not a git work tree"):
        fb.enqueue(signal(), now=NOW)


def test_blooio_is_refused_with_an_explanation(fb, tmp_path):
    """Refusals must be legible, not look like an oversight."""
    target = tmp_path / "blooio_agent"
    fb.SIGNAL_ROUTES = dict(fb.SIGNAL_ROUTES, silent_noop=target)
    with pytest.raises(fb.Refused, match="edited in place"):
        fb.enqueue(signal(), now=NOW)


def test_already_satisfied_predicate_is_refused(fb):
    with pytest.raises(fb.Refused, match="already satisfied"):
        fb.enqueue(signal(), evaluator=lambda p: True, now=NOW)


def test_undeterminable_predicate_still_queues(fb):
    """None is not success. An unreachable oracle must not silently cancel
    a real fix, nor be read as resolution."""
    p = fb.enqueue(signal(), evaluator=lambda pred: None, now=NOW)
    assert p.exists()


def test_false_predicate_queues(fb):
    assert fb.enqueue(signal(), evaluator=lambda pred: False, now=NOW).exists()


def test_attempted_fixes_cap_refuses(fb):
    from relay_drones import attempted_fixes as af
    tgt = "tranchi-upload:silent_noop"
    af.record(target=tgt, action_kind="pr_open", outcome="failed")
    af.record(target=tgt, action_kind="pr_open", outcome="failed")
    with pytest.raises(fb.Refused, match="attempted_fixes"):
        fb.enqueue(signal(target=tgt), now=NOW)


# ---------------------------------------------------------------- batch


def test_enqueue_all_reports_refusals_with_reasons(fb):
    out = fb.enqueue_all([signal(), signal(kind="no_new_off_market", predicate=None)])
    assert len(out["queued"]) == 1
    assert len(out["refused"]) == 1
    kind, why = out["refused"][0]
    assert kind == "no_new_off_market"
    assert "no predicate" in why


def test_enqueue_all_does_not_abort_on_first_refusal(fb):
    out = fb.enqueue_all([
        signal(kind="unknown_a", predicate=None),
        signal(),
    ])
    assert len(out["queued"]) == 1
    assert len(out["refused"]) == 1


def test_default_queue_is_not_the_support_ticket_queue():
    """Cross-wiring guard.

    fixloop_runner takes its repo from an env var and ignores the ticket's
    own `repo` field, so a drone ticket in the support-ticket queue would be
    attempted against manus-tranchi-production whatever repo it names.
    """
    import importlib, os
    os.environ.pop("RELAY_DRONES_FIXLOOP_QUEUE", None)
    from relay_drones import fixloop_bridge as mod
    importlib.reload(mod)
    assert "hermes-tranchi-watcher" not in str(mod.QUEUE)
