"""tranchi_uploads — assert that new properties reach the site every day.

The intake pipelines run on their own LaunchAgents and write logs. Nothing
compares what they *claim* against what actually landed in production, and
the gap between those two is where outages live: a pipeline that selects 21
properties, uploads 0, reports `Failed: 0` and exits clean looks identical
to a quiet day.

So this checks both sides and cross-references them:

  production   bounded COUNTs against TiDB, grouped by day
  pipelines    the tail of each intake log

Signals, highest severity first:

  pipeline_stale     an intake job wrote no log entry for today
  silent_noop        a job selected rows to upload and uploaded none, with
                     zero failures — the failure mode with no error
  no_new_on_market   zero new on-market rows landed today
  no_new_off_market  zero new off-market rows in N days
  qc_purgatory       rows landed but are not investor-visible (failed QC,
                     or photosValidated = 0)
  stale_photo_gate   a pipeline is filtering on a photo floor higher than
                     the current contract

Two rules this module must never break:

  1. **Bounded reads only.** `on_market_properties` is ~437k rows and
     `property_uploads` ~1.5M. Every query here is a COUNT or a small
     GROUP BY with a date predicate — never an unbounded SELECT, which
     OOMs the worker process.
  2. **Never put credentials in a note.** Notes carry counts and table
     names. The env file path may be named; its contents never are.

The DB driver is an optional dependency, in keeping with the project's
stdlib-only rule: without `pymysql` the log-derived signals still work and
the database ones are skipped with a warning.

Config:

  RELAY_DRONES_TRANCHI_ENV          default ~/.tranchi/tidb.env
  RELAY_DRONES_TRANCHI_LOG_DIR      default ~/.openclaw/logs
  RELAY_DRONES_ON_MARKET_MIN        default 1     (min new rows/day)
  RELAY_DRONES_OFF_MARKET_STALE_DAYS default 3
  RELAY_DRONES_PHOTO_FLOOR          default 1     (current contract)
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

# Co-located layout FIRST, package second. The order matters: relay-drones is
# usually pip-installed, so `relay_drones` is importable from anywhere --
# including from inside a separate live deployment. Trying the package first
# therefore hijacks the live tree and writes notes into the package's inbox,
# where no triage daemon is watching and they are silently never processed.
#
# A bare `_lib` only resolves when this file is run as a script from its own
# directory, which is exactly the live layout. Under `-m` it does not resolve
# and we correctly fall through to the package.
try:  # live layout (~/agent-loop/ingestors/, run as a script)
    from _lib import load_state, save_state, write_note  # type: ignore

    import attempted_fixes  # type: ignore
    from config import INBOX  # type: ignore
except ImportError:  # packaged layout (relay-drones)
    from relay_drones import attempted_fixes
    from relay_drones.config import INBOX
    from relay_drones.ingestors._lib import load_state, save_state, write_note

INGESTOR = "tranchi_uploads"

TIDB_ENV = Path(
    os.environ.get("RELAY_DRONES_TRANCHI_ENV", str(Path.home() / ".tranchi" / "tidb.env"))
).expanduser()

LOG_DIR = Path(
    os.environ.get("RELAY_DRONES_TRANCHI_LOG_DIR", str(Path.home() / ".openclaw" / "logs"))
).expanduser()

ON_MARKET_MIN = int(os.environ.get("RELAY_DRONES_ON_MARKET_MIN", "1"))
OFF_MARKET_STALE_DAYS = int(os.environ.get("RELAY_DRONES_OFF_MARKET_STALE_DAYS", "3"))

# Days without a new row in a given dealCategory before it counts as dead.
# Categories are fed by independent pipelines, so this is asked per category:
# tax_lien arriving daily otherwise masks lis_pendens having stopped in May.
CATEGORY_STALE_DAYS = int(os.environ.get("RELAY_DRONES_CATEGORY_STALE_DAYS", "7"))

# Hours without a single new row before intake counts as stalled.
#
# A per-day COUNT cannot see this. Ingest that dies at 07:00 still leaves a
# healthy-looking few thousand rows dated today, so the daily check stays
# quiet while nothing has arrived for hours. Recency is a separate question
# from volume and needs its own probe.
INGEST_STALL_HOURS = int(os.environ.get("RELAY_DRONES_INGEST_STALL_HOURS", "6"))

# The upload contract's photo floor. Lowered 5 -> 1 on 2026-06-29; any
# pipeline still filtering above this is discarding qualifying properties.
PHOTO_FLOOR = int(os.environ.get("RELAY_DRONES_PHOTO_FLOOR", "1"))

# qcStatus values that mean "an investor can actually see this".
VISIBLE_QC = {"full_access_only", "approved", "published", "visible"}

MAX_NEW_NOTES = 4
INBOX_BACKPRESSURE = 8

# Intake pipelines to check. `log` is relative to LOG_DIR.
PIPELINES = [
    {"name": "motivated_seller", "log": "motivated_seller_pipeline.log",
     "label": "motivated-seller (probate / land bank / lis pendens)"},
    {"name": "daily_tranchi", "log": "tranchi_daily.log",
     "label": "daily Tranchi pipeline (on-market intake)"},
]


def _pending_inbox_count() -> int:
    return sum(1 for p in INBOX.glob("*.md") if p.parent == INBOX)


# --------------------------------------------------------------------------
# production snapshot — bounded queries only
# --------------------------------------------------------------------------


def _load_env(path: Path) -> dict:
    """Parse a KEY=VALUE env file. Returned dict is never logged."""
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        return {}
    return out


def db_snapshot(today: date) -> dict | None:
    """Bounded per-day counts from production. None if unreachable.

    Every statement is a COUNT or a small grouped aggregate constrained by a
    date predicate. Nothing here can return a large result set.
    """
    try:
        import pymysql  # optional dependency
    except ImportError:
        print(f"[{INGESTOR}] pymysql not installed — skipping database signals")
        return None

    env = _load_env(TIDB_ENV)
    required = ("TIDB_HOST", "TIDB_PORT", "TIDB_USER", "TIDB_PASSWORD", "TIDB_DATABASE")
    if not all(env.get(k) for k in required):
        print(f"[{INGESTOR}] {TIDB_ENV} missing required keys — skipping database signals")
        return None

    try:
        conn = pymysql.connect(
            host=env["TIDB_HOST"], port=int(env["TIDB_PORT"]),
            user=env["TIDB_USER"], password=env["TIDB_PASSWORD"],
            database=env["TIDB_DATABASE"], ssl={"ssl": {}}, connect_timeout=20,
        )
    except Exception as e:  # network, auth, TLS — all non-fatal here
        print(f"[{INGESTOR}] database unreachable ({type(e).__name__}) — skipping database signals")
        return None

    snap: dict = {
        "on_market_today": 0, "category_age_days": {}, "qc": [],
        "on_market_age_hours": None, "reachable": True,
    }
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COUNT(*) FROM on_market_properties WHERE DATE(createdAt) = %s",
                (today.isoformat(),),
            )
            snap["on_market_today"] = int(cur.fetchone()[0])

            # Recency, asked of the server so a clock skew between this host
            # and TiDB cannot manufacture or mask a stall.
            cur.execute(
                "SELECT TIMESTAMPDIFF(SECOND, MAX(createdAt), NOW())/3600.0 "
                "FROM on_market_properties WHERE createdAt >= DATE_SUB(NOW(), INTERVAL 30 DAY)"
            )
            age = cur.fetchone()[0]
            snap["on_market_age_hours"] = float(age) if age is not None else None

            # `off_market_properties` is a dead legacy table (0 rows, ever).
            # Off-market deal flow lives in on_market_properties keyed by
            # dealCategory, so freshness has to be asked per category --
            # a healthy site-wide total hides a category that died weeks ago.
            # At most a handful of groups, so this stays a bounded read.
            cur.execute(
                "SELECT dealCategory, DATEDIFF(NOW(), MAX(createdAt)) "
                "FROM on_market_properties GROUP BY dealCategory"
            )
            snap["category_age_days"] = {
                str(c): int(d) for c, d in cur.fetchall() if d is not None
            }

            # Small grouped aggregate: at most a handful of (status, flag) pairs.
            cur.execute(
                "SELECT qcStatus, photosValidated, COUNT(*) FROM on_market_properties "
                "WHERE DATE(createdAt) = %s GROUP BY qcStatus, photosValidated",
                (today.isoformat(),),
            )
            snap["qc"] = [(str(q), int(p or 0), int(n)) for q, p, n in cur.fetchall()]
    except Exception as e:
        print(f"[{INGESTOR}] query failed ({type(e).__name__}) — partial database snapshot")
        snap["reachable"] = False
    finally:
        conn.close()

    return snap


# --------------------------------------------------------------------------
# pipeline log snapshot
# --------------------------------------------------------------------------

_RE_DATE = re.compile(r"^Date:\s*(\d{4}-\d{2}-\d{2})", re.M)
_RE_SELECTED = re.compile(r"^Selected for upload:\s*(\d+)", re.M)
_RE_SKIPPED = re.compile(r"^Skipped\s*\(<\s*(\d+)\s*photos?\):\s*(\d+)", re.M)
_RE_UPLOADED = re.compile(r"^Uploaded:\s*(\d+)\s*\|\s*Failed:\s*(\d+)", re.M)
_RE_IMPORTED = re.compile(r"Imported:\s*(\d+)")
# re.M is load-bearing: without it `^` anchors to the start of the whole tail
# buffer and we read the OLDEST line in the window instead of the newest,
# which reports a healthy pipeline as stale.
_RE_LOGDATE = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T]", re.M)


def log_snapshot(pipeline: dict, tail_bytes: int = 200_000) -> dict:
    """Parse the most recent run block out of one pipeline log."""
    path = LOG_DIR / pipeline["log"]
    out: dict = {
        "name": pipeline["name"], "label": pipeline["label"], "path": str(path),
        "exists": path.is_file(), "last_date": None, "selected": None,
        "uploaded": None, "failed": None, "photo_floor": None,
        "skipped_photos": None, "imported": None,
    }
    if not out["exists"]:
        return out

    try:
        # Binary, not text: TextIOWrapper.seek only accepts cookies from
        # tell(), so seeking it to a raw byte offset decodes from an
        # unpredictable position and silently yields the wrong tail.
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > tail_bytes:
                f.seek(size - tail_bytes)
                f.readline()  # discard the partial line we landed mid-way into
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return out

    dates = _RE_DATE.findall(text) or _RE_LOGDATE.findall(text)
    if dates:
        out["last_date"] = dates[-1]

    # Take the final occurrence of each metric — the most recent run.
    if m := _RE_SELECTED.findall(text):
        out["selected"] = int(m[-1])
    if m := _RE_UPLOADED.findall(text):
        out["uploaded"], out["failed"] = int(m[-1][0]), int(m[-1][1])
    if m := _RE_SKIPPED.findall(text):
        out["photo_floor"], out["skipped_photos"] = int(m[-1][0]), int(m[-1][1])
    if m := _RE_IMPORTED.findall(text):
        out["imported"] = max(int(x) for x in m[-6:])

    return out


def gather(today: date) -> dict:
    return {
        "db": db_snapshot(today),
        "pipelines": [log_snapshot(p) for p in PIPELINES],
    }


# --------------------------------------------------------------------------
# signal detection
# --------------------------------------------------------------------------


def detect_signals(today: date | None = None, snap: dict | None = None) -> list[dict]:
    """Signals worth a note. `snap` is injectable so tests need no DB."""
    today = today or date.today()
    snap = snap if snap is not None else gather(today)
    day = today.isoformat()
    signals: list[dict] = []

    db = snap.get("db")
    pipelines = snap.get("pipelines") or []

    # ---- per-pipeline log signals ----------------------------------------
    for p in pipelines:
        name, label = p["name"], p["label"]

        if not p["exists"]:
            continue

        if p["last_date"] and p["last_date"] != day:
            signals.append({
                "kind": "pipeline_stale",
                "seen_key": f"stale:{name}:{day}",
                "target": f"tranchi-upload:stale:{name}",
                "priority": 1,
                "title": f"Intake pipeline wrote nothing today — {label}",
                "body": (
                    f"The **{label}** pipeline has no log entry for {day}; its most "
                    f"recent run was **{p['last_date']}**.\n\n"
                    f"- Log: `{p['path']}`\n\n"
                    "Confirm whether the LaunchAgent fired and, if it did, where it died. "
                    "Read-only: prefer `service_health` (`launchctl list`) then `tail_log`. "
                    "Do not re-run the pipeline manually — a partial re-run can double-upload."
                ),
            })

        # The headline failure mode: work selected, nothing shipped, no error.
        if p["selected"] and p["uploaded"] == 0 and (p["failed"] or 0) == 0:
            signals.append({
                "kind": "silent_noop",
                "seen_key": f"noop:{name}:{day}",
                "target": f"tranchi-upload:silent-noop:{name}",
                "priority": 1,
                "title": f"Pipeline selected {p['selected']} properties and uploaded 0 — {label}",
                "body": (
                    f"**{label}** selected **{p['selected']}** properties for upload, "
                    f"uploaded **0**, and reported **0 failures**. The run exited clean, "
                    "so nothing downstream registers this as a problem.\n\n"
                    f"- Log: `{p['path']}`\n"
                    f"- Last run: {p['last_date']}\n"
                    + (f"- Also skipped {p['skipped_photos']} for having "
                       f"< {p['photo_floor']} photos\n" if p["skipped_photos"] else "")
                    + "\nZero uploaded with zero failed means the upload call is not being "
                    "reached at all — the loop is being skipped, short-circuited by a "
                    "dedup/history check, or gated behind a condition that is never true. "
                    "Find the branch between selection and the HTTP call that drops the "
                    "batch.\n\n"
                    "Read-only diagnosis: `config_inspect` the pipeline source and "
                    "`tail_log`. **Do not** trigger uploads or edit the pipeline — "
                    "propose the fix and use `notify_human`."
                ),
                "predicate": {"kind": "log_uploaded_min", "pipeline": name, "min": 1},
            })

        # A pipeline enforcing a stricter photo floor than the contract.
        if p["photo_floor"] is not None and p["photo_floor"] > PHOTO_FLOOR:
            signals.append({
                "kind": "stale_photo_gate",
                "seen_key": f"photogate:{name}:{day}",
                "target": f"tranchi-upload:photo-gate:{name}",
                "priority": 2,
                "title": f"Pipeline filters on {p['photo_floor']} photos, contract floor is {PHOTO_FLOOR} — {label}",
                "body": (
                    f"**{label}** is discarding properties with fewer than "
                    f"**{p['photo_floor']}** photos"
                    + (f" — {p['skipped_photos']} of them on the last run"
                       if p["skipped_photos"] else "")
                    + f". The upload contract's floor is **{PHOTO_FLOOR}**.\n\n"
                    f"- Log: `{p['path']}`\n\n"
                    "Every property between the two thresholds is being thrown away even "
                    "though it would be accepted. Confirm the pipeline's constant against "
                    "the current contract before changing anything — if the contract has "
                    "moved again, this ingestor's `RELAY_DRONES_PHOTO_FLOOR` is what is "
                    "stale, not the pipeline.\n\n"
                    "Read-only: `config_inspect`. Propose the constant change via "
                    "`config_edit_proposed`; do not edit the pipeline directly."
                ),
                "predicate": {
                    "kind": "log_photo_floor_max", "pipeline": name, "max": PHOTO_FLOOR,
                },
            })

    # ---- production ground truth ------------------------------------------
    if db and db.get("reachable"):
        on_today = db["on_market_today"]
        if on_today < ON_MARKET_MIN:
            claimed = ", ".join(
                f"{p['label']} imported={p['imported']}"
                for p in pipelines if p.get("imported")
            )
            signals.append({
                "kind": "no_new_on_market",
                "seen_key": f"noonmarket:{day}",
                "target": "tranchi-upload:no-new-on-market",
                "priority": 1,
                "title": "No new on-market properties reached production today",
                "body": (
                    f"`on_market_properties` gained **{on_today}** rows with "
                    f"`createdAt` = {day} (floor is {ON_MARKET_MIN}).\n\n"
                    + (f"Pipelines nonetheless reported work done: {claimed}.\n\n"
                       if claimed else "")
                    + "The site shows investors no new on-market inventory today. "
                    "Establish whether intake stopped upstream (scraper produced nothing) "
                    "or the write path is failing after a successful scrape — the "
                    "`property_uploads` table is the intake side and "
                    "`on_market_properties` is what the site reads.\n\n"
                    "Read-only diagnosis. Do not re-run uploads."
                ),
                "predicate": {
                    "kind": "row_count_today_min", "table": "on_market_properties",
                    "min": max(ON_MARKET_MIN, 1),
                },
            })

        # Volume and recency are different questions. A pipeline that dies
        # mid-morning leaves today's count looking healthy for the rest of
        # the day, so this must not be folded into the count check above.
        age = db.get("on_market_age_hours")
        if age is not None and age >= INGEST_STALL_HOURS:
            signals.append({
                "kind": "ingest_stalled",
                "seen_key": f"stalled:{day}",
                "target": "tranchi-upload:ingest-stalled",
                "priority": 1,
                "title": f"On-market ingest has produced nothing for {age:.1f}h",
                "body": (
                    f"The newest row in `on_market_properties` is **{age:.1f} hours old** "
                    f"(threshold {INGEST_STALL_HOURS}h), while today's row count is "
                    f"**{db['on_market_today']}**.\n\n"
                    "Both facts are true at once, and that combination is the point: a "
                    "healthy-looking daily total says nothing about whether rows are still "
                    "arriving. Ingest stopped part-way through the day.\n\n"
                    "Check `MAX(updatedAt)` before concluding the whole pipeline is down — "
                    "if updates are recent then QC and the sweeper are alive and this is an "
                    "ingest-side stall specifically. Saying 'the pipeline is stalled' when "
                    "only intake has stopped overstates it.\n\n"
                    "Read-only diagnosis. Do not re-run intake — a partial re-run can "
                    "double-insert."
                ),
                "predicate": {
                    "kind": "max_age_below", "table": "on_market_properties",
                    "column": "createdAt", "hours": INGEST_STALL_HOURS,
                },
            })

        # Per-category freshness. Site-wide totals are dominated by whichever
        # category is healthiest, so a dead one is invisible in aggregate --
        # tax_lien arriving daily masks lis_pendens having stopped in May.
        for cat, age_days in sorted((db.get("category_age_days") or {}).items()):
            if age_days < CATEGORY_STALE_DAYS:
                continue
            signals.append({
                "kind": "stale_category",
                "seen_key": f"stalecat:{cat}:{day}",
                "target": f"tranchi-upload:stale-category:{cat}",
                "priority": 1 if age_days >= CATEGORY_STALE_DAYS * 3 else 2,
                "title": f"No new '{cat}' deals in {age_days} days",
                "body": (
                    f"The newest `{cat}` row in `on_market_properties` is "
                    f"**{age_days} days old** (threshold {CATEGORY_STALE_DAYS}).\n\n"
                    "Deal categories each have their own pipeline, so one going quiet "
                    "does not move the site-wide totals — a healthy overall row count "
                    "can sit on top of a category that stopped weeks ago.\n\n"
                    "Work backwards: does the source file for this category still get "
                    "refreshed, does its scraper still return rows, and does the upload "
                    "API accept them or skip them as duplicates? An upload reporting "
                    "`imported=0, skipped=N` means the addresses were already in the "
                    "database — which points upstream at a stale source, not at the "
                    "uploader.\n\n"
                    "Read-only diagnosis. Do not backfill."
                ),
                "predicate": {
                    "kind": "category_max_age_below", "category": cat,
                    "days": CATEGORY_STALE_DAYS,
                },
            })

        # Landed, but not visible.
        invisible = sum(n for q, pv, n in db["qc"] if q not in VISIBLE_QC or pv == 0)
        total = sum(n for _, _, n in db["qc"])
        if total and invisible > total * 0.5:
            mix = ", ".join(f"{q}/photosValidated={pv}: {n}" for q, pv, n in db["qc"])
            signals.append({
                "kind": "qc_purgatory",
                "seen_key": f"qc:{day}",
                "target": "tranchi-upload:qc-purgatory",
                "priority": 2,
                "title": f"{invisible} of {total} new properties are not investor-visible",
                "body": (
                    f"Of **{total}** on-market rows created {day}, **{invisible}** are in a "
                    "state investors cannot see — either a `qcStatus` outside "
                    f"{sorted(VISIBLE_QC)} or `photosValidated = 0`.\n\n"
                    f"- Breakdown: {mix}\n\n"
                    "Rows are landing but not surfacing, which looks like healthy intake on "
                    "every dashboard that counts inserts. Determine whether QC is genuinely "
                    "rejecting them or whether a status value changed meaning.\n\n"
                    "Read-only diagnosis. Do not mutate `qcStatus` — that is a human call."
                ),
            })

    signals.sort(key=lambda s: s["priority"])
    return signals


# --------------------------------------------------------------------------
# predicate evaluation — the oracle a patching agent cannot fake
# --------------------------------------------------------------------------

# Identifiers are interpolated into SQL, so they are whitelisted rather than
# quoted. Predicates round-trip through JSON on disk and are read back by a
# fix loop, which means an agent could in principle author one; treat the
# identifier space as untrusted and closed.
_PRED_TABLES = {"on_market_properties", "off_market_properties", "property_uploads"}
_PRED_COLUMNS = {"createdAt", "updatedAt", "created_at", "updated_at"}


def _pred_connect():
    """Connection for predicate evaluation, or None if unavailable."""
    try:
        import pymysql
    except ImportError:
        return None
    env = _load_env(TIDB_ENV)
    if not all(env.get(k) for k in
               ("TIDB_HOST", "TIDB_PORT", "TIDB_USER", "TIDB_PASSWORD", "TIDB_DATABASE")):
        return None
    try:
        return pymysql.connect(
            host=env["TIDB_HOST"], port=int(env["TIDB_PORT"]),
            user=env["TIDB_USER"], password=env["TIDB_PASSWORD"],
            database=env["TIDB_DATABASE"], ssl={"ssl": {}}, connect_timeout=20,
        )
    except Exception:
        return None


def evaluate_predicate(pred: dict, today: date | None = None) -> bool | None:
    """Is the condition this signal complained about now satisfied?

    True  — resolved; the fix loop can stop.
    False — still broken; the fix loop should try again.
    None  — undeterminable (database down, log missing, unknown predicate).

    None must never be read as success. A loop that treats "can't tell" as
    "fixed" closes itself on the first outage of its own oracle.
    """
    today = today or date.today()
    kind = pred.get("kind")

    if kind in ("log_uploaded_min", "log_photo_floor_max"):
        match = next((p for p in PIPELINES if p["name"] == pred.get("pipeline")), None)
        if match is None:
            return None
        snap = log_snapshot(match)
        if not snap["exists"]:
            return None
        if kind == "log_uploaded_min":
            if snap["uploaded"] is None:
                return None
            return snap["uploaded"] >= int(pred.get("min", 1))
        if snap["photo_floor"] is None:
            return None
        return snap["photo_floor"] <= int(pred.get("max", PHOTO_FLOOR))

    if kind == "category_max_age_below":
        cat = pred.get("category")
        if not isinstance(cat, str):
            return None
        conn = _pred_connect()
        if conn is None:
            return None
        try:
            with conn.cursor() as cur:
                # dealCategory is bound as a parameter, never interpolated.
                cur.execute(
                    "SELECT DATEDIFF(NOW(), MAX(createdAt)) FROM on_market_properties "
                    "WHERE dealCategory = %s",
                    (cat,),
                )
                age = cur.fetchone()[0]
                return None if age is None else int(age) < int(pred.get("days", 7))
        except Exception:
            return None
        finally:
            conn.close()

    table = pred.get("table")
    if table not in _PRED_TABLES:
        return None

    conn = _pred_connect()
    if conn is None:
        return None

    try:
        with conn.cursor() as cur:
            if kind == "row_count_today_min":
                cur.execute(
                    f"SELECT COUNT(*) FROM `{table}` WHERE DATE(createdAt) = %s",
                    (today.isoformat(),),
                )
                return int(cur.fetchone()[0]) >= int(pred.get("min", 1))

            if kind == "row_count_min":
                cur.execute(
                    f"SELECT COUNT(*) FROM `{table}` "
                    "WHERE createdAt >= DATE_SUB(NOW(), INTERVAL %s DAY)",
                    (int(pred.get("window_days", 1)),),
                )
                return int(cur.fetchone()[0]) >= int(pred.get("min", 1))

            if kind == "max_age_below":
                col = pred.get("column")
                if col not in _PRED_COLUMNS:
                    return None
                cur.execute(
                    f"SELECT TIMESTAMPDIFF(SECOND, MAX(`{col}`), NOW())/3600.0 "
                    f"FROM `{table}` WHERE `{col}` >= DATE_SUB(NOW(), INTERVAL 30 DAY)"
                )
                age = cur.fetchone()[0]
                return None if age is None else float(age) < float(pred.get("hours", 6))
    except Exception:
        return None
    finally:
        conn.close()

    return None


# --------------------------------------------------------------------------
# cli
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Assert new properties reach the site daily.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true",
                        help="bypass attempted_fixes memory")
    parser.add_argument("--date", help="YYYY-MM-DD to evaluate instead of today")
    args = parser.parse_args(argv)

    pending = _pending_inbox_count()
    if pending >= INBOX_BACKPRESSURE:
        print(f"[{INGESTOR}] inbox has {pending} pending — skip")
        return 0

    try:
        target_day = date.fromisoformat(args.date) if args.date else date.today()
    except ValueError:
        print(f"[{INGESTOR}] bad --date: {args.date!r}")
        return 2

    signals = detect_signals(target_day)
    if not signals:
        print(f"[{INGESTOR}] uploads healthy for {target_day.isoformat()}")
        if not args.dry_run:
            state = load_state(INGESTOR)
            state["last_run"] = datetime.now(timezone.utc).isoformat()
            save_state(INGESTOR, state)
        return 0

    state = load_state(INGESTOR)
    seen: set[str] = set(state.get("seen_keys") or [])
    fresh = [s for s in signals if s["seen_key"] not in seen]
    if not fresh:
        print(f"[{INGESTOR}] {len(signals)} signal(s), all already queued today")
        return 0

    written = suppressed = 0
    for sig in fresh[:MAX_NEW_NOTES]:
        skip, why = attempted_fixes.should_skip(sig["target"], since_hours=24)
        if skip and not args.force:
            print(f"  suppress {sig['target']} — {why}")
            suppressed += 1
            seen.add(sig["seen_key"])
            continue

        if args.dry_run:
            print(f"  [dry-run] [{sig['kind']}] p{sig['priority']} {sig['title']}")
            print(f"            target={sig['target']}")
        else:
            p = write_note(
                sig["title"], sig["body"],
                priority=sig["priority"], source=INGESTOR,
                extra_frontmatter={"target": sig["target"]},
            )
            print(f"  wrote {p.name}  [{sig['kind']}]")
            written += 1
        seen.add(sig["seen_key"])

    dropped = len(fresh) - min(len(fresh), MAX_NEW_NOTES)
    if dropped:
        print(f"[{INGESTOR}] {dropped} further signal(s) held for next run (cap {MAX_NEW_NOTES})")

    if not args.dry_run:
        state["seen_keys"] = list(seen)[-500:]
        state["last_run"] = datetime.now(timezone.utc).isoformat()
        state["last_written"] = written
        save_state(INGESTOR, state)

    print(f"[{INGESTOR}] {written} written, {suppressed} suppressed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
