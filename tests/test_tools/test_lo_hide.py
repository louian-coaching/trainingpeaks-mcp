"""lo_hide_week — hide a finished week, verify every flag, and prove nothing else moved."""

from __future__ import annotations

import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from tp_mcp.tools import lo_hide
from tp_mcp.tools.lo_hide import lo_hide_week


def _raw(wid, title="有氧耐力", hidden=False, **extra):
    return {"workoutId": wid, "title": title, "description": "- 暖身\n－－\n說明", "workoutDay": "2026-12-15T00:00:00",
            "tssPlanned": 50.0, "totalTimePlanned": 1.0, "distancePlanned": None, "workoutTypeValueId": 2,
            "structure": {"structure": [{"length": 3600}]}, "isHidden": hidden, **extra}


def _row(wid, date, sport="Bike", title="有氧耐力", done=False, hidden=False):
    return {"id": str(wid), "date": date, "sport": sport, "title": title, "type": "completed" if done else "planned",
            "duration_actual": 1.0 if done else None, "distance_actual_km": None, "is_hidden": hidden}


class FakeClient:
    """v6 workout documents keyed by id; ``on_put`` lets a test bend what the server stores."""

    def __init__(self, docs, on_put=None, fail_put=()):
        self.docs, self.on_put, self.fail_put, self.puts = copy.deepcopy(docs), on_put, set(fail_put), []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def ensure_athlete_id(self):
        return 77

    async def get(self, ep):
        wid = ep.rsplit("/", 1)[1]
        doc = self.docs.get(wid)
        return SimpleNamespace(is_error=doc is None, data=copy.deepcopy(doc), message="not found", error_code=None)

    async def put(self, ep, json=None):
        wid = ep.rsplit("/", 1)[1]
        self.puts.append((wid, json.get("isHidden")))
        if wid in self.fail_put:
            return SimpleNamespace(is_error=True, data=None, message="HTTP 500", error_code=None)
        self.docs[wid] = self.on_put(wid, copy.deepcopy(json)) if self.on_put else copy.deepcopy(json)
        return SimpleNamespace(is_error=False, data={}, message="", error_code=None)


class FakeHttp:
    """Strength API: raw documents keyed by id. ``on_save`` bends what is stored; ``reply_id`` fakes a duplicate."""

    def __init__(self, docs=None, on_save=None, reply_id=None):
        self.docs, self.on_save, self.reply_id, self.posts = copy.deepcopy(docs or {}), on_save, reply_id or {}, []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def get(self, url, headers=None):
        doc = copy.deepcopy(self.docs.get(url.rsplit("/", 1)[1]))
        return SimpleNamespace(status_code=200 if doc is not None else 404, json=lambda: {"data": doc})

    async def post(self, url, headers=None, json=None):
        wid = str(json["id"])
        self.posts.append(wid)
        self.docs[wid] = self.on_save(wid, copy.deepcopy(json)) if self.on_save else copy.deepcopy(json)
        return SimpleNamespace(status_code=200, json=lambda: {"data": {"id": self.reply_id.get(wid, wid)}})


def _sdoc(wid, **extra):
    return {"id": wid, "title": "力量訓練", "prescribedDate": "2026-12-16", "modifiedDate": "t0",
            "snapshot": {"totalSets": 10, "totalBlocks": 3}, "blocks": [{"exercises": [{"id": "e1"}]}], **extra}


def _env(rows, client, strength=(), http=None):
    items = [s if isinstance(s, dict) else {"workout_id": s} for s in strength]
    return (
        patch("tp_mcp.tools.workouts.tp_get_workouts", AsyncMock(return_value={"workouts": rows})),
        patch("tp_mcp.tools.profile.tp_get_profile", AsyncMock(return_value={"name": "Alice", "athlete_id": 77})),
        patch("tp_mcp.tools.strength.tp_get_strength_workouts",
              AsyncMock(return_value={"workouts": [{"date": "2026-12-16", "title": "力量訓練", **s} for s in items]})),
        patch.object(lo_hide, "TPClient", lambda: client),
        patch("tp_mcp.tools.strength._access", AsyncMock(return_value=(77, "token", None))),
        patch.object(lo_hide, "_http_client", lambda: http or FakeHttp()),
    )


async def _run(rows, client, strength=(), http=None, **kw):
    p1, p2, p3, p4, p5, p6 = _env(rows, client, strength, http)
    with p1, p2, p3, p4, p5, p6:
        return await lo_hide_week("2026-12-14", "2026-12-20", **kw)


async def test_hides_planned_sessions_skips_completed_and_lists_strength_builder():
    rows = [_row(1, "2026-12-14"), _row(2, "2026-12-15", "Run", "輕鬆跑"), _row(3, "2026-12-14", done=True),
            _row(4, "2026-12-16", "DayOff", "休息日", hidden=True)]
    client = FakeClient({"1": _raw(1), "2": _raw(2, "輕鬆跑"), "3": _raw(3), "4": _raw(4, "休息日", hidden=True)})
    r = await _run(rows, client, strength=["S9"], http=FakeHttp({"S9": _sdoc("S9")}))   # no hide flag in the doc
    assert r["success"] is True and "isError" not in r and r["hidden"] is True
    assert [c["id"] for c in r["changed"]] == ["1", "2"] and [c["id"] for c in r["already"]] == ["4"]
    assert [c["id"] for c in r["skipped_completed"]] == ["3"]
    assert r["strength_builder_not_touched"] == [{"id": "S9", "date": "2026-12-16", "title": "力量訓練"}]
    assert r["strength"]["unsupported"][0]["doc_keys"] == ["blocks", "id", "modifiedDate", "prescribedDate",
                                                           "snapshot", "title"]
    assert r["strength"]["unsupported"][0]["snapshot_keys"] == ["totalBlocks", "totalSets"]
    assert client.puts == [("1", True), ("2", True)]      # the completed and the already-hidden one are not written
    assert client.docs["1"]["isHidden"] is True and client.docs["1"]["structure"] == _raw(1)["structure"]


async def test_show_again_and_dry_run_writes_nothing():
    rows = [_row(1, "2026-12-14", hidden=True), _row(2, "2026-12-15", hidden=False)]
    client = FakeClient({"1": _raw(1, hidden=True), "2": _raw(2)})
    dry = await _run(rows, client, hidden=False, dry_run=True)
    assert dry["dry_run"] is True and [c["id"] for c in dry["would_change"]] == ["1"] and client.puts == []
    r = await _run(rows, client, hidden=False)
    assert [c["id"] for c in r["changed"]] == ["1"] and [c["id"] for c in r["already"]] == ["2"]
    assert client.docs["1"]["isHidden"] is False


async def test_flag_that_does_not_land_and_a_write_that_moves_other_fields_both_fail():
    def bend(wid, doc):
        if wid == "1":
            doc["isHidden"] = False                    # server ignored the flag
        if wid == "2":
            doc["structure"] = {"structure": []}       # TECH-48 shape: the PUT ate the structure
        if wid == "3":
            doc.pop("isHidden")                        # read-back has no such field
        return doc
    rows = [_row(i, "2026-12-14") for i in (1, 2, 3, 4)]
    client = FakeClient({str(i): _raw(i) for i in (1, 2, 3, 4)}, on_put=bend, fail_put={"4"})
    r = await _run(rows, client)
    assert r["error_code"] == "HIDE_NOT_VERIFIED" and r["success"] is False and r["changed"] == []
    by = {f["id"]: f for f in r["failed"]}
    assert by["1"]["error"] == "flag did not land" and by["1"]["read_back_has_field"] is True
    assert by["2"] == {"id": "2", "date": "2026-12-14", "sport": "Bike", "title": "有氧耐力",
                       "error": "other fields changed", "fields": ["structure"]}
    assert by["3"]["read_back_has_field"] is False and by["4"]["error"] == "write failed: HTTP 500"


async def test_time_budget_returns_pending_and_workout_ids_resumes(monkeypatch):
    rows = [_row(i, "2026-12-14") for i in (1, 2, 3)]
    client = FakeClient({str(i): _raw(i) for i in (1, 2, 3)})
    ticks = iter([0.0, 0.0, 99.0, 99.0, 99.0])
    monkeypatch.setattr(lo_hide.time, "monotonic", lambda: next(ticks))
    r = await _run(rows, client, time_budget_s=75)
    assert [c["id"] for c in r["changed"]] == ["1"] and r["pending"] == ["2", "3"] and r["success"] is False
    monkeypatch.setattr(lo_hide.time, "monotonic", lambda: 0.0)
    again = await _run(rows, client, workout_ids=r["pending"])
    assert [c["id"] for c in again["changed"]] == ["2", "3"] and again["success"] is True


@pytest.mark.parametrize("start,end", [("nope", "2026-12-20"), ("2026-12-20", "2026-12-14"),
                                       ("2026-12-01", "2027-02-01")])
async def test_bad_or_oversized_range_is_refused(start, end):
    assert (await lo_hide_week(start, end))["error_code"] == "INVALID_ARGS"


# ---------------------------------------------------------------------------
# Strength Builder sessions: flip the hide flag only where the raw document carries one
# ---------------------------------------------------------------------------
async def test_strength_flag_at_top_level_or_in_snapshot_is_flipped_and_verified():
    def touch(wid, doc):
        doc["modifiedDate"] = "t1"                     # a save is expected to move this — not a failure
        return doc
    http = FakeHttp({"S1": _sdoc("S1", isHidden=False), "S2": _sdoc("S2", isHidden=True),
                     "S3": {**_sdoc("S3"), "snapshot": {"totalSets": 10, "totalBlocks": 3, "isHidden": False}}},
                    on_save=touch)
    r = await _run([], FakeClient({}), strength=["S1", "S2", "S3", {"workout_id": "S4", "completed_sets": 6}],
                   http=http)
    assert r["success"] is True and r["strength_builder_not_touched"] == []
    assert [(c["id"], c["field"]) for c in r["strength"]["changed"]] == [("S1", "isHidden"),
                                                                         ("S3", "snapshot.isHidden")]
    assert [c["id"] for c in r["strength"]["already"]] == ["S2"] and http.posts == ["S1", "S3"]
    assert http.docs["S1"]["isHidden"] is True and http.docs["S3"]["snapshot"]["isHidden"] is True
    assert r["skipped_completed"] == [{"id": "S4", "date": "2026-12-16", "title": "力量訓練", "sport": "Strength"}]


async def test_strength_dry_run_reads_but_never_saves():
    http = FakeHttp({"S1": _sdoc("S1", isHidden=False), "S9": _sdoc("S9")})
    r = await _run([], FakeClient({}), strength=["S1", "S9"], http=http, dry_run=True)
    assert r["strength"]["would_change"] == [{"id": "S1", "date": "2026-12-16", "title": "力量訓練",
                                              "field": "isHidden", "is_hidden": False}]
    assert [u["id"] for u in r["strength"]["unsupported"]] == ["S9"] and http.posts == []


async def test_strength_save_that_duplicates_drops_the_flag_or_moves_content_fails():
    def bend(wid, doc):
        if wid == "S2":
            doc["isHidden"] = False
        if wid == "S3":
            doc["blocks"] = []
        return doc
    http = FakeHttp({w: _sdoc(w, isHidden=False) for w in ("S1", "S2", "S3")}, on_save=bend, reply_id={"S1": "S999"})
    r = await _run([], FakeClient({}), strength=["S1", "S2", "S3", "S404"], http=http)
    assert r["error_code"] == "HIDE_NOT_VERIFIED" and r["success"] is False
    by = {f["id"]: f for f in r["failed"]}
    assert by["S1"]["error"] == "save created a duplicate" and by["S1"]["new_id"] == "S999"
    assert by["S2"]["error"] == "flag did not land" and by["S3"]["fields"] == ["blocks"]
    assert by["S404"]["error"] == "read failed" and all(f["sport"] == "Strength" for f in r["failed"])
