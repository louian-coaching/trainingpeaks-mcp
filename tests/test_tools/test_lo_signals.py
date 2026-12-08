"""lo_daily_signals — what athletes wrote on their sessions, read once for a whole roster."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.context import athlete_override
from tp_mcp.tools import lo_signals
from tp_mcp.tools.lo_signals import _thread, lo_daily_signals

TODAY = "2026-12-08"


def _row(wid, date, sport="Run", title="輕鬆跑", done=True):
    return {"id": str(wid), "date": date, "sport": sport, "title": title, "type": "completed" if done else "planned"}


ROWS = {
    "Alice": [_row(1, "2026-12-06", title="長跑"),                      # done, post-activity comment + RPE
              _row(2, "2026-12-07", "Bike", "閾值間歇", done=False),    # missed, says why in the thread
              _row(3, "2026-12-07", "Swim", "有氧耐力"),                # done, athlete left nothing
              _row(4, "2026-12-08", "Bike", "輕鬆騎"),                  # done, RPE only
              _row(5, "2026-12-09", "Run", "節奏跑", done=False)],      # tomorrow — never opened
    "Bob": [_row(9, "2026-12-07")],
}
DOCS = {
    "1": {"rpe": 6, "feeling": 3, "athleteComments": " 後段左膝有點痛 ", "coachComments": "配速放慢",
          "workoutComments": []},
    "2": {"rpe": None, "feeling": None, "athleteComments": None,
          "workoutComments": [{"firstName": "Alice", "lastName": "W", "commenterName": "Alice W", "isCoach": False,
                               "comment": "發燒沒練", "dateCreated": "2026-12-07T21:00:00"},
                              {"commenterName": "Coach Lo", "isCoach": True, "comment": "好好休息",
                               "dateCreated": "2026-12-07T22:00:00"}]},
    "3": {"rpe": None, "feeling": None, "athleteComments": "", "coachComments": "注意換氣",
          "workoutComments": [{"commenterName": "Coach Lo", "isCoach": True, "comment": "游得不錯"}]},   # coach only
    "4": {"rpe": 3, "feeling": None, "athleteComments": None, "workoutComments": None},
    "5": {"athleteComments": "不該被讀到"},
    "9": {"rpe": None, "feeling": None, "athleteComments": None, "workoutComments": []},
}


class FakeClient:
    opened: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def ensure_athlete_id(self):
        return 77

    async def get(self, ep):
        wid = ep.rsplit("/", 1)[1]
        FakeClient.opened.append(wid)
        if wid == "9" and athlete_override.get() == "Bob" and FakeClient.fail_nine:
            return SimpleNamespace(is_error=True, data=None, message="HTTP 500")
        return SimpleNamespace(is_error=False, data=dict(DOCS[wid]), message="")

    fail_nine = False


def _fake_workouts(start_date, end_date, workout_filter="all"):
    rows = [w for w in ROWS.get(athlete_override.get(), []) if start_date <= w["date"] <= end_date]
    return {"workouts": rows, "count": len(rows)}


def _fake_profile():
    who = athlete_override.get()
    if who == "Nobody":
        return {"isError": True, "error_code": "NOT_FOUND", "message": "no"}
    return {"name": {"Alice": "Alice Wang", "Bob": "Bob Lin"}.get(who, who), "athlete_id": 7}


METRICS = {"daily": [{"date": "2026-12-07", "hrv": 61.0, "sleep_hours": 6.5}, {"date": "2026-12-08"}], "count": 2}


@pytest.fixture
def patched():
    FakeClient.opened, FakeClient.fail_nine = [], False
    with patch("tp_mcp.tools.workouts.tp_get_workouts", AsyncMock(side_effect=_fake_workouts)), \
         patch("tp_mcp.tools.profile.tp_get_profile", AsyncMock(side_effect=_fake_profile)), \
         patch("tp_mcp.tools.metrics.tp_get_metrics", AsyncMock(return_value=METRICS)) as met, \
         patch.object(lo_signals, "TPClient", FakeClient):
        yield met


async def test_keeps_only_sessions_the_athlete_wrote_on(patched, tmp_path):
    out = await lo_daily_signals(["Alice"], today=TODAY, end_date="2026-12-09", start_date="2026-12-06",
                                 save_dir=str(tmp_path))
    assert out["levels"] == {"ok": 1, "error": 0, "pending": 0}
    assert FakeClient.opened == ["1", "2", "3", "4"]                  # tomorrow's session is never opened
    saved = json.loads((tmp_path / "Alice_Wang.signals.json").read_text("utf-8"))
    assert saved["checked"] == 4 and [s["id"] for s in saved["sessions"]] == ["1", "2", "4"]
    first, missed, rpe_only = saved["sessions"]
    assert first["athlete_comment"] == "後段左膝有點痛" and first["rpe"] == 6 and first["coach_comment"] == "配速放慢"
    assert missed["type"] == "planned" and missed["thread"] == [
        {"who": "Alice W", "when": "2026-12-07T21:00:00", "text": "發燒沒練", "is_coach": False},
        {"who": "Coach Lo", "when": "2026-12-07T22:00:00", "text": "好好休息", "is_coach": True}]
    assert rpe_only["rpe"] == 3 and rpe_only["athlete_comment"] is None and rpe_only["thread"] == []
    assert saved["metrics"] == [{"date": "2026-12-07", "hrv": 61.0, "sleep_hours": 6.5}]   # empty day dropped
    assert out["comments"] == {"Alice Wang": ["12-06 Run 長跑：後段左膝有點痛", "12-07 Bike 閾值間歇：發燒沒練"]}
    assert "有留言 2" in out["table"] and "指標 1 天" in out["table"]


async def test_default_window_is_three_days_ending_today(patched):
    out = await lo_daily_signals(["Alice"], today=TODAY)
    assert out["window"] == ["2026-12-06", "2026-12-08"] and "save_dir" not in out


async def test_one_athlete_failing_does_not_sink_the_batch(patched):
    FakeClient.fail_nine = True
    out = await lo_daily_signals(["Nobody", "Bob", "Alice"], today=TODAY)
    assert out["levels"] == {"ok": 2, "error": 1, "pending": 0}
    assert out["errors"][0]["athlete"] == "Nobody"
    assert "讀不到" in out["table"]              # Bob's one unreadable session is reported, not hidden


async def test_metrics_failure_is_a_note_not_an_error(patched):
    patched.return_value = {"isError": True, "error_code": "API_ERROR", "message": "boom"}
    out = await lo_daily_signals(["Alice"], today=TODAY)
    assert out["levels"]["ok"] == 1 and "指標讀取失敗" in out["table"]


async def test_metrics_can_be_skipped(patched):
    await lo_daily_signals(["Alice"], today=TODAY, metrics=False)
    patched.assert_not_called()


async def test_time_budget_leaves_the_rest_pending(patched):
    with patch.object(lo_signals, "_now", side_effect=[0.0, 0.0, 100.0]):
        out = await lo_daily_signals(["Alice", "Bob"], today=TODAY, concurrency=1, time_budget_s=10)
    assert out["pending"] == ["Bob"] and out["levels"]["pending"] == 1


async def test_name_mismatch_is_an_error_row(patched):
    other = AsyncMock(return_value={"name": "Someone Else", "athlete_id": 1})
    with patch("tp_mcp.tools.profile.tp_get_profile", other):
        out = await lo_daily_signals(["Carol"], today=TODAY)
    assert out["levels"]["error"] == 1 and "身分待確認" in out["table"]


@pytest.mark.parametrize("kw", [{"athletes": []}, {"athletes": ["A"], "today": "12/08"},
                                {"athletes": ["A"], "start_date": "2026-11-01", "end_date": "2026-12-08"},
                                {"athletes": ["A"], "start_date": "2026-12-09", "end_date": "2026-12-08"}])
async def test_bad_arguments_are_refused(kw):
    out = await lo_daily_signals(**kw)
    assert out["error_code"] == "INVALID_ARGS"


def test_thread_tolerates_unknown_shapes():
    assert _thread(None) == [] and _thread([{"photo": "x"}, 5, "  "]) == []
    assert _thread(["直接是字串"]) == [{"who": None, "when": None, "text": "直接是字串", "is_coach": None}]
    assert _thread([{"text": "hi", "commenterPersonId": 42}]) == [
        {"who": "42", "when": None, "text": "hi", "is_coach": None}]
    assert _thread([{"comment": "x", "firstName": "A", "lastName": "B"}])[0]["who"] == "A B"


def test_registered_read_only_and_takes_its_own_athletes():
    from tp_mcp.server import _ATHLETE_EXEMPT_TOOLS, TOOLS

    tool = next(t for t in TOOLS if t.name == "lo_daily_signals")
    assert tool.annotations.read_only_hint and not tool.annotations.destructive_hint
    assert "lo_daily_signals" in _ATHLETE_EXEMPT_TOOLS
