"""羅教練 fork-only: ``lo_hide_week`` — hide (or show) every planned workout of a week in one call.

**Context (2026/12/08 教練選單裁示).** The coach edits most of the weeks I build before the
athletes should see them. From now on a finished week is hidden for every TP athlete and
the coach un-hides it in the TP web app. ``tp_update_workout`` has always been able to send
``isHidden``, but nothing read it back, so a hide could not be verified (TECH-64: two whole
weeks showed "This workout is hidden" on 11/19 and the cause was never found).

Per workout: GET the full v6 document, set ``isHidden``, PUT it back otherwise untouched,
GET again and check that (a) the flag landed and (b) nothing else moved — title, text, day,
TSS, duration, distance, type and structure.

TP will not hide a workout the athlete has already uploaded data to, so completed sessions
are skipped. Strength Builder sessions live on another API and are only listed. TP never
un-hides on its own: a hidden week stays invisible to the athlete until someone shows it.
"""

from __future__ import annotations

import copy
import datetime as dt
import json
import logging
import time
from typing import Any

from tp_mcp.client import TPClient

logger = logging.getLogger(__name__)

_GUARD = ("title", "description", "workoutDay", "tssPlanned", "totalTimePlanned", "distancePlanned",
          "workoutTypeValueId", "structure")
_MAX_SPAN_DAYS = 31      # a slip of the date must not hide a whole season


def _same(a: Any, b: Any) -> bool:
    def dump(x: Any) -> str:
        return json.dumps(x, sort_keys=True, ensure_ascii=False, default=str)
    return dump(a) == dump(b)


def _brief(w: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(w.get("id")), "date": str(w.get("date"))[:10], "sport": w.get("sport"), "title": w.get("title")}


def _done(w: dict[str, Any]) -> bool:
    return (w.get("type") == "completed" or w.get("duration_actual") is not None
            or w.get("distance_actual_km") is not None)


async def lo_hide_week(start_date: str, end_date: str, hidden: bool = True, dry_run: bool = False,
                       time_budget_s: float = 75.0, workout_ids: list[str] | None = None) -> dict[str, Any]:
    from tp_mcp.tools.lo_review import athlete_identity
    from tp_mcp.tools.workouts import tp_get_workouts

    try:
        d0, d1 = dt.date.fromisoformat(start_date), dt.date.fromisoformat(end_date)
    except ValueError as e:
        return {"isError": True, "error_code": "INVALID_ARGS", "message": str(e)}
    if d1 < d0 or (d1 - d0).days > _MAX_SPAN_DAYS:
        return {"isError": True, "error_code": "INVALID_ARGS",
                "message": f"end_date must be on or after start_date and within {_MAX_SPAN_DAYS} days of it"}
    hidden = bool(hidden)
    only = {str(i) for i in workout_ids} if workout_ids else None
    ident = await athlete_identity()
    listed = await tp_get_workouts(start_date=start_date, end_date=end_date, workout_filter="all")
    if listed.get("isError"):
        return {**listed, **ident}

    targets: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for w in listed.get("workouts") or []:
        if only is not None and str(w.get("id")) not in only:
            continue
        (skipped if _done(w) else targets).append({**_brief(w), "is_hidden": w.get("is_hidden")})

    strength: list[dict[str, Any]] = []
    try:
        from tp_mcp.tools.strength import tp_get_strength_workouts

        s = await tp_get_strength_workouts(start_date, end_date)
        if not s.get("isError"):
            strength = [{"id": str(x.get("workout_id") or x.get("id")), "date": str(x.get("date"))[:10],
                         "title": x.get("title")} for x in s.get("workouts") or []]
    except Exception:  # noqa: BLE001 — the list is a courtesy, never a reason to fail the hide
        logger.exception("strength list failed")

    out: dict[str, Any] = {**ident, "window": [start_date, end_date], "hidden": hidden,
                           "skipped_completed": [{k: v for k, v in b.items() if k != "is_hidden"} for b in skipped],
                           "strength_builder_not_touched": strength}
    note = ("TP 不會自動解除隱藏：隱藏後選手看不到這些課，直到教練在 TP 網頁取消隱藏（或再呼叫本工具帶 hidden=false）。"
            "已有上傳資料的課 TP 不給隱藏，列在 skipped_completed。Strength Builder 肌力課在另一套 API，"
            "本工具不動，列在 strength_builder_not_touched——要隱藏請在 TP 網頁處理。")
    if dry_run:
        return {**out, "dry_run": True, "would_change": [b for b in targets if b.get("is_hidden") is not hidden],
                "already": [b for b in targets if b.get("is_hidden") is hidden], "note": note}

    changed: list[dict[str, Any]] = []
    already: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    pending: list[str] = []
    t0 = time.monotonic()
    async with TPClient() as client:
        athlete_id = await client.ensure_athlete_id()
        if not athlete_id:
            return {"isError": True, "error_code": "AUTH_INVALID",
                    "message": "Could not get athlete ID. Re-authenticate.", **ident}
        for i, t in enumerate(targets):
            b = {k: v for k, v in t.items() if k != "is_hidden"}
            if time_budget_s and time.monotonic() - t0 > float(time_budget_s):
                pending = [x["id"] for x in targets[i:]]
                break
            ep = f"/fitness/v6/athletes/{athlete_id}/workouts/{b['id']}"
            got = await client.get(ep)
            if got.is_error or not isinstance(got.data, dict):
                failed.append({**b, "error": "read failed"})
                continue
            before = got.data
            if before.get("isHidden") is hidden:
                already.append(b)
                continue
            body = copy.deepcopy(before)
            body["isHidden"] = hidden
            put = await client.put(ep, json=body)
            if put.is_error:
                failed.append({**b, "error": f"write failed: {put.message}"})
                continue
            back = await client.get(ep)
            if back.is_error or not isinstance(back.data, dict):
                failed.append({**b, "error": "read-back failed (the write may have landed)"})
                continue
            after = back.data
            moved = [k for k in _GUARD if not _same(before.get(k), after.get(k))]
            if after.get("isHidden") is not hidden:
                failed.append({**b, "error": "flag did not land", "landed": after.get("isHidden"),
                               "read_back_has_field": "isHidden" in after})
            elif moved:
                failed.append({**b, "error": "other fields changed", "fields": moved})
            else:
                changed.append(b)

    out.update(changed=changed, already=already, failed=failed, note=note,
               success=not failed and not pending)
    if pending:
        out["pending"] = pending
        out["pending_note"] = (f"超過 {float(time_budget_s):g} 秒沒輪到 {len(pending)} 堂："
                               "下一次帶 workout_ids＝pending 再呼叫")
    if failed:
        out.update(isError=True, error_code="HIDE_NOT_VERIFIED",
                   message=f"{len(failed)} 堂沒有確認{'隱藏' if hidden else '公開'}成功，見 failed")
    return out


def _as_bool(v: Any, default: bool) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    return default


def register_lo_hide(tools: list[Any], handlers: dict[str, Any]) -> None:
    from mcp.types import Tool

    tools.append(Tool(
        name="lo_hide_week",
        description=(
            "把一位選手某段日期內所有還沒完成的課一次隱藏（選手看不到）或公開，逐堂讀回確認隱藏狀態、"
            "並確認標題／課表文字／日期／TSS／時長／距離／結構都沒被動到。排完整週、檢查通過後呼叫。"
            "TP 不會自動解除隱藏。已完成的課不動；Strength Builder 肌力課只列出、不動。dry_run 只列出會動哪些課。"),
        input_schema={"type": "object", "properties": {
            "athlete": {"type": "string", "description": "Target athlete name or ID (coach accounts only)."},
            "start_date": {"type": "string", "description": "YYYY-MM-DD"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD（含當天；最多 31 天）"},
            "hidden": {"type": "boolean", "default": True, "description": "true＝隱藏、false＝公開"},
            "dry_run": {"type": "boolean", "default": False},
            "workout_ids": {"type": "array", "items": {"type": "string"},
                            "description": "只處理這幾堂（接續 pending 用）"},
            "time_budget_s": {"type": "number", "default": 75,
                              "description": "超過就不再處理下一堂，沒輪到的列在 pending"}},
            "required": ["start_date", "end_date"]},
    ))

    async def _h(a: dict[str, Any]) -> dict[str, Any]:
        return await lo_hide_week(a["start_date"], a["end_date"], _as_bool(a.get("hidden"), True),
                                  _as_bool(a.get("dry_run"), False), float(a.get("time_budget_s", 75)),
                                  list(a.get("workout_ids") or []) or None)

    handlers["lo_hide_week"] = _h
