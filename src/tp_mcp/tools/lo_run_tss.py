"""FORK (羅教練 2026/11/30): lo_run_tss_to_pace — 跑步 TSS 從跑步功率改成配速（rTSS）。

背景：Garmin 錶會在跑步檔裡寫跑步功率。選手沒有跑步專屬功率區間（workoutTypeId 3）時，
TP 拿通用（自行車）FTP 去算跑步 TSS，IF 常常 >1.1，跑步 TSS 被灌水約 2 倍，CTL／ATL／TSB 全部失真
（2026/11/30 Fish Lim：IMM 跑步 TSS 542 vs rTSS 259；全部跑步中位數 127 TSS/h）。

TP 自己的分析端點（``/workout-analysis/v2/analyze/summary``）每堂都會算 rTSS——本工具只是把該堂的
``tssActual`` 換成 TP 自己算的 rTSS，不自己估數字：

  scan（預設）  逐堂抓 summary，列出 tssActual／rTSS／hrTSS／倍率與分類，不寫入。
  write         只改分類為 ``power_inflated`` 的課：GET 原課 → tssActual=rTSS → PUT → 再 GET 讀回驗證。

護欄：
  * 選手有跑步專屬功率區間（powerZones workoutTypeId 3，Stryd 功率跑選手）＝功率 TSS 是對的，
    write 一律拒絕（force=true 才放行）。
  * 只動已完成的跑步課（含 multisport 裡的跑段）；沒有 rTSS 的課跳過。
  * 讀回沒落地連續 3 堂就停（代表 TP 不接受手改或會重算），回報已改清單。
  * 分析端點 429：等 30 秒重試，最多 3 次；再撞就停在原地，回報下次從哪一堂接著跑。

閾值換算（2026/12/21 加，羅教練：謝宗諭 5:05→4:10）：TP 存的 rTSS 是上傳當時用「當時的跑步閾值」算的，
改閾值後舊課不會重算。帶 ``rescale_from_pace``＋``rescale_to_pace``（例 '5:05/km'→'4:10/km'）時，
目標值改成 ``rTSS ×（新閾值秒÷舊閾值秒）²``（IF 與閾值速度成反比、TSS ∝ IF²），只動 power_inflated／already_pace
（＝tssActual 是功率值或 TP 的 rTSS）；已等於目標值的列 ``already_rescaled``、不重寫，所以可重跑。
呼叫端要確認舊值真的是當時算 rTSS 用的閾值（可用 rIF×NGP 反推）。

限制：這只修「已上傳」的課。選手帳號的跑步 TSS 計算偏好要在 TP 網頁改（MCP 寫不到那個欄位，
``preferredRunningTssSource`` 讀回也不可信），沒改之前新上傳的跑步仍會用功率算——週檢可再跑一次 scan。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx

from tp_mcp.client import TPClient

logger = logging.getLogger(__name__)

RUN_TYPE_ID = 3
MAX_SPAN_DAYS = 730
CHUNK_DAYS = 90
RETRY_429_WAIT = 30.0
RETRY_429_MAX = 3
NOT_LANDED_STOP = 3


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def classify(tss_actual: Any, rtss: Any, min_ratio: float = 1.3) -> str:
    """Pure: one run → power_inflated | already_pace | other_source | no_rtss | no_tss."""
    t, r = _num(tss_actual), _num(rtss)
    if t is None:
        return "no_tss"
    if r is None or r <= 0:
        return "no_rtss"
    if abs(t - r) <= max(0.6, 0.02 * r):
        return "already_pace"
    if t >= r * min_ratio:
        return "power_inflated"
    return "other_source"


def parse_pace(v: Any) -> float | None:
    """Pure: 'M:SS/km' | 'M:SS' | seconds → seconds per km."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v) if v > 0 else None
    if not isinstance(v, str):
        return None
    t = v.strip().lower().replace("/km", "").strip()
    try:
        m, sec = t.split(":")
        out = int(m) * 60 + float(sec)
    except ValueError:
        return None
    return out if out > 0 else None


def rescale_factor(from_pace: Any, to_pace: Any) -> float | None:
    """Pure: TSS multiplier when the run threshold pace changes old→new = (new_sec / old_sec)²."""
    a, b = parse_pace(from_pace), parse_pace(to_pace)
    if not a or not b:
        return None
    return (b / a) ** 2


def classify_rescale(tss_actual: Any, rtss: Any, factor: float, min_ratio: float = 1.3,
                     include_other: bool = False) -> tuple[str, float | None]:
    """Pure: rescale mode → (class, target). rescale | already_rescaled | base classes.

    include_other=True also rescales other_source rows — for a second threshold change, when the runs
    already hold an earlier rescaled value (tssActual < rTSS). The target always comes from TP's stored rTSS,
    so from_pace stays the threshold of upload time (e.g. 5:05→4:10, later 5:05→4:05, never 4:10→4:05)."""
    r = _num(rtss)
    base = classify(tss_actual, rtss, min_ratio)
    if r is None or r <= 0:
        return base, None
    target = round(r * factor, 2)
    t = _num(tss_actual)
    if t is not None and abs(t - target) <= max(0.6, 0.02 * target):
        return "already_rescaled", target
    if base in ("power_inflated", "already_pace") or (include_other and base == "other_source"):
        return "rescale", target
    return base, None


def run_power_zone(settings: dict[str, Any]) -> dict[str, Any] | None:
    """Pure: the athlete's run-specific power set (Stryd-style power runner), if any."""
    for g in settings.get("powerZones") or []:
        if isinstance(g, dict) and g.get("workoutTypeId") == RUN_TYPE_ID and (_num(g.get("threshold")) or 0) > 0:
            return {"workoutTypeId": RUN_TYPE_ID, "threshold": g.get("threshold")}
    return None


def summary_totals(body: dict[str, Any] | None) -> dict[str, float | None]:
    """Pure: v2 summary body → {TSS, rTSS, hrTSS, IF, rIF} keyed by friendlyName (fallback identifier)."""
    out: dict[str, float | None] = {}
    for name, meta in ((body or {}).get("data") or {}).items():
        if isinstance(meta, dict):
            out[meta.get("friendlyName") or name] = _num(meta.get("value"))
    return {k: out.get(k) for k in ("TSS", "rTSS", "hrTSS", "IF", "rIF")}


def _chunks(start: date, end: date) -> list[tuple[date, date]]:
    out, s = [], start
    while s <= end:
        e = min(end, s + timedelta(days=CHUNK_DAYS - 1))
        out.append((s, e))
        s = e + timedelta(days=1)
    return out


def _err(code: str, msg: str, **extra: Any) -> dict[str, Any]:
    return {"isError": True, "error_code": code, "message": msg, **extra}


async def _list_runs(start: date, end: date, ids: set[str] | None) -> tuple[list[dict[str, Any]], str | None]:
    from tp_mcp.tools.workouts import tp_get_workouts
    runs: list[dict[str, Any]] = []
    for s, e in _chunks(start, end):
        r = await tp_get_workouts(s.isoformat(), e.isoformat(), "completed")
        if not isinstance(r, dict) or r.get("isError"):
            return runs, f"list {s}..{e}: {(r or {}).get('message') if isinstance(r, dict) else r}"
        for w in r.get("workouts") or []:
            if w.get("sport") != "Run" or w.get("type") != "completed":
                continue
            if ids is not None and str(w.get("id")) not in ids:
                continue
            runs.append(w)
    runs.sort(key=lambda w: (w.get("date") or "", str(w.get("id"))))
    return runs, None


async def _summary(http_client: httpx.AsyncClient, headers: dict[str, str], wid: str) -> tuple[dict | None, dict | None]:
    from tp_mcp.tools.analyze import _SUMMARY_PATH, _post_analysis
    for attempt in range(RETRY_429_MAX + 1):
        body, err = await _post_analysis(http_client, _SUMMARY_PATH, headers, int(wid))
        if err and "429" in str(err.get("message")) and attempt < RETRY_429_MAX:
            await asyncio.sleep(RETRY_429_WAIT)
            continue
        return body, err
    return None, _err("RATE_LIMITED", "analysis API 429")


def _tss_fields(raw: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in raw.items() if "tss" in k.lower() and not isinstance(v, (dict, list))}


async def lo_run_tss_to_pace(
    start_date: str,
    end_date: str,
    mode: str = "scan",
    min_ratio: float = 1.3,
    workout_ids: list[str] | None = None,
    max_workouts: int = 200,
    force: bool = False,
    save_to: str | None = None,
    rescale_from_pace: Any = None,
    rescale_to_pace: Any = None,
    rescale_include_other: bool = False,
) -> dict[str, Any]:
    from tp_mcp.tools.lo_review import athlete_identity

    if mode not in ("scan", "write"):
        return _err("INVALID_ARGS", "mode must be scan or write")
    try:
        start, end = date.fromisoformat(start_date), date.fromisoformat(end_date)
    except (TypeError, ValueError):
        return _err("INVALID_ARGS", "dates must be YYYY-MM-DD")
    if end < start or (end - start).days > MAX_SPAN_DAYS:
        return _err("INVALID_ARGS", f"end must be on/after start, span ≤ {MAX_SPAN_DAYS} days")
    try:
        min_ratio = float(min_ratio)
    except (TypeError, ValueError):
        return _err("INVALID_ARGS", "min_ratio must be a number")
    if min_ratio < 1.1:
        return _err("INVALID_ARGS", "min_ratio must be ≥ 1.1 (below that hrTSS/pace noise gets rewritten)")
    factor = None
    if rescale_from_pace is not None or rescale_to_pace is not None:
        factor = rescale_factor(rescale_from_pace, rescale_to_pace)
        if factor is None:
            return _err("INVALID_ARGS", "rescale needs both rescale_from_pace and rescale_to_pace as 'M:SS/km'")
        if not 0.4 <= factor <= 1.6:
            return _err("INVALID_ARGS", f"rescale factor {factor:.3f} out of 0.4–1.6 — check the two paces")
    max_workouts = max(1, min(int(max_workouts), 500))
    ids = {str(i) for i in workout_ids} if workout_ids else None

    ident = await athlete_identity()
    out: dict[str, Any] = {**ident, "mode": mode, "range": [start_date, end_date], "min_ratio": min_ratio}
    if factor is not None:
        out["rescale"] = {"from": rescale_from_pace, "to": rescale_to_pace, "factor": round(factor, 4)}

    async with TPClient() as client:
        aid = await client.ensure_athlete_id()
        if not aid:
            return _err("AUTH_INVALID", "Could not get athlete ID.")
        sr = await client.get(f"/fitness/v1/athletes/{aid}/settings")
        settings = sr.data if (not sr.is_error and isinstance(sr.data, dict)) else {}
        guard = run_power_zone(settings)
        out["run_power_zone"] = guard
        if mode == "write" and guard and not force:
            return {**out, **_err("POWER_RUNNER", (
                f"選手有跑步專屬功率區間（FTP {guard['threshold']} W）＝功率跑選手，跑步功率 TSS 本來就對。"
                "確定要改才帶 force=true。"))}

        runs, list_err = await _list_runs(start, end, ids)
        if list_err:
            return {**out, **_err("API_ERROR", list_err)}
        out["runs_found"] = len(runs)
        todo, rest = runs[:max_workouts], runs[max_workouts:]
        if rest:
            out["not_reached"] = {"count": len(rest), "resume_from": rest[0].get("date"),
                                  "note": "超過 max_workouts，下次從這天接著跑"}

        token = await client._ensure_access_token()
        access = client._token_cache.access_token if token.success else None
        if not access:
            return {**out, **_err("AUTH_INVALID", token.message or "No access token.")}
        headers = {
            "Authorization": f"Bearer {access}",
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Content-Type": "application/json",
            "Origin": "https://app.trainingpeaks.com",
            "Referer": "https://app.trainingpeaks.com/",
        }

        rows: list[dict[str, Any]] = []
        halted = None
        async with httpx.AsyncClient(timeout=60.0) as http_client:
            for i, w in enumerate(todo):
                wid = str(w.get("id"))
                body, err = await _summary(http_client, headers, wid)
                if err:
                    if err.get("error_code") in ("RATE_LIMITED", "AUTH_EXPIRED") or "429" in str(err.get("message")):
                        halted = {"at": w.get("date"), "workout_id": wid, "reason": err.get("message"),
                                  "note": "下次從這天接著跑（start_date 設這天）"}
                        break
                    rows.append({"id": wid, "date": w.get("date"), "title": w.get("title"),
                                 "class": "no_rtss", "error": err.get("message")})
                    continue
                tot = summary_totals(body)
                t = _num(w.get("tss_actual"))
                if factor is not None:
                    cls, target = classify_rescale(t, tot["rTSS"], factor, min_ratio, rescale_include_other)
                else:
                    cls, target = classify(t, tot["rTSS"], min_ratio), None
                km = _num(w.get("distance_actual_km"))
                row = {"id": wid, "date": w.get("date"), "title": w.get("title"),
                       "km": round(km, 2) if km else None, "tss_actual": t,
                       "rTSS": tot["rTSS"], "hrTSS": tot["hrTSS"], "IF": tot["IF"],
                       "ratio": round(t / tot["rTSS"], 2) if t and tot["rTSS"] else None,
                       "class": cls}
                if target is not None:
                    row["target"] = target
                rows.append(row)
                await asyncio.sleep(0.15)
        if halted:
            out["halted"] = halted

        if mode == "write":
            fails_in_row = 0
            tss_fields_seen: dict[str, Any] | None = None
            write_cls = "rescale" if factor is not None else "power_inflated"
            for row in rows:
                if row.get("class") != write_cls:
                    continue
                if fails_in_row >= NOT_LANDED_STOP:
                    row["status"] = "skipped_after_failures"
                    continue
                ep = f"/fitness/v6/athletes/{aid}/workouts/{row['id']}"
                g = await client.get(ep)
                if g.is_error or not isinstance(g.data, dict):
                    row["status"] = f"get_failed: {g.message}"
                    fails_in_row += 1
                    continue
                raw = g.data
                if raw.get("workoutTypeValueId") != RUN_TYPE_ID:
                    row["status"] = "not_a_run_on_reread"
                    continue
                if tss_fields_seen is None:
                    tss_fields_seen = _tss_fields(raw)
                new = round(float(row["target"] if factor is not None else row["rTSS"]), 2)
                raw["tssActual"] = new
                p = await client.put(ep, json=raw)
                if p.is_error:
                    row["status"] = f"put_failed: {p.message}"
                    fails_in_row += 1
                    continue
                b = await client.get(ep)
                got = _num((b.data or {}).get("tssActual")) if isinstance(b.data, dict) else None
                if got is not None and abs(got - new) < 0.6:
                    row["status"] = "written"
                    row["tss_after"] = got
                    fails_in_row = 0
                else:
                    row["status"] = "not_landed"
                    row["tss_after"] = got
                    fails_in_row += 1
            out["tss_fields_on_first_write"] = tss_fields_seen
            if fails_in_row >= NOT_LANDED_STOP:
                out["stopped"] = f"連續 {NOT_LANDED_STOP} 堂讀回沒落地，已停：TP 可能不接受手改 tssActual 或會重算"

    counts: dict[str, int] = {}
    for r in rows:
        counts[r["class"]] = counts.get(r["class"], 0) + 1
    infl = [r for r in rows if r["class"] == ("rescale" if factor is not None else "power_inflated")]
    out["counts"] = counts
    if factor is not None:
        out["rescale_tss"] = {"before": round(sum(r["tss_actual"] or 0 for r in infl), 1),
                              "after": round(sum(r["target"] or 0 for r in infl), 1)}
    else:
        out["power_inflated_tss"] = {"before": round(sum(r["tss_actual"] or 0 for r in infl), 1),
                                     "after_if_rtss": round(sum(r["rTSS"] or 0 for r in infl), 1)}
    if mode == "write":
        st: dict[str, int] = {}
        for r in infl:
            st[r.get("status", "?")] = st.get(r.get("status", "?"), 0) + 1
        out["write_status"] = st
        out["next_step"] = ("寫完重抓 tp_get_fitness 看 CTL／ATL／TSB；選手帳號的跑步 TSS 偏好沒在 TP 網頁改成 rTSS 前，"
                            "新上傳的跑步仍會用功率算，週檢再跑一次 scan。")
    keep = ("power_inflated", "rescale") if len(rows) > 40 else None
    out["rows"] = [r for r in rows if keep is None or r["class"] in keep]
    if keep:
        out["rows_note"] = f"共 {len(rows)} 堂，只列 power_inflated／rescale；完整清單用 save_to"
    if save_to:
        try:
            Path(save_to).write_text(json.dumps({**out, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
            out["saved_to"] = save_to
        except OSError as e:
            out["save_error"] = str(e)
    return {**out, "success": True}


LO_RUN_TSS_TOOLS = ("lo_run_tss_to_pace",)


def register_lo_run_tss(tools: list[Any], handlers: dict[str, Any]) -> None:
    from mcp.types import Tool
    tools.append(Tool(name="lo_run_tss_to_pace", description=(
        "Runs whose TSS came from running power (Garmin, no run power zone → IF>1) → set tssActual to TP's own "
        "rTSS (pace). mode=scan lists only; write changes power_inflated runs (GET→PUT→read back). Refuses "
        "power runners (run power zone set) unless force. Ask the coach before write. After the run threshold pace "
        "changes, pass rescale_from_pace + rescale_to_pace (old→new, 'M:SS/km') to set tssActual = rTSS × "
        "(new/old)² — rTSS stored by TP keeps the threshold of upload time; rerunnable (already_rescaled skipped)."),
        input_schema={"type": "object", "properties": {
            "start_date": {"type": "string", "description": "YYYY-MM-DD"},
            "end_date": {"type": "string", "description": "YYYY-MM-DD; span ≤ 730 days"},
            "mode": {"type": "string", "enum": ["scan", "write"], "default": "scan"},
            "min_ratio": {"type": "number", "default": 1.3,
                          "description": "tssActual ÷ rTSS at or above this = power_inflated"},
            "workout_ids": {"type": "array", "items": {"type": "string"}},
            "max_workouts": {"type": "integer", "default": 200},
            "force": {"type": "boolean", "default": False},
            "save_to": {"type": "string"},
            "rescale_from_pace": {"type": "string",
                                  "description": "threshold pace TP's stored rTSS was computed with, 'M:SS/km'"},
            "rescale_to_pace": {"type": "string", "description": "new threshold pace, 'M:SS/km'"},
            "rescale_include_other": {"type": "boolean", "default": False, "description": (
                "also rescale runs whose tssActual is neither power nor rTSS (a value from an earlier rescale); "
                "from_pace must still be the upload-time threshold")}},
            "required": ["start_date", "end_date"]}))

    async def _h(a):
        return await lo_run_tss_to_pace(a["start_date"], a["end_date"], a.get("mode", "scan"),
                                        a.get("min_ratio", 1.3), a.get("workout_ids"),
                                        int(a.get("max_workouts", 200)), bool(a.get("force", False)),
                                        a.get("save_to"), a.get("rescale_from_pace"), a.get("rescale_to_pace"),
                                        bool(a.get("rescale_include_other", False)))
    handlers["lo_run_tss_to_pace"] = _h
