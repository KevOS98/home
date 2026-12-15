from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import hmac
import os
import sqlite3
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse
import uvicorn

import db
from mcp_oauth import build_oauth_config, register_login_route

# ---------------------------------------------------------------------------
# Typed Schema Aliases (surfaced as JSON Schema to MCP clients)
# ---------------------------------------------------------------------------

MealLabel = Literal["Breakfast", "Lunch", "Dinner", "Snack", "Drink"]
WorkoutCategory = Literal["Weights", "Cardio", "Other"]
EffortSource = Literal["Stated", "Inferred"]
GoalCategory = Literal["Caloric", "Macro", "Sodium", "Cardio", "Other"]
DeletableTable = Literal["dietary", "workouts", "symptoms", "metrics", "sleep"]

FoodClearableField = Literal[
    "calories_kcal",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sodium_mg",
    "micro_score",
    "micro_rationale",
]
MetricsClearableField = Literal["weight_lbs", "other_metrics"]
SleepClearableField = Literal[
    "hours_slept",
    "nap_hours",
    "bed_time",
    "wake_time",
    "restfulness",
    "notes",
]
WorkoutClearableField = Literal[
    "start_time",
    "duration_min",
    "distance_mi",
    "effort_rpe",
    "effort_source",
    "muscle_group",
    "notes",
]
SymptomClearableField = Literal["notes"]

FOOD_CLEARABLE_FIELDS = (
    "calories_kcal",
    "protein_g",
    "carbs_g",
    "fat_g",
    "fiber_g",
    "sodium_mg",
    "micro_score",
    "micro_rationale",
)
METRICS_CLEARABLE_FIELDS = ("weight_lbs", "other_metrics")
SLEEP_CLEARABLE_FIELDS = (
    "hours_slept",
    "nap_hours",
    "bed_time",
    "wake_time",
    "restfulness",
    "notes",
)
WORKOUT_CLEARABLE_FIELDS = (
    "start_time",
    "duration_min",
    "distance_mi",
    "effort_rpe",
    "effort_source",
    "muscle_group",
    "notes",
)
SYMPTOM_CLEARABLE_FIELDS = ("notes",)

DEDUP_WINDOW_SECONDS = 60


def _validate_non_negative(values: dict[str, float | None]) -> str | None:
    for name, val in values.items():
        if val is not None and val < 0:
            return f"{name} must be >= 0."
    return None


def _validate_clear_fields(
    clear_fields: list[str] | None,
    allowed: tuple[str, ...],
    provided_values: dict[str, Any],
) -> tuple[set[str], str | None]:
    if not clear_fields:
        return set(), None
    clear_set: set[str] = set()
    for field_name in clear_fields:
        cleaned = field_name.strip()
        if cleaned not in allowed:
            return set(), f"Unsupported clear_fields entry '{field_name}'. Allowed: {allowed}."
        if provided_values.get(cleaned) is not None:
            return set(), f"Cannot both provide a value for '{cleaned}' and include it in clear_fields."
        clear_set.add(cleaned)
    return clear_set, None


def _is_within_dedup_window(
    logged_at: str | None, now: datetime, window_sec: int = DEDUP_WINDOW_SECONDS
) -> bool:
    logged_dt = db.parse_logged_at(logged_at)
    if logged_dt is None:
        return False
    # Convert to UTC first so Python PEP 495 intra-zone arithmetic doesn't ignore DST fold.
    delta = (now.astimezone(timezone.utc) - logged_dt.astimezone(timezone.utc)).total_seconds()
    return 0 <= delta <= window_sec


def _attach_post_mutation_context(
    conn: sqlite3.Connection, result: dict[str, Any], table: str, row: sqlite3.Row
) -> None:
    """Attach recalculated day_totals/remaining_targets or weekly_cardio after delete/restore."""
    if table == "dietary":
        day_totals, remaining_targets = db.fetch_dietary_day_totals_and_remaining(
            conn, row["log_date"]
        )
        result["day_totals"] = day_totals
        result["remaining_targets"] = remaining_targets
    elif table == "workouts" and row["category"] == "Cardio":
        active_goals = db.fetch_goals_for_date(conn, row["log_date"])
        result["weekly_cardio"] = db.fetch_weekly_cardio(
            conn, date.fromisoformat(row["log_date"]), active_goals
        )


# ---------------------------------------------------------------------------
# FastMCP + Shared OAuth 2.1 Bootstrap
# (Keep exact build_oauth_config / register_login_route signature intact)
# ---------------------------------------------------------------------------

oauth_provider, auth_settings = build_oauth_config()

mcp = FastMCP(
    "hlog mcp",
    instructions=(
        "Personal nutrition, diet, calorie, macro, fiber, sodium, body weight, sleep, "
        "workout, cardio, symptom, and health goal tracker backed by SQLite (coach.db). "
        "Use these tools whenever the user logs or asks about food, meals, snacks, "
        "drinks, calories, protein, carbs, fat, fiber, sodium, weight, weigh-ins, sleep, "
        "naps, workouts, walks, runs, lifting, cardio, physical symptoms, daily nutrition "
        "summaries, multi-day trends, restoring deleted entries, or fitness/nutrition goals."
    ),
    stateless_http=True,
    auth_server_provider=oauth_provider,
    auth=auth_settings,
    transport_security=TransportSecuritySettings(
        enable_dns_rebinding_protection=False
    ),
)
register_login_route(mcp, oauth_provider)


@mcp.custom_route("/health", methods=["GET"])
async def health(_request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


COACH_DASH_TOKEN = os.environ.get("COACH_DASH_TOKEN", "").strip()


def _snapshot_sync(days: int, date_str: str | None) -> dict[str, Any]:
    daily = _get_daily_summary_sync(date_str=date_str)
    if daily.get("status") == "error":
        return daily
    history = _get_history_sync(
        days=days,
        exclude_today=True,
        include_entries=True,
    )
    if history.get("status") == "error":
        return history
    return {"days": days, "daily": daily, "history": history}


@mcp.custom_route("/api/snapshot", methods=["GET"])
async def api_snapshot(request: Request) -> JSONResponse:
    if not COACH_DASH_TOKEN:
        return JSONResponse(
            {"status": "error", "error": "Dashboard snapshot endpoint is disabled."},
            status_code=503,
            headers={"Cache-Control": "no-store"},
        )

    auth = request.headers.get("authorization", "")
    scheme, _, provided = auth.partition(" ")
    provided_token = provided.strip()
    if (
        scheme.lower() != "bearer"
        or not provided_token
        or not hmac.compare_digest(provided_token, COACH_DASH_TOKEN)
    ):
        return JSONResponse(
            {"status": "error", "error": "Unauthorized."},
            status_code=401,
            headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"},
        )

    raw_days = request.query_params.get("days", "30")
    try:
        days = max(1, min(int(raw_days), 90))
    except ValueError:
        return JSONResponse(
            {"status": "error", "error": "days must be an integer between 1 and 90."},
            status_code=400,
            headers={"Cache-Control": "no-store"},
        )

    date_param = request.query_params.get("date") or None
    payload = await asyncio.to_thread(_snapshot_sync, days, date_param)
    if payload.get("status") == "error":
        return JSONResponse(payload, status_code=400, headers={"Cache-Control": "no-store"})

    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# 11 Focused MCP Tools (All return dict — never bare lists)
# ---------------------------------------------------------------------------


READ_ONLY_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
WRITE_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=False,
    openWorldHint=False,
)
UPSERT_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)
DELETE_ANNOTATIONS = ToolAnnotations(
    readOnlyHint=False,
    destructiveHint=True,
    idempotentHint=False,
    openWorldHint=False,
)


def _log_food_sync(
    meal_label: MealLabel | None = None,
    food_summary: str | None = None,
    calories_kcal: float | None = None,
    protein_g: float | None = None,
    carbs_g: float | None = None,
    fat_g: float | None = None,
    fiber_g: float | None = None,
    sodium_mg: float | None = None,
    micro_score: float | None = None,
    micro_rationale: str | None = None,
    log_date: str | None = None,
    entry_id: int | None = None,
    clear_fields: list[FoodClearableField] | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    if meal_label is not None and meal_label not in db.VALID_MEAL_LABELS:
        return {
            "status": "error",
            "error": f"meal_label must be one of {db.VALID_MEAL_LABELS}.",
        }
    neg_err = _validate_non_negative(
        {
            "calories_kcal": calories_kcal,
            "protein_g": protein_g,
            "carbs_g": carbs_g,
            "fat_g": fat_g,
            "fiber_g": fiber_g,
            "sodium_mg": sodium_mg,
        }
    )
    if neg_err:
        return {"status": "error", "error": neg_err}
    if micro_score is not None and not (0.0 <= micro_score <= 5.0):
        return {"status": "error", "error": "micro_score must be between 0 and 5."}

    try:
        parsed_date = db.parse_optional_date(log_date)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    clean_summary = db.clean_text(food_summary)
    clean_rationale = db.clean_text(micro_rationale)
    clear_set, clear_err = _validate_clear_fields(
        clear_fields,
        FOOD_CLEARABLE_FIELDS,
        {
            "calories_kcal": calories_kcal,
            "protein_g": protein_g,
            "carbs_g": carbs_g,
            "fat_g": fat_g,
            "fiber_g": fiber_g,
            "sodium_mg": sodium_mg,
            "micro_score": micro_score,
            "micro_rationale": clean_rationale,
        },
    )
    if clear_err:
        return {"status": "error", "error": clear_err}

    now = db.now_pt()
    logged_ts = db.now_ts(now)

    with db.db_session(write=True) as conn:
        duplicate_of_id: int | None = None
        if entry_id is not None:
            existing = conn.execute(
                "SELECT * FROM dietary WHERE id = ?", (entry_id,)
            ).fetchone()
            if not existing:
                return {
                    "status": "error",
                    "error": f"Dietary entry_id={entry_id} not found.",
                }
            if existing["deleted_at"] is not None:
                return {
                    "status": "error",
                    "error": f"Dietary entry_id={entry_id} is soft-deleted; restore it with restore_entry first.",
                }

            eff_date = parsed_date if parsed_date is not None else existing["log_date"]
            eff_label = meal_label if meal_label is not None else existing["meal_label"]
            eff_summary = clean_summary if clean_summary is not None else existing["food_summary"]
            eff_cal = None if "calories_kcal" in clear_set else (calories_kcal if calories_kcal is not None else existing["calories_kcal"])
            eff_pro = None if "protein_g" in clear_set else (protein_g if protein_g is not None else existing["protein_g"])
            eff_carb = None if "carbs_g" in clear_set else (carbs_g if carbs_g is not None else existing["carbs_g"])
            eff_fat = None if "fat_g" in clear_set else (fat_g if fat_g is not None else existing["fat_g"])
            eff_fib = None if "fiber_g" in clear_set else (fiber_g if fiber_g is not None else existing["fiber_g"])
            eff_sod = None if "sodium_mg" in clear_set else (sodium_mg if sodium_mg is not None else existing["sodium_mg"])
            eff_ms = None if "micro_score" in clear_set else (micro_score if micro_score is not None else existing["micro_score"])
            eff_mr = None if "micro_rationale" in clear_set else (clean_rationale if clean_rationale is not None else existing["micro_rationale"])

            if eff_label == "Drink" and eff_cal is not None and eff_cal < 50:
                eff_ms = None
                eff_mr = None

            conn.execute(
                """
                UPDATE dietary
                SET log_date = ?, meal_label = ?, food_summary = ?,
                    calories_kcal = ?, protein_g = ?, carbs_g = ?, fat_g = ?,
                    fiber_g = ?, sodium_mg = ?, micro_score = ?, micro_rationale = ?
                WHERE id = ?
                """,
                (
                    eff_date, eff_label, eff_summary, eff_cal, eff_pro,
                    eff_carb, eff_fat, eff_fib, eff_sod, eff_ms, eff_mr, entry_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM dietary WHERE id = ?", (entry_id,)
            ).fetchone()
            status = "updated"
            target_date = eff_date
        else:
            if not meal_label:
                return {"status": "error", "error": "meal_label is required for new entries."}
            if not clean_summary:
                return {"status": "error", "error": "food_summary is required for new entries."}

            target_date = parsed_date if parsed_date is not None else db.current_waking_date(now)

            cand = None
            if not allow_duplicate:
                cand = conn.execute(
                    """
                    SELECT * FROM dietary
                    WHERE log_date = ?
                      AND meal_label = ?
                      AND LOWER(TRIM(food_summary)) = LOWER(TRIM(?))
                      AND calories_kcal IS ?
                      AND deleted_at IS NULL
                    ORDER BY id DESC LIMIT 1
                    """,
                    (target_date, meal_label, clean_summary, calories_kcal),
                ).fetchone()

            if cand is not None and _is_within_dedup_window(cand["logged_at"], now):
                row = cand
                status = "duplicate_skipped"
                duplicate_of_id = int(cand["id"])
            else:
                eff_ms = None if "micro_score" in clear_set else micro_score
                eff_mr = None if "micro_rationale" in clear_set else clean_rationale
                if meal_label == "Drink" and calories_kcal is not None and calories_kcal < 50:
                    eff_ms = None
                    eff_mr = None

                cur = conn.execute(
                    """
                    INSERT INTO dietary (
                        log_date, logged_at, meal_label, food_summary,
                        calories_kcal, protein_g, carbs_g, fat_g, fiber_g, sodium_mg,
                        micro_score, micro_rationale
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_date, logged_ts, meal_label, clean_summary,
                        None if "calories_kcal" in clear_set else calories_kcal,
                        None if "protein_g" in clear_set else protein_g,
                        None if "carbs_g" in clear_set else carbs_g,
                        None if "fat_g" in clear_set else fat_g,
                        None if "fiber_g" in clear_set else fiber_g,
                        None if "sodium_mg" in clear_set else sodium_mg,
                        eff_ms, eff_mr,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM dietary WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                status = "created"

        day_totals, remaining_targets = db.fetch_dietary_day_totals_and_remaining(
            conn, target_date
        )

    result: dict[str, Any] = {
        "status": status,
        "entry": dict(row),
        "day_totals": day_totals,
        "remaining_targets": remaining_targets,
    }
    if duplicate_of_id is not None:
        result["duplicate_of_id"] = duplicate_of_id
    return result


@mcp.tool(annotations=WRITE_ANNOTATIONS)
async def log_food(
    meal_label: Annotated[
        MealLabel | None,
        Field(description="Meal category; required when creating a new entry."),
    ] = None,
    food_summary: Annotated[
        str | None,
        Field(description="Concise description of food/drink and portions; required for new entries."),
    ] = None,
    calories_kcal: Annotated[
        float | None,
        Field(ge=0, description="Estimated energy in kcal (>= 0)."),
    ] = None,
    protein_g: Annotated[
        float | None,
        Field(ge=0, description="Protein in grams (>= 0). Pass 0 when known/estimated zero; omit only if unknown."),
    ] = None,
    carbs_g: Annotated[
        float | None,
        Field(ge=0, description="Carbohydrates in grams (>= 0). Pass 0 when known/estimated zero; omit only if unknown."),
    ] = None,
    fat_g: Annotated[
        float | None,
        Field(ge=0, description="Fat in grams (>= 0). Pass 0 when known/estimated zero; omit only if unknown."),
    ] = None,
    fiber_g: Annotated[
        float | None,
        Field(ge=0, description="Dietary fiber in grams (>= 0). Always estimate (pass 0 for meat, eggs, shakes, coffee); omit only if truly unknown."),
    ] = None,
    sodium_mg: Annotated[
        float | None,
        Field(ge=0, description="Sodium in milligrams (>= 0). Pass 0 when known/estimated zero; omit only if unknown."),
    ] = None,
    micro_score: Annotated[
        float | None,
        Field(
            ge=0,
            le=5,
            description="Micronutrient quality score from 0 to 5 (half-points allowed, e.g. 3.5); omit for < 50 kcal drinks.",
        ),
    ] = None,
    micro_rationale: Annotated[
        str | None,
        Field(description="One-line justification for micro_score."),
    ] = None,
    log_date: Annotated[
        str | None,
        Field(description="Omit for current-day logs (server applies 03:00 PT waking-day cutoff automatically). Pass ISO YYYY-MM-DD only when explicitly backdating a prior day."),
    ] = None,
    entry_id: Annotated[
        int | None,
        Field(ge=1, description="Existing dietary row ID to update in place instead of inserting."),
    ] = None,
    clear_fields: Annotated[
        list[FoodClearableField] | None,
        Field(description="Optional list of nullable fields to explicitly reset to NULL when updating."),
    ] = None,
    allow_duplicate: Annotated[
        bool,
        Field(description="Set True to bypass 60-second retry deduplication for intentional identical logs."),
    ] = False,
) -> dict[str, Any]:
    """Log a food, meal, snack, drink, calories, macros, fiber, sodium, or micronutrient entry — or update an existing dietary entry in place via entry_id.

    Returns day_totals AND remaining_targets in a single round trip.
    Applies the 03:00 America/Los_Angeles waking-day cutoff when log_date is omitted.
    Near-zero-calorie drinks (< 50 kcal) always store micro_score and micro_rationale as NULL.
    """
    return await asyncio.to_thread(
        _log_food_sync,
        meal_label=meal_label,
        food_summary=food_summary,
        calories_kcal=calories_kcal,
        protein_g=protein_g,
        carbs_g=carbs_g,
        fat_g=fat_g,
        fiber_g=fiber_g,
        sodium_mg=sodium_mg,
        micro_score=micro_score,
        micro_rationale=micro_rationale,
        log_date=log_date,
        entry_id=entry_id,
        clear_fields=clear_fields,
        allow_duplicate=allow_duplicate,
    )


def _log_metrics_sync(
    weight_lbs: float | None = None,
    other_metrics: str | None = None,
    log_date: str | None = None,
    replace_notes: bool = False,
    clear_fields: list[MetricsClearableField] | None = None,
) -> dict[str, Any]:
    if weight_lbs is not None and weight_lbs <= 0:
        return {"status": "error", "error": "weight_lbs must be > 0."}

    clean_notes = db.clean_text(other_metrics)
    clear_set, clear_err = _validate_clear_fields(
        clear_fields,
        METRICS_CLEARABLE_FIELDS,
        {"weight_lbs": weight_lbs, "other_metrics": clean_notes},
    )
    if clear_err:
        return {"status": "error", "error": clear_err}

    has_data = weight_lbs is not None or clean_notes is not None
    if not has_data and not replace_notes and not clear_set:
        return {
            "status": "error",
            "error": "Provide at least weight_lbs, other_metrics, replace_notes=True, or clear_fields.",
        }

    try:
        parsed_date = db.parse_optional_date(log_date)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    target_date = parsed_date if parsed_date is not None else db.current_waking_date()
    ts = db.now_ts()

    with db.db_session(write=True) as conn:
        existing = conn.execute(
            "SELECT * FROM metrics WHERE log_date = ?", (target_date,)
        ).fetchone()

        if existing and existing["deleted_at"] is None:
            new_weight = (
                None
                if "weight_lbs" in clear_set
                else (weight_lbs if weight_lbs is not None else existing["weight_lbs"])
            )
            if "other_metrics" in clear_set:
                new_notes = None
            elif replace_notes:
                new_notes = clean_notes
            else:
                new_notes = db.append_semicolon(existing["other_metrics"], clean_notes)

            conn.execute(
                """
                UPDATE metrics
                SET weight_lbs = ?, other_metrics = ?, updated_at = ?
                WHERE log_date = ?
                """,
                (new_weight, new_notes, ts, target_date),
            )
            status = "updated"
        elif existing:
            if not has_data:
                return {
                    "status": "error",
                    "error": f"No active metrics entry exists for {target_date}; provide weight_lbs or other_metrics to create an entry.",
                }
            conn.execute(
                """
                UPDATE metrics
                SET weight_lbs = ?, other_metrics = ?, updated_at = ?, deleted_at = NULL
                WHERE log_date = ?
                """,
                (
                    None if "weight_lbs" in clear_set else weight_lbs,
                    None if "other_metrics" in clear_set else clean_notes,
                    ts,
                    target_date,
                ),
            )
            status = "created"
        else:
            if not has_data:
                return {
                    "status": "error",
                    "error": f"No active metrics entry exists for {target_date}; provide weight_lbs or other_metrics to create an entry.",
                }
            conn.execute(
                """
                INSERT INTO metrics (log_date, weight_lbs, other_metrics, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (
                    target_date,
                    None if "weight_lbs" in clear_set else weight_lbs,
                    None if "other_metrics" in clear_set else clean_notes,
                    ts,
                ),
            )
            status = "created"

        row = conn.execute(
            "SELECT * FROM metrics WHERE log_date = ?", (target_date,)
        ).fetchone()
        weight_trend = (
            db.fetch_weight_trend(conn, target_date, float(row["weight_lbs"]))
            if row["weight_lbs"] is not None
            else None
        )

    result: dict[str, Any] = {"status": status, "entry": dict(row)}
    if weight_trend is not None:
        result["weight_trend"] = weight_trend
    return result


@mcp.tool(annotations=UPSERT_ANNOTATIONS)
async def log_metrics(
    weight_lbs: Annotated[
        float | None,
        Field(gt=0, description="Body weight in pounds (> 0)."),
    ] = None,
    other_metrics: Annotated[
        str | None,
        Field(description="Baseline state/context notes (weigh-in timing, energy, mood)."),
    ] = None,
    log_date: Annotated[
        str | None,
        Field(description="Omit for current-day logs (server applies 03:00 PT waking-day cutoff automatically). Pass ISO YYYY-MM-DD only when explicitly backdating a prior day."),
    ] = None,
    replace_notes: Annotated[
        bool,
        Field(description="Set True to overwrite other_metrics instead of appending with '; '."),
    ] = False,
    clear_fields: Annotated[
        list[MetricsClearableField] | None,
        Field(description="Optional list of fields to reset to NULL on update ('weight_lbs', 'other_metrics')."),
    ] = None,
) -> dict[str, Any]:
    """Log or update daily body weight (lbs) or baseline physical metrics (1 row per log_date).

    Returns weight_trend (prev_weight_lbs, avg_7d_weight_lbs, delta_vs_7d_avg_lbs) when weight_lbs is present.
    Applies the 03:00 PT cutoff when log_date is omitted.
    Appends other_metrics with '; ' by default; pass replace_notes=True to overwrite.
    """
    return await asyncio.to_thread(
        _log_metrics_sync,
        weight_lbs=weight_lbs,
        other_metrics=other_metrics,
        log_date=log_date,
        replace_notes=replace_notes,
        clear_fields=clear_fields,
    )


def _log_sleep_sync(
    hours_slept: float | None = None,
    nap_hours: float | None = None,
    bed_time: str | None = None,
    wake_time: str | None = None,
    restfulness: float | None = None,
    notes: str | None = None,
    log_date: str | None = None,
    replace_notes: bool = False,
    clear_fields: list[SleepClearableField] | None = None,
) -> dict[str, Any]:
    if hours_slept is not None and not (0.0 <= hours_slept <= 24.0):
        return {"status": "error", "error": "hours_slept must be between 0 and 24."}
    if nap_hours is not None and not (0.0 <= nap_hours <= 24.0):
        return {"status": "error", "error": "nap_hours must be between 0 and 24."}
    if restfulness is not None and not (1.0 <= restfulness <= 5.0):
        return {"status": "error", "error": "restfulness must be between 1 and 5."}

    try:
        norm_bed = db.normalize_hhmm(bed_time)
        norm_wake = db.normalize_hhmm(wake_time)
        parsed_date = db.parse_optional_date(log_date)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    clean_notes = db.clean_text(notes)
    clear_set, clear_err = _validate_clear_fields(
        clear_fields,
        SLEEP_CLEARABLE_FIELDS,
        {
            "hours_slept": hours_slept,
            "nap_hours": nap_hours,
            "bed_time": norm_bed,
            "wake_time": norm_wake,
            "restfulness": restfulness,
            "notes": clean_notes,
        },
    )
    if clear_err:
        return {"status": "error", "error": clear_err}

    has_data = any(
        v is not None
        for v in (hours_slept, nap_hours, norm_bed, norm_wake, restfulness, clean_notes)
    )
    if not has_data and not replace_notes and not clear_set:
        return {
            "status": "error",
            "error": (
                "Provide at least one sleep field (hours_slept, nap_hours, bed_time, "
                "wake_time, restfulness, notes), replace_notes=True, or clear_fields."
            ),
        }

    target_date = parsed_date if parsed_date is not None else db.current_calendar_date()
    ts = db.now_ts()

    with db.db_session(write=True) as conn:
        existing = conn.execute(
            "SELECT * FROM sleep WHERE log_date = ?", (target_date,)
        ).fetchone()

        if existing and existing["deleted_at"] is None:
            new_hours = None if "hours_slept" in clear_set else (hours_slept if hours_slept is not None else existing["hours_slept"])
            new_nap = None if "nap_hours" in clear_set else (nap_hours if nap_hours is not None else existing["nap_hours"])
            new_bed = None if "bed_time" in clear_set else (norm_bed if norm_bed is not None else existing["bed_time"])
            new_wake = None if "wake_time" in clear_set else (norm_wake if norm_wake is not None else existing["wake_time"])
            new_rest = None if "restfulness" in clear_set else (restfulness if restfulness is not None else existing["restfulness"])
            if "notes" in clear_set:
                new_notes = None
            elif replace_notes:
                new_notes = clean_notes
            else:
                new_notes = db.append_semicolon(existing["notes"], clean_notes)

            conn.execute(
                """
                UPDATE sleep
                SET hours_slept = ?, nap_hours = ?, bed_time = ?, wake_time = ?,
                    restfulness = ?, notes = ?, updated_at = ?
                WHERE log_date = ?
                """,
                (new_hours, new_nap, new_bed, new_wake, new_rest, new_notes, ts, target_date),
            )
            status = "updated"
        elif existing:
            if not has_data:
                return {
                    "status": "error",
                    "error": f"No active sleep entry exists for {target_date}; provide at least one sleep field to create an entry.",
                }
            conn.execute(
                """
                UPDATE sleep
                SET hours_slept = ?, nap_hours = ?, bed_time = ?, wake_time = ?,
                    restfulness = ?, notes = ?, updated_at = ?, deleted_at = NULL
                WHERE log_date = ?
                """,
                (
                    None if "hours_slept" in clear_set else hours_slept,
                    None if "nap_hours" in clear_set else nap_hours,
                    None if "bed_time" in clear_set else norm_bed,
                    None if "wake_time" in clear_set else norm_wake,
                    None if "restfulness" in clear_set else restfulness,
                    None if "notes" in clear_set else clean_notes,
                    ts,
                    target_date,
                ),
            )
            status = "created"
        else:
            if not has_data:
                return {
                    "status": "error",
                    "error": f"No active sleep entry exists for {target_date}; provide at least one sleep field to create an entry.",
                }
            conn.execute(
                """
                INSERT INTO sleep (
                    log_date, hours_slept, nap_hours, bed_time, wake_time,
                    restfulness, notes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    target_date,
                    None if "hours_slept" in clear_set else hours_slept,
                    None if "nap_hours" in clear_set else nap_hours,
                    None if "bed_time" in clear_set else norm_bed,
                    None if "wake_time" in clear_set else norm_wake,
                    None if "restfulness" in clear_set else restfulness,
                    None if "notes" in clear_set else clean_notes,
                    ts,
                ),
            )
            status = "created"

        row = conn.execute(
            "SELECT * FROM sleep WHERE log_date = ?", (target_date,)
        ).fetchone()

    return {"status": status, "entry": dict(row)}


@mcp.tool(annotations=UPSERT_ANNOTATIONS)
async def log_sleep(
    hours_slept: Annotated[
        float | None,
        Field(ge=0, le=24, description="Overnight sleep duration in hours (0–24)."),
    ] = None,
    nap_hours: Annotated[
        float | None,
        Field(ge=0, le=24, description="Daytime nap duration in hours (0–24); separate from hours_slept."),
    ] = None,
    bed_time: Annotated[
        str | None,
        Field(description="24-hour bedtime HH:MM."),
    ] = None,
    wake_time: Annotated[
        str | None,
        Field(description="24-hour wake time HH:MM."),
    ] = None,
    restfulness: Annotated[
        float | None,
        Field(ge=1, le=5, description="Subjective restfulness score from 1 (exhausted) to 5 (fully restored); half-points allowed."),
    ] = None,
    notes: Annotated[
        str | None,
        Field(description="Sleep context notes (interruptions, dreams, environment)."),
    ] = None,
    log_date: Annotated[
        str | None,
        Field(description="Omit for last night's sleep / today's wake-up morning (server defaults to today's PT calendar date, exempt from 03:00 cutoff). Pass ISO YYYY-MM-DD only when explicitly backdating a prior morning."),
    ] = None,
    replace_notes: Annotated[
        bool,
        Field(description="Set True to overwrite notes instead of appending with '; '."),
    ] = False,
    clear_fields: Annotated[
        list[SleepClearableField] | None,
        Field(description="Optional list of fields to reset to NULL on update."),
    ] = None,
) -> dict[str, Any]:
    """Log or update overnight sleep hours, bedtime, wake time, restfulness rating, or daytime nap duration for a wake-up morning (1 row per log_date).

    EXEMPT from the 03:00 PT waking-day cutoff: defaults to today's PT calendar date.
    Unprovided fields are preserved on upsert (safe for adding an afternoon nap later).
    """
    return await asyncio.to_thread(
        _log_sleep_sync,
        hours_slept=hours_slept,
        nap_hours=nap_hours,
        bed_time=bed_time,
        wake_time=wake_time,
        restfulness=restfulness,
        notes=notes,
        log_date=log_date,
        replace_notes=replace_notes,
        clear_fields=clear_fields,
    )


def _log_workout_sync(
    category: WorkoutCategory | None = None,
    duration_min: float | None = None,
    distance_mi: float | None = None,
    start_time: str | None = None,
    effort_rpe: float | None = None,
    effort_source: EffortSource | None = None,
    muscle_group: str | None = None,
    notes: str | None = None,
    log_date: str | None = None,
    entry_id: int | None = None,
    clear_fields: list[WorkoutClearableField] | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    if category is not None and category not in db.VALID_WORKOUT_CATEGORIES:
        return {
            "status": "error",
            "error": f"category must be one of {db.VALID_WORKOUT_CATEGORIES}.",
        }
    neg_err = _validate_non_negative(
        {"duration_min": duration_min, "distance_mi": distance_mi}
    )
    if neg_err:
        return {"status": "error", "error": neg_err}
    if effort_rpe is not None and not (1.0 <= effort_rpe <= 10.0):
        return {"status": "error", "error": "effort_rpe must be between 1 and 10."}
    if effort_source is not None and effort_source not in db.VALID_EFFORT_SOURCES:
        return {
            "status": "error",
            "error": f"effort_source must be one of {db.VALID_EFFORT_SOURCES}.",
        }

    try:
        norm_start = db.normalize_hhmm(start_time)
        parsed_date = db.parse_optional_date(log_date)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    clean_mg = db.clean_text(muscle_group)
    clean_notes = db.clean_text(notes)
    clear_set, clear_err = _validate_clear_fields(
        clear_fields,
        WORKOUT_CLEARABLE_FIELDS,
        {
            "start_time": norm_start,
            "duration_min": duration_min,
            "distance_mi": distance_mi,
            "effort_rpe": effort_rpe,
            "effort_source": effort_source,
            "muscle_group": clean_mg,
            "notes": clean_notes,
        },
    )
    if clear_err:
        return {"status": "error", "error": clear_err}

    now = db.now_pt()
    logged_ts = db.now_ts(now)

    with db.db_session(write=True) as conn:
        duplicate_of_id: int | None = None
        prior_category: str | None = None
        if entry_id is not None:
            existing = conn.execute(
                "SELECT * FROM workouts WHERE id = ?", (entry_id,)
            ).fetchone()
            if not existing:
                return {
                    "status": "error",
                    "error": f"Workout entry_id={entry_id} not found.",
                }
            if existing["deleted_at"] is not None:
                return {
                    "status": "error",
                    "error": f"Workout entry_id={entry_id} is soft-deleted; restore it with restore_entry first.",
                }
            prior_category = existing["category"]
            eff_date = parsed_date if parsed_date is not None else existing["log_date"]
            conn.execute(
                """
                UPDATE workouts
                SET log_date = ?, start_time = ?, duration_min = ?, distance_mi = ?,
                    category = ?, effort_rpe = ?, effort_source = ?,
                    muscle_group = ?, notes = ?
                WHERE id = ?
                """,
                (
                    eff_date,
                    None if "start_time" in clear_set else (norm_start if norm_start is not None else existing["start_time"]),
                    None if "duration_min" in clear_set else (duration_min if duration_min is not None else existing["duration_min"]),
                    None if "distance_mi" in clear_set else (distance_mi if distance_mi is not None else existing["distance_mi"]),
                    category if category is not None else existing["category"],
                    None if "effort_rpe" in clear_set else (effort_rpe if effort_rpe is not None else existing["effort_rpe"]),
                    None if "effort_source" in clear_set else (effort_source if effort_source is not None else existing["effort_source"]),
                    None if "muscle_group" in clear_set else (clean_mg if clean_mg is not None else existing["muscle_group"]),
                    None if "notes" in clear_set else (clean_notes if clean_notes is not None else existing["notes"]),
                    entry_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM workouts WHERE id = ?", (entry_id,)
            ).fetchone()
            status = "updated"
        else:
            if not category:
                return {"status": "error", "error": "category is required for new workouts."}
            target_date = parsed_date if parsed_date is not None else db.current_waking_date(now)

            cand = None
            if not allow_duplicate:
                cand = conn.execute(
                    """
                    SELECT * FROM workouts
                    WHERE log_date = ?
                      AND category = ?
                      AND duration_min IS ?
                      AND distance_mi IS ?
                      AND LOWER(COALESCE(muscle_group, '')) = LOWER(COALESCE(?, ''))
                      AND deleted_at IS NULL
                    ORDER BY id DESC LIMIT 1
                    """,
                    (target_date, category, duration_min, distance_mi, clean_mg),
                ).fetchone()

            if cand is not None and _is_within_dedup_window(cand["logged_at"], now):
                row = cand
                status = "duplicate_skipped"
                duplicate_of_id = int(cand["id"])
            else:
                cur = conn.execute(
                    """
                    INSERT INTO workouts (
                        log_date, logged_at, start_time, duration_min, distance_mi,
                        category, effort_rpe, effort_source, muscle_group, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_date,
                        logged_ts,
                        None if "start_time" in clear_set else norm_start,
                        None if "duration_min" in clear_set else duration_min,
                        None if "distance_mi" in clear_set else distance_mi,
                        category,
                        None if "effort_rpe" in clear_set else effort_rpe,
                        None if "effort_source" in clear_set else effort_source,
                        None if "muscle_group" in clear_set else clean_mg,
                        None if "notes" in clear_set else clean_notes,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM workouts WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                status = "created"

        weekly_cardio: dict[str, Any] | None = None
        if row["category"] == "Cardio" or prior_category == "Cardio":
            active_goals = db.fetch_goals_for_date(conn, row["log_date"])
            weekly_cardio = db.fetch_weekly_cardio(
                conn, date.fromisoformat(row["log_date"]), active_goals
            )

    result: dict[str, Any] = {"status": status, "entry": dict(row)}
    if duplicate_of_id is not None:
        result["duplicate_of_id"] = duplicate_of_id
    if weekly_cardio is not None:
        result["weekly_cardio"] = weekly_cardio
    return result


@mcp.tool(annotations=WRITE_ANNOTATIONS)
async def log_workout(
    category: Annotated[
        WorkoutCategory | None,
        Field(description="Workout type; required for new entries. Split hybrid sessions so weekly cardio stays clean."),
    ] = None,
    duration_min: Annotated[
        float | None,
        Field(ge=0, description="Session duration in minutes (>= 0)."),
    ] = None,
    distance_mi: Annotated[
        float | None,
        Field(ge=0, description="Distance in miles (>= 0), typically for Cardio."),
    ] = None,
    start_time: Annotated[
        str | None,
        Field(description="Optional 24-hour start time HH:MM."),
    ] = None,
    effort_rpe: Annotated[
        float | None,
        Field(ge=1, le=10, description="Rate of Perceived Exertion from 1 to 10."),
    ] = None,
    effort_source: Annotated[
        EffortSource | None,
        Field(description="Whether effort_rpe was Stated by user or Inferred by coach."),
    ] = None,
    muscle_group: Annotated[
        str | None,
        Field(description="Target muscle group(s) (e.g. 'Chest / Triceps') or modality (e.g. 'Lower Body - Running')."),
    ] = None,
    notes: Annotated[
        str | None,
        Field(description="Exercises, sets/reps, pace, or session notes."),
    ] = None,
    log_date: Annotated[
        str | None,
        Field(description="Omit for current-day logs (server applies 03:00 PT waking-day cutoff automatically). Pass ISO YYYY-MM-DD only when explicitly backdating a prior day."),
    ] = None,
    entry_id: Annotated[
        int | None,
        Field(ge=1, description="Existing workout row ID to update in place instead of inserting."),
    ] = None,
    clear_fields: Annotated[
        list[WorkoutClearableField] | None,
        Field(description="Optional list of nullable fields to reset to NULL on update."),
    ] = None,
    allow_duplicate: Annotated[
        bool,
        Field(description="Set True to bypass 60-second retry deduplication for intentional identical logs."),
    ] = False,
) -> dict[str, Any]:
    """Log an exercise or workout session, or update an existing session in place via entry_id.

    Returns weekly_cardio in the same round trip whenever category is 'Cardio'.
    Applies the 03:00 PT waking-day cutoff when log_date is omitted.
    """
    return await asyncio.to_thread(
        _log_workout_sync,
        category=category,
        duration_min=duration_min,
        distance_mi=distance_mi,
        start_time=start_time,
        effort_rpe=effort_rpe,
        effort_source=effort_source,
        muscle_group=muscle_group,
        notes=notes,
        log_date=log_date,
        entry_id=entry_id,
        clear_fields=clear_fields,
        allow_duplicate=allow_duplicate,
    )


def _log_symptom_sync(
    symptom: str | None = None,
    notes: str | None = None,
    log_date: str | None = None,
    entry_id: int | None = None,
    clear_fields: list[SymptomClearableField] | None = None,
    allow_duplicate: bool = False,
) -> dict[str, Any]:
    try:
        parsed_date = db.parse_optional_date(log_date)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    clean_sym = db.clean_text(symptom)
    clean_notes = db.clean_text(notes)
    clear_set, clear_err = _validate_clear_fields(
        clear_fields,
        SYMPTOM_CLEARABLE_FIELDS,
        {"notes": clean_notes},
    )
    if clear_err:
        return {"status": "error", "error": clear_err}

    now = db.now_pt()
    logged_ts = db.now_ts(now)

    with db.db_session(write=True) as conn:
        duplicate_of_id: int | None = None
        if entry_id is not None:
            existing = conn.execute(
                "SELECT * FROM symptoms WHERE id = ?", (entry_id,)
            ).fetchone()
            if not existing:
                return {
                    "status": "error",
                    "error": f"Symptom entry_id={entry_id} not found.",
                }
            if existing["deleted_at"] is not None:
                return {
                    "status": "error",
                    "error": f"Symptom entry_id={entry_id} is soft-deleted; restore it with restore_entry first.",
                }
            eff_date = parsed_date if parsed_date is not None else existing["log_date"]
            conn.execute(
                """
                UPDATE symptoms
                SET log_date = ?, symptom = ?, notes = ?
                WHERE id = ?
                """,
                (
                    eff_date,
                    clean_sym if clean_sym is not None else existing["symptom"],
                    None if "notes" in clear_set else (clean_notes if clean_notes is not None else existing["notes"]),
                    entry_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM symptoms WHERE id = ?", (entry_id,)
            ).fetchone()
            status = "updated"
        else:
            if not clean_sym:
                return {"status": "error", "error": "symptom is required for new entries."}
            target_date = parsed_date if parsed_date is not None else db.current_waking_date(now)

            cand = None
            if not allow_duplicate:
                cand = conn.execute(
                    """
                    SELECT * FROM symptoms
                    WHERE log_date = ?
                      AND LOWER(TRIM(symptom)) = LOWER(TRIM(?))
                      AND LOWER(COALESCE(notes, '')) = LOWER(COALESCE(?, ''))
                      AND deleted_at IS NULL
                    ORDER BY id DESC LIMIT 1
                    """,
                    (target_date, clean_sym, clean_notes),
                ).fetchone()

            if cand is not None and _is_within_dedup_window(cand["logged_at"], now):
                row = cand
                status = "duplicate_skipped"
                duplicate_of_id = int(cand["id"])
            else:
                cur = conn.execute(
                    """
                    INSERT INTO symptoms (log_date, logged_at, symptom, notes)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        target_date,
                        logged_ts,
                        clean_sym,
                        None if "notes" in clear_set else clean_notes,
                    ),
                )
                row = conn.execute(
                    "SELECT * FROM symptoms WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                status = "created"

    result: dict[str, Any] = {"status": status, "entry": dict(row)}
    if duplicate_of_id is not None:
        result["duplicate_of_id"] = duplicate_of_id
    return result


@mcp.tool(annotations=WRITE_ANNOTATIONS)
async def log_symptom(
    symptom: Annotated[
        str | None,
        Field(description="Short consistent symptom label (e.g. 'Fatigue', 'Mid-back soreness'); required for new entries."),
    ] = None,
    notes: Annotated[
        str | None,
        Field(description="Optional user-shared details (onset, severity, triggers, duration, relief)."),
    ] = None,
    log_date: Annotated[
        str | None,
        Field(description="Omit for current-day logs (server applies 03:00 PT waking-day cutoff automatically). Pass ISO YYYY-MM-DD only when explicitly backdating a prior day."),
    ] = None,
    entry_id: Annotated[
        int | None,
        Field(ge=1, description="Existing symptom row ID to update in place instead of inserting."),
    ] = None,
    clear_fields: Annotated[
        list[SymptomClearableField] | None,
        Field(description="Optional list containing 'notes' to reset notes to NULL on update."),
    ] = None,
    allow_duplicate: Annotated[
        bool,
        Field(description="Set True to bypass 60-second retry deduplication for intentional identical logs."),
    ] = False,
) -> dict[str, Any]:
    """Log a physical symptom, pain, soreness, headache, fatigue, illness, GI issue, or health note, or update an existing symptom entry in place via entry_id.

    Applies the 03:00 PT waking-day cutoff when log_date is omitted.
    """
    return await asyncio.to_thread(
        _log_symptom_sync,
        symptom=symptom,
        notes=notes,
        log_date=log_date,
        entry_id=entry_id,
        clear_fields=clear_fields,
        allow_duplicate=allow_duplicate,
    )


def _delete_entry_sync(
    table: DeletableTable,
    entry_id: int | None = None,
    log_date: str | None = None,
) -> dict[str, Any]:
    t = table.strip().lower()
    if t not in db.DELETABLE_TABLES:
        return {
            "status": "error",
            "error": f"table must be one of {tuple(db.DELETABLE_TABLES.keys())}.",
        }
    key_col = db.DELETABLE_TABLES[t]
    if key_col == "id":
        if entry_id is None:
            return {"status": "error", "error": f"entry_id is required for table '{t}'."}
        key_val: Any = entry_id
    else:
        try:
            parsed_date = db.parse_optional_date(log_date)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        if parsed_date is None:
            return {"status": "error", "error": f"log_date is required for table '{t}'."}
        key_val = parsed_date

    deleted_ts = db.now_ts()
    with db.db_session(write=True) as conn:
        existing = conn.execute(
            f"SELECT * FROM {t} WHERE {key_col} = ?", (key_val,)
        ).fetchone()
        if not existing:
            return {
                "status": "error",
                "error": f"No row found in '{t}' where {key_col}={key_val!r}.",
            }
        if existing["deleted_at"] is not None:
            return {
                "status": "error",
                "error": f"Row in '{t}' where {key_col}={key_val!r} is already soft-deleted.",
            }
        conn.execute(
            f"UPDATE {t} SET deleted_at = ? WHERE {key_col} = ?",
            (deleted_ts, key_val),
        )
        updated = conn.execute(
            f"SELECT * FROM {t} WHERE {key_col} = ?", (key_val,)
        ).fetchone()
        result: dict[str, Any] = {
            "status": "deleted",
            "soft_deleted": True,
            "table": t,
            "deleted_entry": dict(updated),
        }
        _attach_post_mutation_context(conn, result, t, updated)

    return result


@mcp.tool(annotations=DELETE_ANNOTATIONS)
async def delete_entry(
    table: Annotated[
        DeletableTable,
        Field(description="Target table to soft-delete from."),
    ],
    entry_id: Annotated[
        int | None,
        Field(ge=1, description="Row ID (required for 'dietary', 'workouts', 'symptoms')."),
    ] = None,
    log_date: Annotated[
        str | None,
        Field(description="ISO date YYYY-MM-DD (required for 'metrics', 'sleep')."),
    ] = None,
) -> dict[str, Any]:
    """Soft-delete a logged food/dietary, workout, symptom, body metric/weight, or sleep row.

    Sets deleted_at so rows are excluded from summaries/averages and can be recovered via restore_entry.
    Returns recalculated day_totals and remaining_targets for 'dietary', or weekly_cardio for 'Cardio' workouts.
    Goals are append-only versioned via set_goal and cannot be deleted here.
    """
    return await asyncio.to_thread(
        _delete_entry_sync,
        table=table,
        entry_id=entry_id,
        log_date=log_date,
    )


def _restore_entry_sync(
    table: DeletableTable | None = None,
    entry_id: int | None = None,
    log_date: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    clean_log_date_input = db.clean_text(log_date)
    is_restore = entry_id is not None or clean_log_date_input is not None

    if not is_restore:
        if table is not None:
            t = table.strip().lower()
            if t not in db.DELETABLE_TABLES:
                return {
                    "status": "error",
                    "error": f"table must be one of {tuple(db.DELETABLE_TABLES.keys())}.",
                }
            target_tables = (t,)
        else:
            target_tables = tuple(db.DELETABLE_TABLES.keys())

        try:
            clamped_limit = max(1, min(int(limit), 50))
        except (TypeError, ValueError):
            return {"status": "error", "error": "limit must be an integer between 1 and 50."}

        items: list[dict[str, Any]] = []
        with db.db_session() as conn:
            for tbl in target_tables:
                rows = conn.execute(
                    f"SELECT * FROM {tbl} WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC"
                ).fetchall()
                for r in rows:
                    items.append({"table": tbl, "entry": dict(r)})

        items.sort(
            key=lambda item: (
                db.parse_ts_utc_epoch(item["entry"].get("deleted_at")),
                item["table"],
                str(item["entry"].get(db.DELETABLE_TABLES[item["table"]], "")),
            ),
            reverse=True,
        )
        sliced = items[:clamped_limit]
        return {
            "status": "listed",
            "count": len(sliced),
            "deleted_entries": sliced,
        }

    if table is None:
        return {
            "status": "error",
            "error": "table is required when restoring by entry_id or log_date.",
        }
    t = table.strip().lower()
    if t not in db.DELETABLE_TABLES:
        return {
            "status": "error",
            "error": f"table must be one of {tuple(db.DELETABLE_TABLES.keys())}.",
        }

    key_col = db.DELETABLE_TABLES[t]
    if key_col == "id":
        if entry_id is None:
            return {"status": "error", "error": f"entry_id is required for table '{t}'."}
        key_val: Any = entry_id
    else:
        try:
            parsed_date = db.parse_optional_date(log_date)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}
        if parsed_date is None:
            return {"status": "error", "error": f"log_date is required for table '{t}'."}
        key_val = parsed_date

    with db.db_session(write=True) as conn:
        existing = conn.execute(
            f"SELECT * FROM {t} WHERE {key_col} = ?", (key_val,)
        ).fetchone()
        if not existing:
            return {
                "status": "error",
                "error": f"No row found in '{t}' where {key_col}={key_val!r}.",
            }
        if existing["deleted_at"] is None:
            return {
                "status": "error",
                "error": f"Row in '{t}' where {key_col}={key_val!r} is not soft-deleted.",
            }
        conn.execute(
            f"UPDATE {t} SET deleted_at = NULL WHERE {key_col} = ?", (key_val,)
        )
        restored = conn.execute(
            f"SELECT * FROM {t} WHERE {key_col} = ?", (key_val,)
        ).fetchone()
        result: dict[str, Any] = {"status": "restored", "table": t, "entry": dict(restored)}
        _attach_post_mutation_context(conn, result, t, restored)

    return result


@mcp.tool(annotations=WRITE_ANNOTATIONS)
async def restore_entry(
    table: Annotated[
        DeletableTable | None,
        Field(description="Target table to restore from (or filter by when listing recent soft-deleted rows)."),
    ] = None,
    entry_id: Annotated[
        int | None,
        Field(ge=1, description="Row ID to restore (required for 'dietary', 'workouts', 'symptoms' in restore mode)."),
    ] = None,
    log_date: Annotated[
        str | None,
        Field(description="ISO date YYYY-MM-DD to restore (required for 'metrics', 'sleep' in restore mode)."),
    ] = None,
    limit: Annotated[
        int,
        Field(ge=1, le=50, description="Max soft-deleted rows to return when listing (1–50)."),
    ] = 10,
) -> dict[str, Any]:
    """List recently soft-deleted entries (when entry_id and log_date are omitted) or restore a soft-deleted entry back to active state.

    When restoring, returns recalculated day_totals and remaining_targets for 'dietary', or weekly_cardio for 'Cardio' workouts.
    """
    return await asyncio.to_thread(
        _restore_entry_sync,
        table=table,
        entry_id=entry_id,
        log_date=log_date,
        limit=limit,
    )


def _get_daily_summary_sync(date_str: str | None = None) -> dict[str, Any]:
    try:
        parsed_date = db.parse_optional_date(date_str)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    target_str = parsed_date if parsed_date is not None else db.current_waking_date()
    target_dt = date.fromisoformat(target_str)

    with db.db_session() as conn:
        active_goals = db.fetch_goals_for_date(conn, target_str)
        metrics_row = conn.execute(
            "SELECT * FROM metrics WHERE log_date = ? AND deleted_at IS NULL", (target_str,)
        ).fetchone()
        sleep_row = conn.execute(
            "SELECT * FROM sleep WHERE log_date = ? AND deleted_at IS NULL", (target_str,)
        ).fetchone()
        dietary_rows = conn.execute(
            "SELECT * FROM dietary WHERE log_date = ? AND deleted_at IS NULL ORDER BY id ASC", (target_str,)
        ).fetchall()
        workout_rows = conn.execute(
            "SELECT * FROM workouts WHERE log_date = ? AND deleted_at IS NULL ORDER BY id ASC", (target_str,)
        ).fetchall()
        symptom_rows = conn.execute(
            "SELECT * FROM symptoms WHERE log_date = ? AND deleted_at IS NULL ORDER BY id ASC", (target_str,)
        ).fetchall()
        weekly_cardio = db.fetch_weekly_cardio(conn, target_dt, active_goals)

    dietary_totals = db.compute_dietary_agg(dietary_rows)
    remaining = db.compute_remaining_targets(dietary_totals, active_goals)

    return {
        "date": target_str,
        "server_now_pt": db.now_ts(),
        "waking_date_today_pt": db.current_waking_date(),
        "calendar_date_today_pt": db.current_calendar_date(),
        "active_goals": active_goals,
        "dietary_totals": dietary_totals,
        "remaining_targets": remaining,
        "weekly_cardio": weekly_cardio,
        "metrics": dict(metrics_row) if metrics_row else None,
        "sleep": dict(sleep_row) if sleep_row else None,
        "dietary": [dict(r) for r in dietary_rows],
        "workouts": [dict(r) for r in workout_rows],
        "symptoms": [dict(r) for r in symptom_rows],
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_daily_summary(
    date_str: Annotated[
        str | None,
        Field(description="Optional ISO date YYYY-MM-DD; defaults to current PT waking day."),
    ] = None,
) -> dict[str, Any]:
    """Check today's (or a specific date's) full nutrition, weight, sleep, workout, symptom, and weekly cardio summary, including active goals and remaining targets in a single call."""
    return await asyncio.to_thread(_get_daily_summary_sync, date_str=date_str)


def _get_history_sync(
    days: int = 7,
    start_date: str | None = None,
    end_date: str | None = None,
    exclude_today: bool = True,
    include_entries: bool | None = None,
) -> dict[str, Any]:
    try:
        clamped_days = max(1, min(int(days), 365))
        s_in = db.parse_optional_date(start_date)
        e_in = db.parse_optional_date(end_date)
    except (TypeError, ValueError) as exc:
        return {"status": "error", "error": str(exc)}

    today_str = db.current_waking_date()
    yesterday_str = (date.fromisoformat(today_str) - timedelta(days=1)).isoformat()

    if s_in and e_in:
        s_str, e_str = s_in, e_in
        if exclude_today and e_str == today_str and s_str < today_str:
            diet_s_str, diet_e_str = s_str, yesterday_str
        else:
            diet_s_str, diet_e_str = s_str, e_str
    elif s_in:
        s_str, e_str = s_in, today_str
        if exclude_today and s_in < today_str:
            diet_s_str, diet_e_str = s_in, yesterday_str
        else:
            diet_s_str, diet_e_str = s_str, e_str
    elif e_in:
        e_dt = date.fromisoformat(e_in)
        s_str, e_str = (e_dt - timedelta(days=clamped_days - 1)).isoformat(), e_dt.isoformat()
        if exclude_today and e_str == today_str:
            diet_e_dt = date.fromisoformat(yesterday_str)
            diet_s_str, diet_e_str = (diet_e_dt - timedelta(days=clamped_days - 1)).isoformat(), yesterday_str
        else:
            diet_s_str, diet_e_str = s_str, e_str
    else:
        e_dt = date.fromisoformat(today_str)
        s_str, e_str = (e_dt - timedelta(days=clamped_days - 1)).isoformat(), e_dt.isoformat()
        if exclude_today:
            diet_e_dt = date.fromisoformat(yesterday_str)
            diet_s_str, diet_e_str = (diet_e_dt - timedelta(days=clamped_days - 1)).isoformat(), yesterday_str
        else:
            diet_s_str, diet_e_str = s_str, e_str

    if s_str > e_str:
        return {"status": "error", "error": f"start_date ({s_str}) is after end_date ({e_str})."}

    span_days = (date.fromisoformat(e_str) - date.fromisoformat(s_str)).days + 1
    eff_include_entries = (span_days <= 14) if include_entries is None else bool(include_entries)

    with db.db_session() as conn:
        active_goals = db.fetch_active_goals_map(conn)
        dietary_rows = conn.execute(
            "SELECT * FROM dietary WHERE log_date BETWEEN ? AND ? AND deleted_at IS NULL ORDER BY log_date ASC, id ASC",
            (diet_s_str, diet_e_str),
        ).fetchall()
        today_diet_rows = (
            conn.execute(
                "SELECT * FROM dietary WHERE log_date = ? AND deleted_at IS NULL ORDER BY id ASC",
                (today_str,),
            ).fetchall()
            if (exclude_today and s_str <= today_str <= e_str)
            else []
        )
        metrics_rows = conn.execute(
            "SELECT * FROM metrics WHERE log_date BETWEEN ? AND ? AND deleted_at IS NULL ORDER BY log_date ASC",
            (s_str, e_str),
        ).fetchall()
        prior_start = (date.fromisoformat(s_str) - timedelta(days=6)).isoformat()
        prior_end = (date.fromisoformat(s_str) - timedelta(days=1)).isoformat()
        prior_weight_rows = conn.execute(
            """
            SELECT log_date, weight_lbs FROM metrics
            WHERE log_date BETWEEN ? AND ?
              AND weight_lbs IS NOT NULL
              AND deleted_at IS NULL
            ORDER BY log_date ASC
            """,
            (prior_start, prior_end),
        ).fetchall()
        sleep_rows = conn.execute(
            "SELECT * FROM sleep WHERE log_date BETWEEN ? AND ? AND deleted_at IS NULL ORDER BY log_date ASC",
            (s_str, e_str),
        ).fetchall()
        workout_rows = conn.execute(
            "SELECT * FROM workouts WHERE log_date BETWEEN ? AND ? AND deleted_at IS NULL ORDER BY log_date ASC, id ASC",
            (s_str, e_str),
        ).fetchall()
        symptom_rows = conn.execute(
            "SELECT * FROM symptoms WHERE log_date BETWEEN ? AND ? AND deleted_at IS NULL ORDER BY log_date ASC, id ASC",
            (s_str, e_str),
        ).fetchall()

    completed_dietary_rows = (
        [r for r in dietary_rows if r["log_date"] != today_str]
        if exclude_today
        else dietary_rows
    )
    today_in_progress = (
        {**db.compute_dietary_agg(today_diet_rows), "log_date": today_str}
        if (exclude_today and today_diet_rows)
        else None
    )

    by_day: dict[str, list[sqlite3.Row]] = {}
    for r in completed_dietary_rows:
        by_day.setdefault(r["log_date"], []).append(r)

    daily_dietary = []
    for d_str in sorted(by_day.keys()):
        agg = db.compute_dietary_agg(by_day[d_str])
        agg["log_date"] = d_str
        daily_dietary.append(agg)

    n_diet_days = len(daily_dietary)
    overall_diet = db.compute_dietary_agg(completed_dietary_rows)

    nutrient_avgs: dict[str, float | None] = {}
    nutrient_days_counted: dict[str, int] = {}
    for col, avg_key in (
        ("calories_kcal", "avg_calories_kcal"),
        ("protein_g", "avg_protein_g"),
        ("carbs_g", "avg_carbs_g"),
        ("fat_g", "avg_fat_g"),
        ("sodium_mg", "avg_sodium_mg"),
    ):
        complete_vals = [
            d[col]
            for d in daily_dietary
            if d[col] is not None and d["missing_fields"].get(col, 0) == 0
        ]
        nutrient_days_counted[col] = len(complete_vals)
        nutrient_avgs[avg_key] = (
            round(sum(complete_vals) / len(complete_vals), 1)
            if complete_vals
            else None
        )

    complete_fiber_vals = [
        d["fiber_g"]
        for d in daily_dietary
        if d["fiber_g"] is not None and d["fiber_missing_count"] == 0
    ]
    nutrient_days_counted["fiber_g"] = len(complete_fiber_vals)
    nutrient_avgs["avg_fiber_g"] = (
        round(sum(complete_fiber_vals) / len(complete_fiber_vals), 1)
        if complete_fiber_vals
        else None
    )

    dietary_summary: dict[str, Any] = {
        "start_date": diet_s_str,
        "end_date": diet_e_str,
        "days_logged": n_diet_days,
        "total_entries": len(completed_dietary_rows),
        **nutrient_avgs,
        "micro_score_weighted": overall_diet["micro_score_weighted"],
        "partial_macro_days": sum(1 for d in daily_dietary if d["has_partial_macros"]),
        "nutrient_days_counted": nutrient_days_counted,
        "today_in_progress": today_in_progress,
    }
    if eff_include_entries:
        dietary_summary["daily_totals"] = daily_dietary

    # Metrics: NULL-aware weight stats + 7-day rolling averages
    window_weight_points = [
        (r["log_date"], float(r["weight_lbs"]))
        for r in metrics_rows
        if r["weight_lbs"] is not None
    ]
    all_weight_points = [
        (r["log_date"], float(r["weight_lbs"])) for r in prior_weight_rows
    ] + window_weight_points
    weights = [w for _, w in window_weight_points]
    first_7d_avg = (
        db.compute_7d_avg_at(all_weight_points, window_weight_points[0][0])
        if window_weight_points
        else None
    )
    latest_7d_avg = (
        db.compute_7d_avg_at(all_weight_points, window_weight_points[-1][0])
        if window_weight_points
        else None
    )
    rolling_7d_delta = (
        round(latest_7d_avg - first_7d_avg, 2)
        if (
            len(window_weight_points) >= 2
            and first_7d_avg is not None
            and latest_7d_avg is not None
        )
        else None
    )
    metrics_summary: dict[str, Any] = {
        "days_logged": len(weights),
        "avg_weight_lbs": round(sum(weights) / len(weights), 2) if weights else None,
        "min_weight_lbs": min(weights) if weights else None,
        "max_weight_lbs": max(weights) if weights else None,
        "first_weight_lbs": weights[0] if weights else None,
        "latest_weight_lbs": weights[-1] if weights else None,
        "weight_delta_lbs": round(weights[-1] - weights[0], 2) if len(weights) >= 2 else None,
        "first_7d_avg_weight_lbs": first_7d_avg,
        "latest_7d_avg_weight_lbs": latest_7d_avg,
        "rolling_7d_weight_delta_lbs": rolling_7d_delta,
    }
    if eff_include_entries:
        metrics_entries = []
        for r in metrics_rows:
            entry = dict(r)
            entry["rolling_7d_avg_weight_lbs"] = (
                db.compute_7d_avg_at(all_weight_points, r["log_date"])
                if r["weight_lbs"] is not None
                else None
            )
            metrics_entries.append(entry)
        metrics_summary["entries"] = metrics_entries

    # Sleep: NULL-aware overnight & restfulness stats
    hrs = [r["hours_slept"] for r in sleep_rows if r["hours_slept"] is not None]
    rests = [r["restfulness"] for r in sleep_rows if r["restfulness"] is not None]
    naps = [r["nap_hours"] for r in sleep_rows if r["nap_hours"] is not None]
    sleep_summary: dict[str, Any] = {
        "nights_logged": len(hrs),
        "avg_hours_slept": round(sum(hrs) / len(hrs), 2) if hrs else None,
        "avg_restfulness": round(sum(rests) / len(rests), 2) if rests else None,
        "nap_days": len(naps),
        "total_nap_hours": round(sum(naps), 2) if naps else None,
    }
    if eff_include_entries:
        sleep_summary["entries"] = [dict(r) for r in sleep_rows]

    # Workouts: category breakdown + NULL-aware RPE
    rpes = [r["effort_rpe"] for r in workout_rows if r["effort_rpe"] is not None]
    cardio_rows = [r for r in workout_rows if r["category"] == "Cardio"]
    weight_rows = [r for r in workout_rows if r["category"] == "Weights"]
    other_rows = [r for r in workout_rows if r["category"] == "Other"]
    cardio_dists = [r["distance_mi"] for r in cardio_rows if r["distance_mi"] is not None]
    workouts_summary: dict[str, Any] = {
        "total_sessions": len(workout_rows),
        "total_duration_min": round(sum(r["duration_min"] or 0.0 for r in workout_rows), 1),
        "cardio_sessions": len(cardio_rows),
        "cardio_min": round(sum(r["duration_min"] or 0.0 for r in cardio_rows), 1),
        "cardio_distance_mi": round(sum(cardio_dists), 2) if cardio_dists else None,
        "weights_sessions": len(weight_rows),
        "weights_min": round(sum(r["duration_min"] or 0.0 for r in weight_rows), 1),
        "other_sessions": len(other_rows),
        "other_min": round(sum(r["duration_min"] or 0.0 for r in other_rows), 1),
        "avg_rpe": round(sum(rpes) / len(rpes), 2) if rpes else None,
    }
    if eff_include_entries:
        workouts_summary["entries"] = [dict(r) for r in workout_rows]

    symptoms_summary: dict[str, Any] = {
        "total_entries": len(symptom_rows),
    }
    if eff_include_entries:
        symptoms_summary["entries"] = [dict(r) for r in symptom_rows]

    return {
        "start_date": s_str,
        "end_date": e_str,
        "exclude_today": exclude_today,
        "entries_included": eff_include_entries,
        "active_goals": active_goals,
        "dietary_summary": dietary_summary,
        "metrics_summary": metrics_summary,
        "sleep_summary": sleep_summary,
        "workouts_summary": workouts_summary,
        "symptoms_summary": symptoms_summary,
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_history(
    days: Annotated[
        int,
        Field(ge=1, le=365, description="Lookback window in days (1–365)."),
    ] = 7,
    start_date: Annotated[
        str | None,
        Field(description="Optional inclusive start ISO date YYYY-MM-DD."),
    ] = None,
    end_date: Annotated[
        str | None,
        Field(description="Optional inclusive end ISO date YYYY-MM-DD."),
    ] = None,
    exclude_today: Annotated[
        bool,
        Field(
            description=(
                "When True (default), excludes today's incomplete waking day from dietary averages "
                "(shifting the default dietary window to completed days ending yesterday and surfacing "
                "today separately as today_in_progress), while metrics, sleep, workouts, and symptoms "
                "cover the window through today."
            )
        ),
    ] = True,
    include_entries: Annotated[
        bool | None,
        Field(
            description=(
                "Include raw daily_totals and row-level entries lists. "
                "Defaults to True for <= 14 day spans and False for > 14 days to avoid token bloat."
            )
        ),
    ] = None,
) -> dict[str, Any]:
    """Review multi-day nutrition, weight trend (including 7-day rolling averages), sleep average, workout/cardio volume, and symptom history across a date range.

    NULL-aware & partial-macro-aware: averages divide strictly by complete logged days.
    """
    return await asyncio.to_thread(
        _get_history_sync,
        days=days,
        start_date=start_date,
        end_date=end_date,
        exclude_today=exclude_today,
        include_entries=include_entries,
    )


def _get_goals_sync(
    include_archived: bool = False,
    as_of_date: str | None = None,
) -> dict[str, Any]:
    try:
        parsed_date = db.parse_optional_date(as_of_date)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    if parsed_date is not None:
        with db.db_session() as conn:
            goals_map = db.fetch_goals_for_date(conn, parsed_date)
        goals_list = list(goals_map.values())
        return {
            "as_of_date": parsed_date,
            "active_count": len(goals_list),
            "active_goals": goals_list,
            "archived_goals": [],
        }

    with db.db_session() as conn:
        active = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM goals WHERE status = 'Active' ORDER BY id ASC"
            ).fetchall()
        ]
        archived = (
            [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM goals WHERE status = 'Archived' ORDER BY id ASC"
                ).fetchall()
            ]
            if include_archived
            else []
        )
    return {
        "active_count": len(active),
        "active_goals": active,
        "archived_goals": archived,
    }


@mcp.tool(annotations=READ_ONLY_ANNOTATIONS)
async def get_goals(
    include_archived: Annotated[
        bool,
        Field(description="Set True to also return historical Archived goal versions."),
    ] = False,
    as_of_date: Annotated[
        str | None,
        Field(description="Optional ISO date YYYY-MM-DD to return goals effective on that historical date."),
    ] = None,
) -> dict[str, Any]:
    """Retrieve active (and optionally archived, or historical point-in-time) nutrition, calorie, macro, fiber, sodium, cardio, and fitness goals as a dict."""
    return await asyncio.to_thread(
        _get_goals_sync,
        include_archived=include_archived,
        as_of_date=as_of_date,
    )


def _set_goal_sync(
    goal_key: str,
    target_value: str | None = None,
    category: GoalCategory | None = None,
    unit: str | None = None,
    notes: str | None = None,
    review_only: bool = False,
    archive_only: bool = False,
    effective_date: str | None = None,
) -> dict[str, Any]:
    try:
        key = db.normalize_goal_key(goal_key)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    if review_only and archive_only:
        return {"status": "error", "error": "Cannot set both review_only and archive_only."}

    try:
        parsed_date = db.parse_optional_date(effective_date)
    except ValueError as exc:
        return {"status": "error", "error": str(exc)}

    eff_date = parsed_date if parsed_date is not None else db.current_waking_date()
    clean_notes = db.clean_text(notes)
    clean_unit = db.clean_text(unit)

    with db.db_session(write=True) as conn:
        active_matches = conn.execute(
            "SELECT * FROM goals WHERE LOWER(goal_key) = LOWER(?) AND status = 'Active' ORDER BY id ASC",
            (key,),
        ).fetchall()
        existing = active_matches[-1] if active_matches else None

        if active_matches:
            latest_set_date = max(r["set_date"] for r in active_matches)
            if eff_date < latest_set_date:
                return {
                    "status": "error",
                    "error": (
                        f"effective_date ({eff_date}) cannot be earlier than the active "
                        f"'{key}' goal's set_date ({latest_set_date})."
                    ),
                }

        if review_only:
            if not existing:
                return {"status": "error", "error": f"No active goal found for '{key}'."}
            new_notes = clean_notes if clean_notes is not None else existing["notes"]
            conn.execute(
                "UPDATE goals SET last_reviewed = ?, notes = ? WHERE id = ?",
                (eff_date, new_notes, existing["id"]),
            )
            updated = conn.execute(
                "SELECT * FROM goals WHERE id = ?", (existing["id"],)
            ).fetchone()
            return {
                "status": "reviewed",
                "archived_goal": None,
                "active_goal": dict(updated),
            }

        if archive_only:
            if not existing:
                return {"status": "error", "error": f"No active goal found for '{key}'."}
            new_notes = clean_notes if clean_notes is not None else existing["notes"]
            for row_to_archive in active_matches:
                conn.execute(
                    "UPDATE goals SET status = 'Archived', ended_date = ?, notes = ? WHERE id = ?",
                    (eff_date, new_notes, row_to_archive["id"]),
                )
            archived = conn.execute(
                "SELECT * FROM goals WHERE id = ?", (existing["id"],)
            ).fetchone()
            return {
                "status": "archived",
                "archived_goal": dict(archived),
                "active_goal": None,
            }

        if target_value is None or not str(target_value).strip():
            return {"status": "error", "error": "target_value is required unless review_only or archive_only."}

        try:
            cleaned_val = db.clean_target_value(target_value)
        except ValueError as exc:
            return {"status": "error", "error": str(exc)}

        eff_cat = category or (existing["category"] if existing else None)
        if eff_cat not in db.VALID_GOAL_CATEGORIES:
            return {
                "status": "error",
                "error": f"category must be one of {db.VALID_GOAL_CATEGORIES}.",
            }
        eff_unit = clean_unit if clean_unit is not None else (existing["unit"] if existing else None)

        if key.lower() in db.CANONICAL_GOAL_KEYS:
            insert_key = key
        elif existing is not None:
            insert_key = existing["goal_key"]
        else:
            insert_key = key

        archived_row = None
        for row_to_archive in active_matches:
            conn.execute(
                "UPDATE goals SET status = 'Archived', ended_date = ? WHERE id = ?",
                (eff_date, row_to_archive["id"]),
            )
            archived_row = dict(
                conn.execute("SELECT * FROM goals WHERE id = ?", (row_to_archive["id"],)).fetchone()
            )

        cur = conn.execute(
            """
            INSERT INTO goals (
                goal_key, category, target_value, unit, status,
                set_date, last_reviewed, ended_date, notes
            ) VALUES (?, ?, ?, ?, 'Active', ?, ?, NULL, ?)
            """,
            (insert_key, eff_cat, cleaned_val, eff_unit, eff_date, eff_date, clean_notes),
        )
        new_row = dict(
            conn.execute("SELECT * FROM goals WHERE id = ?", (cur.lastrowid,)).fetchone()
        )

    return {
        "status": "updated" if archived_row else "created",
        "archived_goal": archived_row,
        "active_goal": new_row,
    }


@mcp.tool(annotations=WRITE_ANNOTATIONS)
async def set_goal(
    goal_key: Annotated[
        str,
        Field(
            min_length=1,
            description=(
                "Goal identifier; standard keys (TDEE_kcal, Calories_kcal, Protein_g, Carbs_g, "
                "Fat_g, Fiber_g, Sodium_Limit_mg, Weekly_Cardio_min) are normalized case-insensitively."
            ),
        ),
    ],
    target_value: Annotated[
        str | None,
        Field(description="New target value (numeric or descriptive); required unless review_only or archive_only."),
    ] = None,
    category: Annotated[
        GoalCategory | None,
        Field(description="Goal category; required when creating a brand-new goal_key."),
    ] = None,
    unit: Annotated[
        str | None,
        Field(description="Unit string (e.g. 'kcal', 'g', 'mg', 'min')."),
    ] = None,
    notes: Annotated[
        str | None,
        Field(description="Rationale or notes for this goal version."),
    ] = None,
    review_only: Annotated[
        bool,
        Field(description="Bump last_reviewed on the active goal without creating a new version."),
    ] = False,
    archive_only: Annotated[
        bool,
        Field(description="Retire the active goal without creating a replacement."),
    ] = False,
    effective_date: Annotated[
        str | None,
        Field(description="Optional ISO date YYYY-MM-DD; defaults to current PT waking day (03:00 cutoff)."),
    ] = None,
) -> dict[str, Any]:
    """Create, update (archive-old + insert-Active), review, or archive a nutrition or fitness goal transactionally.

    Standard goal_key values are matched and normalized case-insensitively.
    """
    return await asyncio.to_thread(
        _set_goal_sync,
        goal_key=goal_key,
        target_value=target_value,
        category=category,
        unit=unit,
        notes=notes,
        review_only=review_only,
        archive_only=archive_only,
        effective_date=effective_date,
    )


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

db.init_db()
app = mcp.streamable_http_app()

if __name__ == "__main__":
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8000,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )
