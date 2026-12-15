from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import inspect
import os
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

import httpx
import pytest

PT = ZoneInfo("America/Los_Angeles")


def _run(coro):
    return asyncio.run(coro)


def test_invariants_routes_and_typed_tool_schemas(coach_server) -> None:
    assert coach_server.mcp.name == "hlog mcp"
    assert coach_server.mcp.settings.transport_security.enable_dns_rebinding_protection is False

    route_paths = {getattr(r, "path", None) for r in coach_server.app.routes}
    assert "/health" in route_paths
    assert "/login" in route_paths
    assert "/api/snapshot" in route_paths

    tools = asyncio.run(coach_server.mcp.list_tools())
    by_name = {t.name: t for t in tools}
    expected_tools = {
        "log_food",
        "log_metrics",
        "log_sleep",
        "log_workout",
        "log_symptom",
        "delete_entry",
        "restore_entry",
        "get_daily_summary",
        "get_history",
        "get_goals",
        "set_goal",
    }
    assert set(by_name.keys()) == expected_tools
    for tool_name in expected_tools:
        assert inspect.iscoroutinefunction(getattr(coach_server, tool_name))

    # Verify JSON Schema exposes enums, numeric bounds, and descriptions
    food_props = by_name["log_food"].inputSchema["properties"]
    assert "enum" in food_props["meal_label"]["anyOf"][0]
    assert food_props["meal_label"]["anyOf"][0]["enum"] == [
        "Breakfast",
        "Lunch",
        "Dinner",
        "Snack",
        "Drink",
    ]
    assert food_props["calories_kcal"]["anyOf"][0]["minimum"] == 0
    assert food_props["fiber_g"]["anyOf"][0]["minimum"] == 0
    assert food_props["micro_score"]["anyOf"][0]["minimum"] == 0
    assert food_props["micro_score"]["anyOf"][0]["maximum"] == 5
    assert "description" in food_props["allow_duplicate"]

    metrics_props = by_name["log_metrics"].inputSchema["properties"]
    assert metrics_props["weight_lbs"]["anyOf"][0]["exclusiveMinimum"] == 0

    workout_props = by_name["log_workout"].inputSchema["properties"]
    assert workout_props["category"]["anyOf"][0]["enum"] == ["Weights", "Cardio", "Other"]
    assert workout_props["effort_source"]["anyOf"][0]["enum"] == ["Stated", "Inferred"]
    assert workout_props["effort_rpe"]["anyOf"][0]["minimum"] == 1
    assert workout_props["effort_rpe"]["anyOf"][0]["maximum"] == 10

    sleep_props = by_name["log_sleep"].inputSchema["properties"]
    assert sleep_props["hours_slept"]["anyOf"][0]["maximum"] == 24
    assert sleep_props["restfulness"]["anyOf"][0]["minimum"] == 1
    assert sleep_props["restfulness"]["anyOf"][0]["maximum"] == 5

    del_props = by_name["delete_entry"].inputSchema["properties"]
    assert del_props["table"]["enum"] == ["dietary", "workouts", "symptoms", "metrics", "sleep"]

    restore_props = by_name["restore_entry"].inputSchema["properties"]
    assert "table" in restore_props
    assert "entry_id" in restore_props
    assert "log_date" in restore_props
    assert restore_props["limit"]["minimum"] == 1
    assert restore_props["limit"]["maximum"] == 50

    goals_props = by_name["get_goals"].inputSchema["properties"]
    assert "as_of_date" in goals_props


def test_log_food_single_round_trip_clear_fields_bounds_and_dedup(
    coach_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    base_now = datetime(2026, 12, 5, 12, 0, 0, tzinfo=PT)
    monkeypatch.setattr(db, "now_pt", lambda: base_now)

    _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            category="Caloric",
            target_value="2200",
            unit="kcal",
            effective_date="2026-12-01",
        )
    )
    _run(
        coach_server.set_goal(
            goal_key="Protein_g",
            category="Macro",
            target_value="180",
            unit="g",
            effective_date="2026-12-01",
        )
    )
    _run(
        coach_server.set_goal(
            goal_key="fiber_g",
            category="Macro",
            target_value="30",
            unit="g",
            effective_date="2026-12-01",
        )
    )

    assert _run(coach_server.log_food(meal_label="Brunch", food_summary="Toast"))["status"] == "error"
    assert _run(coach_server.log_food(meal_label="Snack", food_summary="Apple", micro_score=6))["status"] == "error"
    assert _run(coach_server.log_food(meal_label="Snack", food_summary="Neg", calories_kcal=-5))["status"] == "error"
    assert _run(coach_server.log_food(meal_label="Snack", food_summary="Neg", protein_g=-1))["status"] == "error"
    assert _run(coach_server.log_food(meal_label="Snack", food_summary="Neg", fiber_g=-1))["status"] == "error"

    drink = _run(
        coach_server.log_food(
            meal_label="Drink",
            food_summary="Diet Coke",
            calories_kcal=0,
            sodium_mg=40,
            micro_score=3,
            micro_rationale="should be nulled",
            log_date="2026-12-05",
        )
    )
    assert drink["status"] == "created"
    assert drink["entry"]["micro_score"] is None
    assert drink["entry"]["micro_rationale"] is None
    assert drink["remaining_targets"]["calories_kcal"] == 2200.0

    meal = _run(
        coach_server.log_food(
            meal_label="Lunch",
            food_summary="Chicken rice bowl",
            calories_kcal=650,
            protein_g=55,
            carbs_g=70,
            fat_g=14,
            fiber_g=8,
            sodium_mg=750,
            micro_score=4,
            micro_rationale="lean protein and veggies",
            log_date="2026-12-05",
        )
    )
    assert meal["status"] == "created"
    assert meal["entry"]["fiber_g"] == 8.0
    assert meal["remaining_targets"]["calories_kcal"] == 1550.0
    assert meal["remaining_targets"]["protein_g"] == 125.0
    assert meal["remaining_targets"]["fiber_g"] == 22.0
    entry_id = meal["entry"]["id"]

    # Immediate retry within 60s deduplicates
    dup = _run(
        coach_server.log_food(
            meal_label="Lunch",
            food_summary="chicken rice bowl",
            calories_kcal=650,
            protein_g=55,
            log_date="2026-12-05",
        )
    )
    assert dup["status"] == "duplicate_skipped"
    assert dup["duplicate_of_id"] == entry_id
    assert dup["remaining_targets"]["calories_kcal"] == 1550.0

    # allow_duplicate=True bypasses dedup
    forced = _run(
        coach_server.log_food(
            meal_label="Lunch",
            food_summary="Chicken rice bowl",
            calories_kcal=650,
            protein_g=55,
            log_date="2026-12-05",
            allow_duplicate=True,
        )
    )
    assert forced["status"] == "created"
    assert forced["day_totals"]["calories_kcal"] == 1300.0
    assert forced["remaining_targets"]["calories_kcal"] == 900.0

    # >60s later allows normal insert without allow_duplicate
    monkeypatch.setattr(db, "now_pt", lambda: base_now + timedelta(seconds=61))
    later = _run(
        coach_server.log_food(
            meal_label="Lunch",
            food_summary="Chicken rice bowl",
            calories_kcal=650,
            protein_g=55,
            log_date="2026-12-05",
        )
    )
    assert later["status"] == "created"

    # Update + clear_fields resets optional columns back to NULL
    conflict = _run(
        coach_server.log_food(
            entry_id=entry_id,
            sodium_mg=500,
            clear_fields=["sodium_mg"],
        )
    )
    assert conflict["status"] == "error"

    cleared = _run(
        coach_server.log_food(
            entry_id=entry_id,
            calories_kcal=700,
            clear_fields=["fiber_g", "sodium_mg", "micro_score", "micro_rationale"],
        )
    )
    assert cleared["status"] == "updated"
    assert cleared["entry"]["calories_kcal"] == 700
    assert cleared["entry"]["fiber_g"] is None
    assert cleared["entry"]["sodium_mg"] is None
    assert cleared["entry"]["micro_score"] is None
    assert cleared["entry"]["micro_rationale"] is None


def test_log_metrics_and_sleep_upserts_clear_and_bounds(coach_server) -> None:
    assert _run(coach_server.log_metrics(weight_lbs=0, log_date="2026-12-02"))["status"] == "error"
    assert _run(coach_server.log_metrics(weight_lbs=-180, log_date="2026-12-02"))["status"] == "error"

    m1 = _run(coach_server.log_metrics(weight_lbs=182.4, other_metrics="fasted", log_date="2026-12-02"))
    assert m1["status"] == "created"
    assert m1["weight_trend"] == {
        "prev_weight_lbs": None,
        "avg_7d_weight_lbs": 182.4,
        "delta_vs_7d_avg_lbs": 0.0,
    }

    m2 = _run(coach_server.log_metrics(other_metrics="high energy", log_date="2026-12-02"))
    assert m2["status"] == "updated"
    assert m2["entry"]["weight_lbs"] == 182.4
    assert m2["entry"]["other_metrics"] == "fasted; high energy"
    assert m2["weight_trend"]["avg_7d_weight_lbs"] == 182.4

    m_notes_only = _run(coach_server.log_metrics(other_metrics="note only", log_date="2026-12-03"))
    assert m_notes_only["status"] == "created"
    assert "weight_trend" not in m_notes_only

    m_clear = _run(coach_server.log_metrics(log_date="2026-12-02", clear_fields=["other_metrics"]))
    assert m_clear["status"] == "updated"
    assert m_clear["entry"]["other_metrics"] is None
    assert m_clear["entry"]["weight_lbs"] == 182.4

    assert _run(coach_server.log_sleep(hours_slept=-1, log_date="2026-12-02"))["status"] == "error"
    assert _run(coach_server.log_sleep(hours_slept=25, log_date="2026-12-02"))["status"] == "error"
    assert _run(coach_server.log_sleep(nap_hours=-0.5, log_date="2026-12-02"))["status"] == "error"
    assert _run(coach_server.log_sleep(hours_slept=7.0, restfulness=6.0, log_date="2026-12-02"))["status"] == "error"

    s1 = _run(
        coach_server.log_sleep(
            hours_slept=7.5,
            bed_time="23:30",
            wake_time="7:00",
            restfulness=4.5,
            notes="solid",
            log_date="2026-12-02",
        )
    )
    assert s1["status"] == "created"
    assert s1["entry"]["wake_time"] == "07:00"

    s2 = _run(coach_server.log_sleep(nap_hours=0.5, notes="afternoon nap", log_date="2026-12-02"))
    assert s2["status"] == "updated"
    assert s2["entry"]["nap_hours"] == 0.5

    s3 = _run(coach_server.log_sleep(log_date="2026-12-02", clear_fields=["nap_hours", "notes"]))
    assert s3["status"] == "updated"
    assert s3["entry"]["nap_hours"] is None
    assert s3["entry"]["notes"] is None
    assert s3["entry"]["hours_slept"] == 7.5

    # Active-row replace_notes=True works for both log_metrics and log_sleep
    m_rep = _run(
        coach_server.log_metrics(
            other_metrics="replaced metric note",
            replace_notes=True,
            log_date="2026-12-02",
        )
    )
    assert m_rep["status"] == "updated"
    assert m_rep["entry"]["other_metrics"] == "replaced metric note"

    m_clear_w = _run(coach_server.log_metrics(log_date="2026-12-02", clear_fields=["weight_lbs"]))
    assert m_clear_w["status"] == "updated"
    assert m_clear_w["entry"]["weight_lbs"] is None
    assert "weight_trend" not in m_clear_w

    s_rep = _run(
        coach_server.log_sleep(
            notes="replaced sleep note",
            replace_notes=True,
            log_date="2026-12-02",
        )
    )
    assert s_rep["status"] == "updated"
    assert s_rep["entry"]["notes"] == "replaced sleep note"

    # Empty-payload guards on log_sleep and log_metrics
    assert _run(coach_server.log_sleep())["status"] == "error"
    assert _run(coach_server.log_sleep(bed_time="N/A", wake_time="N/A", notes="N/A"))["status"] == "error"
    assert _run(coach_server.log_sleep(replace_notes=True, log_date="2026-12-20"))["status"] == "error"
    assert _run(coach_server.log_sleep(clear_fields=["notes"], log_date="2026-12-20"))["status"] == "error"

    assert _run(coach_server.log_metrics())["status"] == "error"
    assert _run(coach_server.log_metrics(other_metrics="N/A", log_date="2026-12-20"))["status"] == "error"
    assert _run(coach_server.log_metrics(replace_notes=True, log_date="2026-12-20"))["status"] == "error"
    assert _run(coach_server.log_metrics(clear_fields=["other_metrics"], log_date="2026-12-20"))["status"] == "error"

    assert _run(coach_server.get_daily_summary(date_str="2026-12-20"))["sleep"] is None
    assert _run(coach_server.get_daily_summary(date_str="2026-12-20"))["metrics"] is None

    # Soft-deleted rows cannot be resurrected with replace_notes/N/A alone
    assert _run(coach_server.delete_entry(table="sleep", log_date="2026-12-02"))["status"] == "deleted"
    assert _run(coach_server.delete_entry(table="metrics", log_date="2026-12-02"))["status"] == "deleted"
    assert _run(coach_server.log_sleep(replace_notes=True, log_date="2026-12-02"))["status"] == "error"
    assert _run(coach_server.log_sleep(notes="N/A", log_date="2026-12-02"))["status"] == "error"
    assert _run(coach_server.log_metrics(replace_notes=True, log_date="2026-12-02"))["status"] == "error"
    assert _run(coach_server.get_daily_summary(date_str="2026-12-02"))["sleep"] is None
    assert _run(coach_server.get_daily_summary(date_str="2026-12-02"))["metrics"] is None


def test_workouts_symptoms_dedup_clear_and_case_insensitive_goals(
    coach_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    base_now = datetime(2026, 12, 2, 17, 0, 0, tzinfo=PT)
    monkeypatch.setattr(db, "now_pt", lambda: base_now)

    # Case-insensitive goal normalization & lookup
    g1 = _run(
        coach_server.set_goal(
            goal_key="protein_g",
            category="Macro",
            target_value="180",
            unit="g",
            effective_date="2026-12-01",
        )
    )
    assert g1["status"] == "created"
    assert g1["active_goal"]["goal_key"] == "Protein_g"

    g2 = _run(
        coach_server.set_goal(
            goal_key="PROTEIN_G",
            target_value="190",
            effective_date="2026-12-02",
        )
    )
    assert g2["status"] == "updated"
    assert g2["archived_goal"]["goal_key"] == "Protein_g"
    assert g2["active_goal"]["goal_key"] == "Protein_g"
    assert _run(coach_server.get_goals())["active_count"] == 1

    g_rev = _run(
        coach_server.set_goal(
            goal_key="protein_g",
            review_only=True,
            notes="checked",
            effective_date="2026-12-02",
        )
    )
    assert g_rev["status"] == "reviewed"

    _run(
        coach_server.set_goal(
            goal_key="Weekly_Cardio_min",
            category="Cardio",
            target_value="150",
            unit="min",
            effective_date="2026-12-01",
        )
    )

    # Negative workout bounds rejected
    assert _run(coach_server.log_workout(category="Cardio", duration_min=-10))["status"] == "error"
    assert _run(coach_server.log_workout(category="Cardio", distance_mi=-1))["status"] == "error"

    # Cardio returns weekly_cardio; Weights omits it
    w_cardio = _run(
        coach_server.log_workout(
            category="Cardio",
            duration_min=30,
            distance_mi=3.0,
            effort_rpe=7,
            effort_source="Stated",
            muscle_group="Lower Body - Running",
            log_date="2026-12-02",
        )
    )
    assert w_cardio["status"] == "created"
    assert w_cardio["weekly_cardio"]["total_min"] == 30.0
    assert w_cardio["weekly_cardio"]["remaining_min"] == 120.0

    # Immediate Cardio retry deduplicates and still returns weekly_cardio
    w_dup = _run(
        coach_server.log_workout(
            category="Cardio",
            duration_min=30,
            distance_mi=3.0,
            muscle_group="lower body - running",
            log_date="2026-12-02",
        )
    )
    assert w_dup["status"] == "duplicate_skipped"
    assert w_dup["weekly_cardio"]["total_min"] == 30.0

    w_weights = _run(
        coach_server.log_workout(
            category="Weights",
            duration_min=45,
            muscle_group="Push",
            log_date="2026-12-02",
        )
    )
    assert w_weights["status"] == "created"
    assert "weekly_cardio" not in w_weights

    # Clear distance_mi on cardio workout
    w_cleared = _run(
        coach_server.log_workout(
            entry_id=w_cardio["entry"]["id"],
            clear_fields=["distance_mi"],
        )
    )
    assert w_cleared["status"] == "updated"
    assert w_cleared["entry"]["distance_mi"] is None
    assert w_cleared["weekly_cardio"]["total_min"] == 30.0

    # Symptom dedup + clear
    sym = _run(coach_server.log_symptom(symptom="Mild soreness", notes="quads", log_date="2026-12-02"))
    assert sym["status"] == "created"
    sym_dup = _run(coach_server.log_symptom(symptom="mild soreness", notes="quads", log_date="2026-12-02"))
    assert sym_dup["status"] == "duplicate_skipped"
    sym_cleared = _run(coach_server.log_symptom(entry_id=sym["entry"]["id"], clear_fields=["notes"]))
    assert sym_cleared["entry"]["notes"] is None

    # Archive case-insensitively
    g_arch = _run(coach_server.set_goal(goal_key="protein_g", archive_only=True, effective_date="2026-12-02"))
    assert g_arch["status"] == "archived"
    assert g_arch["active_goal"] is None


def test_get_history_exclude_today_include_entries_and_partial_macros(
    coach_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    fixed_now = datetime(2026, 12, 10, 9, 0, 0, tzinfo=PT)
    monkeypatch.setattr(db, "now_pt", lambda: fixed_now)

    # Complete days on Dec 8 & Dec 9 (Dec 8 has fiber_g + a <50 kcal drink with omitted macros/fiber/sodium; Dec 9 omits fiber_g)
    _run(
        coach_server.log_food(
            meal_label="Dinner",
            food_summary="Steak & rice",
            calories_kcal=1000,
            protein_g=80,
            carbs_g=90,
            fat_g=35,
            fiber_g=10,
            sodium_mg=900,
            micro_score=4,
            log_date="2026-12-08",
        )
    )
    _run(
        coach_server.log_food(
            meal_label="Drink",
            food_summary="Ghost Energy",
            calories_kcal=10,
            log_date="2026-12-08",
        )
    )
    _run(
        coach_server.log_food(
            meal_label="Dinner",
            food_summary="Salmon & potatoes",
            calories_kcal=1200,
            protein_g=100,
            carbs_g=100,
            fat_g=40,
            sodium_mg=1100,
            micro_score=5,
            log_date="2026-12-09",
        )
    )
    # Partial-macro day on Dec 7 (protein unknown)
    _run(
        coach_server.log_food(
            meal_label="Lunch",
            food_summary="Mystery buffet",
            calories_kcal=800,
            protein_g=None,
            carbs_g=None,
            fat_g=None,
            sodium_mg=None,
            micro_score=2,
            log_date="2026-12-07",
        )
    )
    # Today (Dec 10) breakfast only — should NOT drag averages down when exclude_today=True
    _run(
        coach_server.log_food(
            meal_label="Breakfast",
            food_summary="Greek yogurt",
            calories_kcal=200,
            protein_g=20,
            carbs_g=15,
            fat_g=5,
            sodium_mg=80,
            micro_score=4,
            log_date="2026-12-10",
        )
    )
    # Non-dietary entries on prior days and today (Dec 10) — included in default 7-day window (Dec 4–10)
    _run(coach_server.log_metrics(weight_lbs=182.0, log_date="2026-12-08"))
    _run(coach_server.log_metrics(weight_lbs=180.5, log_date="2026-12-10"))
    _run(coach_server.log_sleep(hours_slept=7.0, restfulness=4.0, log_date="2026-12-09"))
    _run(coach_server.log_sleep(hours_slept=8.0, restfulness=5.0, log_date="2026-12-10"))
    _run(coach_server.log_workout(category="Cardio", duration_min=20, log_date="2026-12-08"))
    _run(coach_server.log_workout(category="Cardio", duration_min=30, log_date="2026-12-10"))
    _run(coach_server.log_symptom(symptom="Fatigue", log_date="2026-12-10"))

    # Default call: exclude_today=True, 7 days -> non-dietary Dec 4–10, dietary Dec 3–9 + today_in_progress
    hist_default = _run(coach_server.get_history(days=7))
    assert hist_default["start_date"] == "2026-12-04"
    assert hist_default["end_date"] == "2026-12-10"
    assert hist_default["exclude_today"] is True
    assert hist_default["entries_included"] is True

    ds = hist_default["dietary_summary"]
    assert ds["start_date"] == "2026-12-03"
    assert ds["end_date"] == "2026-12-09"
    assert ds["days_logged"] == 3
    # Calories complete on all 3 days: (800 + 1010 + 1200) / 3 = 1003.3
    assert ds["avg_calories_kcal"] == 1003.3
    # Protein complete on Dec 8 & Dec 9 (10 kcal drink does NOT poison Dec 8): (80 + 100) / 2 = 90.0
    assert ds["avg_protein_g"] == 90.0
    assert ds["avg_fat_g"] == 37.5
    assert ds["avg_fiber_g"] == 10.0
    assert ds["partial_macro_days"] == 1
    assert ds["nutrient_days_counted"]["calories_kcal"] == 3
    assert ds["nutrient_days_counted"]["protein_g"] == 2
    assert ds["nutrient_days_counted"]["fat_g"] == 2
    assert ds["nutrient_days_counted"]["fiber_g"] == 1
    assert ds["today_in_progress"] is not None
    assert ds["today_in_progress"]["log_date"] == "2026-12-10"
    assert ds["today_in_progress"]["calories_kcal"] == 200.0
    assert "daily_totals" in ds
    assert "entries" in hist_default["metrics_summary"]

    # Non-dietary summaries include today (Dec 10) even with exclude_today=True
    assert hist_default["metrics_summary"]["days_logged"] == 2
    assert hist_default["metrics_summary"]["latest_weight_lbs"] == 180.5
    assert hist_default["metrics_summary"]["first_7d_avg_weight_lbs"] == 182.0
    assert hist_default["metrics_summary"]["latest_7d_avg_weight_lbs"] == 181.25
    assert hist_default["metrics_summary"]["rolling_7d_weight_delta_lbs"] == -0.75
    assert hist_default["sleep_summary"]["nights_logged"] == 2
    assert hist_default["sleep_summary"]["avg_hours_slept"] == 7.5
    assert hist_default["workouts_summary"]["total_sessions"] == 2
    assert hist_default["workouts_summary"]["cardio_min"] == 50.0
    assert hist_default["symptoms_summary"]["total_entries"] == 1

    # Explicit historical range does not leak Dec 10 entries or today_in_progress
    hist_past = _run(coach_server.get_history(start_date="2026-12-07", end_date="2026-12-08"))
    assert hist_past["dietary_summary"]["today_in_progress"] is None
    assert hist_past["metrics_summary"]["latest_weight_lbs"] == 182.0
    assert hist_past["metrics_summary"]["rolling_7d_weight_delta_lbs"] is None
    assert hist_past["workouts_summary"]["total_sessions"] == 1
    assert hist_past["symptoms_summary"]["total_entries"] == 0

    # exclude_today=False includes Dec 10 in dietary averages and sets today_in_progress=None
    hist_incl_today = _run(coach_server.get_history(days=7, exclude_today=False))
    assert hist_incl_today["end_date"] == "2026-12-10"
    assert hist_incl_today["dietary_summary"]["end_date"] == "2026-12-10"
    assert hist_incl_today["dietary_summary"]["today_in_progress"] is None
    assert hist_incl_today["dietary_summary"]["days_logged"] == 4
    # (800 + 1010 + 1200 + 200) / 4 = 802.5
    assert hist_incl_today["dietary_summary"]["avg_calories_kcal"] == 802.5

    # > 14 days omits entries/daily_totals by default
    hist_30 = _run(coach_server.get_history(days=30))
    assert hist_30["entries_included"] is False
    assert "daily_totals" not in hist_30["dietary_summary"]
    assert "entries" not in hist_30["metrics_summary"]
    assert "entries" not in hist_30["sleep_summary"]
    assert "entries" not in hist_30["workouts_summary"]
    assert "entries" not in hist_30["symptoms_summary"]

    # Explicit include_entries override works both ways
    hist_30_full = _run(coach_server.get_history(days=30, include_entries=True))
    assert hist_30_full["entries_included"] is True
    assert "daily_totals" in hist_30_full["dietary_summary"]

    hist_7_compact = _run(coach_server.get_history(days=7, include_entries=False))
    assert hist_7_compact["entries_included"] is False
    assert "daily_totals" not in hist_7_compact["dietary_summary"]


def test_get_daily_summary_and_delete_entry(coach_server) -> None:
    _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            category="Caloric",
            target_value="2200",
            unit="kcal",
            effective_date="2026-12-01",
        )
    )
    food = _run(
        coach_server.log_food(
            meal_label="Dinner",
            food_summary="Steak and potatoes",
            calories_kcal=800,
            protein_g=60,
            carbs_g=65,
            fat_g=30,
            sodium_mg=900,
            micro_score=4,
            log_date="2026-12-02",
        )
    )
    _run(coach_server.log_metrics(weight_lbs=181.0, log_date="2026-12-02"))

    summary = _run(coach_server.get_daily_summary(date_str="2026-12-02"))
    assert summary["date"] == "2026-12-02"
    assert summary["dietary_totals"]["calories_kcal"] == 800.0
    assert summary["remaining_targets"]["calories_kcal"] == 1400.0
    assert summary["metrics"]["weight_lbs"] == 181.0

    bad_del = _run(coach_server.delete_entry(table="goals", entry_id=1))
    assert bad_del["status"] == "error"

    del_food = _run(coach_server.delete_entry(table="dietary", entry_id=food["entry"]["id"]))
    assert del_food["status"] == "deleted"
    assert del_food["soft_deleted"] is True
    assert del_food["deleted_entry"]["deleted_at"] is not None
    assert del_food["day_totals"]["entries_count"] == 0
    assert del_food["day_totals"]["calories_kcal"] == 0.0
    assert del_food["remaining_targets"]["calories_kcal"] == 2200.0

    del_met = _run(coach_server.delete_entry(table="metrics", log_date="2026-12-02"))
    assert del_met["status"] == "deleted"
    assert del_met["soft_deleted"] is True
    assert "day_totals" not in del_met
    assert "weekly_cardio" not in del_met


def test_point_in_time_goals_preserve_last_reviewed_and_historical_summary(
    coach_server,
) -> None:
    g1 = _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            category="Caloric",
            target_value="2500",
            unit="kcal",
            effective_date="2026-12-01",
        )
    )
    assert g1["active_goal"]["ended_date"] is None

    rev = _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            review_only=True,
            effective_date="2026-12-03",
        )
    )
    assert rev["active_goal"]["last_reviewed"] == "2026-12-03"

    g2 = _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            target_value="2050",
            effective_date="2026-12-05",
        )
    )
    assert g2["archived_goal"]["last_reviewed"] == "2026-12-03"
    assert g2["archived_goal"]["ended_date"] == "2026-12-05"
    assert g2["active_goal"]["set_date"] == "2026-12-05"
    assert g2["active_goal"]["ended_date"] is None

    _run(
        coach_server.log_food(
            meal_label="Dinner",
            food_summary="Meal before cut",
            calories_kcal=2000,
            log_date="2026-12-04",
        )
    )
    _run(
        coach_server.log_food(
            meal_label="Dinner",
            food_summary="Meal after cut",
            calories_kcal=2000,
            log_date="2026-12-05",
        )
    )

    sum_before = _run(coach_server.get_daily_summary(date_str="2026-12-04"))
    assert sum_before["active_goals"]["Calories_kcal"]["target_value"] == "2500"
    assert sum_before["remaining_targets"]["calories_kcal"] == 500.0

    sum_after = _run(coach_server.get_daily_summary(date_str="2026-12-05"))
    assert sum_after["active_goals"]["Calories_kcal"]["target_value"] == "2050"
    assert sum_after["remaining_targets"]["calories_kcal"] == 50.0

    goals_dec4 = _run(coach_server.get_goals(as_of_date="2026-12-04"))
    assert goals_dec4["as_of_date"] == "2026-12-04"
    assert goals_dec4["active_goals"][0]["target_value"] == "2500"

    goals_dec5 = _run(coach_server.get_goals(as_of_date="2026-12-05"))
    assert goals_dec5["active_goals"][0]["target_value"] == "2050"

    arch = _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            archive_only=True,
            effective_date="2026-12-10",
        )
    )
    assert arch["archived_goal"]["last_reviewed"] == "2026-12-05"
    assert arch["archived_goal"]["ended_date"] == "2026-12-10"
    assert _run(coach_server.get_goals(as_of_date="2026-12-09"))["active_count"] == 1
    assert _run(coach_server.get_goals(as_of_date="2026-12-10"))["active_count"] == 0


def test_soft_delete_visibility_restore_entry_and_pk_recreation(
    coach_server,
) -> None:
    _run(
        coach_server.set_goal(
            goal_key="Weekly_Cardio_min",
            category="Cardio",
            target_value="150",
            unit="min",
            effective_date="2026-12-01",
        )
    )
    food = _run(
        coach_server.log_food(
            meal_label="Lunch",
            food_summary="Turkey wrap",
            calories_kcal=500,
            protein_g=40,
            carbs_g=45,
            fat_g=15,
            fiber_g=6,
            sodium_mg=600,
            micro_score=4,
            log_date="2026-12-02",
        )
    )
    workout = _run(
        coach_server.log_workout(
            category="Cardio",
            duration_min=30,
            log_date="2026-12-02",
        )
    )
    symptom = _run(
        coach_server.log_symptom(
            symptom="Headache",
            notes="mild",
            log_date="2026-12-02",
        )
    )
    _run(
        coach_server.log_metrics(
            weight_lbs=182.0,
            other_metrics="old note",
            log_date="2026-12-02",
        )
    )
    _run(
        coach_server.log_sleep(
            hours_slept=7.0,
            nap_hours=0.5,
            notes="old sleep note",
            log_date="2026-12-02",
        )
    )

    # Soft-delete food, workout, symptom, metrics, sleep
    del_f = _run(coach_server.delete_entry(table="dietary", entry_id=food["entry"]["id"]))
    assert del_f["status"] == "deleted"
    assert del_f["day_totals"]["calories_kcal"] == 0.0
    del_w = _run(coach_server.delete_entry(table="workouts", entry_id=workout["entry"]["id"]))
    assert del_w["status"] == "deleted"
    assert del_w["weekly_cardio"]["total_min"] == 0.0
    assert del_w["weekly_cardio"]["remaining_min"] == 150.0
    assert _run(coach_server.delete_entry(table="symptoms", entry_id=symptom["entry"]["id"]))["status"] == "deleted"
    assert _run(coach_server.delete_entry(table="metrics", log_date="2026-12-02"))["status"] == "deleted"
    assert _run(coach_server.delete_entry(table="sleep", log_date="2026-12-02"))["status"] == "deleted"

    # Double delete rejected
    assert _run(coach_server.delete_entry(table="dietary", entry_id=food["entry"]["id"]))["status"] == "error"

    # Updating a soft-deleted row via entry_id is rejected
    upd_err = _run(coach_server.log_food(entry_id=food["entry"]["id"], calories_kcal=550))
    assert upd_err["status"] == "error"
    assert "restore_entry" in upd_err["error"]

    # Soft-deleted rows are hidden from get_daily_summary and get_history
    summary = _run(coach_server.get_daily_summary(date_str="2026-12-02"))
    assert summary["dietary"] == []
    assert summary["dietary_totals"]["calories_kcal"] == 0.0
    assert summary["workouts"] == []
    assert summary["weekly_cardio"]["total_min"] == 0.0
    assert summary["symptoms"] == []
    assert summary["metrics"] is None
    assert summary["sleep"] is None

    hist = _run(coach_server.get_history(start_date="2026-12-02", end_date="2026-12-02", exclude_today=False))
    assert hist["dietary_summary"]["days_logged"] == 0
    assert hist["workouts_summary"]["total_sessions"] == 0
    assert hist["metrics_summary"]["days_logged"] == 0
    assert hist["sleep_summary"]["nights_logged"] == 0
    assert hist["symptoms_summary"]["total_entries"] == 0

    # List soft-deleted rows via restore_entry()
    listed_all = _run(coach_server.restore_entry())
    assert listed_all["status"] == "listed"
    assert listed_all["count"] == 5

    listed_diet = _run(coach_server.restore_entry(table="dietary"))
    assert listed_diet["count"] == 1
    assert listed_diet["deleted_entries"][0]["entry"]["id"] == food["entry"]["id"]

    # Restore food & workout and verify they reappear with recalculated totals
    rest_food = _run(coach_server.restore_entry(table="dietary", entry_id=food["entry"]["id"]))
    assert rest_food["status"] == "restored"
    assert rest_food["entry"]["deleted_at"] is None
    assert rest_food["day_totals"]["calories_kcal"] == 500.0
    rest_workout = _run(coach_server.restore_entry(table="workouts", entry_id=workout["entry"]["id"]))
    assert rest_workout["status"] == "restored"
    assert rest_workout["weekly_cardio"]["total_min"] == 30.0
    assert rest_workout["weekly_cardio"]["remaining_min"] == 120.0

    summary_restored = _run(coach_server.get_daily_summary(date_str="2026-12-02"))
    assert len(summary_restored["dietary"]) == 1
    assert summary_restored["dietary_totals"]["calories_kcal"] == 500.0
    assert summary_restored["weekly_cardio"]["total_min"] == 30.0

    # Re-creating metrics & sleep on a soft-deleted PK does NOT leak old fields
    new_m = _run(coach_server.log_metrics(weight_lbs=180.5, log_date="2026-12-02"))
    assert new_m["status"] == "created"
    assert new_m["entry"]["weight_lbs"] == 180.5
    assert new_m["entry"]["other_metrics"] is None
    assert new_m["entry"]["deleted_at"] is None

    new_s = _run(coach_server.log_sleep(hours_slept=8.0, log_date="2026-12-02"))
    assert new_s["status"] == "created"
    assert new_s["entry"]["hours_slept"] == 8.0
    assert new_s["entry"]["nap_hours"] is None
    assert new_s["entry"]["notes"] is None
    assert new_s["entry"]["deleted_at"] is None


def test_set_goal_waking_day_seam_and_inverted_interval_guard(
    coach_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    monkeypatch.setattr(db, "now_pt", lambda: datetime(2026, 12, 3, 1, 0, 0, tzinfo=PT))
    created = _run(
        coach_server.set_goal(
            goal_key="Fiber_g",
            category="Macro",
            target_value="35",
            unit="g",
        )
    )
    assert created["status"] == "created"
    assert created["active_goal"]["set_date"] == "2026-12-02"

    monkeypatch.setattr(db, "now_pt", lambda: datetime(2026, 12, 3, 1, 5, 0, tzinfo=PT))
    snack = _run(
        coach_server.log_food(
            meal_label="Snack",
            food_summary="Raspberries",
            calories_kcal=65,
            protein_g=1.5,
            carbs_g=15,
            fat_g=0.8,
            fiber_g=8,
            sodium_mg=1,
            micro_score=5,
        )
    )
    assert snack["status"] == "created"
    assert snack["entry"]["log_date"] == "2026-12-02"
    assert snack["remaining_targets"]["fiber_g"] == 27.0

    # Reject effective_date earlier than active goal's set_date across update/archive/review
    bad_upd = _run(
        coach_server.set_goal(
            goal_key="Fiber_g",
            target_value="40",
            effective_date="2026-12-01",
        )
    )
    assert bad_upd["status"] == "error"

    bad_arch = _run(
        coach_server.set_goal(
            goal_key="Fiber_g",
            archive_only=True,
            effective_date="2026-12-01",
        )
    )
    assert bad_arch["status"] == "error"

    bad_rev = _run(
        coach_server.set_goal(
            goal_key="Fiber_g",
            review_only=True,
            effective_date="2026-12-01",
        )
    )
    assert bad_rev["status"] == "error"

    # Active goal remains untouched
    goals_now = _run(coach_server.get_goals())
    assert goals_now["active_count"] == 1
    assert goals_now["active_goals"][0]["target_value"] == "35"

    # Same-day effective_date == set_date still succeeds
    same_day = _run(
        coach_server.set_goal(
            goal_key="Fiber_g",
            target_value="38",
            effective_date="2026-12-02",
        )
    )
    assert same_day["status"] == "updated"
    assert same_day["archived_goal"]["ended_date"] == "2026-12-02"
    assert same_day["active_goal"]["target_value"] == "38"


def test_delete_and_restore_recalculated_totals_and_point_in_time_goals(
    coach_server,
) -> None:
    _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            category="Caloric",
            target_value="2400",
            unit="kcal",
            effective_date="2026-12-01",
        )
    )
    _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            target_value="2000",
            effective_date="2026-12-05",
        )
    )
    _run(
        coach_server.set_goal(
            goal_key="Weekly_Cardio_min",
            category="Cardio",
            target_value="150",
            unit="min",
            effective_date="2026-12-01",
        )
    )

    f1 = _run(
        coach_server.log_food(
            meal_label="Breakfast",
            food_summary="Oats",
            calories_kcal=400,
            protein_g=20,
            carbs_g=60,
            fat_g=8,
            fiber_g=8,
            sodium_mg=150,
            micro_score=4,
            log_date="2026-12-03",
        )
    )
    f2 = _run(
        coach_server.log_food(
            meal_label="Dinner",
            food_summary="Salmon bowl",
            calories_kcal=700,
            protein_g=50,
            carbs_g=55,
            fat_g=28,
            fiber_g=6,
            sodium_mg=600,
            micro_score=5,
            log_date="2026-12-03",
        )
    )

    # Deleting f2 leaves f1 and uses historical 2026-12-03 goal (2400, not current 2000)
    del_f2 = _run(coach_server.delete_entry(table="dietary", entry_id=f2["entry"]["id"]))
    assert del_f2["status"] == "deleted"
    assert del_f2["day_totals"]["entries_count"] == 1
    assert del_f2["day_totals"]["calories_kcal"] == 400.0
    assert del_f2["remaining_targets"]["calories_kcal"] == 2000.0

    # Deleting last item f1 gives 0 totals and full 2400 remaining
    del_f1 = _run(coach_server.delete_entry(table="dietary", entry_id=f1["entry"]["id"]))
    assert del_f1["day_totals"]["entries_count"] == 0
    assert del_f1["day_totals"]["calories_kcal"] == 0.0
    assert del_f1["remaining_targets"]["calories_kcal"] == 2400.0

    # Restoring f2 recalculates against 2026-12-03 goal
    rest_f2 = _run(coach_server.restore_entry(table="dietary", entry_id=f2["entry"]["id"]))
    assert rest_f2["status"] == "restored"
    assert rest_f2["day_totals"]["calories_kcal"] == 700.0
    assert rest_f2["remaining_targets"]["calories_kcal"] == 1700.0

    # Cardio vs Weights workout delete/restore
    c1 = _run(coach_server.log_workout(category="Cardio", duration_min=25, log_date="2026-12-03"))
    c2 = _run(coach_server.log_workout(category="Cardio", duration_min=35, log_date="2026-12-04"))
    w1 = _run(coach_server.log_workout(category="Weights", duration_min=50, log_date="2026-12-04"))

    del_c2 = _run(coach_server.delete_entry(table="workouts", entry_id=c2["entry"]["id"]))
    assert del_c2["weekly_cardio"]["sessions_count"] == 1
    assert del_c2["weekly_cardio"]["total_min"] == 25.0
    assert del_c2["weekly_cardio"]["remaining_min"] == 125.0

    rest_c2 = _run(coach_server.restore_entry(table="workouts", entry_id=c2["entry"]["id"]))
    assert rest_c2["weekly_cardio"]["sessions_count"] == 2
    assert rest_c2["weekly_cardio"]["total_min"] == 60.0
    assert rest_c2["weekly_cardio"]["remaining_min"] == 90.0

    del_w1 = _run(coach_server.delete_entry(table="workouts", entry_id=w1["entry"]["id"]))
    assert "weekly_cardio" not in del_w1
    assert "day_totals" not in del_w1
    rest_w1 = _run(coach_server.restore_entry(table="workouts", entry_id=w1["entry"]["id"]))
    assert "weekly_cardio" not in rest_w1
    assert "day_totals" not in rest_w1

    # Non-cardio / non-dietary tables omit totals and weekly_cardio on restore too
    assert c1["weekly_cardio"]["total_min"] == 25.0
    sym = _run(coach_server.log_symptom(symptom="Tightness", log_date="2026-12-03"))
    assert "day_totals" not in _run(coach_server.delete_entry(table="symptoms", entry_id=sym["entry"]["id"]))
    assert "day_totals" not in _run(coach_server.restore_entry(table="symptoms", entry_id=sym["entry"]["id"]))


def test_log_metrics_weight_trend_and_get_history_rolling_7d_delta(
    coach_server,
) -> None:
    # Empty window -> all metrics_summary rolling fields are None
    empty_hist = _run(coach_server.get_history(start_date="2026-12-01", end_date="2026-12-07"))
    assert empty_hist["metrics_summary"]["first_7d_avg_weight_lbs"] is None
    assert empty_hist["metrics_summary"]["latest_7d_avg_weight_lbs"] is None
    assert empty_hist["metrics_summary"]["rolling_7d_weight_delta_lbs"] is None

    # Prior 6 days before 2026-12-10: Dec 4..Dec 9
    prior_weights = [
        ("2026-12-04", 205.0),
        ("2026-12-06", 204.0),
        ("2026-12-08", 203.0),
    ]
    for d, w in prior_weights:
        _run(coach_server.log_metrics(weight_lbs=w, log_date=d))

    # Window Dec 10..Dec 17 (with noisy water-weight spike on Dec 17)
    _run(coach_server.log_metrics(weight_lbs=204.0, log_date="2026-12-10"))
    _run(coach_server.log_metrics(weight_lbs=202.0, log_date="2026-12-12"))
    _run(coach_server.log_metrics(weight_lbs=201.0, log_date="2026-12-14"))
    latest = _run(coach_server.log_metrics(weight_lbs=203.0, log_date="2026-12-17"))

    # Dec 17 7d window [Dec 11..Dec 17] = (202.0 + 201.0 + 203.0) / 3 = 202.0
    assert latest["weight_trend"] == {
        "prev_weight_lbs": 201.0,
        "avg_7d_weight_lbs": 202.0,
        "delta_vs_7d_avg_lbs": 1.0,
    }

    hist = _run(coach_server.get_history(start_date="2026-12-10", end_date="2026-12-17"))
    ms = hist["metrics_summary"]
    # First point in window is Dec 10: [Dec 4..Dec 10] = (205 + 204 + 203 + 204) / 4 = 204.0
    # Latest point in window is Dec 17: [Dec 11..Dec 17] = 202.0
    assert ms["first_weight_lbs"] == 204.0
    assert ms["latest_weight_lbs"] == 203.0
    assert ms["weight_delta_lbs"] == -1.0
    assert ms["first_7d_avg_weight_lbs"] == 204.0
    assert ms["latest_7d_avg_weight_lbs"] == 202.0
    assert ms["rolling_7d_weight_delta_lbs"] == -2.0


def test_async_tool_does_not_block_health_during_sqlite_lock(coach_server) -> None:
    db_path = os.environ["COACH_DB_PATH"]
    lock_acquired = threading.Event()
    lock_err: list[BaseException] = []

    def hold_exclusive_lock() -> None:
        conn = sqlite3.connect(db_path, timeout=5.0, isolation_level=None)
        try:
            conn.execute("BEGIN EXCLUSIVE")
            lock_acquired.set()
            time.sleep(0.25)
        except BaseException as exc:  # pragma: no cover
            lock_err.append(exc)
            lock_acquired.set()
        finally:
            if conn.in_transaction:
                conn.execute("COMMIT")
            conn.close()

    async def scenario() -> None:
        locker = threading.Thread(target=hold_exclusive_lock, daemon=True)
        locker.start()
        assert lock_acquired.wait(timeout=2.0)

        transport = httpx.ASGITransport(app=coach_server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            food_task = asyncio.create_task(
                coach_server.log_food(
                    meal_label="Snack",
                    food_summary="Banana",
                    calories_kcal=105,
                    protein_g=1.3,
                    carbs_g=27,
                    fat_g=0.4,
                    fiber_g=3.1,
                    sodium_mg=1,
                    micro_score=4,
                    log_date="2026-12-06",
                )
            )
            await asyncio.sleep(0.03)
            t0 = time.monotonic()
            health_resp = await client.get("/health")
            health_elapsed = time.monotonic() - t0
            food_res = await food_task

        locker.join(timeout=2.0)
        assert not lock_err
        assert health_resp.status_code == 200
        assert health_resp.text == "ok"
        assert health_elapsed < 0.15
        assert food_res["status"] == "created"

    asyncio.run(scenario())


def test_iso_offset_timestamps_dst_fallback_dedup_and_restore_ordering(
    coach_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    # 2026-11-01 01:59:30 PDT (-07:00, fold=0) -> 60 real seconds later is 01:00:30 PST (-08:00, fold=1)
    t_before_fallback = datetime(2026, 11, 1, 1, 59, 30, tzinfo=PT, fold=0)
    t_60s_after = datetime(2026, 11, 1, 1, 0, 30, tzinfo=PT, fold=1)
    t_61s_after = datetime(2026, 11, 1, 1, 0, 31, tzinfo=PT, fold=1)

    monkeypatch.setattr(db, "now_pt", lambda: t_before_fallback)
    first = _run(
        coach_server.log_food(
            meal_label="Snack",
            food_summary="Late night yogurt",
            calories_kcal=150,
            protein_g=15,
            carbs_g=12,
            fat_g=4,
            fiber_g=0,
            sodium_mg=60,
            micro_score=3.5,
            log_date="2026-10-31",
        )
    )
    assert first["status"] == "created"
    assert first["entry"]["logged_at"] == "2026-11-01T01:59:30-07:00"

    monkeypatch.setattr(db, "now_pt", lambda: t_60s_after)
    dup = _run(
        coach_server.log_food(
            meal_label="Snack",
            food_summary="Late night yogurt",
            calories_kcal=150,
            log_date="2026-10-31",
        )
    )
    assert dup["status"] == "duplicate_skipped"
    assert dup["duplicate_of_id"] == first["entry"]["id"]

    monkeypatch.setattr(db, "now_pt", lambda: t_61s_after)
    second = _run(
        coach_server.log_food(
            meal_label="Snack",
            food_summary="Late night yogurt",
            calories_kcal=150,
            log_date="2026-10-31",
        )
    )
    assert second["status"] == "created"
    assert second["entry"]["logged_at"] == "2026-11-01T01:00:31-08:00"

    # Metrics/sleep updated_at and delete_entry deleted_at carry explicit offset
    met = _run(coach_server.log_metrics(weight_lbs=180.0, log_date="2026-11-01"))
    assert met["entry"]["updated_at"] == "2026-11-01T01:00:31-08:00"

    del_first = _run(coach_server.delete_entry(table="dietary", entry_id=first["entry"]["id"]))
    assert del_first["deleted_entry"]["deleted_at"] == "2026-11-01T01:00:31-08:00"

    # Simulate legacy naive deleted_at + newer ISO offset deleted_at across DST fall-back
    with db.db_session(write=True) as conn:
        conn.execute(
            "UPDATE dietary SET deleted_at = '2026-11-01 00:50:00' WHERE id = ?",
            (first["entry"]["id"],),
        )
    monkeypatch.setattr(db, "now_pt", lambda: t_60s_after)
    _run(coach_server.delete_entry(table="dietary", entry_id=second["entry"]["id"]))

    listed = _run(coach_server.restore_entry(table="dietary"))
    assert listed["status"] == "listed"
    assert [e["entry"]["id"] for e in listed["deleted_entries"]] == [
        second["entry"]["id"],
        first["entry"]["id"],
    ]


def test_api_snapshot_auth_validation_and_payload(
    coach_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import db

    fixed_now = datetime(2026, 12, 15, 14, 30, 0, tzinfo=PT)
    monkeypatch.setattr(db, "now_pt", lambda: fixed_now)

    # Seed goals, 2 days of dietary rows, metrics, sleep, workout, and symptom
    _run(
        coach_server.set_goal(
            goal_key="Calories_kcal",
            category="Caloric",
            target_value="2200",
            unit="kcal",
            effective_date="2026-12-01",
        )
    )
    _run(
        coach_server.set_goal(
            goal_key="Protein_g",
            category="Macro",
            target_value="180",
            unit="g",
            effective_date="2026-12-01",
        )
    )
    _run(
        coach_server.set_goal(
            goal_key="Sodium_Limit_mg",
            category="Sodium",
            target_value="2300",
            unit="mg",
            effective_date="2026-12-01",
        )
    )
    _run(
        coach_server.set_goal(
            goal_key="Weekly_Cardio_min",
            category="Cardio",
            target_value="150",
            unit="min",
            effective_date="2026-12-01",
        )
    )

    _run(
        coach_server.log_food(
            meal_label="Dinner",
            food_summary="Salmon bowl",
            calories_kcal=700,
            protein_g=50,
            carbs_g=60,
            fat_g=24,
            fiber_g=7,
            sodium_mg=620,
            micro_score=4.5,
            log_date="2026-12-14",
        )
    )
    _run(
        coach_server.log_food(
            meal_label="Lunch",
            food_summary="Chicken wrap",
            calories_kcal=550,
            protein_g=45,
            carbs_g=48,
            fat_g=16,
            fiber_g=5,
            sodium_mg=710,
            micro_score=3.5,
            log_date="2026-12-15",
        )
    )
    _run(coach_server.log_metrics(weight_lbs=185.0, log_date="2026-11-30"))
    _run(coach_server.log_metrics(weight_lbs=183.0, log_date="2026-12-02"))
    _run(coach_server.log_metrics(other_metrics="rest day", log_date="2026-12-03"))
    _run(coach_server.log_metrics(weight_lbs=182.4, other_metrics="high energy", log_date="2026-12-15"))
    _run(
        coach_server.log_sleep(
            hours_slept=7.5,
            bed_time="23:15",
            wake_time="06:45",
            restfulness=4.0,
            log_date="2026-12-15",
        )
    )
    _run(
        coach_server.log_workout(
            category="Cardio",
            duration_min=35,
            distance_mi=3.2,
            effort_rpe=7,
            effort_source="Stated",
            notes="Tempo run",
            log_date="2026-12-15",
        )
    )
    _run(
        coach_server.log_symptom(
            symptom="Sore calves",
            notes="Mild post-run tightness",
            log_date="2026-12-15",
        )
    )

    async def scenario() -> None:
        transport = httpx.ASGITransport(app=coach_server.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Disabled when COACH_DASH_TOKEN is unset
            disabled = await client.get("/api/snapshot")
            assert disabled.status_code == 503
            assert disabled.headers["cache-control"] == "no-store"
            assert disabled.json()["status"] == "error"

            # Enable dedicated dashboard token
            monkeypatch.setattr(coach_server, "COACH_DASH_TOKEN", "dash-secret-token")

            # 2. Auth failures (401) + reverse isolation
            for headers in (
                {},
                {"Authorization": "Basic ZGFzaDpzZWNyZXQ="},
                {"Authorization": "Bearer   "},
                {"Authorization": "Bearer wrong-token"},
                {"Authorization": "Bearer test-bearer"},  # MCP token must not work here
            ):
                unauth = await client.get("/api/snapshot", headers=headers)
                assert unauth.status_code == 401
                assert unauth.headers["www-authenticate"] == "Bearer"
                assert unauth.headers["cache-control"] == "no-store"

            assert await coach_server.oauth_provider.load_access_token("dash-secret-token") is None

            # 3. Method enforcement
            auth_hdr = {"Authorization": "Bearer dash-secret-token"}
            post_resp = await client.post("/api/snapshot", headers=auth_hdr)
            assert post_resp.status_code == 405

            # 4. Query validation & clamping
            for bad_query in ("days=abc", "days=", "date=2026-99-99"):
                bad_resp = await client.get(f"/api/snapshot?{bad_query}", headers=auth_hdr)
                assert bad_resp.status_code == 400
                assert bad_resp.headers["cache-control"] == "no-store"
                assert bad_resp.json()["status"] == "error"

            clamp_low = await client.get("/api/snapshot?days=0", headers=auth_hdr)
            assert clamp_low.status_code == 200
            assert clamp_low.json()["days"] == 1

            clamp_high = await client.get("/api/snapshot?days=999", headers=auth_hdr)
            assert clamp_high.status_code == 200
            assert clamp_high.json()["days"] == 90

            default_days = await client.get("/api/snapshot", headers=auth_hdr)
            assert default_days.status_code == 200
            assert default_days.json()["days"] == 30

            # 5. Happy path (today)
            ok = await client.get("/api/snapshot?days=14", headers=auth_hdr)
            assert ok.status_code == 200
            assert ok.headers["cache-control"] == "no-store"
            body = ok.json()
            assert body["days"] == 14

            daily = body["daily"]
            assert daily["date"] == "2026-12-15"
            assert daily["waking_date_today_pt"] == "2026-12-15"
            assert daily["server_now_pt"].startswith("2026-12-15T14:30:00")
            assert set(daily["active_goals"].keys()) >= {
                "Calories_kcal",
                "Protein_g",
                "Sodium_Limit_mg",
                "Weekly_Cardio_min",
            }
            assert daily["dietary_totals"]["calories_kcal"] == 550.0
            assert daily["remaining_targets"]["calories_kcal"] == 1650.0
            assert daily["weekly_cardio"]["total_min"] == 35.0
            assert len(daily["dietary"]) == 1
            assert daily["dietary"][0]["food_summary"] == "Chicken wrap"
            assert daily["metrics"]["weight_lbs"] == 182.4
            assert daily["sleep"]["hours_slept"] == 7.5
            assert len(daily["workouts"]) == 1
            assert len(daily["symptoms"]) == 1

            history = body["history"]
            assert history["exclude_today"] is True
            assert history["entries_included"] is True
            assert len(history["dietary_summary"]["daily_totals"]) == 1
            assert history["dietary_summary"]["daily_totals"][0]["log_date"] == "2026-12-14"
            assert history["dietary_summary"]["today_in_progress"]["calories_kcal"] == 550.0
            m_entries = history["metrics_summary"]["entries"]
            assert [e["log_date"] for e in m_entries] == ["2026-12-02", "2026-12-03", "2026-12-15"]
            assert m_entries[0]["rolling_7d_avg_weight_lbs"] == 184.0
            assert m_entries[0]["rolling_7d_avg_weight_lbs"] == history["metrics_summary"]["first_7d_avg_weight_lbs"]
            assert m_entries[1]["weight_lbs"] is None
            assert m_entries[1]["rolling_7d_avg_weight_lbs"] is None
            assert m_entries[2]["rolling_7d_avg_weight_lbs"] == 182.4
            assert m_entries[2]["rolling_7d_avg_weight_lbs"] == history["metrics_summary"]["latest_7d_avg_weight_lbs"]
            assert len(history["sleep_summary"]["entries"]) == 1
            assert len(history["workouts_summary"]["entries"]) == 1

            # 6. Historical date parameter
            hist_day = await client.get("/api/snapshot?days=14&date=2026-12-14", headers=auth_hdr)
            assert hist_day.status_code == 200
            hist_body = hist_day.json()
            assert hist_body["daily"]["date"] == "2026-12-14"
            assert len(hist_body["daily"]["dietary"]) == 1
            assert hist_body["daily"]["dietary"][0]["food_summary"] == "Salmon bowl"

    asyncio.run(scenario())
