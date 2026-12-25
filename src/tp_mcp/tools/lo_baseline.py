"""羅教練 fork-only: ``lo_load_baseline`` — what the coach actually wants this athlete's week to look like.

**Context (2026/11/17 建課段盤點).** ``learning/coach_edits.jsonl`` showed the coach still
editing 100+ sessions a week: the load I planned was raised by a median +13~18%, easy
rides / easy runs / rest days were swapped for aerobic sessions, and the most-edited
sessions were the aerobic ones, not the quality ones. All three are the same mistake —
planning from my own previous draft instead of from what the coach left on the calendar.

One read-only call before building a week answers, per athlete:

* **load** — for each of the last ``weeks`` full weeks: the tri TSS as it stands now
  (= after the coach's edits) and what I had planned (= now minus the logged edits);
* **mix** — how many easy sessions / rest days / aerobic sessions those weeks hold
  after the coach's edits, and how many the coach removed or added;
* **aerobic templates** — last week's aerobic sessions as the coach left them;
* **precheck** — when the target week is already built: its load and easy+rest count
  against those norms.

It reports numbers and hints only; the week type and the load stay the coach's call.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
from typing import Any

from tp_mcp.client.context import athlete_override

logger = logging.getLogger(__name__)

_TRI = {"Swim", "Bike", "Run"}
_EASY_WORDS = ("輕鬆", "恢復")
_AEROBIC_WORDS = ("有氧", "長距離", "長跑")


def _shift(day: str, days: int) -> str:
    return (dt.date.fromisoformat(day) + dt.timedelta(days=days)).isoformat()


def _has(title: Any, words: tuple[str, ...]) -> bool:
    return any(w in str(title or "") for w in words)


def _mix(rows: list[dict[str, Any]]) -> dict[str, int]:
    easy = rest = aerobic = 0
    for r in rows:
        sport, title = r.get("sport"), r.get("title")
        if sport in ("DayOff", "Day Off"):
            rest += 1
        elif sport in _TRI and (r.get("planned") or r.get("tss_planned")):
            if _has(title, _EASY_WORDS):
                easy += 1
            elif _has(title, _AEROBIC_WORDS):
                aerobic += 1
    return {"easy": easy, "rest": rest, "aerobic": aerobic}


def read_edits(athlete_keys: set[str]) -> list[dict[str, Any]]:
    """Coach edits logged for this athlete (by any of the keys the athlete was called with)."""
    from tp_mcp.tools.lo_sync import learning_dir

    d = learning_dir()
    path = d / "coach_edits.jsonl" if d else None
    if path is None or not path.exists():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and str(row.get("athlete")) in athlete_keys and row.get("kind"):
            out.append(row)
    return out


def _swim_factor(sport: Any, day: Any) -> float:
    """SWIM-107: planned swims dated before the cut-over carry the old, unscaled TSS. Restate
    them on the new scale so a week-on-week comparison does not read the rescale as more load."""
    from tp_mcp.tools.lo_swim import LOAD_SCALE, LOAD_SCALE_FROM

    return LOAD_SCALE if sport == "Swim" and str(day or "")[:10] < LOAD_SCALE_FROM else 1.0


def week_delta(edits: list[dict[str, Any]], start: str, end: str) -> dict[str, Any]:
    """What the coach's edits did to one week: tri TSS added on top of my plan, and the
    easy / rest sessions removed and aerobic sessions added."""
    tss = 0.0
    removed_easy_rest = added_aerobic = n = 0
    for e in edits:
        day = str(e.get("date") or "")[:10]
        if not (start <= day <= end):
            continue
        n += 1
        sport, title, kind = e.get("sport"), e.get("title"), e.get("kind")
        easy_or_rest = sport in ("DayOff", "Day Off") or (sport in _TRI and _has(title, _EASY_WORDS))
        if kind == "deleted" and easy_or_rest:
            removed_easy_rest += 1
        if kind == "added" and sport in _TRI and _has(title, _AEROBIC_WORDS):
            added_aerobic += 1
        if sport not in _TRI:
            continue
        if kind == "changed":
            t = (e.get("changes") or {}).get("tss_planned") or {}
            a, b = t.get("from"), t.get("to")
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                tss += (b - a) * _swim_factor(sport, day)
        elif kind in ("added", "deleted") and isinstance(e.get("tss_planned"), (int, float)):
            t = e["tss_planned"] * _swim_factor(sport, day)
            tss += t if kind == "added" else -t
    return {"tss": round(tss, 1), "edits": n, "removed_easy_rest": removed_easy_rest,
            "added_aerobic": added_aerobic}


# FORK 2026-12-05 (coach menu: 游泳公尺數／一般週量級檢查／帳本提醒).
# Three weeks after PROC-102 the coach still edited ~5 sessions per athlete per week. Replaying
# coach_edits.jsonl against the read-back snapshots (11/23–12/07) showed where the tool could
# and could not help:
#   * week total: when my draft of a normal week was under 97% of last week's coach-edited tri
#     load (21 of 60 athlete-weeks) the coach raised it by >20 TSS in 14 of them; when it was
#     level (0.97–1.03) in 0 of 9. The old 95% threshold and its "減量週屬正常" tail let most of
#     those through → 97%, and the tail is dropped once the coach's week type is passed in.
#   * swims are edited in the body text (reps / sets) and their TSS does not move, so the tri
#     ratio never saw them → metres per week, mine vs the coach's.
#   * NOT built: a per-session check against last week's same session. Whether my easy / aerobic
#     session was under, level with or over last week's, the coach raised 7–12% of them — the
#     position has no predictive value (26 listed, 1 of 11 raised sessions caught). A hint on
#     the coach's week-to-week growth fails the same way (level weeks were not raised).
# weekly_roster.py week types (+ validate_week's); anything else, or none, reads as a normal week
_NON_BUILD = {"deload", "taper", "off_season", "post_race", "race_week", "data_gap", "transition"}
_LOAD_FLOOR = 0.97       # a normal week under 97% of last week's coach-edited load gets a hint
_DELOAD_FLOOR = 0.75     # PER-06d (12/05 教練裁示): a deload week under 75% of the last three weeks' peak gets a hint
_LEDGER_STALE_DAYS = 8   # the weekly build should log every week; 8+ days = last week was skipped


def _kind(sport: Any, title: Any) -> str | None:
    """rest / easy / aerobic / other — same title test as ``_mix`` (easy wins over aerobic)."""
    if sport in ("DayOff", "Day Off"):
        return "rest"
    if sport not in _TRI:
        return None
    if _has(title, _EASY_WORDS):
        return "easy"
    return "aerobic" if _has(title, _AEROBIC_WORDS) else "other"


def swim_metres(workouts: list[dict[str, Any]]) -> tuple[int, dict[str, float]]:
    """Planned swim metres as the calendar stands, and per workout id. The body comes first:
    it is what the athlete reads, and the coach edits reps there without touching the field."""
    from tp_mcp.tools.lo_review import planned_distance_m

    total, by_id = 0.0, {}
    for w in workouts:
        if w.get("sport") != "Swim":
            continue
        m = planned_distance_m(w.get("description"))
        if not m:
            km = w.get("distance_planned_km")
            m = km * 1000.0 if isinstance(km, (int, float)) and km else None
        if m:
            total += m
            by_id[str(w.get("id"))] = m
    return round(total), by_id


def swim_edit_delta_m(edits: list[dict[str, Any]], start: str, end: str, by_id: dict[str, float]) -> int:
    """Metres the coach's edits added to the week's swims: the body diff of changed swims
    (＋ lines minus － lines, each with its own 趟／組 multiplier) and whole swims the coach
    added. A deleted swim left no metres in the log, so it is not subtracted."""
    from tp_mcp.tools.lo_review import planned_distance_m

    delta = 0.0
    for e in edits:
        day = str(e.get("date") or "")[:10]
        if e.get("sport") != "Swim" or not (start <= day <= end):
            continue
        if e.get("kind") == "changed":
            body = (e.get("changes") or {}).get("body")
            if not isinstance(body, list):
                continue
            lines = [ln for ln in body if isinstance(ln, str)]
            plus = "\n".join(ln[1:] for ln in lines if ln.startswith("+") and not ln.startswith("+++"))
            minus = "\n".join(ln[1:] for ln in lines if ln.startswith("-") and not ln.startswith("---"))
            delta += (planned_distance_m(plus) or 0.0) - (planned_distance_m(minus) or 0.0)
        elif e.get("kind") == "added":
            delta += by_id.get(str(e.get("workout_id")), 0.0)
    return round(delta)


def ledger_status(athlete_id: Any, today: str) -> dict[str, Any] | None:
    """When this athlete was last logged in learning/capability_log.jsonl (PROC-84d). 12/05:
    the ledger had 1–4 athletes a day since 10/21 and nothing after 11/24 — the scan is in
    sop-weekly 8f but not on the card-only read path, so the build never ran it."""
    try:
        from tp_mcp.tools import lo_progress as lp

        if lp.ledger_path() is None:
            return None
        last = max((str(r.get("logged") or "")[:10] for r in lp.read_ledger(str(athlete_id))), default="")
        days = (dt.date.fromisoformat(today) - dt.date.fromisoformat(last)).days if last else None
    except Exception:  # noqa: BLE001 — a reminder must never break the baseline
        return None
    return {"last_logged": last or None, "days_since": days,
            "stale": days is None or days > _LEDGER_STALE_DAYS}


def _median(vals: list[float]) -> float | None:
    vals = [v for v in vals if isinstance(v, (int, float))]
    return round(statistics.median(vals), 2) if vals else None


async def lo_load_baseline(week_start: str, weeks: int = 4, today: str | None = None,
                           week_type: str | None = None) -> dict[str, Any]:
    from tp_mcp.tools.lo_review import athlete_identity, summarize_workouts
    from tp_mcp.tools.workouts import tp_get_workouts

    try:
        dt.date.fromisoformat(week_start)
    except ValueError as e:
        return {"isError": True, "error_code": "INVALID_ARGS", "message": str(e)}
    weeks = max(1, min(int(weeks), 8))
    today = today or dt.date.today().isoformat()
    week_type = (week_type or "").strip().lower() or None
    build_week = week_type not in _NON_BUILD
    ident = await athlete_identity()
    keys = {str(athlete_override.get() or ""), str(ident.get("athlete_id") or ""),
            str(ident.get("athlete_name") or "")} - {""}
    edits = read_edits(keys)

    async def week(start: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        end = _shift(start, 6)
        res = await tp_get_workouts(start_date=start, end_date=end, workout_filter="all")
        if res.get("isError"):
            raise RuntimeError(f"{start}: {res.get('error_code')} {res.get('message')}")
        raw = res.get("workouts") or []
        summ = summarize_workouts(raw, today=today)
        rows = summ.get("workouts") or []
        coach = float((summ.get("totals") or {}).get("tss_planned_tri") or 0.0)
        for r in rows:                                        # SWIM-107: old swims → new TSS scale
            f = _swim_factor(r.get("sport"), r.get("date"))
            if f != 1.0 and isinstance(r.get("tss_planned"), (int, float)):
                coach += r["tss_planned"] * (f - 1)
                r["tss_planned"] = round(r["tss_planned"] * f, 1)
        d = week_delta(edits, start, end)
        mine = round(coach - d["tss"], 1)
        swim_m, by_id = swim_metres(raw)                      # FORK 2026-12-05
        return ({"week": start, "mine_tri": mine, "coach_tri": round(coach, 1),
                 "ratio": round(coach / mine, 2) if mine > 0 else None, **_mix(rows),
                 "swim_m": swim_m, "swim_m_mine": swim_m - swim_edit_delta_m(edits, start, end, by_id),
                 "coach_removed_easy_rest": d["removed_easy_rest"], "coach_added_aerobic": d["added_aerobic"],
                 "edits": d["edits"]}, rows)

    try:
        past = [await week(_shift(week_start, -7 * i)) for i in range(weeks, 0, -1)]
        target_row, target_rows = await week(week_start)
    except Exception as e:  # noqa: BLE001
        logger.exception("baseline read failed")
        return {"isError": True, "error_code": "API_ERROR", "message": f"{type(e).__name__}: {e}", **ident}

    rows = [p[0] for p in past]
    last_row, last_rows = past[-1]
    # Weeks far below the latest one (before the athlete started, off-season, race week)
    # are not what a normal week looks like — 11/17 實測: two pre-start weeks halved the
    # aerobic-session norm of an athlete who had only trained with us for two weeks.
    usable = [r for r in rows if r["coach_tri"] >= 0.5 * last_row["coach_tri"]] or rows
    norms = {"ratio_median": _median([r["ratio"] for r in usable if r["edits"]]),
             "easy_plus_rest_median": _median([r["easy"] + r["rest"] for r in usable]),
             "aerobic_median": _median([r["aerobic"] for r in usable]),
             "coach_tri_median": _median([r["coach_tri"] for r in usable]),
             "last_week_coach_tri": last_row["coach_tri"],
             "swim_m_median": _median([r["swim_m"] for r in usable if r["swim_m"]]),
             "last_week_swim_m": last_row["swim_m"],
             "weeks_used": [r["week"] for r in usable]}

    def template(kind: str) -> list[dict[str, Any]]:
        return [{k: r.get(k) for k in ("id", "date", "sport", "title", "planned", "unit", "tss_planned")}
                for r in last_rows
                if _kind(r.get("sport"), r.get("title")) == kind and (r.get("planned") or r.get("tss_planned"))]

    out: dict[str, Any] = {**ident, "week_start": week_start, "week_type": week_type, "weeks": rows,
                           "norms": norms, "aerobic_templates_last_week": template("aerobic"),
                           "easy_templates_last_week": template("easy")}
    led = ledger_status(ident.get("athlete_id"), today)
    if led:
        out["capability_ledger"] = led
        if led["stale"]:
            when = (f"最後入帳 {led['last_logged']}（{led['days_since']} 天前）" if led["last_logged"]
                    else "還沒有這位選手的紀錄")
            out["reminders"] = [f"能力帳本{when}：排課前跑 lo_capability_scan（PROC-84／84d）"]
    built = [r for r in target_rows if r.get("sport") in _TRI and (r.get("planned") or r.get("tss_planned"))]
    if built:
        hints: list[str] = []
        er = target_row["easy"] + target_row["rest"]
        norm = norms["easy_plus_rest_median"]
        if norm is not None and er - norm >= 1:        # PROC-102 (11/17 教練裁示): 多 1 堂就提
            hints.append(f"輕鬆課＋休息日 {er} 堂，近 {weeks} 週教練改後的中位數是 {norm:g}")
        vs_last = (round(target_row["coach_tri"] / last_row["coach_tri"], 2) if last_row["coach_tri"] else None)
        gap = round(last_row["coach_tri"] - target_row["coach_tri"], 1)
        if build_week:      # FORK 2026-12-05: 減量／比賽／賽後週本來就該低，只回數字不提示
            tail = "" if week_type else "（減量、比賽、賽後週屬正常）"
            if vs_last is not None and vs_last < _LOAD_FLOOR:
                hints.append(f"三項 {target_row['coach_tri']:g} 是上週教練改後 {last_row['coach_tri']:g} 的 "
                             f"{vs_last:.0%}，差 {gap:g} TSS{tail}")
            if last_row["swim_m"] and target_row["swim_m"] < 0.95 * last_row["swim_m"]:
                hints.append(f"游泳 {target_row['swim_m']:g} 公尺低於上週教練改後的 {last_row['swim_m']:g}{tail}")
        # FORK 2026-12-05 (PER-06d, coach menu): my deload weeks sat at 64–82% of the last three
        # weeks' coach-edited peak (median 68%, n=5); the coach left them at 71–93% (median 82%)
        # and raised 4 of the 5. PER-06 says 70–80%.
        peak = max((r["coach_tri"] for r in rows[-3:]), default=0.0)
        vs_peak = target_row["coach_tri"] / peak if peak else None
        if week_type == "deload" and vs_peak is not None and vs_peak < _DELOAD_FLOOR:
            hints.append(f"減量週三項 {target_row['coach_tri']:g} 是前三週教練改後高點 {peak:g} 的 {vs_peak:.0%}，"
                         f"低於 75%（PER-06d），差 {round(_DELOAD_FLOOR * peak - target_row['coach_tri'], 1):g} TSS")
        out["precheck"] = {"tri": target_row["coach_tri"], "mine_tri": target_row["mine_tri"],
                           "ratio": target_row["ratio"], "edits": target_row["edits"],
                           "vs_last_week": vs_last,
                           "recent_peak_tri": peak, "vs_recent_peak": round(vs_peak, 2) if vs_peak else None,
                           "swim_m": target_row["swim_m"], "swim_m_mine": target_row["swim_m_mine"],
                           "easy": target_row["easy"],
                           "rest": target_row["rest"], "aerobic": target_row["aerobic"],
                           "hints": hints}
    out["note"] = ("coach_tri＝日曆現況（教練改後）；mine_tri＝現況扣掉 coach_edits.jsonl 記到的改動。"
                   "沒被 lo_diff_week 掃過的週 edits=0、比值不列入中位數。"
                   "swim_m＝課表本體加總的游泳公尺（教練改後）；swim_m_mine 扣掉教練在本體加的公尺與整堂新增的游泳課"
                   "（刪掉的游泳課帳本沒記公尺，不扣）。一般週三項低於上週教練改後的 97% 才提示；week_type 給 deload／"
                   "taper／race_week／post_race／off_season／data_gap 時不發「低於」類提示。"
                   "減量週（deload）另比前三週教練改後的最高一週：低於 75% 提示（PER-06d）。"
                   "2026-12-26 以前的游泳預排 TSS 已乘 1.65 換成新口徑再比（SWIM-107）。"
                   "數字只供送審，量級與週型由教練決定。")
    return out


def register_lo_baseline(tools: list[Any], handlers: dict[str, Any]) -> None:
    from mcp.types import Tool

    tools.append(Tool(
        name="lo_load_baseline",
        description=(
            "排課前置：這位選手近 N 個完整週「我排的三項 TSS → 教練改後」與比值、游泳公尺數（我排 → 教練改後）、"
            "教練改後每週的輕鬆課／休息日／有氧課數、教練刪掉的輕鬆課與休息日數、上一週教練改後的有氧課與輕鬆課"
            "清單（當範本）；目標週已建課時另回 precheck（三項量、游泳公尺、輕鬆課＋休息日數對照上週與常態的提示；"
            "減量週低於前三週高點 75% 的提示）。"
            "reminders＝能力帳本超過 8 天沒入帳時提醒跑 lo_capability_scan。唯讀，只給數字與提示。"),
        input_schema={"type": "object", "properties": {
            "athlete": {"type": "string", "description": "Target athlete name or ID (coach accounts only)."},
            "week_start": {"type": "string", "description": "要排的那週週一 YYYY-MM-DD"},
            "weeks": {"type": "integer", "default": 4, "description": "往前看幾個完整週（1–8）"},
            "week_type": {"type": "string",
                          "description": "教練定的週型（weekly_roster 的值）：normal｜deload｜off_season｜post_race｜"
                                         "race_week｜data_gap，或 taper。不給＝當一般週。"},
            "today": {"type": "string", "description": "YYYY-MM-DD; default server local date."}},
            "required": ["week_start"]},
    ))

    async def _h(a: dict[str, Any]) -> dict[str, Any]:
        return await lo_load_baseline(a["week_start"], int(a.get("weeks", 4)), a.get("today"), a.get("week_type"))

    handlers["lo_load_baseline"] = _h
