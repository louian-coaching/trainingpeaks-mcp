"""Tests for lo_render.py / lo_sync.py — the coach-edit sync tools (2026/09/23)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.tools.lo_render import (
    compare_body,
    fmt_time,
    line_signature,
    render_body_lines,
    render_for_workout,
    thresholds_from_settings,
)
from tp_mcp.tools.lo_sync import (
    diff_rows,
    lo_delete_workouts_batch,
    lo_diff_week,
    lo_render_body,
    load_snapshot,
    save_snapshot,
)


def step(sec=None, m=None, lo=50, hi=65, cls="active", cad=None):
    ln = {"value": m, "unit": "meter"} if m is not None else {"value": sec, "unit": "second"}
    t = [{"minValue": lo, "maxValue": hi}]
    if cad:
        t.append({"minValue": cad[0], "maxValue": cad[1], "unit": "roundOrStridePerMinute"})
    return {"length": ln, "targets": t, "intensityClass": cls}


def single(st):
    return {"type": "step", "length": {"value": 1, "unit": "repetition"}, "steps": [st]}


def rep(n, *sts):
    return {"type": "repetition", "length": {"value": n, "unit": "repetition"}, "steps": list(sts)}


BIKE = {"bike_ftp": 265.0, "run_pace_sec": 230.0}

# abu wuda 10/03 as the coach rebuilt it in the TP builder
ABU_1003 = {
    "primaryIntensityMetric": "percentOfFtp", "primaryLengthMetric": "duration",
    "structure": [
        single(step(600, lo=50, hi=65, cls="warmUp")),
        single(step(2700, lo=65, hi=75)),
        rep(4, step(360, lo=85, hi=95), step(180, lo=50, hi=60, cls="rest")),
        single(step(2400, lo=65, hi=75)),
        single(step(300, lo=50, hi=60, cls="coolDown")),
    ],
}


# ---------------------------------------------------------------------------
# thresholds
# ---------------------------------------------------------------------------


def test_thresholds_prefer_sport_specific_groups():
    s = {"settings": {
        "powerZones": [{"workoutTypeId": 0, "threshold": 20}, {"workoutTypeId": 2, "threshold": 265},
                       {"workoutTypeId": 3, "threshold": 290}],
        "speedZones": [{"workoutTypeId": 0, "threshold": 2.68}, {"workoutTypeId": 3, "threshold": 4.347826086956522}],
    }}
    th = thresholds_from_settings(s)
    assert th["bike_ftp"] == 265 and th["bike_ftp_source"] == "bike"   # not the stale generic 20W
    assert th["run_ftp"] == 290
    assert round(th["run_pace_sec"]) == 230                              # 3:50/km


# ---------------------------------------------------------------------------
# rendering
# ---------------------------------------------------------------------------


def test_render_bike_long_ride_with_intervals():
    lines = render_body_lines(ABU_1003, "Bike", BIKE, "長距離騎乘")
    assert lines == [
        "- 熱身騎10分鐘@133~172W",
        "- 45分鐘@172~199W",
        "- 6分鐘@225~252W+恢復3分鐘@133~159W, 4組",
        "- 40分鐘@172~199W",
        "- 緩騎5分鐘@133~159W",
    ]


def test_render_bike_hours_and_cadence():
    sw = {"primaryIntensityMetric": "percentOfFtp", "structure": [
        single(step(600, cls="warmUp")),
        rep(2, step(30, lo=110, hi=115, cad=(100, 120)), step(120, lo=50, hi=60, cls="rest")),
        single(step(3600, lo=65, hi=72)),
        single(step(300, lo=50, hi=60, cls="coolDown")),
    ]}
    lines = render_body_lines(sw, "Bike", BIKE)
    assert lines[1] == "- 30秒@292~305W（100~120rpm）+恢復2分鐘@133~159W, 2組"
    assert lines[2] == "- 1小時@172~191W"                       # BIKE-12


def test_render_run_tempo_distance():
    sw = {"primaryIntensityMetric": "percentOfThresholdPace", "primaryLengthMetric": "distance", "structure": [
        single(step(300, lo=65, hi=72, cls="warmUp")),
        single(step(m=3000, lo=75, hi=85, cls="warmUp")),
        single(step(m=1000, lo=85, hi=90, cls="warmUp")),
        single(step(120, lo=60, hi=65, cls="rest")),
        single(step(m=6000, lo=91, hi=95)),
        single(step(300, lo=68, hi=72, cls="coolDown")),
    ]}
    assert render_body_lines(sw, "Run", BIKE, "節奏跑") == [
        "- 暖身跑5分鐘+伸展",
        "- 3公里@5:07~4:31/km",
        "- 1公里@4:31~4:16/km",
        "- 慢跑恢復2分鐘",
        "- 6公里@4:13~4:02/km",
        "- 緩跑5分鐘",
        "- 伸展",
    ]


def test_render_easy_run_with_strides():
    sw = {"primaryIntensityMetric": "percentOfThresholdPace", "structure": [
        single(step(1500, lo=70, hi=80)),
        rep(3, step(20, lo=95, hi=100), step(100, lo=65, hi=75, cls="rest")),
    ]}
    assert render_body_lines(sw, "Run", {"run_pace_sec": 265}, "輕鬆跑") == [
        "- 伸展",
        "- 輕鬆慢跑25分鐘，配速不限，以能夠只以鼻子呼吸為原則。",
        "- 20秒加速跑, 慢跑恢復1分40秒, 3組",
        "- 伸展",
    ]


def test_fmt_time():
    assert fmt_time(90) == "1分30秒"
    assert fmt_time(4500) == "1小時15分"
    assert fmt_time(4500, big_hours=False) == "75分鐘"


# ---------------------------------------------------------------------------
# comparison
# ---------------------------------------------------------------------------


def test_compare_keeps_coach_labels_and_tolerates_rounding():
    """熱身跑 vs 暖身跑 is wording; 4:57 vs 4:59 is % rounding — neither is stale."""
    body = "- 熱身跑5分鐘+伸展\n- 8公里@4:57~4:45/km\n- 伸展\n"
    rendered = ["- 暖身跑5分鐘+伸展", "- 8公里@4:59~4:44/km", "- 伸展"]
    r = compare_body(body, rendered)
    assert r["in_sync"] is True
    assert r["suggested_body"] == body


def test_compare_flags_real_change():
    """赵祎明 9/29: coach stretched the graph to 50 min, text still said 35."""
    body = "- 熱身騎5分鐘@115~138W\n- 35分鐘@138~161W\n- 緩騎5分鐘@115~138W\n"
    rendered = ["- 熱身騎5分鐘@115~138W", "- 50分鐘@138~161W", "- 緩騎5分鐘@115~138W"]
    r = compare_body(body, rendered)
    assert r["in_sync"] is False
    assert {"new": "- 50分鐘@138~161W"} in r["changed_lines"]
    assert {"old": "- 35分鐘@138~161W"} in r["changed_lines"]
    assert "- 50分鐘@138~161W" in r["suggested_body"]


def test_signature_units():
    assert line_signature("- 1小時@172~191W") == line_signature("- 60分鐘@172~191W")
    assert line_signature("- 3公里@5:07~4:31/km") == ("d3000", "p5:07~4:31")


def test_render_for_workout_not_renderable_for_swim():
    assert render_for_workout({"sport": "Swim", "description": "x"}, BIKE)["renderable"] is False


# ---------------------------------------------------------------------------
# snapshot + diff
# ---------------------------------------------------------------------------


def _row(i, date, title="有氧耐力", sport="Bike", desc="- 1小時@172~191W\n－－\n說明", sw=None, tss=50.0):
    return {"id": i, "date": date, "title": title, "sport": sport, "description": desc,
            "tss_planned": tss, "duration_planned": 1.0, "distance_planned_km": None, "structured_workout": sw}


def test_snapshot_window_replace(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    save_snapshot([_row("1", "2026-09-28"), _row("2", "2026-10-05")], "2026-09-28", "2026-10-05")
    save_snapshot([_row("3", "2026-09-29")], "2026-09-28", "2026-10-04")
    ws = load_snapshot()["workouts"]
    assert set(ws) == {"2", "3"}          # 1 fell inside the replaced window, 2 did not


def test_diff_added_deleted_moved_changed():
    before = {
        "1": _row("1", "2026-09-29"),
        "2": _row("2", "2026-09-30", sport="Swim", title="閾值耐力"),
        "3": _row("3", "2026-10-01", desc="- 5公里@4:57~4:45/km\n－－\n五公里整段", sport="Run"),
    }
    after = [
        _row("1", "2026-09-29"),
        _row("3", "2026-10-02", desc="- 8公里@4:57~4:45/km\n－－\n五公里整段", sport="Run", tss=48.8),
        _row("9", "2026-10-01", title="有氧耐力"),
    ]
    d = diff_rows(before, after, "2026-09-28", "2026-10-04")
    assert [a["id"] for a in d["added"]] == ["9"]
    assert [x["id"] for x in d["deleted"]] == ["2"]
    ch = d["changed"][0]["changes"]
    assert ch["date"] == {"from": "2026-10-01", "to": "2026-10-02"}
    assert "body" in ch and "explanation" not in ch
    assert ch["tss_planned"]["to"] == 48.8
    assert d["unchanged"] == 1


@pytest.mark.asyncio
async def test_lo_diff_week_reports_stale_body(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    old = _row("7", "2026-10-03", title="長距離騎乘",
               desc="- 熱身騎10分鐘@133~172W\n- 2小時@172~191W\n－－\n說明", sw=None)
    save_snapshot([old], "2026-09-28", "2026-10-04")
    new = dict(old, structured_workout=ABU_1003, tss_planned=120.9)
    week = {"success": True, "rows": [new], "week_load": {"tri_tss": 120.9}}
    settings = {"settings": {"powerZones": [{"workoutTypeId": 2, "threshold": 265}], "speedZones": []}}
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate", AsyncMock(return_value=week)), \
         patch("tp_mcp.tools.settings.tp_get_athlete_settings", AsyncMock(return_value=settings)):
        out = await lo_diff_week("2026-09-28", "2026-10-04")
    assert out["changed"][0]["changes"]["structure"] is True
    assert out["stale_bodies"][0]["id"] == "7"
    assert "- 6分鐘@225~252W+恢復3分鐘@133~159W, 4組" in out["stale_bodies"][0]["suggested_body"]
    assert out["snapshot"]


@pytest.mark.asyncio
async def test_lo_render_body_apply_keeps_explanation():
    desc = "- 熱身騎10分鐘@133~172W\n- 2小時@172~191W\n－－\n補給句\n\n說明段"
    detail = {"id": "7", "date": "2026-10-03T00:00:00", "title": "長距離騎乘", "sport": "Bike",
              "description": desc, "metrics": {}, "structured_workout": ABU_1003}
    settings = {"settings": {"powerZones": [{"workoutTypeId": 2, "threshold": 265}]}}
    upd = AsyncMock(return_value={"success": True})
    with patch("tp_mcp.tools.workouts.tp_get_workout", AsyncMock(return_value=detail)), \
         patch("tp_mcp.tools.settings.tp_get_athlete_settings", AsyncMock(return_value=settings)), \
         patch("tp_mcp.tools.lo_tools._update_verified", upd):
        out = await lo_render_body("7", apply=True)
    assert out["applied"] is True
    sent = upd.call_args.kwargs["description"]
    assert sent.endswith("－－\n補給句\n\n說明段")
    assert "- 6分鐘@225~252W+恢復3分鐘@133~159W, 4組" in sent


# ---------------------------------------------------------------------------
# batch delete
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_delete_batch_verifies_and_skips_completed():
    details = {
        "1": {"id": "1", "date": "2026-09-21", "sport": "Bike", "title": "a", "metrics": {}},
        "2": {"id": "2", "date": "2026-09-22", "sport": "Run", "title": "b", "metrics": {"duration_actual": 0.5}},
    }
    deleted: set[str] = set()

    async def get(workout_id):
        if workout_id in deleted or workout_id not in details:
            return {"isError": True, "message": "Invalid workoutId"}
        return details[workout_id]

    async def delete(workout_id):
        deleted.add(workout_id)
        return {"success": True}

    with patch("tp_mcp.tools.workouts.tp_get_workout", side_effect=get), \
         patch("tp_mcp.tools.workouts.tp_delete_workout", side_effect=delete):
        out = await lo_delete_workouts_batch(["1", "2"])
    st = {r["id"]: r["status"] for r in out["results"]}
    assert st == {"1": "deleted", "2": "skipped_completed"}
    assert out["success"] is True


@pytest.mark.asyncio
async def test_delete_batch_identity_mismatch_deletes_nothing():
    with patch("tp_mcp.tools.profile.tp_get_profile", AsyncMock(return_value={"name": "Yema Selena"})), \
         patch("tp_mcp.tools.workouts.tp_delete_workout", AsyncMock()) as d:
        out = await lo_delete_workouts_batch(["1"], expect_athlete_name="abu wuda")
    assert out["error_code"] == "ATHLETE_MISMATCH"
    d.assert_not_called()


@pytest.mark.asyncio
async def test_delete_batch_dry_run():
    detail = {"id": "1", "date": "2026-09-21", "sport": "Bike", "title": "a", "metrics": {}}
    with patch("tp_mcp.tools.workouts.tp_get_workout", AsyncMock(return_value=detail)), \
         patch("tp_mcp.tools.workouts.tp_delete_workout", AsyncMock()) as d:
        out = await lo_delete_workouts_batch(["1"], dry_run=True)
    assert out["results"][0]["status"] == "would_delete"
    d.assert_not_called()


def test_render_run_strides_keep_target_and_match_both_writings():
    from tp_mcp.tools.lo_render import compare_body
    sw = {"primaryIntensityMetric": "percentOfThresholdPace", "structure": [
        rep(2, step(30, lo=112, hi=117), step(90, lo=50, hi=65, cls="rest")),
    ]}
    lines = render_body_lines(sw, "Run", {"run_pace_sec": 280}, "速度間歇")
    assert lines[0] == "- 30秒@4:10~3:59/km, 慢跑恢復1分30秒, 2組"
    # a body written with the pace, or as bare 衝刺跑, both count as in sync
    assert compare_body("- 30秒@4:10~3:59/km, 慢跑恢復1分30秒, 2組\n- 伸展", lines)["in_sync"]
    assert compare_body("- 30秒衝刺跑, 慢跑恢復1分30秒, 2組\n- 伸展", lines)["in_sync"]


# ---------------------------------------------------------------------------
# 2026/10/03: our own writes join the baseline; stale explanation numbers
# ---------------------------------------------------------------------------

from tp_mcp.tools.lo_sync import (  # noqa: E402
    drop_snapshot_ids,
    stale_explanation_numbers,
    upsert_snapshot_rows,
)


def test_upsert_only_touches_rows_the_snapshot_covers():
    save_snapshot([_row("1", "2026-09-29")], "2026-09-28", "2026-10-04")
    assert upsert_snapshot_rows([_row("1", "2026-09-29", title="改過"), _row("2", "2026-09-30"),
                                 _row("3", "2026-11-20")])
    ws = load_snapshot()["workouts"]
    assert ws["1"]["title"] == "改過" and "2" in ws and "3" not in ws


def test_upsert_without_any_snapshot_writes_nothing():
    assert upsert_snapshot_rows([_row("1", "2026-09-29")]) is None
    assert load_snapshot()["workouts"] == {}


def test_our_own_edit_is_not_reported_as_a_coach_change():
    save_snapshot([_row("1", "2026-09-29")], "2026-09-28", "2026-10-04")
    mine = _row("1", "2026-09-29", desc="- 90分鐘@172~191W\n－－\n說明")
    upsert_snapshot_rows([mine])
    d = diff_rows(load_snapshot()["workouts"], [mine], "2026-09-28", "2026-10-04")
    assert d["changed"] == [] and d["unchanged"] == 1


def test_deleted_ids_leave_the_baseline():
    save_snapshot([_row("1", "2026-09-29"), _row("2", "2026-09-30")], "2026-09-28", "2026-10-04")
    drop_snapshot_ids(["2"])
    d = diff_rows(load_snapshot()["workouts"], [_row("1", "2026-09-29")], "2026-09-28", "2026-10-04")
    assert d["deleted"] == []


def test_stale_explanation_numbers_found():
    old = "- 1.6公里@4:05~3:58/km+恢復慢跑400公尺, 3組"
    new = "- 1.2公里@4:05~3:58/km+恢復慢跑400公尺, 4組"
    expl = "今天三組1.6公里，配速4:05~3:58/km，組間400公尺慢跑。"
    assert stale_explanation_numbers(old, new, expl) == ["1.6公里", "三組"]   # 12/18：中文寫的組數也抓


def test_stale_explanation_numbers_surface_in_diff():
    before = {"1": _row("1", "2026-10-07", sport="Run",
                        desc="- 1.6公里@4:05~3:58/km, 3組\n－－\n三組1.6公里")}
    after = [_row("1", "2026-10-07", sport="Run", desc="- 1.2公里@4:05~3:58/km, 4組\n－－\n三組1.6公里")]
    d = diff_rows(before, after, "2026-10-05", "2026-10-11")
    assert d["changed"][0]["changes"]["stale_explanation_numbers"] == ["1.6公里", "三組"]
    assert d["stale_explanations"][0]["numbers"] == ["1.6公里", "三組"]


@pytest.mark.asyncio
async def test_lo_diff_week_logs_human_edits_once(tmp_path, monkeypatch):
    import json as _json

    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TP_LO_LEARNING_DIR", str(tmp_path / "learn"))
    old = _row("7", "2026-10-03", title="長距離騎乘", desc="- 2小時@172~191W\n－－\n說明", sw=None)
    save_snapshot([old], "2026-09-28", "2026-10-04")
    new = dict(old, description="- 1小時40分@172~191W\n－－\n說明", tss_planned=95.0)
    week = {"success": True, "rows": [new], "week_load": {"tri_tss": 95.0}}
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate", AsyncMock(return_value=week)):
        out = await lo_diff_week("2026-09-28", "2026-10-04", render=False, save_snapshot_after=False)
        again = await lo_diff_week("2026-09-28", "2026-10-04", render=False, save_snapshot_after=False)
    assert len(out["edit_log_ids"]) == 1 and "edit_log_ids" not in again
    rec = _json.loads((tmp_path / "learn" / "coach_edits.jsonl").read_text(encoding="utf-8").strip())
    assert rec["kind"] == "changed" and rec["workout_id"] == "7" and rec["reasons"] == []
    assert rec["changes"]["tss_planned"]["to"] == 95.0 and "body" in rec["changes"]


@pytest.mark.asyncio
async def test_lo_diff_week_without_snapshot_logs_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TP_LO_LEARNING_DIR", str(tmp_path / "learn"))
    week = {"success": True, "rows": [_row("1", "2026-09-29")], "week_load": {}}
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate", AsyncMock(return_value=week)):
        out = await lo_diff_week("2026-09-28", "2026-10-04", render=False)
    assert "edit_log_ids" not in out and not (tmp_path / "learn" / "coach_edits.jsonl").exists()


# FORK 2026/10/05: upper-limit wording is the fast end of the rendered range
def test_upper_limit_sentence_matches_rendered_range():
    from tp_mcp.tools.lo_render import compare_body

    cur = "- 30公里@3:55~3:50/km\n- 12.2公里慢跑，配速不要快過5:00/km\n- 伸展\n"
    rendered = ["- 30公里@3:55~3:50/km", "- 12.195公里@5:32~5:00/km", "- 伸展"]
    r = compare_body(cur, rendered)
    assert r["in_sync"] is True
    assert "12.2公里慢跑，配速不要快過5:00/km" in r["suggested_body"]


def test_upper_limit_on_untargeted_cooldown_still_in_sync():
    from tp_mcp.tools.lo_render import compare_body

    cur = "- 8公里@3:55~3:50/km\n- 緩跑5分鐘，配速不要快過5:00/km\n- 伸展\n"
    r = compare_body(cur, ["- 8公里@3:55~3:50/km", "- 緩跑5分鐘", "- 伸展"])
    assert r["in_sync"] is True


def test_upper_limit_that_disagrees_is_reported():
    from tp_mcp.tools.lo_render import compare_body

    cur = "- 12公里慢跑，配速不要快過4:30/km\n- 伸展\n"
    r = compare_body(cur, ["- 12公里@5:32~5:00/km", "- 伸展"])
    assert r["in_sync"] is False


def test_rounded_distance_mismatch_beyond_10m_is_reported():
    from tp_mcp.tools.lo_render import compare_body

    r = compare_body("- 12.2公里@5:32~5:00/km\n", ["- 12.1公里@5:32~5:00/km"])
    assert r["in_sync"] is False


def test_cadence_dash_and_tilde_are_same_target():
    """2026/10/16 黃之震 10/24：本體寫 90-100rpm 高踏頻、圖形渲染 90~100rpm，數字相同不是過期本體。"""
    from tp_mcp.tools.lo_render import compare_body

    cur = ("- 熱身騎10分鐘@115~150W\n"
           "- 5分鐘@150~173W（90-100rpm 高踏頻）+5分鐘@150~173W（自然踏頻）, 4組\n"
           "- 緩騎5分鐘@115~150W\n")
    rendered = ["- 熱身騎10分鐘@115~150W", "- 5分鐘@150~173W（90~100rpm）+5分鐘@150~173W, 4組",
                "- 緩騎5分鐘@115~150W"]
    r = compare_body(cur, rendered)
    assert r["in_sync"] is True
    assert "90-100rpm 高踏頻" in r["suggested_body"]


def test_cadence_value_change_still_reported():
    from tp_mcp.tools.lo_render import compare_body

    r = compare_body("- 5分鐘@150~173W（90-100rpm）\n", ["- 5分鐘@150~173W（95~105rpm）"])
    assert r["in_sync"] is False


def test_swim_estimate_matches_project_model():
    """lo_swim 與專案 swim_gen.py --css 同口徑（黃之震 10/23 2300m、CSS 2:03 → 70 分／58.4；12/25 起時長 ×0.91、TSS ×1.65）。"""
    from tp_mcp.tools.lo_swim import estimate_swim

    desc = ("- 下水前｜肩胸動態熱身：靠牆天使10下\n==\n- 暖身游200公尺\n- 腳蹼浮板打腿100公尺, 2組\n"
            "- 單手划水左右各25公尺+慢游50公尺, 2組\n==\n- 100公尺@70%, 15趟, 間休15~25秒\n==\n"
            "- 緩游200公尺\n－－\n說明")
    est = estimate_swim(desc, 123)
    assert est["meters"] == 2300
    assert est["duration_minutes"] == 70
    assert abs(est["tss_planned"] - 58.4) < 0.2


def test_swim_duration_scale_and_skips():
    """SWIM-42（2026/12/25）：×0.91、取最近 5 分鐘、不出現 55／65。"""
    from tp_mcp.tools.lo_swim import bucket

    got = [bucket(m) for m in (47, 60, 62, 69.9, 72, 77, 80, 86, 97)]
    assert got == [45, 50, 60, 60, 70, 70, 75, 80, 90]


def test_swim_css_from_settings():
    from tp_mcp.tools.lo_render import thresholds_from_settings

    th = thresholds_from_settings({"speedZones": [{"workoutTypeId": 1, "threshold": 100 / 123}]})
    assert th["swim_css_sec"] == 123.0


def test_warmup_label_not_carried_to_cooldown():
    """2026/10/16 Nathan 10/22：教練把熱身改成 126~164W，舊熱身行 126~151W 不可被搬到緩騎位置。"""
    from tp_mcp.tools.lo_render import compare_body

    cur = "- 熱身騎5分鐘@126~151W\n- 50分鐘@151~176W\n- 緩騎5分鐘@126~151W\n"
    rendered = ["- 熱身騎5分鐘@126~164W", "- 1小時@164~189W", "- 緩騎5分鐘@126~151W"]
    r = compare_body(cur, rendered)
    assert r["suggested_body"] == "- 熱身騎5分鐘@126~164W\n- 1小時@164~189W\n- 緩騎5分鐘@126~151W\n"
    assert r["in_sync"] is False


@pytest.mark.asyncio
async def test_lo_diff_week_completed_is_not_deleted(tmp_path, monkeypatch):
    """FORK 2026/10/16: 選手做完的課離開 planned 讀回，不得當成教練刪課、也不得進改課紀錄。"""
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TP_LO_LEARNING_DIR", str(tmp_path / "learn"))
    save_snapshot([_row("5", "2026-10-14", title="輕鬆騎"), _row("6", "2026-10-15")], "2026-10-12", "2026-10-18")
    week = {"success": True, "rows": [_row("6", "2026-10-15")], "week_load": {}}
    listed = {"workouts": [{"id": "5", "type": "completed"}, {"id": "6", "type": "planned"}]}
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate", AsyncMock(return_value=week)), \
         patch("tp_mcp.tools.workouts.tp_get_workouts", AsyncMock(return_value=listed)):
        out = await lo_diff_week("2026-10-12", "2026-10-18", render=False, save_snapshot_after=False)
    assert out["deleted"] == []
    assert [c["id"] for c in out["completed_since"]] == ["5"]
    assert "edit_log_ids" not in out


# ---------------------------------------------------------------------------
# TECH-56 (2026/10/30): a read-back between the coach's edit and lo_diff_week
# must not swallow the edit (Justin 10/29 swim body, 10/31 long-ride structure)
# ---------------------------------------------------------------------------

_SWIM_OLD = "- 200公尺@75-80%, 3趟, 間休20秒\n－－\n說明"
_SWIM_NEW = "- 150公尺@80-85%, 4趟, 間休20秒\n－－\n說明"


@pytest.mark.asyncio
async def test_readback_in_between_keeps_the_coach_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TP_LO_LEARNING_DIR", str(tmp_path / "learn"))
    old = _row("5", "2026-10-29", title="力量耐力", sport="Swim", desc=_SWIM_OLD)
    save_snapshot([old], "2026-10-26", "2026-11-01")            # our build read-back
    new = dict(old, description=_SWIM_NEW)
    save_snapshot([new], "2026-10-26", "2026-11-01")            # some other read-back
    assert "5" in load_snapshot()["pending_before"]
    week = {"success": True, "rows": [new], "week_load": {}}
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate", AsyncMock(return_value=week)):
        out = await lo_diff_week("2026-10-26", "2026-11-01", render=False)
    assert out["changed"][0]["id"] == "5" and "body" in out["changed"][0]["changes"]
    assert out["caught_from_readbacks"][0]["id"] == "5"
    assert len(out["edit_log_ids"]) == 1
    assert "pending_before" not in load_snapshot()             # reported once, then cleared
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate", AsyncMock(return_value=week)):
        again = await lo_diff_week("2026-10-26", "2026-11-01", render=False)
    assert again["changed"] == []


@pytest.mark.asyncio
async def test_absorbed_structure_change_reaches_changed(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TP_LO_LEARNING_DIR", str(tmp_path / "learn"))
    old = _row("7", "2026-10-31", title="長距離騎乘", desc="- 2小時@172~191W\n－－\n說明", sw=None)
    save_snapshot([old], "2026-10-26", "2026-11-01")
    new = dict(old, structured_workout=ABU_1003, tss_planned=120.9)
    save_snapshot([new], "2026-10-26", "2026-11-01")            # absorbed
    week = {"success": True, "rows": [new], "week_load": {}}
    settings = {"settings": {"powerZones": [{"workoutTypeId": 2, "threshold": 265}], "speedZones": []}}
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate", AsyncMock(return_value=week)), \
         patch("tp_mcp.tools.settings.tp_get_athlete_settings", AsyncMock(return_value=settings)):
        out = await lo_diff_week("2026-10-26", "2026-11-01")
    assert out["changed"][0]["changes"]["structure"] is True
    assert out["edit_log_ids"]
    assert "stale_unexplained" not in out                      # explained by the change above


def test_our_own_write_then_readback_is_not_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    old = _row("5", "2026-10-29", sport="Swim", desc=_SWIM_OLD)
    save_snapshot([old], "2026-10-26", "2026-11-01")
    mine = dict(old, description=_SWIM_NEW)
    upsert_snapshot_rows([mine], only_fields={"description"})
    save_snapshot([mine], "2026-10-26", "2026-11-01")
    assert "pending_before" not in load_snapshot()


def test_tp_recomputing_tss_is_not_a_human_edit(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    old = _row("3", "2026-10-28", sport="Run", desc="- 10公里@5:10~4:55/km\n－－\n說明", tss=70.0)
    save_snapshot([old], "2026-10-26", "2026-11-01")
    save_snapshot([dict(old, tss_planned=73.4)], "2026-10-26", "2026-11-01")
    assert "pending_before" not in load_snapshot()


@pytest.mark.asyncio
async def test_stale_body_without_a_change_is_flagged(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path / "snap"))
    monkeypatch.setenv("TP_LO_LEARNING_DIR", str(tmp_path / "learn"))
    row = _row("7", "2026-10-31", title="長距離騎乘", desc="- 2小時@172~191W\n－－\n說明",
               sw=ABU_1003, tss=120.9)
    save_snapshot([row], "2026-10-26", "2026-11-01")
    week = {"success": True, "rows": [row], "week_load": {}}
    settings = {"settings": {"powerZones": [{"workoutTypeId": 2, "threshold": 265}], "speedZones": []}}
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate", AsyncMock(return_value=week)), \
         patch("tp_mcp.tools.settings.tp_get_athlete_settings", AsyncMock(return_value=settings)):
        out = await lo_diff_week("2026-10-26", "2026-11-01")
    assert out["changed"] == [] and out["stale_unexplained"] == ["7"]
