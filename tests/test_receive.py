"""Tests for relay_drones.receive — remote signal intake (hermes note-drop)."""
from __future__ import annotations

import io
import time
from pathlib import Path

import pytest


@pytest.fixture
def rcv(monkeypatch, tmp_path: Path):
    """Redirect inbox + ingestor state to tmp dirs, return the receive module."""
    from relay_drones.ingestors import _lib

    monkeypatch.setattr(_lib, "INBOX", tmp_path / "inbox")
    monkeypatch.setattr(_lib, "STATE_DIR", tmp_path / "state")
    from relay_drones import receive

    return receive


def _run(rcv, monkeypatch, argv, stdin="evidence body"):
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    return rcv.main(argv)


def test_writes_note_with_target_frontmatter(rcv, monkeypatch, tmp_path: Path, capsys):
    assert _run(rcv, monkeypatch, [
        "--title", "Deal intake stalled", "--target", "tranchi-deal-intake",
    ]) == 0
    notes = list((tmp_path / "inbox").glob("*.md"))
    assert len(notes) == 1
    text = notes[0].read_text()
    assert "source: hermes" in text
    assert "target: tranchi-deal-intake" in text
    assert "priority: 2" in text
    assert "evidence body" in text
    # known target → investigation playbook appended
    assert "collect_spark.py" in text
    assert "push-to-tranchi" in text
    assert "suppressed" not in capsys.readouterr().out


def test_cooldown_suppresses_repeat_same_target(rcv, monkeypatch, tmp_path: Path, capsys):
    argv = ["--title", "Deal intake stalled", "--target", "tranchi-deal-intake"]
    assert _run(rcv, monkeypatch, argv) == 0
    assert _run(rcv, monkeypatch, argv) == 0  # second signal within cooldown
    assert len(list((tmp_path / "inbox").glob("*.md"))) == 1
    assert "suppressed" in capsys.readouterr().out


def test_different_target_not_suppressed(rcv, monkeypatch, tmp_path: Path):
    assert _run(rcv, monkeypatch, ["--title", "a", "--target", "t-one"]) == 0
    assert _run(rcv, monkeypatch, ["--title", "b", "--target", "t-two"]) == 0
    assert len(list((tmp_path / "inbox").glob("*.md"))) == 2


def test_cooldown_expiry_allows_new_note(rcv, monkeypatch, tmp_path: Path):
    argv = ["--title", "Deal intake stalled", "--target", "tranchi-deal-intake"]
    assert _run(rcv, monkeypatch, argv) == 0
    state = rcv.load_state(rcv.STATE_NAME)
    key = "hermes:tranchi-deal-intake"
    state[key]["last_received_epoch"] = time.time() - 7 * 3600
    rcv.save_state(rcv.STATE_NAME, state)
    assert _run(rcv, monkeypatch, argv) == 0
    assert len(list((tmp_path / "inbox").glob("*.md"))) == 2


def test_no_target_means_no_cooldown_and_no_playbook(rcv, monkeypatch, tmp_path: Path):
    argv = ["--title", "ad-hoc signal"]
    assert _run(rcv, monkeypatch, argv) == 0
    assert _run(rcv, monkeypatch, argv) == 0
    notes = list((tmp_path / "inbox").glob("*.md"))
    assert len(notes) == 2
    assert "target:" not in notes[0].read_text()


def test_empty_body_gets_placeholder(rcv, monkeypatch, tmp_path: Path):
    assert _run(rcv, monkeypatch, ["--title", "ping", "--target", "t"], stdin="") == 0
    note = next((tmp_path / "inbox").glob("*.md")).read_text()
    assert "empty body" in note


def test_unknown_target_gets_no_playbook(rcv, monkeypatch, tmp_path: Path):
    assert _run(rcv, monkeypatch, ["--title", "x", "--target", "something-else"]) == 0
    note = next((tmp_path / "inbox").glob("*.md")).read_text()
    assert "Local investigation context" not in note
