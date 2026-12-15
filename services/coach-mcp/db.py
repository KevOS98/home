from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
import os
from pathlib import Path
import re
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo

# ---------------------------------------------------------------------------
# Config, Constants & Timezone
# ---------------------------------------------------------------------------

TZ = ZoneInfo(os.environ.get("TZ", "America/Los_Angeles"))

_DEFAULT_DB = (
    "/data/coach/coach.db"
    if Path("/data/coach").exists()
    else "/data/coach.db"
)
DB_PATH = os.environ.get("COACH_DB_PATH") or os.environ.get("DB_PATH") or _DEFAULT_DB

SCHEMA_VERSION = 4

VALID_GOAL_CATEGORIES = ("Caloric", "Macro", "Sodium", "Cardio", "Other")
VALID_MEAL_LABELS = ("Breakfast", "Lunch", "Dinner", "Snack", "Drink")
VALID_WORKOUT_CATEGORIES = ("Weights", "Cardio", "Other")
VALID_EFFORT_SOURCES = ("Stated", "Inferred")
DELETABLE_TABLES = {
    "dietary": "id",
    "workouts": "id",
    "symptoms": "id",
    "metrics": "log_date",
    "sleep": "log_date",
}

CANONICAL_GOAL_KEYS = {
    "tdee_kcal": "TDEE_kcal",
    "calories_kcal": "Calories_kcal",
    "protein_g": "Protein_g",
    "carbs_g": "Carbs_g",
    "fat_g": "Fat_g",
    "fiber_g": "Fiber_g",
    "sodium_limit_mg": "Sodium_Limit_mg",
    "weekly_cardio_min": "Weekly_Cardio_min",
}

_NUMERIC_STR_RE = re.compile(r"^[+-]?(\d{1,3}(,\d{3})*|\d+)(\.\d+)?$")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

_CORE_TABLES = ("goals", "metrics", "dietary", "workouts", "sleep", "symptoms")

_V2_TABLE_DDL: dict[str, str] = {
    "goals": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goal_key TEXT NOT NULL,
            category TEXT NOT NULL
                CHECK(category IN ('Caloric', 'Macro', 'Sodium', 'Cardio', 'Other')),
            target_value TEXT NOT NULL,
            unit TEXT,
            status TEXT NOT NULL
                CHECK(status IN ('Active', 'Archived')),
            set_date TEXT NOT NULL,
            last_reviewed TEXT NOT NULL,
            notes TEXT
        ) STRICT
    """,
    "metrics": """
        CREATE TABLE IF NOT EXISTS {table} (
            log_date TEXT PRIMARY KEY,
            weight_lbs REAL CHECK(weight_lbs IS NULL OR weight_lbs > 0),
            other_metrics TEXT,
            updated_at TEXT NOT NULL
        ) STRICT
    """,
    "dietary": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            logged_at TEXT NOT NULL,
            meal_label TEXT NOT NULL
                CHECK(meal_label IN ('Breakfast', 'Lunch', 'Dinner', 'Snack', 'Drink')),
            food_summary TEXT NOT NULL,
            calories_kcal REAL CHECK(calories_kcal IS NULL OR calories_kcal >= 0),
            protein_g REAL CHECK(protein_g IS NULL OR protein_g >= 0),
            carbs_g REAL CHECK(carbs_g IS NULL OR carbs_g >= 0),
            fat_g REAL CHECK(fat_g IS NULL OR fat_g >= 0),
            sodium_mg REAL CHECK(sodium_mg IS NULL OR sodium_mg >= 0),
            micro_score REAL CHECK(micro_score IS NULL OR (micro_score >= 0 AND micro_score <= 5)),
            micro_rationale TEXT
        ) STRICT
    """,
    "workouts": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            logged_at TEXT NOT NULL,
            start_time TEXT,
            duration_min REAL CHECK(duration_min IS NULL OR duration_min >= 0),
            distance_mi REAL CHECK(distance_mi IS NULL OR distance_mi >= 0),
            category TEXT NOT NULL
                CHECK(category IN ('Weights', 'Cardio', 'Other')),
            effort_rpe REAL CHECK(effort_rpe IS NULL OR (effort_rpe >= 1 AND effort_rpe <= 10)),
            effort_source TEXT CHECK(effort_source IS NULL OR effort_source IN ('Stated', 'Inferred')),
            muscle_group TEXT,
            notes TEXT
        ) STRICT
    """,
    "sleep": """
        CREATE TABLE IF NOT EXISTS {table} (
            log_date TEXT PRIMARY KEY,
            hours_slept REAL CHECK(hours_slept IS NULL OR (hours_slept >= 0 AND hours_slept <= 24)),
            nap_hours REAL CHECK(nap_hours IS NULL OR (nap_hours >= 0 AND nap_hours <= 24)),
            bed_time TEXT,
            wake_time TEXT,
            restfulness REAL CHECK(restfulness IS NULL OR (restfulness >= 1 AND restfulness <= 5)),
            notes TEXT,
            updated_at TEXT NOT NULL
        ) STRICT
    """,
    "symptoms": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            logged_at TEXT NOT NULL,
            symptom TEXT NOT NULL,
            notes TEXT
        ) STRICT
    """,
}

_V2_TABLE_COLUMNS: dict[str, str] = {
    "goals": "id, goal_key, category, target_value, unit, status, set_date, last_reviewed, notes",
    "metrics": "log_date, weight_lbs, other_metrics, updated_at",
    "dietary": "id, log_date, logged_at, meal_label, food_summary, calories_kcal, protein_g, carbs_g, fat_g, sodium_mg, micro_score, micro_rationale",
    "workouts": "id, log_date, logged_at, start_time, duration_min, distance_mi, category, effort_rpe, effort_source, muscle_group, notes",
    "sleep": "log_date, hours_slept, nap_hours, bed_time, wake_time, restfulness, notes, updated_at",
    "symptoms": "id, log_date, logged_at, symptom, notes",
}

_V2_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_goals_active_key ON goals(goal_key) WHERE status = 'Active'",
    "CREATE INDEX IF NOT EXISTS idx_goals_key_status ON goals(goal_key, status)",
    "CREATE INDEX IF NOT EXISTS idx_dietary_log_date ON dietary(log_date)",
    "CREATE INDEX IF NOT EXISTS idx_workouts_log_date ON workouts(log_date)",
    "CREATE INDEX IF NOT EXISTS idx_symptoms_log_date ON symptoms(log_date)",
)

_TABLE_DDL: dict[str, str] = {
    "goals": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            goal_key TEXT NOT NULL,
            category TEXT NOT NULL
                CHECK(category IN ('Caloric', 'Macro', 'Sodium', 'Cardio', 'Other')),
            target_value TEXT NOT NULL,
            unit TEXT,
            status TEXT NOT NULL
                CHECK(status IN ('Active', 'Archived')),
            set_date TEXT NOT NULL,
            last_reviewed TEXT NOT NULL,
            ended_date TEXT,
            notes TEXT
        ) STRICT
    """,
    "metrics": """
        CREATE TABLE IF NOT EXISTS {table} (
            log_date TEXT PRIMARY KEY,
            weight_lbs REAL CHECK(weight_lbs IS NULL OR weight_lbs > 0),
            other_metrics TEXT,
            updated_at TEXT NOT NULL,
            deleted_at TEXT
        ) STRICT
    """,
    "dietary": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            logged_at TEXT NOT NULL,
            meal_label TEXT NOT NULL
                CHECK(meal_label IN ('Breakfast', 'Lunch', 'Dinner', 'Snack', 'Drink')),
            food_summary TEXT NOT NULL,
            calories_kcal REAL CHECK(calories_kcal IS NULL OR calories_kcal >= 0),
            protein_g REAL CHECK(protein_g IS NULL OR protein_g >= 0),
            carbs_g REAL CHECK(carbs_g IS NULL OR carbs_g >= 0),
            fat_g REAL CHECK(fat_g IS NULL OR fat_g >= 0),
            fiber_g REAL CHECK(fiber_g IS NULL OR fiber_g >= 0),
            sodium_mg REAL CHECK(sodium_mg IS NULL OR sodium_mg >= 0),
            micro_score REAL CHECK(micro_score IS NULL OR (micro_score >= 0 AND micro_score <= 5)),
            micro_rationale TEXT,
            deleted_at TEXT
        ) STRICT
    """,
    "workouts": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            logged_at TEXT NOT NULL,
            start_time TEXT,
            duration_min REAL CHECK(duration_min IS NULL OR duration_min >= 0),
            distance_mi REAL CHECK(distance_mi IS NULL OR distance_mi >= 0),
            category TEXT NOT NULL
                CHECK(category IN ('Weights', 'Cardio', 'Other')),
            effort_rpe REAL CHECK(effort_rpe IS NULL OR (effort_rpe >= 1 AND effort_rpe <= 10)),
            effort_source TEXT CHECK(effort_source IS NULL OR effort_source IN ('Stated', 'Inferred')),
            muscle_group TEXT,
            notes TEXT,
            deleted_at TEXT
        ) STRICT
    """,
    "sleep": """
        CREATE TABLE IF NOT EXISTS {table} (
            log_date TEXT PRIMARY KEY,
            hours_slept REAL CHECK(hours_slept IS NULL OR (hours_slept >= 0 AND hours_slept <= 24)),
            nap_hours REAL CHECK(nap_hours IS NULL OR (nap_hours >= 0 AND nap_hours <= 24)),
            bed_time TEXT,
            wake_time TEXT,
            restfulness REAL CHECK(restfulness IS NULL OR (restfulness >= 1 AND restfulness <= 5)),
            notes TEXT,
            updated_at TEXT NOT NULL,
            deleted_at TEXT
        ) STRICT
    """,
    "symptoms": """
        CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            logged_at TEXT NOT NULL,
            symptom TEXT NOT NULL,
            notes TEXT,
            deleted_at TEXT
        ) STRICT
    """,
}

_INDEX_STATEMENTS: tuple[str, ...] = (
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_goals_active_key ON goals(LOWER(goal_key)) WHERE status = 'Active'",
    "CREATE INDEX IF NOT EXISTS idx_goals_key_status ON goals(goal_key, status)",
    "CREATE INDEX IF NOT EXISTS idx_goals_key_dates ON goals(goal_key, set_date, ended_date)",
    "CREATE INDEX IF NOT EXISTS idx_dietary_log_date ON dietary(log_date)",
    "CREATE INDEX IF NOT EXISTS idx_workouts_log_date ON workouts(log_date)",
    "CREATE INDEX IF NOT EXISTS idx_symptoms_log_date ON symptoms(log_date)",
)

SCHEMA_SQL = ";\n".join(
    [_TABLE_DDL[name].format(table=name).strip() for name in _CORE_TABLES]
    + list(_INDEX_STATEMENTS)
) + ";"


# ---------------------------------------------------------------------------
# Date, Time & Formatting Helpers
# ---------------------------------------------------------------------------


def now_pt() -> datetime:
    """Return the current timezone-aware datetime in configured TZ (default PT)."""
    return datetime.now(TZ)


def now_ts(dt: datetime | None = None) -> str:
    """Return the current PT timestamp formatted as ISO-8601 with explicit offset."""
    return (dt or now_pt()).isoformat(timespec="seconds")


def parse_logged_at(value: str | None) -> datetime | None:
    """Parse ISO-8601 (with offset) or legacy naive PT timestamps into tz-aware datetime."""
    if not value:
        return None
    s = value.strip()
    if "T" in s or "t" in s or " " in s:
        try:
            parsed = datetime.fromisoformat(s)
            if parsed.tzinfo is not None:
                return parsed
            return parsed.replace(tzinfo=TZ)
        except ValueError:
            pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=TZ)
        except ValueError:
            continue
    return None


def parse_ts_utc_epoch(value: str | None) -> float:
    """Convert a stored timestamp string into a UTC epoch float for DST-safe ordering."""
    dt = parse_logged_at(value)
    if dt is None:
        return float("-inf")
    return dt.astimezone(timezone.utc).timestamp()


def current_calendar_date(dt: datetime | None = None) -> str:
    """Return the ISO calendar date in PT."""
    return (dt or now_pt()).date().isoformat()


def current_waking_date(dt: datetime | None = None) -> str:
    """00:00–02:59 PT belongs to the previous waking day."""
    cur = dt or now_pt()
    if cur.hour < 3:
        return (cur.date() - timedelta(days=1)).isoformat()
    return cur.date().isoformat()


def validate_date(value: str) -> str:
    """Validate and normalize an ISO YYYY-MM-DD date string."""
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except (TypeError, ValueError) as exc:
        raise ValueError(
            f"Invalid date '{value}'; expected ISO format YYYY-MM-DD."
        ) from exc


def parse_optional_date(value: str | None) -> str | None:
    """Parse an optional ISO date string, returning None when blank or N/A."""
    cleaned = clean_text(value)
    if cleaned is None:
        return None
    return validate_date(cleaned)


def normalize_hhmm(value: str | None) -> str | None:
    """Validate and zero-pad a 24-hour HH:MM string, or return None when blank/N/A."""
    if value is None:
        return None
    s = value.strip()
    if not s or s.upper() == "N/A":
        return None
    m = _TIME_RE.match(s)
    if not m:
        raise ValueError(f"Invalid 24-hour time '{value}'; expected HH:MM.")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"Time out of range: '{value}'.")
    return f"{hh:02d}:{mm:02d}"


def clean_text(value: str | None) -> str | None:
    """Strip text and convert empty or 'N/A' values to None."""
    if value is None:
        return None
    s = value.strip()
    if not s or s.upper() == "N/A":
        return None
    return s


def normalize_goal_key(raw_key: str) -> str:
    """Normalize known standard goal keys case-insensitively while preserving custom keys."""
    s = raw_key.strip()
    if not s:
        raise ValueError("goal_key cannot be empty.")
    return CANONICAL_GOAL_KEYS.get(s.lower(), s)


def clean_target_value(value: str) -> str:
    """Normalize goal target values, stripping commas from numeric strings."""
    s = str(value).strip()
    if not s:
        raise ValueError("target_value cannot be empty.")
    if _NUMERIC_STR_RE.match(s):
        return s.replace(",", "")
    return s


def try_float(value: Any) -> float | None:
    """Attempt to coerce a value (with optional commas) to float, else None."""
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def append_semicolon(existing: str | None, addition: str | None) -> str | None:
    """Append a note fragment with '; ' if non-empty and not already present."""
    new_part = clean_text(addition)
    if new_part is None:
        return existing
    if not existing:
        return new_part
    existing_parts = [p.strip() for p in existing.split(";") if p.strip()]
    if new_part in existing_parts:
        return existing
    return f"{existing}; {new_part}"


def week_bounds_monday(anchor: date) -> tuple[str, str]:
    """Return ISO (Monday, Sunday) bounds for the week containing anchor."""
    monday = anchor - timedelta(days=anchor.weekday())
    sunday = monday + timedelta(days=6)
    return monday.isoformat(), sunday.isoformat()


def round_or_none(val: float | None, digits: int = 2) -> float | None:
    """Round a float to `digits` decimal places, preserving None."""
    return None if val is None else round(val, digits)


# ---------------------------------------------------------------------------
# SQLite Connection, Schema & Migration Scaffold
# ---------------------------------------------------------------------------


def get_db_path(db_path: str | Path | None = None) -> str:
    """Resolve the active SQLite database path."""
    return str(db_path) if db_path is not None else DB_PATH


@contextmanager
def db_session(
    *, write: bool = False, db_path: str | Path | None = None
) -> Iterator[sqlite3.Connection]:
    """Open a SQLite connection with WAL-safe pragmas and explicit transaction."""
    resolved = get_db_path(db_path)
    Path(resolved).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(resolved, timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        try:
            yield conn
            if conn.in_transaction:
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def _migrate_to_v2(conn: sqlite3.Connection) -> None:
    """Rebuild existing v0/v1 tables as STRICT with CHECK constraints inside one transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table_name in _CORE_TABLES:
            staging = f"{table_name}__v2"
            cols = _V2_TABLE_COLUMNS[table_name]
            conn.execute(f"DROP TABLE IF EXISTS {staging}")
            conn.execute(_V2_TABLE_DDL[table_name].format(table=staging))
            conn.execute(
                f"INSERT INTO {staging} ({cols}) SELECT {cols} FROM {table_name}"
            )
            conn.execute(f"DROP TABLE {table_name}")
            conn.execute(f"ALTER TABLE {staging} RENAME TO {table_name}")

        for idx_sql in _V2_INDEX_STATEMENTS:
            conn.execute(idx_sql)

        conn.execute("PRAGMA user_version = 2;")
        if conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Return existing column names for a table."""
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table});").fetchall()}


def _migrate_to_v3(conn: sqlite3.Connection) -> None:
    """Upgrade v2 schema to v3 (fiber_g, goals.ended_date, soft-delete deleted_at)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        goals_cols = _table_columns(conn, "goals")
        if "ended_date" not in goals_cols:
            conn.execute("ALTER TABLE goals ADD COLUMN ended_date TEXT")

        dietary_cols = _table_columns(conn, "dietary")
        if "fiber_g" not in dietary_cols:
            conn.execute(
                "ALTER TABLE dietary ADD COLUMN fiber_g REAL CHECK(fiber_g IS NULL OR fiber_g >= 0)"
            )
        if "deleted_at" not in dietary_cols:
            conn.execute("ALTER TABLE dietary ADD COLUMN deleted_at TEXT")

        for table_name in ("metrics", "workouts", "sleep", "symptoms"):
            cols = _table_columns(conn, table_name)
            if "deleted_at" not in cols:
                conn.execute(f"ALTER TABLE {table_name} ADD COLUMN deleted_at TEXT")

        conn.execute(
            """
            UPDATE goals
            SET ended_date = last_reviewed
            WHERE status = 'Archived' AND ended_date IS NULL
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_goals_key_dates ON goals(goal_key, set_date, ended_date)"
        )
        conn.execute("PRAGMA user_version = 3;")
        if conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _migrate_to_v4(conn: sqlite3.Connection) -> None:
    """Upgrade v3 schema to v4 (case-insensitive active-goal unique index)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        active_rows = conn.execute(
            "SELECT id, goal_key, set_date FROM goals WHERE status = 'Active' ORDER BY id ASC"
        ).fetchall()
        grouped: dict[str, list[tuple[int, str, str]]] = {}
        for row_id, goal_key, set_date in active_rows:
            grouped.setdefault(goal_key.lower(), []).append((row_id, goal_key, set_date))

        for group in grouped.values():
            if len(group) <= 1:
                continue
            newest_set_date = group[-1][2]
            for older_id, _, _ in group[:-1]:
                conn.execute(
                    """
                    UPDATE goals
                    SET status = 'Archived', ended_date = COALESCE(ended_date, ?)
                    WHERE id = ?
                    """,
                    (newest_set_date, older_id),
                )

        conn.execute("DROP INDEX IF EXISTS idx_goals_active_key")
        conn.execute(
            "CREATE UNIQUE INDEX idx_goals_active_key ON goals(LOWER(goal_key)) WHERE status = 'Active'"
        )
        conn.execute("PRAGMA user_version = 4;")
        if conn.in_transaction:
            conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def _run_migrations(conn: sqlite3.Connection) -> None:
    """Run incremental schema migrations tracked via PRAGMA user_version."""
    version = int(conn.execute("PRAGMA user_version;").fetchone()[0])
    if version < 2:
        _migrate_to_v2(conn)
    if version < 3:
        _migrate_to_v3(conn)
    if version < 4:
        _migrate_to_v4(conn)


def init_db(db_path: str | Path | None = None) -> None:
    """Initialize SQLite WAL mode, schema tables/indexes, and run migrations."""
    resolved = get_db_path(db_path)
    Path(resolved).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(resolved, timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")

        existing_tables = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        is_fresh = existing_tables.isdisjoint(_CORE_TABLES)

        if is_fresh:
            conn.executescript(SCHEMA_SQL)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                if conn.in_transaction:
                    conn.execute("COMMIT")
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
        else:
            _run_migrations(conn)
            conn.executescript(SCHEMA_SQL)
        conn.execute("PRAGMA optimize;")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Shared Query & Aggregation Helpers
# ---------------------------------------------------------------------------


def _rows_to_goals_map(rows: list[sqlite3.Row]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for r in rows:
        d = dict(r)
        d["numeric_value"] = try_float(d["target_value"])
        canonical_key = normalize_goal_key(d["goal_key"])
        result[canonical_key] = d
    return result


def fetch_active_goals_map(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Return active goals keyed by canonical goal_key with parsed numeric_value."""
    rows = conn.execute(
        "SELECT * FROM goals WHERE status = 'Active' ORDER BY id ASC"
    ).fetchall()
    return _rows_to_goals_map(rows)


def fetch_goals_for_date(
    conn: sqlite3.Connection, target_date: str
) -> dict[str, dict[str, Any]]:
    """Return goals effective on target_date using half-open [set_date, ended_date) intervals."""
    rows = conn.execute(
        """
        SELECT * FROM goals
        WHERE set_date <= ?
          AND ((status = 'Active' AND ended_date IS NULL)
               OR (ended_date IS NOT NULL AND ended_date > ?))
        ORDER BY set_date ASC, id ASC
        """,
        (target_date, target_date),
    ).fetchall()
    return _rows_to_goals_map(rows)


def _is_nutrient_missing(row: sqlite3.Row, col: str) -> bool:
    """Return True if a NULL nutrient value represents genuinely missing macro data."""
    if row[col] is not None:
        return False
    cal = row["calories_kcal"]
    if col == "calories_kcal":
        return True
    is_low_cal_drink = row["meal_label"] == "Drink" and cal is not None and cal < 50
    if col in ("protein_g", "carbs_g", "fat_g", "fiber_g"):
        return not (is_low_cal_drink or (cal is not None and cal == 0))
    if col == "sodium_mg":
        return not is_low_cal_drink
    return True


def compute_dietary_agg(rows: list[sqlite3.Row]) -> dict[str, Any]:
    """Compute dietary totals, missing-macro coverage flags, and calorie-weighted micro_score."""
    if not rows:
        return {
            "entries_count": 0,
            "calories_kcal": 0.0,
            "protein_g": 0.0,
            "carbs_g": 0.0,
            "fat_g": 0.0,
            "fiber_g": 0.0,
            "sodium_mg": 0.0,
            "micro_score_weighted": None,
            "micro_scored_calories": 0.0,
            "micro_scored_count": 0,
            "missing_fields": {},
            "fiber_missing_count": 0,
            "has_partial_macros": False,
        }

    core_nutrients = ("calories_kcal", "protein_g", "carbs_g", "fat_g", "sodium_mg")
    totals: dict[str, float | None] = {}
    missing_fields: dict[str, int] = {}

    for col in core_nutrients:
        known_vals = [r[col] for r in rows if r[col] is not None]
        missing_count = sum(1 for r in rows if _is_nutrient_missing(r, col))
        if known_vals:
            totals[col] = round(sum(known_vals), 1)
        elif missing_count > 0:
            totals[col] = None
        else:
            totals[col] = 0.0

        if missing_count > 0:
            missing_fields[col] = missing_count

    known_fiber = [r["fiber_g"] for r in rows if r["fiber_g"] is not None]
    fiber_missing_count = sum(1 for r in rows if _is_nutrient_missing(r, "fiber_g"))
    if known_fiber:
        fiber_total: float | None = round(sum(known_fiber), 1)
    elif fiber_missing_count > 0:
        fiber_total = None
    else:
        fiber_total = 0.0

    weighted_num = 0.0
    weighted_den = 0.0
    scored_count = 0
    for r in rows:
        ms = r["micro_score"]
        kc = r["calories_kcal"]
        if ms is not None and kc is not None and kc > 0:
            weighted_num += kc * ms
            weighted_den += kc
            scored_count += 1

    return {
        "entries_count": len(rows),
        "calories_kcal": totals["calories_kcal"],
        "protein_g": totals["protein_g"],
        "carbs_g": totals["carbs_g"],
        "fat_g": totals["fat_g"],
        "fiber_g": fiber_total,
        "sodium_mg": totals["sodium_mg"],
        "micro_score_weighted": (
            round(weighted_num / weighted_den, 2) if weighted_den > 0 else None
        ),
        "micro_scored_calories": round(weighted_den, 1),
        "micro_scored_count": scored_count,
        "missing_fields": missing_fields,
        "fiber_missing_count": fiber_missing_count,
        "has_partial_macros": bool(missing_fields),
    }


def compute_remaining_targets(
    dietary_totals: dict[str, Any],
    active_goals: dict[str, dict[str, Any]],
) -> dict[str, float | None]:
    """Compute remaining daily nutrition targets against active goals."""

    def _goal_num(key: str) -> float | None:
        g = active_goals.get(key)
        return g["numeric_value"] if g else None

    def _rem(target: float | None, consumed: float | None) -> float | None:
        if target is None or consumed is None:
            return None
        return round(target - consumed, 1)

    cal_target = _goal_num("Calories_kcal")
    tdee_target = _goal_num("TDEE_kcal")
    pro_target = _goal_num("Protein_g")
    carb_target = _goal_num("Carbs_g")
    fat_target = _goal_num("Fat_g")
    fiber_target = _goal_num("Fiber_g")
    sod_target = _goal_num("Sodium_Limit_mg")

    cal_consumed = dietary_totals["calories_kcal"]
    return {
        "calories_kcal": _rem(cal_target, cal_consumed),
        "protein_g": _rem(pro_target, dietary_totals["protein_g"]),
        "carbs_g": _rem(carb_target, dietary_totals["carbs_g"]),
        "fat_g": _rem(fat_target, dietary_totals["fat_g"]),
        "fiber_g": _rem(fiber_target, dietary_totals["fiber_g"]),
        "sodium_mg": _rem(sod_target, dietary_totals["sodium_mg"]),
        "estimated_deficit_vs_tdee_kcal": (
            round(tdee_target - cal_consumed, 1)
            if (
                tdee_target is not None
                and dietary_totals["entries_count"] > 0
                and cal_consumed is not None
            )
            else None
        ),
    }


def fetch_weekly_cardio(
    conn: sqlite3.Connection,
    anchor_date: date,
    active_goals: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Compute Monday–Sunday cardio summary and remaining weekly cardio target."""
    week_start, week_end = week_bounds_monday(anchor_date)
    cardio_week = conn.execute(
        """
        SELECT COUNT(*) AS sessions,
               COALESCE(SUM(duration_min), 0.0) AS total_min,
               COALESCE(SUM(distance_mi), 0.0) AS total_distance_mi
        FROM workouts
        WHERE category = 'Cardio'
          AND log_date BETWEEN ? AND ?
          AND deleted_at IS NULL
        """,
        (week_start, week_end),
    ).fetchone()

    goal_row = active_goals.get("Weekly_Cardio_min")
    cardio_target = goal_row["numeric_value"] if goal_row else None
    cardio_min = round(float(cardio_week["total_min"] or 0.0), 1)

    return {
        "week_start": week_start,
        "week_end": week_end,
        "sessions_count": int(cardio_week["sessions"] or 0),
        "total_min": cardio_min,
        "total_distance_mi": (
            round(float(cardio_week["total_distance_mi"]), 2)
            if cardio_week["total_distance_mi"]
            else None
        ),
        "target_min": cardio_target,
        "remaining_min": (
            round(cardio_target - cardio_min, 1) if cardio_target is not None else None
        ),
    }


def fetch_dietary_day_totals_and_remaining(
    conn: sqlite3.Connection, target_date: str
) -> tuple[dict[str, Any], dict[str, float | None]]:
    """Fetch active dietary rows and compute day_totals and remaining_targets for target_date."""
    day_rows = conn.execute(
        "SELECT * FROM dietary WHERE log_date = ? AND deleted_at IS NULL ORDER BY id ASC",
        (target_date,),
    ).fetchall()
    active_goals = fetch_goals_for_date(conn, target_date)
    day_totals = compute_dietary_agg(day_rows)
    remaining_targets = compute_remaining_targets(day_totals, active_goals)
    return day_totals, remaining_targets


def fetch_weight_trend(
    conn: sqlite3.Connection, target_date: str, current_weight: float
) -> dict[str, float | None]:
    """Compute prior weigh-in, 7-day rolling weight average, and delta vs 7-day average."""
    prev_row = conn.execute(
        """
        SELECT weight_lbs FROM metrics
        WHERE log_date < ? AND weight_lbs IS NOT NULL AND deleted_at IS NULL
        ORDER BY log_date DESC LIMIT 1
        """,
        (target_date,),
    ).fetchone()
    prev_weight = round(float(prev_row["weight_lbs"]), 2) if prev_row else None

    window_start = (date.fromisoformat(target_date) - timedelta(days=6)).isoformat()
    avg_row = conn.execute(
        """
        SELECT AVG(weight_lbs) AS avg_w FROM metrics
        WHERE log_date BETWEEN ? AND ? AND weight_lbs IS NOT NULL AND deleted_at IS NULL
        """,
        (window_start, target_date),
    ).fetchone()
    avg_7d = (
        round(float(avg_row["avg_w"]), 2)
        if avg_row and avg_row["avg_w"] is not None
        else None
    )
    delta_vs_7d = (
        round(float(current_weight) - avg_7d, 2) if avg_7d is not None else None
    )
    return {
        "prev_weight_lbs": prev_weight,
        "avg_7d_weight_lbs": avg_7d,
        "delta_vs_7d_avg_lbs": delta_vs_7d,
    }


def compute_7d_avg_at(
    weight_points: list[tuple[str, float]], anchor_date: str
) -> float | None:
    """Compute the 7-day rolling weight average ending on anchor_date inclusive."""
    window_start = (date.fromisoformat(anchor_date) - timedelta(days=6)).isoformat()
    vals = [w for d, w in weight_points if window_start <= d <= anchor_date]
    if not vals:
        return None
    return round(sum(vals) / len(vals), 2)
