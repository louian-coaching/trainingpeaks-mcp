"""lo_verify_intervals_batch — FORK 2026-11-22."""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import pytest

from tp_mcp.client.context import athlete_override
from tp_mcp.tools import lo_verify
from tp_mcp.tools import lo_verify_batch as vb

OK = {"success": True, "align": "laps", "segments": [{"name": "閾值 #1"}], "drift_pct": 0.3}
DRIFTED = {"success": True, "align": "elapsed", "warning": "Actual elapsed is +37.0% vs the prescription",
           "segments": [{"name": "閾值 #1"}], "drift_pct": 37.0}


def test_normalize_items_validates_and_dedupes():
    assert isinstance(vb.normalize_items([]), str)
    assert isinstance(vb.normalize_items([{"workout_id": "1"}]), str)          # athlete missing
    assert isinstance(vb.normalize_items(["1"]), str)
    assert isinstance(vb.normalize_items([{"workout_id": "1", "athlete": "5"}] * (vb.MAX_ITEMS + 1)), str)
    got = vb.normalize_items([{"workout_id": 1, "athlete": 5}, {"workout_id": "1", "athlete": "5"},
                              {"workout_id": "2", "athlete": "6"}])
    assert got == [{"workout_id": "1", "athlete": "5"}, {"workout_id": "2", "athlete": "6"}]


def test_summarize_statuses():
    assert vb.summarize("1", "5", OK)["status"] == "ok"
    assert vb.summarize("1", "5", DRIFTED)["status"] == "unaligned"
    # elapsed without a drift warning is a plain time-prescribed session, not a failed alignment
    assert vb.summarize("1", "5", {**OK, "align": "elapsed"})["status"] == "ok"
    row = vb.summarize("1", "5", {"isError": True, "error_code": "NO_STRUCTURE", "message": "x"})
    assert row["status"] == "error" and row["error_code"] == "NO_STRUCTURE"


async def test_batch_writes_one_file_per_workout_and_targets_each_athlete(tmp_path, monkeypatch):
    monkeypatch.setattr(vb, "BACKOFF_S", (0.0, 0.0))
    seen: dict[str, str | None] = {}
    tries: dict[str, int] = {}

    async def fake(workout_id, align="auto", **k):
        seen[workout_id] = athlete_override.get()
        tries[workout_id] = tries.get(workout_id, 0) + 1
        await asyncio.sleep(0)
        if workout_id == "2":
            return {"isError": True, "error_code": "NO_STRUCTURE", "message": "no structure"}
        if workout_id == "3":
            return {"isError": True, "error_code": "API_ERROR", "message": "Analysis API error: 429"}
        if workout_id == "4":
            return DRIFTED
        return {**OK, "workout_id": workout_id}

    items = [{"workout_id": "1", "athlete": "111"}, {"workout_id": "2", "athlete": "222"},
             {"workout_id": "3", "athlete": "333"}, {"workout_id": "4", "athlete": "444"}]
    with patch.object(lo_verify, "lo_verify_intervals", side_effect=fake):
        r = await vb.lo_verify_intervals_batch(items, str(tmp_path / "v"), concurrency=2)
    assert seen == {"1": "111", "2": "222", "3": "333", "4": "444"}      # each call ran as its own athlete
    assert athlete_override.get() is None                                 # and nothing leaked out
    assert r["counts"] == {"ok": 1, "unaligned": 1, "error": 2, "cached": 0}
    assert r["retry"] == ["3"] and r["remaining"] == [] and r["complete"] is False
    assert sorted(x["workout_id"] for x in r["rows"]) == ["2", "4"]       # only the ones a person must look at
    assert r["transient"] == {"Analysis API error: 429": 1}               # the 429 is just counted
    assert tries["3"] == 3                                                # one try + two waits-and-retries
    files = sorted(p.name for p in (tmp_path / "v").iterdir())
    assert files == ["1.json", "2.json", "4.json"]                        # the 429 left no file behind
    assert json.loads((tmp_path / "v" / "2.json").read_text())["error_code"] == "NO_STRUCTURE"
    assert json.loads((tmp_path / "v" / "1.json").read_text())["segments"][0]["name"] == "閾值 #1"

    # second call: files on disk are skipped, only the transient failure is fetched again
    calls: list[str] = []

    async def fake2(workout_id, align="auto", **k):
        calls.append(workout_id)
        return OK

    with patch.object(lo_verify, "lo_verify_intervals", side_effect=fake2):
        r2 = await vb.lo_verify_intervals_batch(items, str(tmp_path / "v"), detail="rows")
    assert calls == ["3"]
    assert r2["counts"] == {"ok": 1, "unaligned": 0, "error": 0, "cached": 3} and r2["complete"] is True
    assert len(r2["rows"]) == 4


async def test_batch_stops_at_the_time_budget_and_reports_remaining(tmp_path):
    async def slow(workout_id, align="auto", **k):
        await asyncio.sleep(0.6)
        return OK

    items = [{"workout_id": str(i), "athlete": "5"} for i in range(1, 5)]
    with patch.object(lo_verify, "lo_verify_intervals", side_effect=slow):
        r = await vb.lo_verify_intervals_batch(items, str(tmp_path), concurrency=1, time_budget_s=1)
    assert r["counts"]["ok"] == 2                 # started at 0 s and 0.6 s; 1.2 s is past the budget
    assert r["remaining"] == ["3", "4"] and r["complete"] is False


async def test_batch_rejects_bad_arguments(tmp_path):
    r = await vb.lo_verify_intervals_batch([], str(tmp_path))
    assert r["isError"] and r["error_code"] == "INVALID_ARGS"
    r = await vb.lo_verify_intervals_batch([{"workout_id": "1", "athlete": "5"}], str(tmp_path), align="nope")
    assert r["error_code"] == "INVALID_ARGS"
    r = await vb.lo_verify_intervals_batch([{"workout_id": "1", "athlete": "5"}], "")
    assert r["error_code"] == "INVALID_ARGS"


async def test_one_exception_does_not_sink_the_batch(tmp_path):
    async def boom(workout_id, align="auto", **k):
        if workout_id == "1":
            raise RuntimeError("socket closed")
        return OK

    items = [{"workout_id": "1", "athlete": "5"}, {"workout_id": "2", "athlete": "5"}]
    with patch.object(lo_verify, "lo_verify_intervals", side_effect=boom):
        r = await vb.lo_verify_intervals_batch(items, str(tmp_path))
    assert r["counts"]["ok"] == 1 and r["retry"] == ["1"]
    assert not (tmp_path / "1.json").exists()


@pytest.mark.asyncio
async def test_registered_handler_passes_arguments(tmp_path):
    tools: list = []
    handlers: dict = {}
    vb.register_lo_verify_batch(tools, handlers)
    assert tools[0].name == "lo_verify_intervals_batch"

    async def fake(workout_id, align="auto", **k):
        return OK

    with patch.object(lo_verify, "lo_verify_intervals", side_effect=fake):
        r = await handlers["lo_verify_intervals_batch"](
            {"items": [{"workout_id": "9", "athlete": "5"}], "save_dir": str(tmp_path)})
    assert r["counts"]["ok"] == 1 and (tmp_path / "9.json").exists()


async def test_items_file_takes_a_threshold_audit_plan(tmp_path):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([{"workout_id": "7", "athlete_id": 123, "sport": "Run", "title": "閾值間歇"},
                                {"workout_id": "8", "athlete_id": 456, "sport": "Bike", "title": "節奏騎"}]))
    seen: dict[str, str | None] = {}

    async def fake(workout_id, align="auto", **k):
        seen[workout_id] = athlete_override.get()
        return OK

    with patch.object(lo_verify, "lo_verify_intervals", side_effect=fake):
        r = await vb.lo_verify_intervals_batch(None, str(tmp_path / "v"), items_file=str(plan))
    assert seen == {"7": "123", "8": "456"} and r["complete"] is True
    r = await vb.lo_verify_intervals_batch(None, str(tmp_path / "v"), items_file=str(tmp_path / "missing.json"))
    assert r["error_code"] == "INVALID_ARGS"


async def test_a_429_waits_and_retries_and_halts_when_the_budget_cannot_cover_the_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(vb, "BACKOFF_S", (0.0, 0.0))
    calls: list[str] = []

    async def once_limited(workout_id, align="auto", **k):
        calls.append(workout_id)
        if calls.count(workout_id) == 1 and workout_id == "1":
            return {"isError": True, "error_code": "API_ERROR", "message": "Analysis API error: 429"}
        return OK

    items = [{"workout_id": "1", "athlete": "5"}, {"workout_id": "2", "athlete": "5"}]
    with patch.object(lo_verify, "lo_verify_intervals", side_effect=once_limited):
        r = await vb.lo_verify_intervals_batch(items, str(tmp_path / "a"))
    assert calls == ["1", "1", "2"] and r["complete"] is True and r["transient"] is None

    # a wait longer than what is left of the budget: stop, and leave the rest for the next call
    monkeypatch.setattr(vb, "BACKOFF_S", (30.0,))

    async def limited(workout_id, align="auto", **k):
        return {"isError": True, "error_code": "API_ERROR", "message": "Analysis API error: 429"}

    with patch.object(lo_verify, "lo_verify_intervals", side_effect=limited):
        r = await vb.lo_verify_intervals_batch(items, str(tmp_path / "b"), time_budget_s=1)
    assert r["retry"] == ["1"] and r["remaining"] == ["2"] and r["rows"] == []
