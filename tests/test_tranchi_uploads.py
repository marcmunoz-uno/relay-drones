"""Tests for the tranchi_uploads ingestor.

All signal tests inject a snapshot, so nothing here touches the network or
the production database.

The load-bearing case is `test_silent_noop_*`: a pipeline that selects work,
uploads nothing and reports zero failures exits clean, so every downstream
check that keys on exit status or error count sees a healthy run.
"""
from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

DAY = date(2026, 8, 11)


@pytest.fixture
def tu(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("RELAY_DRONES_TRANCHI_LOG_DIR", str(tmp_path / "logs"))
    monkeypatch.setenv("RELAY_DRONES_TRANCHI_ENV", str(tmp_path / "tidb.env"))
    monkeypatch.setenv("RELAY_DRONES_DB", str(tmp_path / "queue.db"))
    import importlib
    from relay_drones import config as config_mod
    importlib.reload(config_mod)
    from relay_drones.ingestors import tranchi_uploads as mod
    importlib.reload(mod)
    return mod


def pipeline(name="motivated_seller", label="motivated-seller", exists=True,
             last_date=DAY.isoformat(), selected=None, uploaded=None, failed=None,
             photo_floor=None, skipped=None, imported=None):
    return {
        "name": name, "label": label, "path": f"/tmp/{name}.log", "exists": exists,
        "last_date": last_date, "selected": selected, "uploaded": uploaded,
        "failed": failed, "photo_floor": photo_floor, "skipped_photos": skipped,
        "imported": imported,
    }


def db(on_today=100, cat_ages=None, qc=None, reachable=True):
    return {
        "on_market_today": on_today,
        "category_age_days": {"tax_lien": 0} if cat_ages is None else cat_ages,
        "qc": qc if qc is not None else [("full_access_only", 1, on_today)],
        "reachable": reachable,
    }


def snap(pipelines=None, database=None):
    return {"db": database, "pipelines": pipelines or []}


def kinds(sigs):
    return [s["kind"] for s in sigs]


# -------------------------------------------------------------- silent noop


def test_silent_noop_detected(tu):
    """Selected > 0, uploaded 0, failed 0 — the failure with no error."""
    s = snap([pipeline(selected=21, uploaded=0, failed=0)], db())
    sigs = tu.detect_signals(DAY, s)
    assert "silent_noop" in kinds(sigs)
    sig = next(x for x in sigs if x["kind"] == "silent_noop")
    assert sig["priority"] == 1
    assert "21" in sig["title"]


def test_real_uploads_are_not_a_noop(tu):
    s = snap([pipeline(selected=21, uploaded=21, failed=0)], db())
    assert "silent_noop" not in kinds(tu.detect_signals(DAY, s))


def test_upload_failures_are_not_a_silent_noop(tu):
    """Failures are loud and handled elsewhere; this signal is for silence."""
    s = snap([pipeline(selected=21, uploaded=0, failed=21)], db())
    assert "silent_noop" not in kinds(tu.detect_signals(DAY, s))


def test_nothing_selected_is_not_a_noop(tu):
    """A genuinely quiet day selects nothing and uploads nothing."""
    s = snap([pipeline(selected=0, uploaded=0, failed=0)], db())
    assert "silent_noop" not in kinds(tu.detect_signals(DAY, s))


# ------------------------------------------------------------ pipeline stale


def test_pipeline_stale_when_last_run_is_old(tu):
    s = snap([pipeline(last_date="2026-08-04")], db())
    assert "pipeline_stale" in kinds(tu.detect_signals(DAY, s))


def test_pipeline_fresh_today_is_silent(tu):
    s = snap([pipeline(last_date=DAY.isoformat())], db())
    assert "pipeline_stale" not in kinds(tu.detect_signals(DAY, s))


def test_missing_log_is_not_reported_as_stale(tu):
    """An absent log means the pipeline isn't installed here, not that it broke."""
    s = snap([pipeline(exists=False, last_date=None)], db())
    assert kinds(tu.detect_signals(DAY, s)) == []


# --------------------------------------------------------------- photo gate


def test_stale_photo_gate_detected(tu):
    s = snap([pipeline(photo_floor=5, skipped=29)], db())
    sigs = tu.detect_signals(DAY, s)
    assert "stale_photo_gate" in kinds(sigs)
    sig = next(x for x in sigs if x["kind"] == "stale_photo_gate")
    assert "5" in sig["title"] and "29" in sig["body"]


def test_photo_gate_at_contract_floor_is_fine(tu):
    s = snap([pipeline(photo_floor=1, skipped=3)], db())
    assert "stale_photo_gate" not in kinds(tu.detect_signals(DAY, s))


def test_photo_gate_note_admits_the_ingestor_may_be_the_stale_one(tu):
    """The contract has moved before; don't let the drone assert it blindly."""
    s = snap([pipeline(photo_floor=5, skipped=29)], db())
    body = next(x for x in tu.detect_signals(DAY, s) if x["kind"] == "stale_photo_gate")["body"]
    assert "RELAY_DRONES_PHOTO_FLOOR" in body


# ------------------------------------------------------------ production db


def test_no_new_on_market_detected(tu):
    s = snap([pipeline()], db(on_today=0, qc=[]))
    assert "no_new_on_market" in kinds(tu.detect_signals(DAY, s))


def test_healthy_on_market_is_silent(tu):
    s = snap([pipeline()], db(on_today=2495))
    assert "no_new_on_market" not in kinds(tu.detect_signals(DAY, s))


def test_stale_category_detected(tu):
    """A dead category is invisible in site-wide totals, so it is asked about
    per category: tax_lien arriving daily otherwise masks lis_pendens having
    stopped months ago."""
    s = snap([pipeline()], db(on_today=2495,
                              cat_ages={"tax_lien": 0, "lis_pendens": 85}))
    sigs = tu.detect_signals(DAY, s)
    assert "stale_category" in kinds(sigs)
    sig = next(x for x in sigs if x["kind"] == "stale_category")
    assert "lis_pendens" in sig["title"] and "85" in sig["title"]
    assert sig["predicate"]["category"] == "lis_pendens"


def test_fresh_categories_are_silent(tu):
    s = snap([pipeline()], db(cat_ages={"tax_lien": 0, "foreclosure_auction": 1}))
    assert "stale_category" not in kinds(tu.detect_signals(DAY, s))


def test_long_dead_category_outranks_a_recently_stale_one(tu):
    s = snap([pipeline()], db(cat_ages={"probate": 8, "lis_pendens": 85}))
    sigs = [x for x in tu.detect_signals(DAY, s) if x["kind"] == "stale_category"]
    by_cat = {x["predicate"]["category"]: x["priority"] for x in sigs}
    assert by_cat["lis_pendens"] < by_cat["probate"]


def test_each_stale_category_gets_its_own_target(tu):
    """One dedup key per category, so fixing one does not silence the others."""
    s = snap([pipeline()], db(cat_ages={"probate": 20, "land_bank": 30}))
    sigs = [x for x in tu.detect_signals(DAY, s) if x["kind"] == "stale_category"]
    assert len({x["target"] for x in sigs}) == 2


def test_on_market_note_cites_pipeline_claims(tu):
    """Contradiction between claim and production is the useful part."""
    s = snap([pipeline(imported=50)], db(on_today=0, qc=[]))
    body = next(x for x in tu.detect_signals(DAY, s) if x["kind"] == "no_new_on_market")["body"]
    assert "imported=50" in body


def test_db_unreachable_skips_db_signals_but_keeps_log_signals(tu):
    s = snap([pipeline(selected=21, uploaded=0, failed=0)], None)
    k = kinds(tu.detect_signals(DAY, s))
    assert "silent_noop" in k
    assert "no_new_on_market" not in k and "no_new_off_market" not in k


# ------------------------------------------------------------ qc purgatory


def test_qc_purgatory_detected(tu):
    s = snap([pipeline()], db(on_today=100, qc=[("pending_review", 1, 90), ("full_access_only", 1, 10)]))
    assert "qc_purgatory" in kinds(tu.detect_signals(DAY, s))


def test_photos_unvalidated_counts_as_invisible(tu):
    s = snap([pipeline()], db(on_today=100, qc=[("full_access_only", 0, 100)]))
    assert "qc_purgatory" in kinds(tu.detect_signals(DAY, s))


def test_all_visible_is_silent(tu):
    s = snap([pipeline()], db(on_today=2495, qc=[("full_access_only", 1, 2495)]))
    assert kinds(tu.detect_signals(DAY, s)) == []


# ------------------------------------------------------------------- shape


def test_signals_sorted_by_priority(tu):
    s = snap([pipeline(selected=21, uploaded=0, failed=0, photo_floor=5, skipped=29)],
             db(on_today=0, cat_ages={"lis_pendens": 85}, qc=[]))
    p = [x["priority"] for x in tu.detect_signals(DAY, s)]
    assert p == sorted(p)


def test_targets_omit_the_date_for_attempted_fixes_dedup(tu):
    s = snap([pipeline(selected=21, uploaded=0, failed=0)], db())
    for sig in tu.detect_signals(DAY, s):
        assert DAY.isoformat() not in sig["target"]
        assert DAY.isoformat() in sig["seen_key"]


def test_notes_never_embed_credentials(tu, tmp_path):
    """Notes carry counts and table names; never the contents of tidb.env."""
    (tmp_path / "tidb.env").write_text("TIDB_PASSWORD=hunter2\nTIDB_USER=secretuser\n")
    s = snap([pipeline(selected=21, uploaded=0, failed=0)], db(on_today=0, cat_ages={"lis_pendens": 85}, qc=[]))
    for sig in tu.detect_signals(DAY, s):
        assert "hunter2" not in sig["body"]
        assert "secretuser" not in sig["body"]


# ------------------------------------------------------------ log parsing


def test_log_parser_reads_a_real_shaped_block(tu, tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "motivated_seller_pipeline.log").write_text(
        "=== MOTIVATED SELLER PIPELINE ===\n"
        "Date: 2026-08-11\n"
        "Probate scraped: 5 | Qualifying: 5\n"
        "Dedup removed: 1556\n"
        "Selected for upload: 21\n"
        "  probate_deals: 2\n"
        "Skipped (< 5 photos): 29\n"
        "Uploaded: 0 | Failed: 0\n"
    )
    got = tu.log_snapshot(tu.PIPELINES[0])
    assert got["last_date"] == "2026-08-11"
    assert got["selected"] == 21
    assert got["uploaded"] == 0 and got["failed"] == 0
    assert got["photo_floor"] == 5 and got["skipped_photos"] == 29


def test_log_parser_takes_the_most_recent_run(tu, tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "motivated_seller_pipeline.log").write_text(
        "Date: 2026-08-10\nSelected for upload: 22\nUploaded: 22 | Failed: 0\n"
        "Date: 2026-08-11\nSelected for upload: 21\nUploaded: 0 | Failed: 0\n"
    )
    got = tu.log_snapshot(tu.PIPELINES[0])
    assert got["last_date"] == "2026-08-11"
    assert got["selected"] == 21 and got["uploaded"] == 0


def test_missing_log_parses_to_absent(tu):
    got = tu.log_snapshot(tu.PIPELINES[0])
    assert got["exists"] is False and got["last_date"] is None


def test_timestamp_prefixed_log_reads_the_newest_line_not_the_oldest(tu, tmp_path):
    """Regression: `^` without re.M anchored to the start of the tail buffer,
    so a busy pipeline whose log window opened on an old day was reported
    stale. The newest timestamp in the window must win."""
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "tranchi_daily.log").write_text(
        "2026-07-22 09:00:00,000 [INFO] older run\n"
        "2026-08-10 09:00:00,000 [INFO] Imported:   50\n"
        "2026-08-11 09:07:58,680 [INFO] Imported:   50\n"
        "2026-08-11 09:07:58,680 [INFO] ==========\n"
    )
    got = tu.log_snapshot(tu.PIPELINES[1])
    assert got["last_date"] == "2026-08-11"


# ------------------------------------------------------- ingest recency

def test_ingest_stall_detected_despite_healthy_daily_count(tu):
    """The blind spot that motivated this check.

    Ingest that dies mid-morning leaves a large, healthy-looking row count
    dated today. Volume says fine; recency says dead. Both are true and only
    recency is actionable.
    """
    d = db(on_today=2495)
    d["on_market_age_hours"] = 17.3
    sigs = tu.detect_signals(DAY, snap([pipeline()], d))
    assert "ingest_stalled" in kinds(sigs)
    assert "no_new_on_market" not in kinds(sigs)


def test_fresh_ingest_is_silent(tu):
    d = db(on_today=2495)
    d["on_market_age_hours"] = 0.4
    assert kinds(tu.detect_signals(DAY, snap([pipeline()], d))) == []


def test_unknown_ingest_age_does_not_fire(tu):
    """No timestamp is not evidence of a stall."""
    d = db(on_today=2495)
    d["on_market_age_hours"] = None
    assert "ingest_stalled" not in kinds(tu.detect_signals(DAY, snap([pipeline()], d)))


# ----------------------------------------------------------- predicates

def test_db_signals_carry_a_predicate(tu):
    d = db(on_today=0, cat_ages={"lis_pendens": 85}, qc=[])
    d["on_market_age_hours"] = 20.0
    for sig in tu.detect_signals(DAY, snap([pipeline()], d)):
        if sig["kind"] in ("no_new_on_market", "stale_category", "ingest_stalled"):
            assert "predicate" in sig, sig["kind"]


def test_log_signals_carry_a_predicate(tu):
    s = snap([pipeline(selected=21, uploaded=0, failed=0, photo_floor=5, skipped=29)], db())
    for sig in tu.detect_signals(DAY, s):
        if sig["kind"] in ("silent_noop", "stale_photo_gate"):
            assert "predicate" in sig, sig["kind"]


def test_predicate_rejects_tables_outside_the_whitelist(tu):
    """Predicates round-trip through JSON, so identifiers are untrusted."""
    assert tu.evaluate_predicate({"kind": "row_count_min", "table": "users; DROP"}) is None
    assert tu.evaluate_predicate({"kind": "row_count_min", "table": "cash_buyer_pool"}) is None


def test_predicate_rejects_columns_outside_the_whitelist(tu):
    bad = {"kind": "max_age_below", "table": "on_market_properties", "column": "x`; --"}
    assert tu.evaluate_predicate(bad) is None


def test_unknown_predicate_kind_is_undeterminable_not_success(tu):
    assert tu.evaluate_predicate({"kind": "nonsense"}) is None


def test_log_predicate_resolves_from_the_log(tu, tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "motivated_seller_pipeline.log").write_text(
        "Date: 2026-08-11\nSelected for upload: 21\n"
        "Skipped (< 1 photos): 2\nUploaded: 21 | Failed: 0\n"
    )
    assert tu.evaluate_predicate(
        {"kind": "log_uploaded_min", "pipeline": "motivated_seller", "min": 1}) is True
    assert tu.evaluate_predicate(
        {"kind": "log_photo_floor_max", "pipeline": "motivated_seller", "max": 1}) is True


def test_log_predicate_still_false_while_broken(tu, tmp_path):
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    (log_dir / "motivated_seller_pipeline.log").write_text(
        "Date: 2026-08-11\nSelected for upload: 21\n"
        "Skipped (< 5 photos): 29\nUploaded: 0 | Failed: 0\n"
    )
    assert tu.evaluate_predicate(
        {"kind": "log_uploaded_min", "pipeline": "motivated_seller", "min": 1}) is False
    assert tu.evaluate_predicate(
        {"kind": "log_photo_floor_max", "pipeline": "motivated_seller", "max": 1}) is False


def test_missing_log_is_undeterminable(tu):
    assert tu.evaluate_predicate(
        {"kind": "log_uploaded_min", "pipeline": "motivated_seller"}) is None
