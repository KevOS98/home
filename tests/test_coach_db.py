from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
import sqlite3
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

COACH_DB_FILE = Path(__file__).resolve().parent.parent / "services" / "coach-mcp" / "db.py"
PT = ZoneInfo("America/Los_Angeles")


def test_db_module_has_no_web_or_mcp_dependencies() -> None:
    tree = ast.parse(COACH_DB_FILE.read_text(encoding="utf-8"))
    imported_roots: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imported_roots.add(alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_roots.add(node.module.split(".")[0])

    forbidden = {"mcp", "uvicorn", "starlette", "pydantic", "mcp_oauth"}
    assert imported_roots.isdisjoint(forbidden)


def test_init_db_schema_wal_strict_and_user_version_idempotent(
    coach_db, temp_db_path: Path
) -> None:
    coach_db.init_db()

    conn = sqlite3.connect(str(temp_db_path))
    try:
        table_rows = conn.execute("PRAGMA table_list;").fetchall()
        strict_map = {r[1]: r[5] for r in table_rows if r[0] == "main"}
        for name in ("goals", "metrics", "dietary", "workouts", "sleep", "symptoms"):
            assert name in strict_map
            assert strict_map[name] == 1

        journal_mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        user_version = conn.execute("PRAGMA user_version;").fetchone()[0]
        assert journal_mode.lower() == "wal"
        assert user_version == 4

        idx_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = 'idx_goals_active_key'"
        ).fetchone()[0]
        assert "lower(goal_key)" in idx_sql.lower()

        conn.execute(
            """
            INSERT INTO goals (goal_key, category, target_value, unit, status, set_date, last_reviewed)
            VALUES ('Protein_g', 'Macro', '180', 'g', 'Active', '2026-12-01', '2026-12-01')
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO goals (goal_key, category, target_value, unit, status, set_date, last_reviewed)
                VALUES ('protein_g', 'Macro', '190', 'g', 'Active', '2026-12-02', '2026-12-02')
                """
            )
        conn.execute(
            """
            INSERT INTO goals (goal_key, category, target_value, unit, status, set_date, last_reviewed, ended_date)
            VALUES ('protein_g', 'Macro', '170', 'g', 'Archived', '2026-11-01', '2026-11-30', '2026-12-01')
            """
        )
    finally:
        conn.close()


def test_migrate_legacy_v0_db_to_v2_preserves_data_and_enforces_strict(
    temp_db_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    legacy_path = temp_db_dir / "legacy_v0.db"
    conn = sqlite3.connect(str(legacy_path))
    try:
        conn.executescript(
            """
            CREATE TABLE goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                goal_key TEXT NOT NULL,
                category TEXT NOT NULL CHECK(category IN ('Caloric', 'Macro', 'Sodium', 'Cardio', 'Other')),
                target_value TEXT NOT NULL,
                unit TEXT,
                status TEXT NOT NULL CHECK(status IN ('Active', 'Archived')),
                set_date TEXT NOT NULL,
                last_reviewed TEXT NOT NULL,
                notes TEXT
            );
            CREATE UNIQUE INDEX idx_goals_active_key ON goals(goal_key) WHERE status = 'Active';
            CREATE INDEX idx_goals_key_status ON goals(goal_key, status);

            CREATE TABLE metrics (
                log_date TEXT PRIMARY KEY,
                weight_lbs REAL,
                other_metrics TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE dietary (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                log_date TEXT NOT NULL,
                logged_at TEXT NOT NULL,
                meal_label TEXT NOT NULL CHECK(meal_label IN ('Breakfast', 'Lunch', 'Dinner', 'Snack', 'Drink')),
                food_summary TEXT NOT NULL,
                calories_kcal REAL,
                protein_g REAL,
                carbs_g REAL,
                fat_g REAL,
                sodium_mg REAL,
                micro_score REAL CHECK(micro_score IS NULL OR (micro_score >= 0 AND micro_score <= 5)),
                micro_rationale TEXT
            );
            CREATE INDEX idx_dietary_log_date ON dietary(log_date);

            CREATE TABLE workouts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                log_date TEXT NOT NULL,
                logged_at TEXT NOT NULL,
                start_time TEXT,
                duration_min REAL,
                distance_mi REAL,
                category TEXT NOT NULL CHECK(category IN ('Weights', 'Cardio', 'Other')),
                effort_rpe REAL CHECK(effort_rpe IS NULL OR (effort_rpe >= 1 AND effort_rpe <= 10)),
                effort_source TEXT CHECK(effort_source IS NULL OR effort_source IN ('Stated', 'Inferred')),
                muscle_group TEXT,
                notes TEXT
            );
            CREATE INDEX idx_workouts_log_date ON workouts(log_date);

            CREATE TABLE sleep (
                log_date TEXT PRIMARY KEY,
                hours_slept REAL,
                nap_hours REAL,
                bed_time TEXT,
                wake_time TEXT,
                restfulness REAL CHECK(restfulness IS NULL OR (restfulness >= 1 AND restfulness <= 5)),
                notes TEXT,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE symptoms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                log_date TEXT NOT NULL,
                logged_at TEXT NOT NULL,
                symptom TEXT NOT NULL,
                notes TEXT
            );
            CREATE INDEX idx_symptoms_log_date ON symptoms(log_date);

            INSERT INTO goals (id, goal_key, category, target_value, unit, status, set_date, last_reviewed, notes)
            VALUES (5, 'Protein_g', 'Macro', '180', 'g', 'Active', '2026-11-01', '2026-11-01', 'seed');
            INSERT INTO metrics VALUES ('2026-12-01', 182.5, 'fasted', '2026-12-01 07:00');
            INSERT INTO dietary (id, log_date, logged_at, meal_label, food_summary, calories_kcal, protein_g, carbs_g, fat_g, sodium_mg, micro_score, micro_rationale)
            VALUES (12, '2026-12-01', '2026-12-01 08:30', 'Breakfast', 'Eggs', 350, 28, 2, 24, 300, 4, 'whole food');
            INSERT INTO workouts (id, log_date, logged_at, start_time, duration_min, distance_mi, category, effort_rpe, effort_source, muscle_group, notes)
            VALUES (8, '2026-12-01', '2026-12-01 17:00', '17:00', 30, 3.0, 'Cardio', 7, 'Stated', 'Running', 'easy');
            INSERT INTO sleep VALUES ('2026-12-01', 7.5, NULL, '23:30', '07:00', 4, 'good', '2026-12-01 07:05');
            INSERT INTO symptoms (id, log_date, logged_at, symptom, notes)
            VALUES (4, '2026-12-01', '2026-12-01 09:00', 'Soreness', 'quads');
            """
        )
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 0
    finally:
        conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(legacy_path))
    db.init_db()

    with db.db_session(write=True) as migrated:
        assert migrated.execute("PRAGMA user_version;").fetchone()[0] == 4

        # All 6 tables are STRICT
        strict_map = {
            r[1]: r[5]
            for r in migrated.execute("PRAGMA table_list;").fetchall()
            if r[0] == "main"
        }
        for name in ("goals", "metrics", "dietary", "workouts", "sleep", "symptoms"):
            assert strict_map[name] == 1

        # All 6 indexes survived/added
        indexes = {
            r[0]
            for r in migrated.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%'"
            ).fetchall()
        }
        assert indexes == {
            "idx_goals_active_key",
            "idx_goals_key_status",
            "idx_goals_key_dates",
            "idx_dietary_log_date",
            "idx_workouts_log_date",
            "idx_symptoms_log_date",
        }

        # Existing rows & primary key IDs preserved
        assert migrated.execute("SELECT id, goal_key FROM goals").fetchone()["id"] == 5
        assert migrated.execute("SELECT weight_lbs FROM metrics").fetchone()["weight_lbs"] == 182.5
        assert migrated.execute("SELECT id, food_summary FROM dietary").fetchone()["id"] == 12
        assert migrated.execute("SELECT id FROM workouts").fetchone()["id"] == 8
        assert migrated.execute("SELECT hours_slept FROM sleep").fetchone()["hours_slept"] == 7.5
        assert migrated.execute("SELECT id FROM symptoms").fetchone()["id"] == 4

        # AUTOINCREMENT sequence preserved
        cur = migrated.execute(
            "INSERT INTO dietary (log_date, logged_at, meal_label, food_summary, calories_kcal) VALUES ('2026-12-01', '2026-12-01 12:00:00', 'Snack', 'Apple', 95)"
        )
        assert cur.lastrowid == 13

        # CHECK(>= 0) enforced (including fiber_g)
        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                "INSERT INTO dietary (log_date, logged_at, meal_label, food_summary, calories_kcal) VALUES ('2026-12-01', '2026-12-01 12:00:00', 'Snack', 'Bad', -10)"
            )
        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                "INSERT INTO dietary (log_date, logged_at, meal_label, food_summary, fiber_g) VALUES ('2026-12-01', '2026-12-01 12:00:00', 'Snack', 'BadFiber', -1)"
            )

        # STRICT type checking enforced (string rejected in REAL column)
        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                "INSERT INTO dietary (log_date, logged_at, meal_label, food_summary, calories_kcal) VALUES ('2026-12-01', '2026-12-01 12:00:00', 'Snack', 'BadType', 'not-a-number')"
            )


def test_migrate_v2_to_v3_backfills_archived_ended_date_and_adds_columns(
    temp_db_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    v2_path = temp_db_dir / "v2.db"
    conn = sqlite3.connect(str(v2_path))
    try:
        for table_name, ddl in db._V2_TABLE_DDL.items():
            conn.execute(ddl.format(table=table_name))
        for idx_sql in db._V2_INDEX_STATEMENTS:
            conn.execute(idx_sql)
        conn.execute(
            """
            INSERT INTO goals (id, goal_key, category, target_value, unit, status, set_date, last_reviewed, notes)
            VALUES
              (1, 'Calories_kcal', 'Caloric', '2300', 'kcal', 'Archived', '2026-11-01', '2026-11-15', 'old'),
              (2, 'Calories_kcal', 'Caloric', '2050', 'kcal', 'Active', '2026-11-15', '2026-11-20', 'cut')
            """
        )
        conn.execute(
            """
            INSERT INTO dietary (log_date, logged_at, meal_label, food_summary, calories_kcal, protein_g, carbs_g, fat_g, sodium_mg)
            VALUES ('2026-11-20', '2026-11-20 12:00:00', 'Lunch', 'Bowl', 600, 45, 50, 15, 500)
            """
        )
        conn.execute("PRAGMA user_version = 2;")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(v2_path))
    db.init_db()

    with db.db_session(write=True) as migrated:
        assert migrated.execute("PRAGMA user_version;").fetchone()[0] == 4
        g1 = migrated.execute("SELECT * FROM goals WHERE id = 1").fetchone()
        g2 = migrated.execute("SELECT * FROM goals WHERE id = 2").fetchone()
        assert g1["ended_date"] == "2026-11-15"
        assert g1["last_reviewed"] == "2026-11-15"
        assert g2["ended_date"] is None

        for tbl in ("dietary", "metrics", "workouts", "sleep", "symptoms"):
            cols = {r[1] for r in migrated.execute(f"PRAGMA table_info({tbl});").fetchall()}
            assert "deleted_at" in cols
        diet_cols = {r[1] for r in migrated.execute("PRAGMA table_info(dietary);").fetchall()}
        assert "fiber_g" in diet_cols

        # Pre-v3 dietary row with NULL fiber_g does NOT trigger partial-macro bias
        rows = migrated.execute("SELECT * FROM dietary WHERE log_date = '2026-11-20'").fetchall()
        agg = db.compute_dietary_agg(rows)
        assert agg["fiber_g"] is None
        assert agg["fiber_missing_count"] == 1
        assert agg["missing_fields"] == {}
        assert agg["has_partial_macros"] is False

        # Point-in-time goal lookup respects half-open [set_date, ended_date)
        assert db.fetch_goals_for_date(migrated, "2026-11-14")["Calories_kcal"]["target_value"] == "2300"
        assert db.fetch_goals_for_date(migrated, "2026-11-15")["Calories_kcal"]["target_value"] == "2050"
        assert db.fetch_goals_for_date(migrated, "2026-10-31") == {}

        # CHECK(fiber_g >= 0) enforced
        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                "INSERT INTO dietary (log_date, logged_at, meal_label, food_summary, fiber_g) VALUES ('2026-11-21', '2026-11-21 12:00:00', 'Snack', 'Bad', -0.5)"
            )


def test_migrate_v3_to_v4_case_insensitive_active_goal_index(
    temp_db_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    v3_path = temp_db_dir / "v3.db"
    conn = sqlite3.connect(str(v3_path))
    try:
        for table_name, ddl in db._TABLE_DDL.items():
            conn.execute(ddl.format(table=table_name))
        for idx_sql in db._V2_INDEX_STATEMENTS:
            conn.execute(idx_sql)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_goals_key_dates ON goals(goal_key, set_date, ended_date)"
        )
        conn.execute(
            """
            INSERT INTO goals (id, goal_key, category, target_value, unit, status, set_date, last_reviewed, ended_date)
            VALUES
              (1, 'custom_goal', 'Other', '10', 'pts', 'Active', '2026-11-01', '2026-11-01', NULL),
              (2, 'Custom_Goal', 'Other', '15', 'pts', 'Active', '2026-11-10', '2026-11-10', NULL),
              (3, 'Protein_g', 'Macro', '180', 'g', 'Active', '2026-11-01', '2026-11-01', NULL)
            """
        )
        conn.execute("PRAGMA user_version = 3;")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(db, "DB_PATH", str(v3_path))
    db.init_db()

    with db.db_session(write=True) as migrated:
        assert migrated.execute("PRAGMA user_version;").fetchone()[0] == 4
        g1 = migrated.execute("SELECT * FROM goals WHERE id = 1").fetchone()
        g2 = migrated.execute("SELECT * FROM goals WHERE id = 2").fetchone()
        g3 = migrated.execute("SELECT * FROM goals WHERE id = 3").fetchone()
        assert g1["status"] == "Archived"
        assert g1["ended_date"] == "2026-11-10"
        assert g2["status"] == "Active"
        assert g3["status"] == "Active"

        with pytest.raises(sqlite3.IntegrityError):
            migrated.execute(
                """
                INSERT INTO goals (goal_key, category, target_value, unit, status, set_date, last_reviewed)
                VALUES ('PROTEIN_G', 'Macro', '190', 'g', 'Active', '2026-11-12', '2026-11-12')
                """
            )
        migrated.execute(
            """
            INSERT INTO goals (goal_key, category, target_value, unit, status, set_date, last_reviewed, ended_date)
            VALUES ('PROTEIN_G', 'Macro', '165', 'g', 'Archived', '2026-10-01', '2026-11-01', '2026-11-01')
            """
        )


def test_weight_trend_and_7d_rolling_avg_helpers(coach_db) -> None:
    with coach_db.db_session(write=True) as conn:
        conn.execute(
            """
            INSERT INTO metrics (log_date, weight_lbs, updated_at, deleted_at)
            VALUES
              ('2026-12-01', 204.0, '2026-12-01 07:00:00', NULL),
              ('2026-12-03', 203.0, '2026-12-03 07:00:00', NULL),
              ('2026-12-05', 200.0, '2026-12-05 07:00:00', '2026-12-05 08:00:00'),
              ('2026-12-06', 202.0, '2026-12-06 07:00:00', NULL),
              ('2026-12-08', 201.0, '2026-12-08 07:00:00', NULL)
            """
        )

    with coach_db.db_session() as conn:
        first = coach_db.fetch_weight_trend(conn, "2026-12-01", 204.0)
        assert first == {
            "prev_weight_lbs": None,
            "avg_7d_weight_lbs": 204.0,
            "delta_vs_7d_avg_lbs": 0.0,
        }

        # Dec 8 window [Dec 2..Dec 8] has active weights 203.0, 202.0, 201.0 (Dec 5 soft-deleted) -> avg 202.0
        latest = coach_db.fetch_weight_trend(conn, "2026-12-08", 201.0)
        assert latest == {
            "prev_weight_lbs": 202.0,
            "avg_7d_weight_lbs": 202.0,
            "delta_vs_7d_avg_lbs": -1.0,
        }

    points = [
        ("2026-12-01", 204.0),
        ("2026-12-03", 203.0),
        ("2026-12-06", 202.0),
        ("2026-12-08", 201.0),
    ]
    assert coach_db.compute_7d_avg_at(points, "2026-12-08") == 202.0
    assert coach_db.compute_7d_avg_at(points, "2026-11-20") is None


def test_waking_day_cutoff_and_calendar_date(coach_db) -> None:
    before_cutoff = datetime(2026, 12, 2, 2, 59, tzinfo=PT)
    at_cutoff = datetime(2026, 12, 2, 3, 0, tzinfo=PT)

    assert coach_db.current_waking_date(before_cutoff) == "2026-12-01"
    assert coach_db.current_waking_date(at_cutoff) == "2026-12-02"
    assert coach_db.current_calendar_date(before_cutoff) == "2026-12-02"
    assert coach_db.current_calendar_date(at_cutoff) == "2026-12-02"


def test_date_time_text_goal_key_and_week_helpers(coach_db) -> None:
    assert coach_db.validate_date(" 2026-12-02 ") == "2026-12-02"
    with pytest.raises(ValueError):
        coach_db.validate_date("2026/12/02")

    assert coach_db.parse_optional_date(None) is None
    assert coach_db.parse_optional_date("N/A") is None
    assert coach_db.parse_optional_date("2026-12-02") == "2026-12-02"

    assert coach_db.normalize_hhmm("7:05") == "07:05"
    assert coach_db.normalize_hhmm("N/A") is None
    with pytest.raises(ValueError):
        coach_db.normalize_hhmm("25:00")

    assert coach_db.clean_text("  ") is None
    assert coach_db.clean_text("n/a") is None
    assert coach_db.clean_text(" oats ") == "oats"

    assert coach_db.normalize_goal_key("protein_g") == "Protein_g"
    assert coach_db.normalize_goal_key("SODIUM_LIMIT_MG") == "Sodium_Limit_mg"
    assert coach_db.normalize_goal_key("Daily_Steps") == "Daily_Steps"
    with pytest.raises(ValueError):
        coach_db.normalize_goal_key("   ")

    assert coach_db.parse_logged_at("2026-12-02 12:34:56") == datetime(2026, 12, 2, 12, 34, 56, tzinfo=PT)
    assert coach_db.parse_logged_at("2026-12-02 12:34") == datetime(2026, 12, 2, 12, 34, 0, tzinfo=PT)
    assert coach_db.parse_logged_at("2026-12-02T12:34:56-08:00") == datetime(2026, 12, 2, 12, 34, 56, tzinfo=PT)
    assert coach_db.parse_logged_at("2026-07-02T12:34:56-07:00").utcoffset().total_seconds() == -7 * 3600
    assert coach_db.parse_logged_at("2026-12-02T20:34:56Z") == datetime(2026, 12, 2, 20, 34, 56, tzinfo=timezone.utc)
    assert coach_db.parse_logged_at("2026-12-02") is None

    ts_iso = coach_db.now_ts(datetime(2026, 12, 2, 18, 35, 32, tzinfo=PT))
    assert ts_iso == "2026-12-02T18:35:32-08:00"

    # DST fall-back ordering: 01:30 PDT (-07:00) occurs 1 hour BEFORE 01:15 PST (-08:00)
    e_pdt = coach_db.parse_ts_utc_epoch("2026-11-01T01:30:00-07:00")
    e_pst = coach_db.parse_ts_utc_epoch("2026-11-01T01:15:00-08:00")
    e_legacy = coach_db.parse_ts_utc_epoch("2026-11-01 00:45:00")
    assert e_legacy < e_pdt < e_pst
    assert coach_db.parse_ts_utc_epoch(None) == float("-inf")

    assert coach_db.clean_target_value("2,400") == "2400"
    assert coach_db.try_float("2,400.5") == 2400.5

    notes = coach_db.append_semicolon(None, "fasted")
    notes = coach_db.append_semicolon(notes, "hydrated")
    notes = coach_db.append_semicolon(notes, "fasted")
    assert notes == "fasted; hydrated"

    assert coach_db.week_bounds_monday(date(2026, 12, 2)) == ("2026-11-30", "2026-12-06")


def test_dietary_agg_partial_macros_remaining_and_weekly_cardio(coach_db) -> None:
    with coach_db.db_session(write=True) as conn:
        conn.execute(
            """
            INSERT INTO goals (goal_key, category, target_value, unit, status, set_date, last_reviewed)
            VALUES
              ('Calories_kcal', 'Caloric', '2200', 'kcal', 'Active', '2026-12-01', '2026-12-01'),
              ('TDEE_kcal', 'Caloric', '2700', 'kcal', 'Active', '2026-12-01', '2026-12-01'),
              ('Protein_g', 'Macro', '180', 'g', 'Active', '2026-12-01', '2026-12-01'),
              ('Fiber_g', 'Macro', '30', 'g', 'Active', '2026-12-01', '2026-12-01'),
              ('Weekly_Cardio_min', 'Cardio', '150', 'min', 'Active', '2026-12-01', '2026-12-01')
            """
        )
        conn.execute(
            """
            INSERT INTO dietary (
                log_date, logged_at, meal_label, food_summary,
                calories_kcal, protein_g, carbs_g, fat_g, fiber_g, sodium_mg, micro_score, micro_rationale
            ) VALUES
              ('2026-12-02', '2026-12-02 08:00:00', 'Breakfast', 'Eggs & oats', 600, 40, 60, 20, 8, 500, 4, 'solid'),
              ('2026-12-02', '2026-12-02 10:00:00', 'Drink', 'Black coffee', 5, 0, 1, 0, 0, 10, NULL, NULL),
              ('2026-12-02', '2026-12-02 12:00:00', 'Lunch', 'Salmon bowl', 300, 30, 25, 10, 6, 400, 5, 'nutrient dense'),
              ('2026-12-03', '2026-12-03 12:00:00', 'Lunch', 'Mystery takeout', 500, NULL, NULL, NULL, NULL, NULL, 2, 'unknown macros'),
              ('2026-12-04', '2026-12-04 09:00:00', 'Drink', 'Sparkling water', 0, NULL, NULL, NULL, NULL, NULL, NULL, NULL)
            """
        )
        conn.execute(
            """
            INSERT INTO workouts (log_date, logged_at, duration_min, distance_mi, category, deleted_at)
            VALUES
              ('2026-11-30', '2026-11-30 17:00:00', 35, 3.2, 'Cardio', NULL),
              ('2026-12-02', '2026-12-02 17:00:00', 25, 2.1, 'Cardio', NULL),
              ('2026-12-02', '2026-12-02 17:30:00', 60, 5.0, 'Cardio', '2026-12-02 18:00:00'),
              ('2026-12-02', '2026-12-02 18:00:00', 45, NULL, 'Weights', NULL)
            """
        )

    with coach_db.db_session() as conn:
        active_goals = coach_db.fetch_active_goals_map(conn)
        rows = conn.execute(
            "SELECT * FROM dietary WHERE log_date = '2026-12-02' ORDER BY id ASC"
        ).fetchall()
        agg = coach_db.compute_dietary_agg(rows)
        rem = coach_db.compute_remaining_targets(agg, active_goals)
        cardio = coach_db.fetch_weekly_cardio(conn, date(2026, 12, 2), active_goals)

        partial_rows = conn.execute(
            "SELECT * FROM dietary WHERE log_date = '2026-12-03' ORDER BY id ASC"
        ).fetchall()
        partial_agg = coach_db.compute_dietary_agg(partial_rows)
        partial_rem = coach_db.compute_remaining_targets(partial_agg, active_goals)

        zero_drink_rows = conn.execute(
            "SELECT * FROM dietary WHERE log_date = '2026-12-04' ORDER BY id ASC"
        ).fetchall()
        zero_drink_agg = coach_db.compute_dietary_agg(zero_drink_rows)

    assert agg["entries_count"] == 3
    assert agg["calories_kcal"] == 905.0
    assert agg["protein_g"] == 70.0
    assert agg["fiber_g"] == 14.0
    assert agg["fiber_missing_count"] == 0
    assert agg["micro_score_weighted"] == 4.33
    assert agg["micro_scored_calories"] == 900.0
    assert agg["micro_scored_count"] == 2
    assert agg["missing_fields"] == {}
    assert agg["has_partial_macros"] is False

    assert rem["calories_kcal"] == 1295.0
    assert rem["protein_g"] == 110.0
    assert rem["fiber_g"] == 16.0
    assert rem["estimated_deficit_vs_tdee_kcal"] == 1795.0
    assert rem["carbs_g"] is None

    assert partial_agg["calories_kcal"] == 500.0
    assert partial_agg["protein_g"] is None
    assert partial_agg["missing_fields"] == {
        "protein_g": 1,
        "carbs_g": 1,
        "fat_g": 1,
        "sodium_mg": 1,
    }
    assert partial_agg["has_partial_macros"] is True
    assert partial_rem["protein_g"] is None
    assert partial_rem["calories_kcal"] == 1700.0

    # 0-kcal drink with NULL macros/sodium does NOT trigger missing_fields
    assert zero_drink_agg["protein_g"] == 0.0
    assert zero_drink_agg["missing_fields"] == {}
    assert zero_drink_agg["has_partial_macros"] is False

    assert cardio["sessions_count"] == 2
    assert cardio["total_min"] == 60.0
    assert cardio["total_distance_mi"] == 5.3
    assert cardio["remaining_min"] == 90.0


def test_is_nutrient_missing_low_cal_drink_exemptions(coach_db) -> None:
    with coach_db.db_session(write=True) as conn:
        conn.execute(
            """
            INSERT INTO dietary (
                log_date, logged_at, meal_label, food_summary,
                calories_kcal, protein_g, carbs_g, fat_g, fiber_g, sodium_mg
            ) VALUES
              ('2026-12-10', '2026-12-10 07:00:00', 'Drink', 'Black coffee', 5, NULL, NULL, NULL, NULL, NULL),
              ('2026-12-10', '2026-12-10 10:00:00', 'Drink', 'Ghost Energy', 10, NULL, NULL, NULL, NULL, NULL),
              ('2026-12-10', '2026-12-10 14:00:00', 'Drink', 'Edge low-cal tea', 49, NULL, NULL, NULL, NULL, NULL),
              ('2026-12-11', '2026-12-11 09:00:00', 'Drink', 'Borderline drink', 50, 0, 12, NULL, 0, 20),
              ('2026-12-12', '2026-12-12 11:00:00', 'Drink', 'Fairlife shake', 230, 42, 6, 4.5, NULL, 260),
              ('2026-12-13', '2026-12-13 15:00:00', 'Snack', 'Zero-cal pickle', 0, NULL, NULL, NULL, NULL, NULL)
            """
        )

    with coach_db.db_session() as conn:
        low_cal = conn.execute(
            "SELECT * FROM dietary WHERE log_date = '2026-12-10' ORDER BY id ASC"
        ).fetchall()
        borderline = conn.execute(
            "SELECT * FROM dietary WHERE log_date = '2026-12-11' ORDER BY id ASC"
        ).fetchall()
        fairlife = conn.execute(
            "SELECT * FROM dietary WHERE log_date = '2026-12-12' ORDER BY id ASC"
        ).fetchall()
        zero_snack = conn.execute(
            "SELECT * FROM dietary WHERE log_date = '2026-12-13' ORDER BY id ASC"
        ).fetchall()

    low_agg = coach_db.compute_dietary_agg(low_cal)
    assert low_agg["calories_kcal"] == 64.0
    assert low_agg["missing_fields"] == {}
    assert low_agg["fiber_missing_count"] == 0
    assert low_agg["has_partial_macros"] is False

    border_agg = coach_db.compute_dietary_agg(borderline)
    assert border_agg["missing_fields"] == {"fat_g": 1}
    assert border_agg["has_partial_macros"] is True
    assert border_agg["fiber_missing_count"] == 0

    fairlife_agg = coach_db.compute_dietary_agg(fairlife)
    assert fairlife_agg["missing_fields"] == {}
    assert fairlife_agg["has_partial_macros"] is False
    assert fairlife_agg["fiber_missing_count"] == 1

    snack_agg = coach_db.compute_dietary_agg(zero_snack)
    assert snack_agg["missing_fields"] == {"sodium_mg": 1}
    assert snack_agg["has_partial_macros"] is True
    assert snack_agg["fiber_missing_count"] == 0


def test_concurrent_wal_writes_and_reads(coach_db) -> None:
    def writer(worker_id: int) -> None:
        for idx in range(20):
            with coach_db.db_session(write=True) as conn:
                conn.execute(
                    """
                    INSERT INTO dietary (
                        log_date, logged_at, meal_label, food_summary, calories_kcal
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    ("2026-12-02", "2026-12-02 12:00:00", "Snack", f"w{worker_id}-{idx}", 100.0),
                )

    def reader() -> int:
        total = 0
        for _ in range(20):
            with coach_db.db_session(write=False) as conn:
                row = conn.execute("SELECT COUNT(*) AS c FROM dietary").fetchone()
                total = max(total, int(row["c"]))
        return total

    with ThreadPoolExecutor(max_workers=10) as pool:
        write_futures = [pool.submit(writer, wid) for wid in range(8)]
        read_futures = [pool.submit(reader) for _ in range(2)]
        for f in write_futures:
            f.result()
        for f in read_futures:
            assert f.result() >= 0

    with coach_db.db_session() as conn:
        count = conn.execute("SELECT COUNT(*) FROM dietary").fetchone()[0]
    assert count == 160
