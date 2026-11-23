"""lo_verify_intervals_batch — 一次逐段驗收多堂課、逐堂落檔（FORK 2026-11-22）。

Why: 全名單「閾值疑低估」掃描（專案 ``tp-ai-layer/tools/threshold_audit.py``）要對近 4 週
每堂質量課跑 ``lo_verify_intervals``；2026/11/22 第一次做是 95 次單堂呼叫。這支把它收成
一次呼叫：每堂結果寫到 ``save_dir/<workout_id>.json``，回傳只有統計與沒過的那幾堂。

* 橋接端等不到 80 秒就放棄等待，所以有 ``time_budget_s``：到時間就不再開新的，回
  ``remaining``。``skip_existing`` 預設開，同樣參數再呼叫一次就從沒做完的接下去。
* 確定性的結果才落檔：成功、``NO_STRUCTURE``、``NO_TIMESERIES``。其他錯誤（429、逾時、
  找不到課）不落檔，下次會重試——不留一個會被 ``skip_existing`` 永遠跳過的空檔。
* 每堂帶自己的 ``athlete``（TP ID 或名字），和單堂工具一樣經 ``athlete_override``。

Read-only against TrainingPeaks; writes only under ``save_dir``.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

from tp_mcp.client.context import athlete_override

MAX_ITEMS = 300
PERSIST_ERRORS = {"NO_STRUCTURE", "NO_TIMESERIES"}   # 重跑也不會變的錯誤
# 2026-11-23 線上實測：concurrency 1（約 4 秒一堂）不撞 429；2 以上跑十幾堂就整輪 429，
# 而且 http 層的 1 秒、3 秒重試救不回來——所以預設 1，撞到就全體停下來等。
BACKOFF_S: tuple[float, ...] = (10.0, 20.0)


def is_rate_limited(res: dict[str, Any]) -> bool:
    return bool(res.get("isError")) and "429" in str(res.get("message") or "")


def _err(code: str, message: str) -> dict[str, Any]:
    return {"isError": True, "error_code": code, "message": message}


def summarize(wid: str, athlete: str, res: dict[str, Any]) -> dict[str, Any]:
    """One compact row per workout: ok / unaligned / error."""
    row: dict[str, Any] = {"workout_id": wid, "athlete": athlete}
    if res.get("isError") or res.get("success") is False:
        row.update(status="error", error_code=res.get("error_code") or "ERROR",
                   message=str(res.get("message") or "")[:160])
        return row
    unaligned = res.get("align") == "elapsed" and bool(res.get("warning"))
    row.update(status="unaligned" if unaligned else "ok", align=res.get("align"),
               segments=len(res.get("segments") or []), drift_pct=res.get("drift_pct"))
    return row


def normalize_items(items: Any) -> list[dict[str, str]] | str:
    """Validate and de-duplicate ``[{workout_id, athlete}]`` (``athlete_id`` is accepted for
    ``athlete``, so a threshold_audit.py plan file works as is). Returns a message on bad input."""
    if not isinstance(items, list) or not items:
        return "items must be a non-empty list of {workout_id, athlete}"
    if len(items) > MAX_ITEMS:
        return f"at most {MAX_ITEMS} items per call (got {len(items)})"
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            return f"items[{i}] must be an object"
        wid = str(it.get("workout_id") or "").strip()
        ath = str(it.get("athlete") or it.get("athlete_id") or "").strip()
        if not wid or not ath:
            return f"items[{i}] needs both workout_id and athlete"
        if wid in seen:
            continue
        seen.add(wid)
        out.append({"workout_id": wid, "athlete": ath})
    return out


async def lo_verify_intervals_batch(
    items: list[dict[str, Any]],
    save_dir: str,
    concurrency: int = 1,
    skip_existing: bool = True,
    align: str = "auto",
    time_budget_s: float = 60.0,
    detail: str = "problems",
    items_file: str | None = None,
) -> dict[str, Any]:
    """Run ``lo_verify_intervals`` over many workouts, one JSON file per workout.

    Args:
        items: ``[{workout_id, athlete}]`` — athlete is the TP ID or name the workout belongs to.
        save_dir: directory on the machine running this server; ``<workout_id>.json`` per workout.
        concurrency: workouts verified at the same time. Leave it at 1: the analysis API
            rate-limits, and 2+ ran into 429 after a dozen workouts (2026-11-23).
        skip_existing: a workout whose file is already in ``save_dir`` is not fetched again.
        align: passed to every ``lo_verify_intervals`` call.
        time_budget_s: stop starting new workouts after this many seconds; the rest come back
            under ``remaining`` — call again with the same arguments to continue.
        detail: ``problems`` (default) returns only non-ok rows; ``rows`` returns every row.
        items_file: JSON file on this machine holding the same list (e.g. the ``plan.json`` written
            by threshold_audit.py); added to ``items`` so a long list need not be pasted.
    """
    from tp_mcp.tools.lo_verify import _ALIGN_MODES, lo_verify_intervals

    if items_file:
        try:
            loaded = json.loads(Path(str(items_file)).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            return _err("INVALID_ARGS", f"items_file: {e}")
        if not isinstance(loaded, list):
            return _err("INVALID_ARGS", "items_file must hold a JSON list")
        items = list(items or []) + loaded
    norm = normalize_items(items)
    if isinstance(norm, str):
        return _err("INVALID_ARGS", norm)
    if align not in _ALIGN_MODES:
        return _err("INVALID_ARGS", f"align must be one of {', '.join(_ALIGN_MODES)}")
    if not save_dir:
        return _err("INVALID_ARGS", "save_dir is required")
    sd = Path(str(save_dir)).expanduser()
    try:
        sd.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return _err("SAVE_DIR_UNWRITABLE", f"{sd}: {e}")

    rows: list[dict[str, Any]] = []
    queue: list[dict[str, str]] = []
    for it in norm:
        if skip_existing and (sd / f"{it['workout_id']}.json").exists():
            rows.append({**it, "status": "cached"})
        else:
            queue.append(it)

    started = time.monotonic()
    budget = max(1.0, float(time_budget_s))
    remaining: list[str] = []
    pos = 0
    lock = asyncio.Lock()
    cool_until = 0.0      # shared: a 429 anywhere makes every worker wait
    halted = False        # a 429 with no budget left to wait: stop handing out workouts

    async def run_one(it: dict[str, str]) -> dict[str, Any]:
        wait = cool_until - time.monotonic()
        if wait > 0:
            await asyncio.sleep(wait)
        token = athlete_override.set(it["athlete"])
        try:
            return await lo_verify_intervals(workout_id=it["workout_id"], align=align)
        except Exception as e:  # noqa: BLE001 - one bad workout must not sink the batch
            return _err("EXCEPTION", f"{type(e).__name__}: {e}")
        finally:
            athlete_override.reset(token)

    async def worker() -> None:
        nonlocal pos, cool_until, halted
        while True:
            async with lock:
                if pos >= len(queue) or halted:
                    return
                if time.monotonic() - started > budget:
                    return
                it = queue[pos]
                pos += 1
            res = await run_one(it)
            for wait in BACKOFF_S:
                if not is_rate_limited(res):
                    break
                if time.monotonic() - started + wait > budget:
                    halted = True          # no time left to wait it out; the rest stay in `remaining`
                    break
                cool_until = max(cool_until, time.monotonic() + wait)
                res = await run_one(it)
            if is_rate_limited(res):
                halted = True
            row = summarize(it["workout_id"], it["athlete"], res)
            if row["status"] != "error" or row.get("error_code") in PERSIST_ERRORS:
                payload = res if row["status"] != "error" else {
                    "success": False, "workout_id": it["workout_id"],
                    "error_code": res.get("error_code"), "message": res.get("message")}
                try:
                    (sd / f"{it['workout_id']}.json").write_text(
                        json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                    row["saved"] = True
                except OSError as e:
                    row.update(status="error", error_code="SAVE_FAILED", message=str(e)[:160])
            rows.append(row)

    await asyncio.gather(*(worker() for _ in range(max(1, min(int(concurrency), 8)))))
    remaining = [it["workout_id"] for it in queue[pos:]]

    count = {k: sum(1 for r in rows if r["status"] == k) for k in ("ok", "unaligned", "error", "cached")}
    retry = [r["workout_id"] for r in rows
             if r["status"] == "error" and r.get("error_code") not in PERSIST_ERRORS]
    transient: dict[str, int] = {}
    for r in rows:
        if r["status"] == "error" and r.get("error_code") not in PERSIST_ERRORS:
            key = str(r.get("message") or r.get("error_code"))
            transient[key] = transient.get(key, 0) + 1
    # problems = what a person has to look at; transient failures are just listed under `retry`
    shown = rows if detail == "rows" else [
        r for r in rows if r["status"] == "unaligned"
        or (r["status"] == "error" and r.get("error_code") in PERSIST_ERRORS)]
    return {
        "requested": len(norm), "done": len(rows) - count["cached"], "counts": count,
        "remaining": remaining, "retry": retry, "complete": not remaining and not retry,
        "transient": transient or None,
        "rows": shown, "save_dir": str(sd), "elapsed_s": round(time.monotonic() - started, 1),
        "note": ("每堂一檔 <workout_id>.json；unaligned＝實際與處方時長差太多、段落邊界會漂，不能直接判。"
                 "remaining＝時間到沒開始的、retry＝暫時性錯誤沒落檔的：同樣參數再呼叫一次就會接著做"
                 "（skip_existing）。判讀用專案 tools/threshold_audit.py report。"),
    }


def register_lo_verify_batch(tools: list[Any], handlers: dict[str, Any]) -> None:
    """Append ``lo_verify_intervals_batch`` to ``tools``/``handlers`` (server.py 接點)."""
    from mcp.types import Tool  # local import: keep module importable in tests

    tools.append(Tool(
        name="lo_verify_intervals_batch",
        description=(
            "lo_verify_intervals over MANY workouts in one call: each result is written to "
            "save_dir/<workout_id>.json and the response is only counts plus the workouts that "
            "need a look (unaligned / error). Built for roster-wide checks such as the 閾值疑低估 "
            "scan (project tools/threshold_audit.py: `plan` lists the quality sessions, this tool "
            "verifies them, `report` judges PROC-84e/07b). Every item carries its own athlete. "
            "Stops starting new workouts after time_budget_s and returns `remaining`; with "
            "skip_existing (default) the same call again continues where it stopped. Transient "
            "errors (429, timeouts) are not written, so they are retried next time; a 429 makes the "
            "batch wait and retry, and stop early if the budget is too short to wait. About 4 s per "
            "workout, so ~12 per call. Read-only."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "description": ("[{workout_id, athlete}] — athlete = TP ID or name owning the "
                                    "workout. Omit when items_file is given."),
                    "items": {
                        "type": "object",
                        "properties": {"workout_id": {"type": "string"}, "athlete": {"type": "string"}},
                        "required": ["workout_id"],
                    },
                },
                "save_dir": {
                    "type": "string",
                    "description": "Directory ON THE MACHINE RUNNING THIS SERVER; one <workout_id>.json each.",
                },
                "concurrency": {"type": "integer", "default": 1,
                                "description": "Leave at 1: 2+ hit the analysis API's 429 after a dozen workouts."},
                "skip_existing": {"type": "boolean", "default": True,
                                  "description": "Do not fetch a workout whose file is already in save_dir."},
                "align": {"type": "string", "enum": ["auto", "laps", "shift", "elapsed", "scale"], "default": "auto"},
                "time_budget_s": {
                    "type": "number", "default": 60,
                    "description": "Stop starting new workouts after this many seconds (bridge waits ~80 s).",
                },
                "detail": {"type": "string", "enum": ["problems", "rows"], "default": "problems"},
                "items_file": {
                    "type": "string",
                    "description": "JSON file ON THIS MACHINE with the same list (threshold_audit.py plan.json works).",
                },
            },
            "required": ["save_dir"],
        },
    ))

    async def _h(args: dict[str, Any]) -> dict[str, Any]:
        return await lo_verify_intervals_batch(
            items=list(args.get("items") or []), save_dir=str(args.get("save_dir") or ""),
            concurrency=int(args.get("concurrency", 1)), skip_existing=bool(args.get("skip_existing", True)),
            align=str(args.get("align", "auto")), time_budget_s=float(args.get("time_budget_s", 60)),
            detail=str(args.get("detail", "problems")), items_file=args.get("items_file"),
        )

    handlers["lo_verify_intervals_batch"] = _h
