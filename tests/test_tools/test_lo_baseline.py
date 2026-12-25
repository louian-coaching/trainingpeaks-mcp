"""lo_load_baseline — plan from what the coach left on the calendar, not from my own draft."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.context import athlete_override
from tp_mcp.tools import lo_progress, lo_sync
from tp_mcp.tools.lo_baseline import (
    ledger_status,
    lo_load_baseline,
    swim_edit_delta_m,
    swim_metres,
    week_delta,
)


def _w(date, sport, title, tss=None, dur=1.0):
    return {"id": f"{date}{sport}{title}", "date": date, "title": title, "type": "planned", "sport": sport,
            "duration_planned": dur if sport != "DayOff" else None, "duration_actual": None,
            "distance_planned_km": None, "distance_actual_km": None, "tss_planned": tss, "tss_actual": None,
            "description": ""}


CAL = [
    _w("2026-11-03", "Bike", "有氧耐力", 70), _w("2026-11-05", "Run", "輕鬆跑", 30), _w("2026-11-06", "DayOff", "休息日"),
    _w("2026-11-10", "Bike", "有氧耐力", 80, 1.5), _w("2026-11-12", "Run", "有氧耐力", 45),
    _w("2026-11-13", "Run", "輕鬆跑", 30), _w("2026-11-14", "DayOff", "休息日"), _w("2026-11-15", "Run", "長跑", 100),
    _w("2026-11-16", "DayOff", "休息日"), _w("2026-11-17", "Run", "輕鬆跑", 30), _w("2026-11-18", "Run", "輕鬆跑", 30),
    _w("2026-11-19", "DayOff", "休息日"), _w("2026-11-20", "Run", "輕鬆跑", 30), _w("2026-11-21", "Bike", "有氧耐力", 50),
]
EDITS = [
    {"athlete": "Alice", "kind": "changed", "date": "2026-11-10", "sport": "Bike", "title": "有氧耐力",
     "changes": {"tss_planned": {"from": 60, "to": 80}}},
    {"athlete": "Alice", "kind": "deleted", "date": "2026-11-12", "sport": "Run", "title": "輕鬆跑", "tss_planned": 25},
    {"athlete": "Alice", "kind": "added", "date": "2026-11-12", "sport": "Run", "title": "有氧耐力", "tss_planned": 45},
    {"athlete": "Bob", "kind": "added", "date": "2026-11-12", "sport": "Run", "title": "有氧耐力", "tss_planned": 99},
]


def _fake(start_date, end_date, workout_filter="all"):
    rows = [w for w in CAL if start_date <= w["date"] <= end_date]
    return {"workouts": rows, "count": len(rows)}


@pytest.fixture
def env(tmp_path, monkeypatch):
    (tmp_path / "coach_edits.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in EDITS),
                                                encoding="utf-8")
    monkeypatch.setattr(lo_sync, "learning_dir", lambda: tmp_path)
    monkeypatch.setattr(lo_progress, "learning_dir", lambda: None)     # no real ledger in unit tests
    token = athlete_override.set("Alice")
    with patch("tp_mcp.tools.workouts.tp_get_workouts", AsyncMock(side_effect=_fake)), \
         patch("tp_mcp.tools.profile.tp_get_profile", AsyncMock(return_value={"name": "Alice Wang", "athlete_id": 7})):
        yield
    athlete_override.reset(token)


def test_week_delta_telescopes_changed_added_deleted():
    d = week_delta([e for e in EDITS if e["athlete"] == "Alice"], "2026-11-09", "2026-11-15")
    assert d == {"tss": 40.0, "edits": 3, "removed_easy_rest": 1, "added_aerobic": 1}


async def test_baseline_reports_my_plan_vs_the_coachs_week(env):
    out = await lo_load_baseline("2026-11-16", weeks=2, today="2026-11-17")
    w1, w2 = out["weeks"]
    assert (w1["week"], w1["edits"], w1["coach_tri"]) == ("2026-11-02", 0, 100.0)
    assert (w2["mine_tri"], w2["coach_tri"], w2["ratio"]) == (215.0, 255.0, 1.19)
    assert (w2["easy"], w2["rest"], w2["aerobic"]) == (1, 1, 3)
    assert out["norms"]["ratio_median"] == 1.19                 # the unedited week is left out
    assert out["norms"]["easy_plus_rest_median"] == 2
    assert out["norms"]["weeks_used"] == ["2026-11-09"]         # the 100-TSS week is not a normal week
    assert [t["title"] for t in out["aerobic_templates_last_week"]] == ["有氧耐力", "有氧耐力", "長跑"]
    pre = out["precheck"]
    assert (pre["tri"], pre["easy"], pre["rest"]) == (140.0, 3, 2)
    assert (pre["mine_tri"], pre["ratio"], pre["edits"]) == (140.0, 1.0, 0)
    assert len(pre["hints"]) == 2 and "5 堂" in pre["hints"][0]
    # FORK 2026-12-05: the load hint carries the ratio and the gap; no week type given → the caveat stays
    assert pre["hints"][1] == "三項 140 是上週教練改後 255 的 55%，差 115 TSS（減量、比賽、賽後週屬正常）"
    assert pre["vs_last_week"] == 0.55
    assert [t["title"] for t in out["easy_templates_last_week"]] == ["輕鬆跑"]


async def test_no_precheck_when_the_target_week_is_empty(env):
    out = await lo_load_baseline("2026-11-23", weeks=1, today="2026-11-17")
    assert "precheck" not in out and out["weeks"][0]["week"] == "2026-11-16"


async def test_bad_date():
    assert (await lo_load_baseline("nope"))["error_code"] == "INVALID_ARGS"


async def test_one_extra_easy_or_rest_session_is_enough_for_a_hint(env):
    extra = [w for w in CAL if w["date"] <= "2026-11-15"]
    extra += [_w("2026-11-16", "DayOff", "休息日"), _w("2026-11-17", "Run", "輕鬆跑", 30),
              _w("2026-11-18", "Run", "輕鬆跑", 30), _w("2026-11-21", "Bike", "有氧耐力", 200)]   # 3 vs norm 2
    with patch("tp_mcp.tools.workouts.tp_get_workouts",
               AsyncMock(side_effect=lambda start_date, end_date, workout_filter="all": {
                   "workouts": [w for w in extra if start_date <= w["date"] <= end_date]})):
        out = await lo_load_baseline("2026-11-16", weeks=2, today="2026-11-17")
    assert out["precheck"]["easy"] + out["precheck"]["rest"] == 3
    assert any("輕鬆課＋休息日 3 堂" in h for h in out["precheck"]["hints"])


# ---------------------------------------------------------------------------
# FORK 2026-12-05: swim metres, normal-week load floor, week type, ledger reminder
# ---------------------------------------------------------------------------
SWIM_BODY = "- 暖身游200公尺\n- 100公尺@70%, 8趟, 間休15秒\n- 緩游100公尺\n－－\n說明：每100公尺 1:50"


def test_swim_metres_reads_the_body_before_the_field():
    ws = [{"id": 1, "sport": "Swim", "description": SWIM_BODY, "distance_planned_km": 0.9},
          {"id": 2, "sport": "Swim", "description": "泳班", "distance_planned_km": 2.0},
          {"id": 3, "sport": "Swim", "description": None, "distance_planned_km": None},      # unplanned lap swim
          {"id": 4, "sport": "Run", "description": "- 8公里@5:30/km", "distance_planned_km": 8}]
    total, by_id = swim_metres(ws)
    assert total == 3100 and by_id == {"1": 1100.0, "2": 2000.0}


def test_swim_edit_delta_counts_body_diffs_and_added_swims():
    edits = [
        {"kind": "changed", "sport": "Swim", "date": "2026-12-10", "workout_id": "1",
         "changes": {"body": ["@@ -9 +9 @@", "-- 50公尺@95%, 8趟, 間休40秒", "+- 50公尺@95%, 12趟, 間休30秒",
                              "-- 400公尺@70%, 2趟, 間休30秒", "+- 300公尺@70%, 2趟, 間休20秒"]}},
        {"kind": "added", "sport": "Swim", "date": "2026-12-12", "workout_id": "9", "changes": None},
        {"kind": "deleted", "sport": "Swim", "date": "2026-12-11", "workout_id": "8"},
        {"kind": "changed", "sport": "Run", "date": "2026-12-10", "changes": {"body": ["-- 5公里", "+- 8公里"]}},
        {"kind": "changed", "sport": "Swim", "date": "2026-12-20", "changes": {"body": ["+- 100公尺, 10趟"]}},
    ]
    # (600 − 400) + (600 − 800) = 0, plus the added 2500 m swim; the run and the other week are ignored
    assert swim_edit_delta_m(edits, "2026-12-07", "2026-12-13", {"9": 2500.0}) == 2500
    assert swim_edit_delta_m(edits[:1], "2026-12-07", "2026-12-13", {}) == 0


def _cal_env(cal):
    return patch("tp_mcp.tools.workouts.tp_get_workouts",
                 AsyncMock(side_effect=lambda start_date, end_date, workout_filter="all": {
                     "workouts": [w for w in cal if start_date <= w["date"] <= end_date]}))


async def test_normal_week_under_97_percent_of_last_week_is_flagged_without_the_caveat(env):
    last = _w("2026-11-24", "Bike", "有氧耐力", 222)
    with _cal_env([last, _w("2026-12-01", "Bike", "有氧耐力", 214)]):
        low = await lo_load_baseline("2026-11-30", weeks=1, today="2026-11-29", week_type="normal")
    with _cal_env([last, _w("2026-12-01", "Bike", "有氧耐力", 218)]):
        level = await lo_load_baseline("2026-11-30", weeks=1, today="2026-11-29", week_type="normal")
    assert low["precheck"]["hints"] == ["三項 214 是上週教練改後 222 的 96%，差 8 TSS"]
    assert level["precheck"]["hints"] == [] and level["precheck"]["vs_last_week"] == 0.98
    assert low["week_type"] == "normal"


async def test_deload_week_is_checked_against_the_recent_peak_not_last_week(env):
    cal = [_w("2026-11-24", "Bike", "有氧耐力", 222), _w("2026-12-01", "Bike", "有氧耐力", 150)]
    with _cal_env(cal):
        deload = await lo_load_baseline("2026-11-30", weeks=1, today="2026-11-29", week_type="Deload")
        plain = await lo_load_baseline("2026-11-30", weeks=1, today="2026-11-29")
    # no "低於上週" hint in a deload week — but 68% of the recent peak is under the PER-06d floor
    assert deload["precheck"]["hints"] == ["減量週三項 150 是前三週教練改後高點 222 的 68%，低於 75%（PER-06d），差 16.5 TSS"]
    assert deload["precheck"]["vs_last_week"] == 0.68 and deload["precheck"]["vs_recent_peak"] == 0.68
    assert len(plain["precheck"]["hints"]) == 1 and "屬正常" in plain["precheck"]["hints"][0]


async def test_swim_metres_per_week_and_the_low_swim_hint(env, tmp_path):
    def swim(date, reps):
        w = _w(date, "Swim", "有氧耐力", 40)
        w["description"] = f"- 暖身游200公尺\n- 100公尺@70%, {reps}趟, 間休15秒\n－－\n說明"
        w["id"] = f"S{date}"
        return w
    edits = [{"athlete": "Alice", "kind": "changed", "sport": "Swim", "date": "2026-11-25", "title": "有氧耐力",
              "workout_id": "S2026-11-25",
              "changes": {"body": ["-- 100公尺@70%, 10趟, 間休15秒", "+- 100公尺@70%, 16趟, 間休15秒"]}}]
    (tmp_path / "coach_edits.jsonl").write_text("\n".join(json.dumps(e, ensure_ascii=False) for e in edits),
                                                encoding="utf-8")
    with _cal_env([swim("2026-11-25", 16), swim("2026-12-02", 10)]):
        out = await lo_load_baseline("2026-11-30", weeks=1, today="2026-11-29", week_type="normal")
    last = out["weeks"][0]
    assert (last["swim_m"], last["swim_m_mine"]) == (1800, 1200)       # the coach added 6 × 100 m
    assert out["norms"]["last_week_swim_m"] == 1800 and out["norms"]["swim_m_median"] == 1800
    assert (out["precheck"]["swim_m"], out["precheck"]["swim_m_mine"]) == (1200, 1200)
    assert out["precheck"]["hints"] == ["游泳 1200 公尺低於上週教練改後的 1800"]


async def test_ledger_reminder_when_the_athlete_was_not_logged_for_over_a_week(env, tmp_path, monkeypatch):
    monkeypatch.setattr(lo_progress, "learning_dir", lambda: tmp_path)
    (tmp_path / "capability_log.jsonl").write_text(
        json.dumps({"athlete_id": "7", "workout_id": "1", "logged": "2026-11-24"}) + "\n"
        + json.dumps({"athlete_id": "8", "workout_id": "2", "logged": "2026-12-04"}) + "\n", encoding="utf-8")
    assert ledger_status(7, "2026-12-05") == {"last_logged": "2026-11-24", "days_since": 11, "stale": True}
    assert ledger_status(8, "2026-12-05")["stale"] is False
    assert ledger_status(9, "2026-12-05") == {"last_logged": None, "days_since": None, "stale": True}
    out = await lo_load_baseline("2026-11-16", weeks=1, today="2026-12-05")
    assert out["reminders"] == ["能力帳本最後入帳 2026-11-24（11 天前）：排課前跑 lo_capability_scan（PROC-84／84d）"]
    assert out["capability_ledger"]["days_since"] == 11


async def test_no_ledger_reminder_without_a_learning_dir(env, monkeypatch):
    monkeypatch.setattr(lo_progress, "learning_dir", lambda: None)
    out = await lo_load_baseline("2026-11-16", weeks=1, today="2026-12-05")
    assert "reminders" not in out and "capability_ledger" not in out


async def test_deload_floor_uses_the_peak_of_the_last_three_weeks_and_only_in_deload(env):
    past = [_w("2026-11-10", "Bike", "有氧耐力", 200), _w("2026-11-17", "Bike", "有氧耐力", 240),
            _w("2026-11-24", "Bike", "有氧耐力", 222)]
    with _cal_env(past + [_w("2026-12-01", "Bike", "有氧耐力", 185)]):          # 185 / 240 = 77%
        ok = await lo_load_baseline("2026-11-30", weeks=4, today="2026-11-29", week_type="deload")
    with _cal_env(past + [_w("2026-12-01", "Bike", "有氧耐力", 170)]):          # 170 / 240 = 71%
        low = await lo_load_baseline("2026-11-30", weeks=4, today="2026-11-29", week_type="deload")
        normal = await lo_load_baseline("2026-11-30", weeks=4, today="2026-11-29", week_type="normal")
    assert ok["precheck"]["hints"] == [] and ok["precheck"]["recent_peak_tri"] == 240
    assert low["precheck"]["hints"] == ["減量週三項 170 是前三週教練改後高點 240 的 71%，低於 75%（PER-06d），差 10 TSS"]
    assert not any("減量週" in h for h in normal["precheck"]["hints"]) and normal["precheck"]["vs_recent_peak"] == 0.71


def test_old_swims_are_restated_on_the_new_tss_scale():
    """SWIM-107: planned swims before 2026-12-26 ×1.65; later swims and other sports untouched."""
    ed = [{"kind": "changed", "date": "2026-12-20", "sport": "Swim", "title": "有氧耐力",
           "changes": {"tss_planned": {"from": 30, "to": 40}}},
          {"kind": "added", "date": "2026-12-26", "sport": "Swim", "title": "有氧耐力", "tss_planned": 50},
          {"kind": "added", "date": "2026-12-20", "sport": "Run", "title": "有氧耐力", "tss_planned": 20}]
    assert week_delta(ed, "2026-12-14", "2026-12-20")["tss"] == 36.5
    assert week_delta(ed, "2026-12-21", "2026-12-27")["tss"] == 50.0


async def test_baseline_week_total_restates_old_swims(env):
    CAL.append(_w("2026-11-11", "Swim", "有氧耐力", 40))
    try:
        out = await lo_load_baseline("2026-11-16", weeks=1, today="2026-11-17")
    finally:
        CAL.pop()
    assert out["weeks"][0]["coach_tri"] == 255 + 66.0
