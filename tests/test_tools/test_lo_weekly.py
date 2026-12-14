"""Tests for tools/lo_weekly.py — the one-call 週檢."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.context import athlete_override
from tp_mcp.tools.lo_weekly import assess, lo_weekly_check


def _w(date, sport="Bike", type_="planned", tss_p=None, tss_a=None, dur_p=1.0, dur_a=None, title="課"):
    return {"id": f"{date}{sport}{title}", "date": date, "title": title, "type": type_, "sport": sport,
            "duration_planned": dur_p, "duration_actual": dur_a, "distance_planned_km": None,
            "distance_actual_km": None, "tss_planned": tss_p, "tss_actual": tss_a, "description": ""}


# Week data keyed by window start, per athlete.
WEEKS = {
    "Alice": {
        "2026-09-28": [_w("2026-09-29", tss_p=100, type_="completed", dur_a=1.0, tss_a=95),
                       _w("2026-09-30", sport="Run", tss_p=60, title="節奏跑"),        # missed
                       _w("2026-10-03", sport="Swim", tss_p=40, title="有氧游"),       # pending today
                       _w("2026-10-04", tss_p=200, title="長騎"),
                       _w("2026-10-01", sport="Strength", tss_p=50, title="肌力", type_="completed", dur_a=1.0)],
        "2026-10-05": [_w("2026-10-07", tss_p=230), _w("2026-10-09", tss_p=230),
                       _w("2026-10-08", sport="Strength", tss_p=80, title="肌力")],
    },
}


def _fake_workouts(start_date, end_date, workout_filter="all"):
    who = athlete_override.get()
    data = WEEKS.get(who, {})
    rows = [w for start, ws in data.items() for w in ws if start_date <= w["date"] <= end_date]
    return {"workouts": rows, "count": len(rows)}


def _fake_profile():
    who = athlete_override.get()
    if who == "Nobody":
        return {"isError": True, "error_code": "NOT_FOUND", "message": "no"}
    return {"name": {"alice": "Alice Wang", "bob": "Robert Lin"}.get(who.lower(), who), "athlete_id": 7}


FIT = {"current": {"ctl": 60.0, "atl": 85.0, "tsb": -25.0},
       "daily_data": [{"ctl": 57.0}, {"ctl": 60.0}]}


@pytest.fixture
def patched():
    with patch("tp_mcp.tools.workouts.tp_get_workouts", AsyncMock(side_effect=_fake_workouts)), \
         patch("tp_mcp.tools.profile.tp_get_profile", AsyncMock(side_effect=_fake_profile)), \
         patch("tp_mcp.tools.fitness.tp_get_fitness", AsyncMock(return_value=FIT)) as fit:
        yield fit


@pytest.mark.asyncio
async def test_one_call_covers_review_load_and_fitness(patched, tmp_path):
    out = await lo_weekly_check(["Alice"], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11",
                                today="2026-10-03", save_dir=str(tmp_path), detail="rows")
    assert out["windows"]["prev_full_week"] == ["2026-09-28", "2026-10-04"]
    row = out["athletes"][0]
    assert row["athlete_name"] == "Alice Wang"
    assert row["review"]["missed"] == ["09-30 Run 節奏跑"]
    assert row["review"]["pending_today"] == ["Swim 有氧游"]
    # previous FULL week (incl. Sunday 長騎), tri only — strength 50 left out
    assert row["load"]["prev_week_planned_tri"] == 400
    assert row["load"]["target_planned_tri"] == 460
    assert row["load"]["change_pct"] == 15.0
    assert row["load"]["target_planned_other"] == 80
    assert row["fitness"]["ctl_change_7d"] == 3.0
    assert "TSB -25.0" in row["flags"] and "漏課1堂" in row["flags"]
    # 11/17: one of the two tri sessions due so far was missed = 50% by volume (< 70%) → red;
    # today's swim is pending, not part of the denominator.
    assert row["review"]["volume_pct"] == 50 and row["level"] == "red"
    saved = json.loads((tmp_path / "Alice_Wang.json").read_text())
    assert saved["target"]["totals"]["tss_planned_tri"] == 460
    assert "Alice Wang" in out["table"]
    patched.assert_awaited_with(start_date="2026-09-26", end_date="2026-10-03")


@pytest.mark.asyncio
async def test_unresolvable_athlete_is_an_error_row_not_a_crash(patched):
    out = await lo_weekly_check(["Alice", "Nobody"], "2026-09-28", "2026-10-03",
                                "2026-10-05", "2026-10-11", today="2026-10-03")
    assert out["athletes"][0]["athlete"] == "Nobody"       # errors sort first
    assert out["athletes"][0]["level"] == "error"
    assert out["levels"]["error"] == 1 and out["count"] == 2


@pytest.mark.asyncio
async def test_identity_mismatch_is_flagged_red(patched):
    out = await lo_weekly_check(["Bob"], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11",
                                today="2026-10-03")
    row = out["athletes"][0]
    assert row["level"] == "red" and row["flags"][0].startswith("身分待確認")


@pytest.mark.asyncio
async def test_override_is_restored_after_the_batch(patched):
    assert athlete_override.get() is None
    await lo_weekly_check(["Alice"], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11")
    assert athlete_override.get() is None


@pytest.mark.asyncio
async def test_bad_dates_and_empty_list_are_rejected():
    assert (await lo_weekly_check([], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11"))["isError"]
    assert (await lo_weekly_check(["A"], "2026-9-28", "x", "2026-10-05", "2026-10-11"))["isError"]


def _summ(tri, other=0.0, workouts=(), **lists):
    return {"workouts": list(workouts), "totals": {"tss_planned_tri": tri, "tss_planned_other": other}, **lists}


def _row(date, sport, title, planned, unit, done_pct=None, type_="planned", tss_a=None):
    r = {"date": date, "sport": sport, "title": title, "planned": planned, "unit": unit, "type": type_}
    if done_pct is not None:
        r["done_pct"] = done_pct
        r["type"] = "completed"
    if tss_a is not None:
        r["tss_actual"] = tss_a
    return r


def test_assess_ramp_is_a_signal_only_when_last_week_was_not_absorbed():
    done = [_row("2026-11-10", "Bike", "閾值間歇", 60, "min", 100.0)]
    half = [_row("2026-11-10", "Bike", "閾值間歇", 60, "min", 100.0),
            _row("2026-11-12", "Run", "節奏跑", 10, "km")]
    miss = [{"date": "2026-11-12", "sport": "Run", "title": "節奏跑", "planned": 10, "unit": "km"}]
    ok = assess(_summ(0, workouts=done), _summ(300), _summ(420), None)             # +40%, 100% done
    assert ok["level"] == "green" and "下週tri +40%" in ok["notes"]
    bad = assess(_summ(0, workouts=half, missed=miss), _summ(300), _summ(420), None)  # 52% done
    assert bad["level"] == "red" and "下週tri +40%" in bad["flags"]
    assert bad["review"]["volume_pct"] == 52
    row = assess(_summ(0), _summ(300), _summ(0), None)
    assert "下週未排課" in row["flags"]
    assert assess(_summ(0), _summ(300), _summ(320), None)["level"] == "green"
    assert assess(_summ(0), _summ(400), _summ(300), None)["flags"] == []            # smaller week: never a flag


def test_assess_unpaired_file_counts_as_done_same_day_then_adjacent_day():
    ws = [_row("2026-11-10", "Bike", "有氧耐力", 75, "min"), _row("2026-11-14", "Bike", "長距離騎乘", 90, "min")]
    missed = [{"date": w["date"], "sport": "Bike", "title": w["title"], "planned": w["planned"], "unit": "min"}
              for w in ws]
    unplanned = [{"date": "2026-11-11", "sport": "Bike", "title": "Road Cycling", "actual": 89.8, "unit": "min"},
                 {"date": "2026-11-14", "sport": "Bike", "title": "Road Cycling", "actual": 45.0, "unit": "min"},
                 {"date": "2026-11-12", "sport": "Other", "title": "Yoga", "actual": 20.0, "unit": "min"},
                 {"date": "2026-11-13", "sport": "Run", "title": "Running", "actual": 8.0, "unit": "min"}]
    r = assess(_summ(0, workouts=ws, missed=missed, unplanned=unplanned), _summ(200), _summ(200), None)
    assert r["review"]["missed"] == [] and len(r["review"]["matched_unplanned"]) == 2
    assert r["review"]["volume_pct"] == 73                     # (75 + 45) / 165
    assert r["review"]["unplanned"] == [] and r["review"]["other_activities"] == 1
    assert r["flags"] == [] and "短活動1筆" in r["notes"] and r["level"] == "green"


def test_assess_week_types_and_key_sessions():
    easy = [{"date": "2026-11-13", "sport": "Run", "title": "輕鬆跑", "planned": 40, "unit": "min"},
            {"date": "2026-11-13", "sport": "Strength", "title": "力量訓練", "planned": 60, "unit": "min"}]
    big = [_row("2026-11-10", "Bike", "長距離騎乘", 300, "min", 100.0), _row("2026-11-13", "Run", "輕鬆跑", 40, "min")]
    r = assess(_summ(0, workouts=big, missed=easy), _summ(300), _summ(300), None)
    assert r["level"] == "yellow" and "漏課2堂" in r["flags"]                       # two easy misses: not red
    off = assess(_summ(0, workouts=big, missed=easy), _summ(100), _summ(300), None, week_type="off_season")
    assert off["level"] == "green" and "可選課未做2堂" in off["notes"]
    gap = assess(_summ(0, workouts=big, missed=easy), _summ(100), _summ(300), None, week_type="data_gap")
    assert gap["flags"] == ["資料缺口"] and gap["level"] == "yellow"
    race = assess(_summ(0, workouts=[_row("2026-11-10", "Run", "節奏跑", 10, "km", 60.0)]),
                  _summ(100), _summ(300), None, week_type="post_race")
    assert "下週tri +200%" in race["notes"] and race["level"] == "green"


def test_assess_flags_identical_tss_as_duplicate_upload():
    ws = [_row("2026-11-15", "Run", "有氧耐力", 14, "km", 100.1, tss_a=90.95),
          {"date": "2026-11-15", "sport": "Run", "title": "Running", "planned": None, "unit": "min",
           "actual": 72.4, "type": "completed", "tss_actual": 90.95}]
    r = assess(_summ(0, workouts=ws), _summ(100), _summ(100), None)
    assert r["review"]["duplicates"] == ["11-15 Run Running"] and "疑似重複檔1筆" in r["flags"]


@pytest.mark.asyncio
async def test_with_save_dir_the_response_is_the_table_only(patched, tmp_path):
    out = await lo_weekly_check(["Alice"], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11",
                                today="2026-10-03", save_dir=str(tmp_path), week_types={"Alice": "post_race"})
    assert "athletes" not in out and out["errors"] == [] and "賽後" in out["table"]
    saved = json.loads((tmp_path / "Alice_Wang.json").read_text())
    assert saved["check"]["week_type"] == "post_race"
    bad = await lo_weekly_check(["Alice"], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11",
                                week_types={"Alice": "holiday"})
    assert bad["error_code"] == "INVALID_ARGS"


@pytest.mark.asyncio
async def test_a_failure_while_assessing_is_an_error_row_with_the_reason(patched, monkeypatch):
    from tp_mcp.tools import lo_weekly

    def boom(*a, **k):
        raise ValueError("bad row")
    monkeypatch.setattr(lo_weekly, "assess", boom)
    out = await lo_weekly_check(["Alice"], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11",
                                today="2026-10-03")
    row = out["athletes"][0]
    assert row["level"] == "error" and "ValueError: bad row" in row["flags"][0]


# ---------------------------------------------------------------------------
# 2026/11/28 週檢降噪：deload 基準、已裁示、測驗待判讀、待複查、上次下水、教練改後
# ---------------------------------------------------------------------------

from tp_mcp.tools.lo_review import summarize_workouts  # noqa: E402
from tp_mcp.tools.lo_weekly import _table, light_diff  # noqa: E402


def _sum(rows, today="2026-11-28"):
    return summarize_workouts(rows, today=today)


def _done(date, sport="Bike", tss=80, title="有氧耐力", dur=1.0):
    return _w(date, sport=sport, type_="completed", tss_p=tss, tss_a=tss, dur_p=dur, dur_a=dur, title=title)


def test_deload_compares_with_week_before():
    review = _sum([_done("2026-11-24", tss=250), _done("2026-11-26", tss=250)])     # 500, all done
    target = _sum([_w("2026-12-01", tss_p=350), _w("2026-12-03", tss_p=350)])       # 700 = +40% vs deload
    base = _sum([_done("2026-11-17", tss=340), _done("2026-11-19", tss=340)])       # 680 → +3%
    plain = assess(review, review, target, None)
    assert any("下週tri" in n for n in plain["notes"])                               # done 100% → note only
    row = assess(review, review, target, None, week_type="deload", baseline=base)
    assert row["load"]["baseline_planned_tri"] == 680
    assert row["load"]["baseline_change_pct"] == pytest.approx(2.9, abs=0.1)
    assert not any("下週tri" in x for x in row["flags"] + row["notes"])              # +3% is nothing
    assert row["level"] == "green"


def test_deload_still_flags_a_real_ramp_after_a_poor_week():
    review = _sum([_done("2026-11-24", tss=250), _w("2026-11-25", tss_p=120, title="節奏騎"),
                   _w("2026-11-26", tss_p=130, title="長騎")])                       # 2 key sessions missed
    target = _sum([_w("2026-12-01", tss_p=450), _w("2026-12-03", tss_p=450)])       # 900
    base = _sum([_done("2026-11-17", tss=300), _done("2026-11-19", tss=300)])       # 600 → +50%
    row = assess(review, review, target, None, week_type="deload", baseline=base)
    assert any("對上上週" in f for f in row["flags"])
    assert row["level"] == "red"


def test_deload_without_baseline_is_a_note():
    review = _sum([_done("2026-11-24", tss=250)])
    target = _sum([_w("2026-12-01", tss_p=400)])
    row = assess(review, review, target, None, week_type="deload", baseline=None)
    assert any("無上上週可比" in n for n in row["notes"]) and not row["flags"]


def test_ack_moves_red_to_ack_and_keeps_raw_level():
    review = _sum([_w("2026-11-24", tss_p=100, title="節奏騎"), _w("2026-11-25", sport="Run", tss_p=90, title="長跑")])
    target = _sum([_w("2026-12-01", tss_p=100)])
    row = assess(review, review, target, None, ack="11/26 教練：家裡忙，照上週量")
    assert row["level"] == "ack" and row["level_raw"] == "red"
    assert "A|" in _table([{**row, "athlete": "x"}]) and "已裁示" in _table([{**row, "athlete": "x"}])
    calm = assess(_sum([_done("2026-11-24")]), _sum([_done("2026-11-24")]), _sum([_w("2026-12-01", tss_p=80)]),
                  None, ack="11/26 教練裁示")
    assert calm["level"] == "green" and "level_raw" not in calm


def test_tests_done_and_recheck():
    week = [_done("2026-11-26", title="Ramp Test 階梯測試"), _done("2026-11-27", sport="Run", title="輕鬆跑"),
            _w("2026-11-28", sport="Run", tss_p=120, title="長跑"),                 # today, not recorded yet
            _w("2026-11-29", tss_p=150, title="長距離騎乘"),                        # tomorrow, same week
            _w("2026-11-29", sport="Run", tss_p=30, title="輕鬆跑")]                # easy → not a recheck
    review = _sum([w for w in week if w["date"] <= "2026-11-28"])
    prev = _sum(week)
    row = assess(review, prev, _sum([_w("2026-12-01", tss_p=100)]), None)
    assert [t["title"] for t in row["review"]["tests_done"]] == ["Ramp Test 階梯測試"]
    assert any("測驗待判讀" in n for n in row["notes"])
    assert len(row["recheck"]) == 2 and "長跑" in row["recheck"][0] and "長距離騎乘" in row["recheck"][1]


def test_test_with_no_session_in_that_sport_is_flagged():
    review = _sum([_done("2026-11-24")])
    target = _sum([_w("2026-11-30", sport="Swim", tss_p=38, title="CSS測驗"), _w("2026-12-02", sport="Swim", tss_p=38)])
    row = assess(review, review, target, None, last={"Swim": "2026-11-20", "Bike": "2026-11-24"}, history_days=14)
    assert any("測驗前10天未練" in f for f in row["flags"])
    assert any("游泳8天未下水" in n for n in row["notes"])
    assert row["last_session"] == {"Swim": "2026-11-20", "Bike": "2026-11-24", "Run": None}
    # the swap the coach approved on 11/28: an aerobic swim first, the test two days later
    swapped = _sum([_w("2026-11-30", sport="Swim", tss_p=38), _w("2026-12-02", sport="Swim", tss_p=38, title="CSS測驗")])
    ok = assess(review, review, swapped, None, last={"Swim": "2026-11-20"}, history_days=14)
    assert not any("測驗前" in f for f in ok["flags"])


def test_light_diff():
    snap = {"updated": "2026-11-25T15:17:13", "workouts": {
        "1": {"id": "1", "date": "2026-12-06", "sport": "Run", "title": "上海馬拉松", "tss_planned": 229.5,
              "duration_planned": 3.6, "description": "- 30公里@5:22~5:02/km"},
        "2": {"id": "2", "date": "2026-12-01", "sport": "Bike", "title": "有氧耐力", "tss_planned": 50.0,
              "duration_planned": 1.0, "description": "a"},
        "3": {"id": "3", "date": "2026-12-02", "sport": "Swim", "title": "有氧耐力", "tss_planned": 30.0},
        "9": {"id": "9", "date": "2026-11-20", "sport": "Run", "title": "不在窗內", "tss_planned": 1.0}}}
    now = [{"id": 1, "date": "2026-12-06T00:00:00", "sport": "Run", "title": "上海馬拉松", "type": "planned",
            "tss_planned": 260.8, "duration_planned": 3.6178, "description": "- 30公里@5:27~5:02/km"},
           {"id": 2, "date": "2026-12-01", "sport": "Bike", "title": "有氧耐力", "type": "planned",
            "tss_planned": 50.0, "duration_planned": 1.0, "description": "a\r\n"},
           {"id": 4, "date": "2026-12-03", "sport": "Bike", "title": "輕鬆騎", "type": "planned", "tss_planned": 30.0},
           {"id": 5, "date": "2026-12-03", "sport": "Run", "title": "Running", "type": "completed"}]
    d = light_diff(snap, now, "2026-11-30", "2026-12-06")
    assert d["baseline"] == "2026-11-25T15:17:13" and d["n"] == 3
    assert len(d["changed"]) == 1 and "TSS 229.5→260.8" in d["changed"][0] and "課表文字" in d["changed"][0]
    assert len(d["added"]) == 1 and "輕鬆騎" in d["added"][0]
    assert len(d["deleted"]) == 1 and "Swim" in d["deleted"][0]
    assert light_diff({"workouts": {}}, now, "2026-11-30", "2026-12-06") == {"baseline": None}


def _swim(date, type_="completed", plan_m=None, act_km=None, title="有氧耐力", dur_a=0.4, tss_p=None):
    return {"id": f"{date}{title}{act_km}", "date": date, "title": title, "type": type_, "sport": "Swim",
            "duration_planned": 1.0 if plan_m else None, "duration_actual": dur_a,
            "distance_planned_km": plan_m / 1000 if plan_m else None, "distance_actual_km": act_km,
            "tss_planned": tss_p, "tss_actual": 20.0, "description": ""}


def test_device_named_fragments_join_an_unfinished_session():
    # Yema 11/25: 2100 m planned, 1000 m paired, two more files named by the watch.
    rows = [_swim("2026-11-25", plan_m=2100, act_km=1.0, tss_p=35), _swim("2026-11-25", act_km=0.9, title="Lap Swimming"),
            _swim("2026-11-25", act_km=0.2, title="Lap Swimming")]
    s = _sum(rows)
    assert len(s["merged_fragments"]) == 2 and not s.get("unplanned") and not s.get("incomplete")
    host = next(w for w in s["workouts"] if w["title"] == "有氧耐力")
    assert host["actual"] == 2100 and host["done_pct"] == 100.0


def test_device_named_file_stays_separate_when_the_session_is_full_or_would_overshoot():
    full = _sum([_swim("2026-11-25", plan_m=2000, act_km=2.0, tss_p=35), _swim("2026-11-25", act_km=1.5, title="Lap Swimming")])
    assert not full.get("merged_fragments") and len(full["unplanned"]) == 1
    over = _sum([_swim("2026-11-25", plan_m=2000, act_km=1.0, tss_p=35), _swim("2026-11-25", act_km=3.0, title="Open Water Swimming")])
    assert not over.get("merged_fragments") and len(over["unplanned"]) == 1
    named = _sum([_swim("2026-11-25", plan_m=2000, act_km=1.0, tss_p=35), _swim("2026-11-25", act_km=0.8, title="泳班")])
    assert not named.get("merged_fragments")


async def test_lo_weekly_check_new_arguments(tmp_path):
    with patch("tp_mcp.tools.workouts.tp_get_workouts", new=AsyncMock(side_effect=_fake_workouts)), \
         patch("tp_mcp.tools.fitness.tp_get_fitness", new=AsyncMock(return_value={"isError": True})), \
         patch("tp_mcp.tools.lo_review.athlete_identity", new=AsyncMock(return_value={"athlete_name": "Alice", "athlete_id": 1})), \
         patch("tp_mcp.tools.lo_sync.snapshot_dir", return_value=tmp_path / "snaps"):
        out = await lo_weekly_check(athletes=["Alice"], review_start="2026-09-28", review_end="2026-10-03",
                                    target_start="2026-10-05", target_end="2026-10-11", today="2026-10-03",
                                    save_dir=str(tmp_path), week_types={"Alice": "deload"},
                                    acknowledged={"Alice": "10/02 教練：照排"})
    assert out["levels"]["ack"] + out["levels"]["green"] == 1
    assert "Alice" in out["recheck"] and any("長騎" in x for x in out["recheck"]["Alice"])
    assert out["tests_done"] == {} and out["coach_changed"] == {}
    saved = json.loads((tmp_path / "Alice.json").read_text(encoding="utf-8"))
    assert saved["check"]["target_diff"] == {"baseline": None} and "baseline_week" in saved
    assert "教練改" in out["table"].splitlines()[0]


@pytest.mark.asyncio
async def test_week_type_alias_and_recheck_mode(patched, tmp_path):
    """12/14 週檢優化⑥⑦: card aliases (taper) are accepted; baseline_dir reports only changes."""
    first = tmp_path / "first"
    out = await lo_weekly_check(["Alice"], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11",
                                today="2026-10-03", save_dir=str(first), week_types={"Alice": "taper"},
                                target_diff=False)
    assert "isError" not in out and "減量" in out["table"]
    again = await lo_weekly_check(["Alice"], "2026-09-28", "2026-10-03", "2026-10-05", "2026-10-11",
                                  today="2026-10-03", save_dir=str(tmp_path / "second"),
                                  baseline_dir=str(first), target_diff=False)
    # nothing changed between the two reads → no row, empty report
    assert again["recheck_report"] == {} and again["count"] == 0
