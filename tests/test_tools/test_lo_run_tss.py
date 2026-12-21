"""FORK 2026-11-30: lo_run_tss_to_pace（純函式＋假 client）。"""
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.client.http import APIResponse
from tp_mcp.tools import lo_run_tss
from tp_mcp.tools.lo_run_tss import (
    classify,
    classify_rescale,
    lo_run_tss_to_pace,
    parse_pace,
    rescale_factor,
    run_power_zone,
    summary_totals,
)


def test_classify():
    assert classify(542.2, 259, 1.3) == "power_inflated"   # Fish IMM 2025 run
    assert classify(194, 106, 1.3) == "power_inflated"
    assert classify(106.3, 106, 1.3) == "already_pace"
    assert classify(120, 106, 1.3) == "other_source"       # e.g. hrTSS, left alone
    assert classify(80, None, 1.3) == "no_rtss"
    assert classify(None, 50, 1.3) == "no_tss"


def test_run_power_zone_guard():
    assert run_power_zone({"powerZones": [{"workoutTypeId": 0, "threshold": 230}]}) is None
    assert run_power_zone({"powerZones": [{"workoutTypeId": 3, "threshold": 250}]})["threshold"] == 250
    assert run_power_zone({"powerZones": [{"workoutTypeId": 3, "threshold": 0}]}) is None


def test_summary_totals_friendly_names():
    body = {"data": {"TrainingStressScore": {"friendlyName": "TSS", "value": 194},
                     "RunningTrainingStressScore": {"friendlyName": "rTSS", "value": 106},
                     "HeartRateTrainingStressScore": {"friendlyName": "hrTSS", "value": 120}}}
    t = summary_totals(body)
    assert (t["TSS"], t["rTSS"], t["hrTSS"]) == (194, 106, 120)


RUNS = [
    {"id": "1", "date": "2026-11-24", "sport": "Run", "type": "completed", "title": "Running",
     "tss_actual": 194.0, "distance_actual_km": 14.66},
    {"id": "2", "date": "2026-11-25", "sport": "Run", "type": "completed", "title": "Easy",
     "tss_actual": 40.0, "distance_actual_km": 6.0},
    {"id": "3", "date": "2026-11-25", "sport": "Bike", "type": "completed", "title": "Ride", "tss_actual": 90.0},
]
RTSS = {"1": 106.0, "2": 40.0}


class FakeClient:
    def __init__(self, settings, land=True):
        self.settings, self.land = settings, land
        self.raw = {wid: {"workoutId": int(wid), "workoutTypeValueId": 3, "tssActual": next(
            r["tss_actual"] for r in RUNS if r["id"] == wid)} for wid in RTSS}
        self.puts = []
        self._token_cache = type("T", (), {"access_token": "tok"})()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return None

    async def ensure_athlete_id(self):
        return 4613981

    async def _ensure_access_token(self):
        return APIResponse(success=True, data=None)

    async def get(self, ep, params=None):
        if ep.endswith("/settings"):
            return APIResponse(success=True, data=self.settings)
        wid = ep.rsplit("/", 1)[-1]
        return APIResponse(success=True, data=dict(self.raw[wid]))

    async def put(self, ep, json=None):
        wid = ep.rsplit("/", 1)[-1]
        self.puts.append((wid, json["tssActual"]))
        if self.land:
            self.raw[wid]["tssActual"] = json["tssActual"]
        return APIResponse(success=True, data=None)


def _patches(fake):
    async def fake_summary(http_client, headers, wid):
        return {"data": {"x": {"friendlyName": "rTSS", "value": RTSS[wid]}}}, None
    return [
        patch.object(lo_run_tss, "TPClient", return_value=fake),
        patch.object(lo_run_tss, "_summary", side_effect=fake_summary),
        patch.object(lo_run_tss, "_list_runs", AsyncMock(return_value=(
            [r for r in RUNS if r["sport"] == "Run"], None))),
        patch("tp_mcp.tools.lo_review.athlete_identity",
              AsyncMock(return_value={"athlete_name": "Fish Lim", "athlete_id": 4613981})),
        patch.object(lo_run_tss.asyncio, "sleep", AsyncMock()),
    ]


async def _run(fake, **kw):
    ps = _patches(fake)
    for p in ps:
        p.start()
    try:
        return await lo_run_tss_to_pace("2026-11-01", "2026-11-30", **kw)
    finally:
        for p in ps:
            p.stop()


@pytest.mark.asyncio
async def test_scan_writes_nothing():
    fake = FakeClient({"powerZones": [{"workoutTypeId": 0, "threshold": 230}]})
    r = await _run(fake)
    assert r["success"] and fake.puts == []
    assert r["counts"] == {"power_inflated": 1, "already_pace": 1}
    assert r["power_inflated_tss"] == {"before": 194.0, "after_if_rtss": 106.0}


@pytest.mark.asyncio
async def test_write_only_inflated_and_verifies():
    fake = FakeClient({"powerZones": [{"workoutTypeId": 0, "threshold": 230}]})
    r = await _run(fake, mode="write")
    assert fake.puts == [("1", 106.0)]
    assert r["write_status"] == {"written": 1}
    assert r["rows"][0]["tss_after"] == 106.0


@pytest.mark.asyncio
async def test_write_reports_not_landed():
    fake = FakeClient({"powerZones": []}, land=False)
    r = await _run(fake, mode="write")
    assert r["write_status"] == {"not_landed": 1}


@pytest.mark.asyncio
async def test_power_runner_refused_unless_force():
    fake = FakeClient({"powerZones": [{"workoutTypeId": 3, "threshold": 250}]})
    r = await _run(fake, mode="write")
    assert r["isError"] and r["error_code"] == "POWER_RUNNER" and fake.puts == []
    r2 = await _run(fake, mode="write", force=True)
    assert r2["write_status"] == {"written": 1}


@pytest.mark.asyncio
async def test_bad_args():
    assert (await lo_run_tss_to_pace("2026-11-30", "2026-11-01"))["error_code"] == "INVALID_ARGS"
    assert (await lo_run_tss_to_pace("2024-01-01", "2026-11-30"))["error_code"] == "INVALID_ARGS"
    assert (await lo_run_tss_to_pace("2026-11-01", "2026-11-30", min_ratio=1.0))["error_code"] == "INVALID_ARGS"


def test_parse_pace_and_factor():
    assert parse_pace("5:05/km") == 305 and parse_pace("4:10") == 250 and parse_pace(250) == 250
    assert parse_pace("abc") is None and parse_pace(None) is None
    assert round(rescale_factor("5:05/km", "4:10/km"), 4) == round((250 / 305) ** 2, 4)
    assert rescale_factor("5:05", None) is None


def test_classify_rescale():
    f = 0.5
    assert classify_rescale(106.0, 106, f) == ("rescale", 53.0)        # already_pace → rescale
    assert classify_rescale(194.0, 106, f) == ("rescale", 53.0)        # power_inflated → rescale
    assert classify_rescale(53.2, 106, f) == ("already_rescaled", 53.0)
    assert classify_rescale(80.0, 106, f) == ("other_source", None)    # left alone
    assert classify_rescale(50.0, None, f) == ("no_rtss", None)
    assert classify_rescale(80.0, 106, f, include_other=True) == ("rescale", 53.0)   # second threshold change


@pytest.mark.asyncio
async def test_rescale_write_and_rerun_idempotent():
    fake = FakeClient({"powerZones": []})
    r = await _run(fake, mode="write", rescale_from_pace="5:00/km", rescale_to_pace="4:00/km")
    f = (240 / 300) ** 2
    assert sorted(fake.puts) == sorted([("1", round(106 * f, 2)), ("2", round(40 * f, 2))])
    assert r["write_status"] == {"written": 2} and r["rescale"]["factor"] == round(f, 4)
    runs2 = [dict(x, tss_actual=fake.raw[x["id"]]["tssActual"]) for x in RUNS if x["sport"] == "Run"]
    ps = _patches(fake)
    for p in ps:
        p.start()
    try:
        with patch.object(lo_run_tss, "_list_runs", AsyncMock(return_value=(runs2, None))):
            fake.puts.clear()
            r2 = await lo_run_tss_to_pace("2026-11-01", "2026-11-30", mode="write",
                                          rescale_from_pace="5:00/km", rescale_to_pace="4:00/km")
    finally:
        for p in ps:
            p.stop()
    assert fake.puts == [] and r2["counts"] == {"already_rescaled": 2}


@pytest.mark.asyncio
async def test_rescale_bad_args():
    r = await lo_run_tss_to_pace("2026-11-01", "2026-11-30", rescale_from_pace="5:05")
    assert r["error_code"] == "INVALID_ARGS"
    assert (await lo_run_tss_to_pace("2026-11-01", "2026-11-30", rescale_from_pace="9:00",
                                     rescale_to_pace="3:00"))["error_code"] == "INVALID_ARGS"
