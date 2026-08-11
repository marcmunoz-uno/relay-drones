"""Tests for the county_portal ingestor.

The load-bearing case is `test_blackout_is_detected`: upstream
`detect_regressions()` iterates `summary["portals"]`, so when that list is
empty it reports nothing and a total blackout goes unnoticed indefinitely.
This ingestor exists largely to close that hole, so the hole gets a test.
"""
from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

DAY = date(2026, 8, 10)
YESTERDAY = DAY - timedelta(days=1)


@pytest.fixture
def cp(monkeypatch, tmp_path: Path):
    """Point the ingestor at tmp dirs and return a freshly imported module."""
    replay = tmp_path / "autoskill_leads"
    replay.mkdir()
    monkeypatch.setenv("RELAY_DRONES_COUNTY_REPLAY_DIR", str(replay))
    monkeypatch.setenv("RELAY_DRONES_COUNTY_AUTOSKILL_ROOT", str(tmp_path / "autoskill"))
    monkeypatch.setenv("RELAY_DRONES_DB", str(tmp_path / "queue.db"))

    import importlib
    from relay_drones import config as config_mod
    importlib.reload(config_mod)
    from relay_drones.ingestors import county_portal as mod
    importlib.reload(mod)
    mod._TEST_REPLAY = replay  # convenience handle for tests
    return mod


def write_summary(mod, day: date, portals: list[dict], **extra) -> None:
    d = mod.REPLAY_DIR / day.isoformat()
    d.mkdir(parents=True, exist_ok=True)
    body = {
        "date": day.isoformat(),
        "elapsed_s": 12.3,
        "workers": 3,
        "totals": {
            "ok": sum(1 for p in portals if p.get("status") == "ok"),
            "ok_empty": sum(1 for p in portals if p.get("status") == "ok_empty"),
            "errors": sum(1 for p in portals if p.get("status") == "replay_error"),
            "total_records": sum(p.get("record_count", 0) for p in portals),
        },
        "portals": portals,
    }
    body.update(extra)
    (d / "summary.json").write_text(json.dumps(body))


def portal(market="Cleveland OH", deal="probate", status="ok", count=24, error=None):
    return {
        "market": market, "deal_type": deal, "status": status,
        "record_count": count, "elapsed_s": 1.5, "error": error,
    }


def kinds(signals) -> list[str]:
    return [s["kind"] for s in signals]


# ---------------------------------------------------------------- blackout


def test_blackout_is_detected(cp):
    """portals: [] is the exact shape detect_regressions() cannot see."""
    write_summary(cp, DAY, [])
    sigs = cp.detect_signals(DAY)
    assert kinds(sigs) == ["blackout"]
    assert sigs[0]["priority"] == 1
    assert sigs[0]["target"] == "county-portal:replay-blackout"


def test_blackout_suppresses_per_portal_signals(cp):
    """With zero portals there is nothing per-market to say — one note, not many."""
    write_summary(cp, YESTERDAY, [portal(count=200)])
    write_summary(cp, DAY, [])
    sigs = cp.detect_signals(DAY)
    assert kinds(sigs) == ["blackout"]


def test_blackout_note_names_the_billing_cause_path(cp):
    """The advisor must be steered to notify_human, not a code fix, for 402s."""
    write_summary(cp, DAY, [])
    body = cp.detect_signals(DAY)[0]["body"]
    assert "402" in body
    assert "notify_human" in body


# ------------------------------------------------------------------- stale


def test_stale_when_no_summary_for_today(cp):
    write_summary(cp, DAY - timedelta(days=5), [portal()])
    sigs = cp.detect_signals(DAY)
    assert kinds(sigs) == ["stale"]
    assert sigs[0]["target"] == "county-portal:replay-stale"


def test_yesterday_only_is_not_yet_stale(cp):
    """One missed day is within tolerance; the cron may simply not have run yet."""
    write_summary(cp, YESTERDAY, [portal()])
    assert cp.detect_signals(DAY) == []


# -------------------------------------------------------------- regression


def test_regression_detected_above_threshold(cp):
    write_summary(cp, YESTERDAY, [portal(count=200)])
    write_summary(cp, DAY, [portal(count=0, status="ok_empty")])
    sigs = cp.detect_signals(DAY)
    assert kinds(sigs) == ["regression"]
    assert sigs[0]["target"] == "county-portal:regression:cleveland-oh:probate"


def test_regression_ignored_below_threshold(cp):
    """A portal that only ever returns 3 records is too noisy to alert on."""
    write_summary(cp, YESTERDAY, [portal(count=3)])
    write_summary(cp, DAY, [portal(count=0, status="ok_empty")])
    assert cp.detect_signals(DAY) == []


def test_healthy_day_is_silent(cp):
    write_summary(cp, YESTERDAY, [portal(count=200)])
    write_summary(cp, DAY, [portal(count=198)])
    assert cp.detect_signals(DAY) == []


def test_new_portal_with_no_history_is_not_a_regression(cp):
    write_summary(cp, YESTERDAY, [])
    write_summary(cp, DAY, [portal(count=0, status="ok_empty")])
    assert kinds(cp.detect_signals(DAY)) == []


# ------------------------------------------------------------------- error


def test_replay_error_produces_signal(cp):
    write_summary(cp, YESTERDAY, [portal(count=200)])
    write_summary(cp, DAY, [portal(status="replay_error", count=0, error="timeout after 300s")])
    sigs = cp.detect_signals(DAY)
    assert kinds(sigs) == ["error"]
    assert "timeout after 300s" in sigs[0]["body"]


def test_error_takes_precedence_over_regression(cp):
    """An errored portal is an error, not a silent regression — never both."""
    write_summary(cp, YESTERDAY, [portal(count=200)])
    write_summary(cp, DAY, [portal(status="replay_error", count=0, error="boom")])
    assert kinds(cp.detect_signals(DAY)) == ["error"]


# ------------------------------------------------------------------ healed


def test_healed_sop_requests_a_draft_pr(cp):
    write_summary(
        cp, DAY, [portal(count=42)],
        heals=[{
            "market": "Memphis TN", "deal_type": "foreclosure",
            "status": "healed", "baseline_count": 0, "healed_count": 37,
        }],
    )
    sigs = cp.detect_signals(DAY)
    assert kinds(sigs) == ["healed"]
    assert "pr_open" in sigs[0]["body"]
    assert "draft" in sigs[0]["body"].lower()


def test_failed_heal_produces_no_review_note(cp):
    write_summary(
        cp, DAY, [portal(count=42)],
        heals=[{"market": "Memphis TN", "deal_type": "foreclosure", "status": "heal_timeout"}],
    )
    assert cp.detect_signals(DAY) == []


# ------------------------------------------------------------------ dedup


def test_seen_key_is_date_scoped_but_target_is_not(cp):
    """The two dedup layers must key differently.

    seen_key carries the date so a signal fires once per day; target omits it
    so attempted_fixes can suppress a problem already handed off twice.
    """
    write_summary(cp, DAY, [])
    write_summary(cp, DAY + timedelta(days=1), [])

    a = cp.detect_signals(DAY)[0]
    b = cp.detect_signals(DAY + timedelta(days=1))[0]

    assert a["seen_key"] != b["seen_key"]
    assert a["target"] == b["target"]


def test_signals_sorted_by_priority(cp):
    write_summary(cp, YESTERDAY, [portal(market="A ST", count=200), portal(market="B ST", count=200)])
    write_summary(
        cp, DAY,
        [
            portal(market="A ST", status="replay_error", count=0, error="boom"),
            portal(market="B ST", count=0, status="ok_empty"),
        ],
        heals=[{"market": "C ST", "deal_type": "probate", "status": "healed",
                "baseline_count": 0, "healed_count": 5}],
    )
    sigs = cp.detect_signals(DAY)
    priorities = [s["priority"] for s in sigs]
    assert priorities == sorted(priorities)


# ----------------------------------------------------------------- resilience


def test_corrupt_summary_is_treated_as_missing(cp):
    d = cp.REPLAY_DIR / DAY.isoformat()
    d.mkdir(parents=True)
    (d / "summary.json").write_text("{not json")
    write_summary(cp, DAY - timedelta(days=5), [portal()])
    assert kinds(cp.detect_signals(DAY)) == ["stale"]


def test_missing_replay_dir_exits_cleanly(cp, monkeypatch, tmp_path):
    monkeypatch.setattr(cp, "REPLAY_DIR", tmp_path / "nope")
    assert cp.main(["--dry-run"]) == 0
