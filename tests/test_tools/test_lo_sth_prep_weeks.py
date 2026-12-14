"""lo_sth_prep_weeks — several STH athletes in one call, never past the bridge timeout."""

from __future__ import annotations

from tp_mcp.tools import lo_sth_ext


async def test_two_done_one_failed_one_pending(monkeypatch, tmp_path):
    clock = {"t": 0.0}
    monkeypatch.setattr("time.monotonic", lambda: clock["t"])

    async def fake(uid, week_start, save_dir, history_days, template_days, client_factory=None, intervals=True):
        clock["t"] += 30.0                                  # each athlete "takes" 30 s
        if uid.startswith("bad"):
            raise RuntimeError("sth down")
        return {"digest_file": f"{save_dir}/prep.json",
                "summary": {"planned_past": 8, "done": 7, "missed": ["11-15 肌力"], "last_swim": "2026-11-16",
                            "next_week_existing": [1, 2, 3]}}

    monkeypatch.setattr(lo_sth_ext, "lo_sth_prep_week", fake)
    out = await lo_sth_ext.lo_sth_prep_weeks(["aaaaaaaa1", "bad00000x", "cccccccc3", "dddddddd4"], "2026-11-16",
                                             str(tmp_path), concurrency=1, time_budget_s=55)
    rows = {r["tri_user_id"]: r for r in out["athletes"]}
    assert rows["aaaaaaaa1"]["done"] == 7 and rows["aaaaaaaa1"]["next_week_sessions"] == 3
    assert rows["aaaaaaaa1"]["digest_file"].endswith("aaaaaaaa/prep.json")
    assert rows["bad00000x"]["isError"] and "sth down" in rows["bad00000x"]["message"]
    assert out["pending"] == ["cccccccc3", "dddddddd4"] and "pending" in out["next"]


async def test_empty_list_is_rejected(tmp_path):
    out = await lo_sth_ext.lo_sth_prep_weeks([], "2026-11-16", str(tmp_path))
    assert out["error_code"] == "INVALID_ARGS"


async def test_rotation_weeks_writes_hist_and_never_sinks_the_row(monkeypatch, tmp_path):
    """12/14 週檢優化②: hist.json = week + 3 weeks back; a failed read is 輪替未查, not an error row."""
    from tp_mcp.tools import lo_sth_more

    async def fake(uid, week_start, save_dir, history_days, template_days, client_factory=None, intervals=True):
        return {"digest_file": f"{save_dir}/prep.json", "summary": {"planned_past": 3, "done": 3}}

    calls = []

    async def fake_hist(uid, d_from, d_to, save_to, client_factory=None):
        calls.append((uid, d_from, d_to))
        if uid.startswith("bad"):
            return {"isError": True, "message": "timeout"}
        return {"saved_to": save_to}

    monkeypatch.setattr(lo_sth_ext, "lo_sth_prep_week", fake)
    monkeypatch.setattr(lo_sth_more, "lo_sth_get_week_for_validate", fake_hist)
    out = await lo_sth_ext.lo_sth_prep_weeks(["good1234xx", "bad99999yy"], "2026-12-14", str(tmp_path),
                                             rotation_weeks=4)
    rows = {r["tri_user_id"]: r for r in out["athletes"]}
    assert ("good1234xx", "2026-11-23", "2026-12-20") in calls
    assert rows["good1234xx"]["rotation"].endswith("good1234/hist.json")
    assert rows["bad99999yy"]["rotation"].startswith("輪替未查") and not rows["bad99999yy"].get("isError")
