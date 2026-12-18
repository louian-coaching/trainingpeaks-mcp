"""2026/12/18 自動排課首跑檢討（教練核准設計稿）：誤報修正、整輪改課收帳、照圖同步。"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.context import athlete_override
from tp_mcp.tools.lo_render import compare_body, is_aux_line, render_body_lines, render_for_workout
from tp_mcp.tools.lo_sync import (
    MAX_DIFF_BATCH,
    lo_diff_week,
    lo_diff_weeks_batch,
    lo_sync_from_structure,
    roster_ids,
    save_snapshot,
    stale_explanation_numbers,
)


def step(sec=None, m=None, lo=50, hi=65, cls="active"):
    ln = {"value": m, "unit": "meter"} if m is not None else {"value": sec, "unit": "second"}
    return {"length": ln, "targets": [{"minValue": lo, "maxValue": hi}], "intensityClass": cls}


def single(st):
    return {"type": "step", "length": {"value": 1, "unit": "repetition"}, "steps": [st]}


def rep(n, *sts):
    return {"type": "repetition", "length": {"value": n, "unit": "repetition"}, "steps": list(sts)}


TH = {"bike_ftp": 265.0, "run_pace_sec": 268.0}
SETTINGS = {"settings": {"powerZones": [{"workoutTypeId": 2, "threshold": 265}],
                         "speedZones": [{"workoutTypeId": 3, "threshold": 3.7313}]}}
EASY_40 = {"primaryIntensityMetric": "percentOfThresholdPace", "primaryLengthMetric": "duration",
           "structure": [single(step(2400, lo=60, hi=75))]}
EASY_50 = {"primaryIntensityMetric": "percentOfThresholdPace", "primaryLengthMetric": "duration",
           "structure": [single(step(3000, lo=60, hi=75))]}
AUX = ("- 彈力帶側向行走（螃蟹步）左右各10步 2組\n- 靠牆臀中肌等長左右各30秒\n- 單腿站立平衡左右各30秒\n")
EASY_BODY = AUX + "- 伸展\n- 輕鬆慢跑40分鐘，配速不限，以能夠只以鼻子呼吸為原則。\n- 伸展\n"


def tempo(reps):
    return {"primaryIntensityMetric": "percentOfFtp", "primaryLengthMetric": "duration", "structure": [
        single(step(600, lo=50, hi=65, cls="warmUp")),
        rep(reps, step(360, lo=85, hi=95), step(180, lo=50, hi=60, cls="rest")),
        single(step(300, lo=50, hi=60, cls="coolDown"))]}


TEMPO_BODY = "- 熱身騎10分鐘@133~172W\n- 6分鐘@225~252W+恢復3分鐘@133~159W, 4組\n- 緩騎5分鐘@133~159W\n"


def row(i, title, sport, desc, sw, date="2026-12-22", km=None):
    return {"id": i, "date": date, "title": title, "sport": sport, "description": desc,
            "tss_planned": 50.0, "duration_planned": 1.0, "distance_planned_km": km, "structured_workout": sw}


# ---------------------------------------------------------------------------
# 誤報修正
# ---------------------------------------------------------------------------


def test_aux_lines_do_not_make_the_body_stale():
    assert is_aux_line("- 靠牆臀中肌等長左右各30秒") and not is_aux_line("- 30秒@297~315W（100~120rpm）")
    c = compare_body(EASY_BODY, render_body_lines(EASY_40, "Run", TH, "輕鬆跑"))
    assert c["in_sync"] is True and c["changed_lines"] == []
    assert c["suggested_body"] == EASY_BODY


def test_aux_lines_stay_in_place_when_the_graph_changed():
    c = compare_body(EASY_BODY, render_body_lines(EASY_50, "Run", TH, "輕鬆跑"))
    assert c["in_sync"] is False
    assert c["suggested_body"].startswith(AUX + "- 伸展\n- 輕鬆慢跑50分鐘")
    assert [x for x in c["changed_lines"] if "old" in x] == [
        {"old": "- 輕鬆慢跑40分鐘，配速不限，以能夠只以鼻子呼吸為原則。"}]


def test_test_workouts_are_not_rendered():
    for title in ("5公里測驗", "Ramp Test 階梯測試", "20分鐘FTP測試"):
        r = render_for_workout(row("1", title, "Run", "- 手寫的測驗流程\n－－\n說明", EASY_40), TH)
        assert r["renderable"] is False and "test workout" in r["reason"]


@pytest.mark.asyncio
async def test_diff_week_no_longer_lists_them_as_stale(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    rows = [row("1", "輕鬆跑", "Run", EASY_BODY + "－－\n說明", EASY_40),
            row("2", "5公里測驗", "Run", "- 暖身跑5分鐘+伸展\n- 5公里全力\n－－\n說明", EASY_40)]
    save_snapshot(rows, "2026-12-21", "2026-12-27")
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate",
               AsyncMock(return_value={"success": True, "rows": rows})), \
         patch("tp_mcp.tools.settings.tp_get_athlete_settings", AsyncMock(return_value=SETTINGS)):
        out = await lo_diff_week("2026-12-21", "2026-12-27")
    assert out["stale_bodies"] == [] and "stale_unexplained" not in out


def _fartlek(rest_lo, rest_hi, work_s=180, rest_cls="rest"):
    return {"primaryIntensityMetric": "percentOfThresholdPace", "primaryLengthMetric": "duration", "structure": [
        single(step(300, lo=65, hi=75, cls="warmUp")),
        rep(5, step(work_s, lo=90, hi=93), step(180, lo=rest_lo, hi=rest_hi, cls=rest_cls)),
        single(step(300, lo=60, hi=70, cls="coolDown"))]}


def test_float_rest_with_a_pace_is_in_sync_either_way():
    """謝昌泓 12/22 變速跑：慢段在圖上是 rest 類但有配速，本體寫了配速 → 不該算過期。"""
    alts: dict[str, str] = {}
    ren = render_body_lines(_fartlek(72, 76), "Run", TH, "變速跑", alts=alts)
    main = next(r for r in ren if "5組" in r)
    assert "慢跑恢復" not in main and main.count("/km") == 2            # ≥70%：帶配速
    assert "慢跑恢復3分鐘" in alts[main]
    body = "- 暖身跑5分鐘+伸展\n" + main + "（全程連續、不停下來）\n- 緩跑5分鐘\n- 伸展\n"
    assert compare_body(body, ren, alts)["in_sync"] is True
    plain = body.replace(main, alts[main])
    c = compare_body(plain, ren, alts)
    assert c["in_sync"] is True and alts[main] in c["suggested_body"]   # 教練寫「慢跑恢復」也算一致、照留
    r = render_for_workout(row("1", "變速跑", "Run", body + "－－\n說明", _fartlek(72, 76)), TH)
    assert r["in_sync"] is True


def test_jog_rest_keeps_the_old_writing_and_real_changes_still_show():
    alts: dict[str, str] = {}
    ren = render_body_lines(_fartlek(50, 65), "Run", TH, "速度間歇", alts=alts)
    main = next(r for r in ren if "5組" in r)
    assert "慢跑恢復3分鐘" in main                                       # <70%：照舊
    body = "- 暖身跑5分鐘+伸展\n" + main + "\n- 緩跑5分鐘\n- 伸展\n"
    assert compare_body(body, ren, alts)["in_sync"] is True
    alts2: dict[str, str] = {}
    ren2 = render_body_lines(_fartlek(72, 76, work_s=240), "Run", TH, "變速跑", alts=alts2)
    c = compare_body(body, ren2, alts2)                                  # 快段 3→4 分鐘：真的改了
    assert c["in_sync"] is False and any("4分鐘" in x.get("new", "") for x in c["changed_lines"])


def test_chinese_set_counts_are_caught():
    old, new = TEMPO_BODY, TEMPO_BODY.replace("4組", "5組")
    assert stale_explanation_numbers(old, new, "四組6分鐘都落在225~252W就完成。") == ["四組"]
    assert stale_explanation_numbers(old, new, "每組6分鐘都落在225~252W就完成。") == []
    run2, run3 = "- 1公里@4:00~3:50/km, 2趟\n", "- 1公里@4:00~3:50/km, 3趟\n"
    assert stale_explanation_numbers(run2, run3, "兩趟都跑穩") == ["兩趟"]


# ---------------------------------------------------------------------------
# lo_diff_weeks_batch
# ---------------------------------------------------------------------------


def test_roster_ids_reads_autoplan_done_and_json(tmp_path):
    f = tmp_path / "done.txt"
    f.write_text("nathan｜TP｜5347678\nhu-yifan｜STH｜cb129370\nyema｜TP｜4025942\n", encoding="utf-8")
    assert roster_ids(str(f)) == ["5347678", "4025942"]
    g = tmp_path / "ids.json"
    g.write_text(json.dumps(["1", {"id": 2}]), encoding="utf-8")
    assert roster_ids(str(g)) == ["1", "2"]


def _fake_diff(calls, changed=("11",), fail=()):
    async def f(start_date, end_date, save_snapshot_after=True, render=True, save_to=None):
        ath = athlete_override.get()
        calls.append((ath, save_to))
        if ath in fail:
            return {"isError": True, "error_code": "API_ERROR", "message": "429"}
        hit = ath in changed
        return {"success": True, "added": [], "deleted": [],
                "changed": [{"id": "w1"}] if hit else [],
                "stale_bodies": [{"id": "w1"}] if hit else [],
                "edit_log_ids": ["E1"] if hit else []}
    return f


@pytest.mark.asyncio
async def test_batch_one_file_per_athlete_and_summary(tmp_path):
    calls: list = []
    with patch("tp_mcp.tools.lo_sync.lo_diff_week", _fake_diff(calls)):
        out = await lo_diff_weeks_batch(["11", "22", "11"], "2026-12-21", "2026-12-27", str(tmp_path))
    assert [c[0] for c in calls] == ["11", "22"]                       # de-duplicated, each under its own athlete
    assert athlete_override.get() is None                              # override restored
    assert out["counts"] == {"changed": 1, "unchanged": 1, "error": 0} and out["complete"] is True
    assert out["totals"]["changed"] == 1 and out["totals"]["stale_bodies"] == 1
    r = {x["athlete"]: x for x in out["rows"]}
    assert r["11"]["edit_log_ids"] == ["E1"] and r["22"]["status"] == "unchanged"
    assert (tmp_path / "diff_11_2026-12-21_2026-12-27.json").exists()
    assert calls[0][1].endswith("readback_11.json")


@pytest.mark.asyncio
async def test_batch_never_diffs_an_athlete_twice_and_retries_errors(tmp_path):
    calls: list = []
    with patch("tp_mcp.tools.lo_sync.lo_diff_week", _fake_diff(calls, fail=("22",))):
        first = await lo_diff_weeks_batch(["11", "22"], "2026-12-21", "2026-12-27", str(tmp_path))
    assert first["retry"] == ["22"] and first["complete"] is False
    assert not (tmp_path / "diff_22_2026-12-21_2026-12-27.json").exists()   # errors are not written
    calls.clear()
    with patch("tp_mcp.tools.lo_sync.lo_diff_week", _fake_diff(calls)):
        second = await lo_diff_weeks_batch(["11", "22"], "2026-12-21", "2026-12-27", str(tmp_path))
    assert [c[0] for c in calls] == ["22"]                              # 11 came from its file
    assert second["cached"] == 1 and second["complete"] is True
    assert {x["athlete"]: x["status"] for x in second["rows"]} == {"11": "changed", "22": "unchanged"}
    assert second["rows"][1] == {"athlete": "22", "status": "unchanged"}      # quiet rows stay short
    with patch("tp_mcp.tools.lo_sync.lo_diff_week", _fake_diff(calls)):
        third = await lo_diff_weeks_batch(["11", "22"], "2026-12-21", "2026-12-27", str(tmp_path))
    assert [x["athlete"] for x in third["rows"]] == ["11"]                    # cached + quiet = counted only
    assert third["cached_quiet_not_listed"] == 1 and third["counts"]["unchanged"] == 1
    assert third["totals"]["changed"] == 1


@pytest.mark.asyncio
async def test_batch_stops_at_nine_and_continues(tmp_path):
    ids = [str(100 + i) for i in range(MAX_DIFF_BATCH + 3)]
    calls: list = []
    with patch("tp_mcp.tools.lo_sync.lo_diff_week", _fake_diff(calls, changed=())):
        first = await lo_diff_weeks_batch(ids, "2026-12-21", "2026-12-27", str(tmp_path))
        assert first["done"] == MAX_DIFF_BATCH and first["remaining"] == ids[MAX_DIFF_BATCH:]
        second = await lo_diff_weeks_batch(ids, "2026-12-21", "2026-12-27", str(tmp_path))
    assert second["done"] == 3 and second["remaining"] == [] and second["complete"] is True
    assert len(calls) == len(ids)


@pytest.mark.asyncio
async def test_batch_needs_athletes(tmp_path):
    out = await lo_diff_weeks_batch([], "2026-12-21", "2026-12-27", str(tmp_path))
    assert out["error_code"] == "INVALID_ARGS"


# ---------------------------------------------------------------------------
# lo_sync_from_structure
# ---------------------------------------------------------------------------


async def _sync(rows, mode="apply", upd=None, **kw):
    upd = upd or AsyncMock(return_value={"success": True})
    with patch("tp_mcp.tools.lo_tools.lo_get_week_for_validate",
               AsyncMock(return_value={"success": True, "rows": rows})), \
         patch("tp_mcp.tools.settings.tp_get_athlete_settings", AsyncMock(return_value=SETTINGS)), \
         patch("tp_mcp.tools.lo_tools._update_verified", upd):
        return await lo_sync_from_structure("2026-12-21", "2026-12-27", mode=mode, **kw), upd


@pytest.mark.asyncio
async def test_sync_writes_body_and_keeps_explanation(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    rows = [row("7", "節奏騎", "Bike", TEMPO_BODY + "－－\n補給句\n\n每組6分鐘都落在225~252W就完成。", tempo(5)),
            row("8", "輕鬆跑", "Run", EASY_BODY + "－－\n說明", EASY_40),          # in sync (aux lines)
            row("9", "5公里測驗", "Run", "- 手寫\n－－\n說明", EASY_50)]          # test workout: left alone
    out, upd = await _sync(rows)
    assert out["counts"] == {"synced": 1, "swim_fixed": 0, "needs_review": 0, "failed": 0,
                             "already_in_sync": 1, "not_renderable": 1}
    assert upd.call_count == 1 and upd.call_args.args == ("7",)
    sent = upd.call_args.kwargs["description"]
    assert "- 6分鐘@225~252W+恢復3分鐘@133~159W, 5組\n" in sent
    assert sent.endswith("－－\n補給句\n\n每組6分鐘都落在225~252W就完成。")
    assert out["synced"][0]["written"] is True


@pytest.mark.asyncio
async def test_sync_holds_back_what_the_explanation_contradicts(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    rows = [row("7", "節奏騎", "Bike", TEMPO_BODY + "－－\n四組6分鐘都落在225~252W就完成。", tempo(5))]
    out, upd = await _sync(rows)
    assert upd.call_count == 0
    assert out["counts"]["needs_review"] == 1 and out["needs_review"][0]["unresolved"] == ["四組"]
    assert ", 5組" in out["needs_review"][0]["draft_description"]


@pytest.mark.asyncio
async def test_sync_dry_run_and_workout_filter(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    rows = [row("7", "節奏騎", "Bike", TEMPO_BODY + "－－\n說明", tempo(5)),
            row("8", "節奏騎", "Bike", TEMPO_BODY + "－－\n說明", tempo(6), date="2026-12-24")]
    out, upd = await _sync(rows, mode="dry_run")
    assert upd.call_count == 0 and out["counts"]["synced"] == 2 and "written" not in out["synced"][0]
    out, upd = await _sync(rows, workout_ids=["8"])
    assert [u.args[0] for u in upd.call_args_list] == ["8"]
    bad, _ = await _sync(rows, mode="preview")
    assert bad["error_code"] == "INVALID_ARGS"


@pytest.mark.asyncio
async def test_sync_fixes_swim_distance_from_body(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    swim = row("5", "有氧耐力", "Swim", "- 暖身游200公尺\n- 200公尺@75-80%, 8趟, 間休20秒\n- 緩游200公尺\n－－\n說明",
               None, km=1.6)
    out, upd = await _sync([swim])
    assert out["counts"]["swim_fixed"] == 1
    assert upd.call_args.args == ("5",) and upd.call_args.kwargs["distance_km"] == 2.0
    out, upd = await _sync([swim], fix_swim=False)
    assert upd.call_count == 0 and out["counts"]["swim_fixed"] == 0


@pytest.mark.asyncio
async def test_sync_leaves_test_swims_alone(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    css = row("6", "CSS測驗", "Swim",
              "- 暖身游300公尺\n- 400公尺全力計時\n- 輕鬆游／休息10~15分鐘（可慢游200~300公尺放鬆）\n"
              "- 200公尺全力計時\n- 緩游200公尺\n－－\n說明", None, km=1.85)
    out, upd = await _sync([css])
    assert upd.call_count == 0 and out["counts"]["swim_fixed"] == 0


@pytest.mark.asyncio
async def test_sync_reports_a_write_that_did_not_land(tmp_path, monkeypatch):
    monkeypatch.setenv("TP_LO_SNAPSHOT_DIR", str(tmp_path))
    rows = [row("7", "節奏騎", "Bike", TEMPO_BODY + "－－\n說明", tempo(5))]
    out, _ = await _sync(rows, upd=AsyncMock(return_value={"success": False, "error_code": "WRITE_NOT_LANDED"}))
    assert out["success"] is False and out["failed"][0]["error_code"] == "WRITE_NOT_LANDED"
    assert out["counts"]["synced"] == 0
