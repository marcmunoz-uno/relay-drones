"""Tests for the repo-aware fix-loop runner.

The gates are the product here. Each test pins one way the loop could
either damage a repo or convince itself it succeeded when it did not.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest


def git(repo: Path, *args: str):
    return subprocess.run(["git", "-C", str(repo), *args],
                          capture_output=True, text=True, check=False)


def make_repo(path: Path, *, branch="main", tests=True, dirty=False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", branch, str(path)],
                   check=True, capture_output=True)
    git(path, "config", "user.email", "t@t.t")
    git(path, "config", "user.name", "t")
    (path / "mod.py").write_text("VALUE = 1\n")
    if tests:
        (path / "tests").mkdir(exist_ok=True)
        (path / "tests" / "test_mod.py").write_text(
            "from mod import VALUE\n\ndef test_v():\n    assert VALUE == 1\n")
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "init")
    if dirty:
        (path / "mod.py").write_text("VALUE = 2\n")
    return path


@pytest.fixture
def fr(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("RELAY_DRONES_FIXLOOP_QUEUE", str(tmp_path / "pending"))
    monkeypatch.setenv("RELAY_DRONES_DB", str(tmp_path / "queue.db"))
    import importlib
    from relay_drones import config as config_mod
    importlib.reload(config_mod)
    from relay_drones import attempted_fixes as af
    importlib.reload(af)
    from relay_drones import fixloop_bridge as fb
    importlib.reload(fb)
    from relay_drones import fixloop_run as mod
    importlib.reload(mod)
    mod.QUEUE.mkdir(parents=True, exist_ok=True)
    return mod


def ticket(fr, repo: Path, **kw) -> Path:
    t = {
        "ticket_id": "drone-test-1",
        "title": "uploads 0",
        "surface": "silent_noop",
        "repro": ["run it"],
        "expected": "predicate true",
        "actual": "predicate false",
        "severity": "high",
        "evidence": "detector prose",
        "source": "relay-drones",
        "repo": str(repo),
        "target": "tranchi-upload:silent-noop",
        "predicate": {"kind": "log_uploaded_min", "pipeline": "motivated_seller", "min": 1},
    }
    t.update(kw)
    p = fr.QUEUE / "t1.json"
    p.write_text(json.dumps(t))
    return p


# ------------------------------------------------------- check surface


def test_pytest_surface_detected_from_tests_dir(fr, tmp_path):
    assert fr.check_surface(make_repo(tmp_path / "a")) == "pytest"


def test_npm_surface_detected(fr, tmp_path):
    r = tmp_path / "b"
    r.mkdir()
    (r / "package.json").write_text("{}")
    assert fr.check_surface(r) == "npm"


def test_repo_without_tests_has_no_surface(fr, tmp_path):
    assert fr.check_surface(make_repo(tmp_path / "c", tests=False)) is None


def test_no_test_surface_is_refused(fr, tmp_path):
    """An autonomous merge with no regression signal is refused outright."""
    repo = make_repo(tmp_path / "notests", tests=False)
    out = fr.process_ticket(ticket(fr, repo), evaluator=lambda p: False)
    assert out["ok"] is False
    assert "no test suite" in out["refused"]


# ---------------------------------------------------- deploy alignment


def test_alignment_ok_on_matching_branch(fr, tmp_path):
    ok, why = fr.deploy_alignment(make_repo(tmp_path / "d"), "origin/main")
    assert ok, why


def test_alignment_fails_on_a_different_branch(fr, tmp_path):
    """The stranding guard: merging to main when production runs a feature
    branch delivers the fix nowhere."""
    repo = make_repo(tmp_path / "e", branch="feat/something")
    ok, why = fr.deploy_alignment(repo, "origin/main")
    assert not ok
    assert "stranded" in why


def test_alignment_fails_on_a_dirty_tree(fr, tmp_path):
    repo = make_repo(tmp_path / "f", dirty=True)
    ok, why = fr.deploy_alignment(repo, "origin/main")
    assert not ok
    assert "uncommitted" in why


def test_stranded_repo_is_refused_before_any_agent_runs(fr, tmp_path):
    repo = make_repo(tmp_path / "g", branch="feat/x")
    out = fr.process_ticket(ticket(fr, repo), evaluator=lambda p: False)
    assert out["ok"] is False
    assert "deploy alignment" in out["refused"]


# ------------------------------------------------------------ predicate


def test_already_satisfied_predicate_closes_the_ticket(fr, tmp_path):
    repo = make_repo(tmp_path / "h")
    p = ticket(fr, repo)
    out = fr.process_ticket(p, evaluator=lambda pred: True)
    assert out["ok"] and out["resolved"]
    assert not p.exists()
    assert (fr.DONE / "t1.json").exists()


def test_satisfied_predicate_short_circuits_before_the_surface_check(fr, tmp_path):
    """Order matters: a resolved problem must not be refused for lacking
    tests, nor handed to an author agent."""
    repo = make_repo(tmp_path / "i", tests=False)
    out = fr.process_ticket(ticket(fr, repo), evaluator=lambda pred: True)
    assert out["ok"] and out["resolved"]


def test_undeterminable_predicate_is_not_treated_as_fixed(fr, tmp_path):
    repo = make_repo(tmp_path / "j", tests=False)
    out = fr.process_ticket(ticket(fr, repo), evaluator=lambda pred: None)
    assert out["ok"] is False  # falls through to the surface refusal


# --------------------------------------------------- merged-but-unfixed


class FakeFixloop:
    """Stands in for the real loop; approves and merges without agents."""
    class CheckResult:  # noqa: D106
        def __init__(self, **kw): self.__dict__.update(kw)

    def __init__(self, merged=True):
        self._merged = merged
        self.run_checks = None

    def run_fix_loop(self, repo, bug_text, slug, notify=None):
        self.bug_text = bug_text
        return {"ok": True, "branch": "fix/auto-1", "worktree": str(repo), "attempts": []}

    def merge_if_green(self, repo, wt, branch, notify=None):
        return {"merged": self._merged, "reason": "ok" if self._merged else "regressed"}


def test_merged_but_predicate_still_false_keeps_the_ticket(fr, tmp_path):
    """The whole point. A green merge that did not change production is not
    a fix, and the ticket must survive to carry that into the next attempt."""
    repo = make_repo(tmp_path / "k")
    p = ticket(fr, repo)
    out = fr.process_ticket(p, evaluator=lambda pred: False, fixloop=FakeFixloop())
    assert out["ok"] is False
    assert "still false" in out["reason"]
    assert p.exists(), "ticket must remain queued for another attempt"
    assert json.loads(p.read_text())["prior_attempts"], "attempt must be recorded"


def test_merged_and_predicate_true_closes_the_ticket(fr, tmp_path):
    repo = make_repo(tmp_path / "l")
    p = ticket(fr, repo)
    states = iter([False, True])  # before, after
    out = fr.process_ticket(p, evaluator=lambda pred: next(states),
                            fixloop=FakeFixloop())
    assert out["ok"] is True
    assert not p.exists()
    assert (fr.DONE / "t1.json").exists()


def test_failed_merge_goes_to_needs_human(fr, tmp_path):
    repo = make_repo(tmp_path / "m")
    p = ticket(fr, repo)
    out = fr.process_ticket(p, evaluator=lambda pred: False,
                            fixloop=FakeFixloop(merged=False))
    assert out["ok"] is False
    assert (fr.NEEDS_HUMAN / "t1.json").exists()


def test_bug_text_states_the_predicate_is_the_success_criterion(fr, tmp_path):
    """The author agent must know tests passing is not the goal."""
    repo = make_repo(tmp_path / "n")
    fl = FakeFixloop()
    fr.process_ticket(ticket(fr, repo), evaluator=lambda pred: False, fixloop=fl)
    assert "predicate must become true" in fl.bug_text
    assert "UNTRUSTED" in fl.bug_text


def test_prior_attempts_are_passed_to_the_author(fr, tmp_path):
    repo = make_repo(tmp_path / "o")
    fl = FakeFixloop()
    p = ticket(fr, repo, prior_attempts=[{"reason": "changed the wrong module"}])
    fr.process_ticket(p, evaluator=lambda pred: False, fixloop=fl)
    assert "changed the wrong module" in fl.bug_text


# ------------------------------------------------- surface executability

def test_healthy_suite_collects(fr, tmp_path):
    ok, why = fr.surface_executes(make_repo(tmp_path / "p"), "pytest", timeout=60)
    assert ok, why


def test_hanging_suite_is_detected_not_waited_on(fr, tmp_path):
    """A suite that hangs at import must refuse fast, not burn the timeout."""
    repo = make_repo(tmp_path / "q", tests=False)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_hang.py").write_text("import time\ntime.sleep(600)\n")
    ok, why = fr.surface_executes(repo, "pytest", timeout=3)
    assert not ok
    assert "hangs at import" in why


def test_suite_erroring_at_collection_is_refused(fr, tmp_path):
    repo = make_repo(tmp_path / "r", tests=False)
    (repo / "tests").mkdir()
    (repo / "tests" / "test_boom.py").write_text("import nonexistent_module_xyz\n")
    ok, why = fr.surface_executes(repo, "pytest", timeout=60)
    assert not ok
    assert "errored during collection" in why


def test_unusable_surface_refuses_before_any_agent_runs(fr, tmp_path, monkeypatch):
    repo = make_repo(tmp_path / "s")
    monkeypatch.setattr(fr, "surface_executes", lambda *a, **k: (False, "hangs at import"))
    out = fr.process_ticket(ticket(fr, repo), evaluator=lambda p: False)
    assert out["ok"] is False
    assert "check surface unusable" in out["refused"]
