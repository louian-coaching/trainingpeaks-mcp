"""Tests for tools/lo_weekly_plus.py — 週檢優化 ④⑤⑦（2026/12/14）."""

from __future__ import annotations

import json

from tp_mcp.tools.lo_weekly import assess
from tp_mcp.tools.lo_weekly_plus import (count_main_done, distance_test_validity, load_baseline,
                                         main_set_spec, ramp_validity, recheck_changes)


def _step(name, unit, val, lo, hi, cls="active"):
    return {"name": name, "type": "step", "length": {"value": val, "unit": unit},
            "targets": [{"minValue": lo, "maxValue": hi}], "intensityClass": cls}


BULLET_SW = {"structure": [
    {"type": "step", "length": {"value": 1, "unit": "repetition"}, "steps": [_step("暖身", "meter", 2000, 75, 85, "warmUp")]},
    {"type": "repetition", "length": {"value": 3, "unit": "repetition"},
     "steps": [_step("喚醒", "second", 30, 115, 120), _step("慢跑恢復", "second", 90, 60, 70, "rest")]},
    {"type": "repetition", "length": {"value": 8, "unit": "repetition"},
     "steps": [_step("600公尺", "meter", 600, 115, 120), _step("恢復", "second", 120, 50, 65, "rest")]},
]}


def test_main_set_spec_skips_activation():
    spec = main_set_spec(BULLET_SW)
    assert spec == {"name": "600公尺", "unit": "meter", "length": 600.0, "reps": 8}


def test_main_set_spec_none_for_easy():
    assert main_set_spec({"structure": [{"type": "step", "length": {"value": 1, "unit": "repetition"},
                                         "steps": [_step("有氧", "second", 3600, 65, 75)]}]}) is None


def test_count_main_done_from_device_laps():
    # 12/08 Bullet: elapsed fallback, 8 laps of ~0.6 km between short recoveries
    laps = [{"lap": 1, "len_s": 300, "km": 0.86}, {"lap": 2, "len_s": 340, "km": 1.0}]
    for i in range(8):
        laps += [{"lap": 10 + 2 * i, "len_s": 118, "km": 0.6 + (0.01 if i % 2 else -0.01)},
                 {"lap": 11 + 2 * i, "len_s": 119, "km": 0.08}]
    got = count_main_done({"align": "elapsed", "device_laps": laps}, main_set_spec(BULLET_SW))
    assert got == {"done": 8, "of": 8, "basis": "device_laps"}


def test_count_main_done_from_aligned_segments():
    segs = [{"name": f"600公尺 #{i}", "samples": 100 if i <= 6 else 0} for i in range(1, 9)]
    got = count_main_done({"align": "laps", "segments": segs}, main_set_spec(BULLET_SW))
    assert got == {"done": 6, "of": 8, "basis": "laps"}


def _ramp(rows):
    return {"align": "laps", "segments": [{"name": n, "samples": smp, "avg_power": p, "avg_cadence": c}
                                          for n, smp, p, c in rows]}


def test_ramp_invalid_like_alison_1212():
    v = ramp_validity(_ramp([("熱身騎", 299, 76, 36), ("100W", 60, 67, 33), ("120W", 60, 50.7, 28),
                             ("140W", 60, 54.5, 25), ("160W", 60, 72, 30), ("180W", 60, 41.7, 26)]))
    assert v["validity"] == "無效" and "100W→67" in v["reason"]


def test_ramp_valid_estimate_and_low_cadence_flag():
    rows = [(f"{w}W", 60, w + 2, 88) for w in range(100, 300, 20)] + [("300W", 35, 280, 80)]
    v = ramp_validity(_ramp(rows))
    assert v["validity"] == "有效" and v["best_1min_w"] == 282 and v["ftp_estimate"] == 212
    rows[-2] = ("280W", 60, 282, 62)
    assert ramp_validity(_ramp(rows))["validity"] == "待人工判"


def test_distance_test_validity():
    assert distance_test_validity({"sport": "Run", "title": "5公里測驗", "unit": "km", "actual": 5.02,
                                   "planned": 12.0})["validity"] == "有效"
    assert distance_test_validity({"sport": "Run", "title": "5公里測驗", "unit": "km", "actual": 4.1,
                                   "planned": 12.0})["validity"] == "無效"
    assert distance_test_validity({"sport": "Swim", "title": "CSS 測驗"})["validity"] == "待人工判"


def test_assess_main_set_full_is_not_incomplete():
    review = {"today": "2026-12-11", "workouts": [],
              "incomplete": [{"date": "2026-12-08", "sport": "Run", "title": "速度間歇", "done_pct": 80.0}]}
    row = assess(review, {}, {"totals": {"tss_planned_tri": 600}}, None,
                 main_sets={"12-08 Run 速度間歇": {"done": 8, "of": 8, "basis": "device_laps"}})
    assert not any("未完成" in f for f in row["flags"])
    assert any("主組全做8/8" in n for n in row["notes"])
    row = assess(review, {}, {"totals": {"tss_planned_tri": 600}}, None,
                 main_sets={"12-08 Run 速度間歇": {"done": 6, "of": 8, "basis": "laps"}})
    assert any("未完成1堂" in f for f in row["flags"]) and any("主組6/8" in n for n in row["notes"])


def test_assess_invalid_test_flags():
    review = {"today": "2026-12-13", "workouts": [
        {"id": 9, "date": "2026-12-12", "sport": "Bike", "title": "Ramp Test 階梯測試", "type": "completed"}]}
    row = assess(review, {}, {"totals": {"tss_planned_tri": 200}}, None,
                 test_checks={"9": {"validity": "無效", "reason": "x"}})
    assert row["review"]["tests_done"][0]["validity"] == "無效"
    assert any(f.startswith("測驗數據無效") for f in row["flags"]) and row["level"] == "yellow"


def test_recheck_changes_and_baseline(tmp_path):
    old = {"recheck": ["12-12 Bike 長距離騎乘", "12-13 Run 長跑"], "level": "red",
           "review": {"missed": ["12-09 Run 變速跑"]}, "fitness": {"tsb": -39.2}}
    new = {"level": "red", "review": {"missed": ["12-09 Run 變速跑", "12-13 Run 長跑"]},
           "fitness": {"tsb": -33.0}, "target_diff": {"n": 1}}
    ch = recheck_changes(old, new)
    assert "12-12 Bike 長距離騎乘：已做" in ch and "12-13 Run 長跑：沒做" in ch
    assert "新漏課：12-13 Run 長跑" in ch and "TSB -39.2 → -33.0" in ch and "目標週教練改 1 堂" in ch
    assert recheck_changes(new | {"recheck": []}, new | {"recheck": []}) == ["目標週教練改 1 堂"]
    (tmp_path / "A.json").write_text(json.dumps({"athlete": "123", "check": old}), encoding="utf-8")
    (tmp_path / "A_hist.json").write_text(json.dumps({"workouts": []}), encoding="utf-8")
    assert list(load_baseline(tmp_path)) == ["123"]
