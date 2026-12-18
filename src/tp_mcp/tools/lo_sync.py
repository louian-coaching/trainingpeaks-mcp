"""Coach-edit sync tools (2026/09/23 教練裁示「四點都做」)：

  lo_diff_week             — what changed in TP since the last week read-back
  lo_render_body           — rebuild 課表本體 lines from structured_workout
  lo_delete_workouts_batch — delete several workouts, each verified gone

Background: the working pattern is "assistant builds → coach edits in the TP
builder → assistant syncs the text". On 2026/09/23 that sync ran seven times
by hand (Yema ×2, 赵祎明 ×1, abu ×4): read back, diff against the build file,
convert % to watts / pace, rewrite, validate. Changes were missed (abu 10/1 and
10/4 surfaced only while syncing 10/3) and one text/graph conflict (赵祎明 10/1,
45 vs 64 min) had to be escalated.

Snapshot: every planned-week read-back through ``lo_get_week_for_validate``
(which the create/update batch tools also use for whole-week read-back) stores
the rows per athlete under ``~/trainingpeaks-mcp/_scratch/snapshots/``. The
diff compares the live week against that snapshot; workouts are matched by id,
so a moved workout is reported as moved, not as delete + add.
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from tp_mcp.client.context import athlete_override
from tp_mcp.tools.lo_render import (
    render_for_workout,
    split_description,
    thresholds_from_settings,
)

# ---------------------------------------------------------------------------
# snapshot store
# ---------------------------------------------------------------------------


def snapshot_dir() -> Path:
    env = os.environ.get("TP_LO_SNAPSHOT_DIR")
    return Path(env).expanduser() if env else Path.home() / "trainingpeaks-mcp" / "_scratch" / "snapshots"


def _athlete_key() -> str:
    raw = athlete_override.get() or "self"
    return re.sub(r"[^\w\-]+", "_", str(raw).strip()) or "self"


def _snap_path(key: str | None = None) -> Path:
    return snapshot_dir() / f"{key or _athlete_key()}.json"


def load_snapshot(key: str | None = None) -> dict[str, Any]:
    p = _snap_path(key)
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"workouts": {}}


def _day(v: Any) -> str:
    return str(v or "")[:10]


def save_snapshot(rows: list[dict[str, Any]], start: str, end: str, key: str | None = None,
                  *, track_pending: bool = True, clear_pending: bool = False) -> str | None:
    """Replace the snapshot's [start, end] window with ``rows``. Never raises.

    FORK (2026/10/30, TECH-56): every planned-week read-back writes here, and
    used to overwrite the window silently. A coach edit made between two
    read-backs (we read back to validate, the coach edits in TP, we read back
    again for some other reason) therefore became the new baseline and
    ``lo_diff_week`` later reported nothing — Justin 10/29 swim body and 10/31
    long-ride structure, 2026/10/21. Our own writes are already merged into
    the baseline when they happen (``upsert_snapshot_rows``), so what still
    differs at read-back time is someone else's edit. ``track_pending`` keeps
    the pre-edit row in ``pending_before`` until ``lo_diff_week`` reports it
    (``clear_pending``). New ids are not tracked: single creates do not pass
    through the baseline, so "added" here would mostly be our own work.
    """
    try:
        snap = load_snapshot(key)
        ws: dict[str, Any] = snap.get("workouts") or {}
        pending: dict[str, Any] = dict(snap.get("pending_before") or {})
        if track_pending:
            now_ids = {str(r.get("id")): r for r in rows if r.get("id") is not None}
            for wid, old in ws.items():
                if not (start <= _day(old.get("date")) <= end) or wid in pending:
                    continue
                new = now_ids.get(wid)
                if new is None or _human_change(old, new):
                    pending[wid] = {**old, "_absorbed_at": datetime.now().isoformat(timespec="seconds")}
        if clear_pending:
            ids_now = {str(r.get("id")) for r in rows if r.get("id") is not None}
            pending = {i: r for i, r in pending.items()
                       if i not in ids_now and not (start <= _day(r.get("date")) <= end)}
        ws = {i: w for i, w in ws.items() if not (start <= _day(w.get("date")) <= end)}
        for r in rows:
            if r.get("id") is not None:
                ws[str(r["id"])] = r
        windows = [w for w in (snap.get("windows") or []) if isinstance(w, dict)]
        if {"start": start, "end": end} not in windows:
            windows.append({"start": start, "end": end})
        snap = {"workouts": ws, "updated": datetime.now().isoformat(timespec="seconds"),
                "last_window": {"start": start, "end": end}, "windows": windows[-12:]}
        if pending:
            snap["pending_before"] = pending
        p = _snap_path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        return str(p)
    except Exception:  # noqa: BLE001 — a snapshot must never break a read-back
        return None


def _covered(snap: dict[str, Any], day: str) -> bool:
    wins = list(snap.get("windows") or [])
    if isinstance(snap.get("last_window"), dict):
        wins.append(snap["last_window"])
    return any(isinstance(w, dict) and str(w.get("start")) <= day <= str(w.get("end")) for w in wins)


_FIELD_MAP = {
    "description": ("description",), "title": ("title",), "sport": ("sport",), "date": ("date",),
    "tss_planned": ("tss_planned",), "duration_minutes": ("duration_planned",),
    "distance_km": ("distance_planned_km",),
    "structured_workout": ("structured_workout", "tss_planned", "duration_planned"),
    "structure": ("structured_workout", "tss_planned", "duration_planned"),
}


def upsert_snapshot_rows(rows: list[dict[str, Any]], key: str | None = None,
                         only_fields: set[str] | None = None) -> str | None:
    """FORK (2026/10/03): record our OWN writes in the baseline. Never raises.

    Without this, every edit made through an lo_ write tool stayed in the
    snapshot as its pre-edit version, so the next ``lo_diff_week`` reported
    Claude's own change as "the coach edited this" and the real coach edits
    were buried among them. Only rows the snapshot already knows (same id, or
    a date inside a window it has read) are written — a partial snapshot must
    not pretend to cover a week it never read."""
    try:
        snap = load_snapshot(key)
        ws: dict[str, Any] = snap.get("workouts") or {}
        touched = 0
        for r in rows or []:
            wid = r.get("id")
            if wid is None:
                continue
            if str(wid) in ws or _covered(snap, _day(r.get("date"))):
                if only_fields is not None and str(wid) in ws:
                    # FORK 2026/10/16: only what WE sent joins the baseline. Copying the whole
                    # read-back also swallowed a coach edit made between the last snapshot and
                    # our update (Bullet 10/24 bike: structure change never logged).
                    merged = dict(ws[str(wid)])
                    for f in only_fields:
                        for col in _FIELD_MAP.get(f, ()):
                            merged[col] = r.get(col)
                    ws[str(wid)] = merged
                else:
                    ws[str(wid)] = r
                touched += 1
        if not touched:
            return None
        snap["workouts"] = ws
        snap["updated"] = datetime.now().isoformat(timespec="seconds")
        p = _snap_path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        return str(p)
    except Exception:  # noqa: BLE001
        return None


def drop_snapshot_ids(ids: list[str], key: str | None = None) -> str | None:
    """FORK (2026/10/03): forget workouts we deleted ourselves. Never raises."""
    try:
        snap = load_snapshot(key)
        ws: dict[str, Any] = snap.get("workouts") or {}
        gone = [i for i in map(str, ids or []) if i in ws]
        if not gone:
            return None
        for i in gone:
            ws.pop(i, None)
        snap["workouts"] = ws
        snap["updated"] = datetime.now().isoformat(timespec="seconds")
        p = _snap_path(key)
        p.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
        return str(p)
    except Exception:  # noqa: BLE001
        return None


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------

_SCALARS = (
    ("title", None),
    ("sport", None),
    ("tss_planned", 0.5),
    ("duration_planned", 1 / 60),   # hours; 1 minute
    ("distance_planned_km", 0.01),
)


def _close(a: Any, b: Any, tol: float | None) -> bool:
    if tol is None:
        return a == b
    if a is None or b is None:
        return a is None and b is None
    try:
        return abs(float(a) - float(b)) <= tol
    except (TypeError, ValueError):
        return a == b


def _steps_sig(sw: Any) -> list[Any]:
    """Exact step signature: (reps, [(len, unit, class, targets…)])."""
    if not isinstance(sw, dict):
        return []
    out = []
    for blk in sw.get("structure") or []:
        if not isinstance(blk, dict):
            continue
        reps = (blk.get("length") or {}).get("value")
        steps = []
        for st in blk.get("steps") or []:
            if not isinstance(st, dict):
                continue
            ln = st.get("length") or {}
            tg = tuple((t.get("minValue"), t.get("maxValue"), t.get("unit"))
                       for t in st.get("targets") or [] if isinstance(t, dict))
            steps.append((ln.get("value"), ln.get("unit"), st.get("intensityClass"), tg))
        out.append((reps, tuple(steps)))
    return out


def _text_diff(a: str, b: str, limit: int = 30) -> list[str]:
    import difflib

    return list(difflib.unified_diff(a.splitlines(), b.splitlines(), lineterm="", n=0))[2:2 + limit]


# A "number with meaning": has a unit, a pace/time colon, or a range. Bare
# integers (「5」) are everywhere in prose and would only produce noise.
_NUM_TOKEN = re.compile(
    r"\d+(?:[.:]\d+)?(?:\s*[~～\-]\s*\d+(?:[.:]\d+)?)?"
    r"(?:\s*(?:公里|公尺|分鐘|秒|W|/km|/100m|km|k|組|趟|%|bpm))?"
)


def _meaningful_numbers(text: str) -> set[str]:
    out = set()
    for m in _NUM_TOKEN.finditer(text or ""):
        tok = re.sub(r"\s+", "", m.group(0))
        if re.search(r"[:~～\-]|[^\d.]$", tok):
            out.add(tok)
    return out


def stale_explanation_numbers(old_body: str, new_body: str, new_explanation: str) -> list[str]:
    """FORK (2026/10/03): numbers the coach removed from the body that the
    explanation still quotes (e.g. body 3×1.6k → 4×1.2k, explanation still
    says 「1.6公里」). The explanation is never rewritten automatically; this
    just points at what to update."""
    removed = _meaningful_numbers(old_body) - _meaningful_numbers(new_body)
    expl = re.sub(r"\s+", "", new_explanation or "")
    out = {t for t in removed if t in expl}
    # FORK 2026-12-18: the explanation usually spells set counts in Chinese (「四組都落在…」), which a
    # digit match never sees — a body that went 4組 → 5組 was synced with 「四組」 left behind.
    for t in removed:
        m = re.fullmatch(r"(\d+)(組|趟)", t)
        if m and 1 <= int(m.group(1)) <= 10:
            n = int(m.group(1))
            for cn in ({"兩", "二"} if n == 2 else {"零一二三四五六七八九十"[n]}):
                if cn + m.group(2) in expl:
                    out.add(cn + m.group(2))
    return sorted(out)


def diff_rows(before: dict[str, dict[str, Any]], after: list[dict[str, Any]], start: str, end: str) -> dict[str, Any]:
    now = {str(w.get("id")): w for w in after if w.get("id") is not None}
    in_window_before = {i: w for i, w in before.items() if start <= _day(w.get("date")) <= end}
    added, deleted, changed = [], [], []
    unchanged = 0
    for wid, w in now.items():
        old = before.get(wid)
        brief = {"id": wid, "date": _day(w.get("date")), "sport": w.get("sport"), "title": w.get("title")}
        if old is None:
            added.append({**brief, "tss_planned": w.get("tss_planned")})
            continue
        ch: dict[str, Any] = {}
        if _day(old.get("date")) != _day(w.get("date")):
            ch["date"] = {"from": _day(old.get("date")), "to": _day(w.get("date"))}
        for f, tol in _SCALARS:
            if not _close(old.get(f), w.get(f), tol):
                ch[f] = {"from": old.get(f), "to": w.get(f)}
        ob, oe = split_description(old.get("description"))
        nb, ne = split_description(w.get("description"))
        if ob.strip() != nb.strip():
            ch["body"] = _text_diff(ob, nb)
            stale_nums = stale_explanation_numbers(ob, nb, ne)
            if stale_nums:
                ch["stale_explanation_numbers"] = stale_nums
        if oe.strip() != ne.strip():
            ch["explanation"] = _text_diff(oe, ne)
        if _steps_sig(old.get("structured_workout")) != _steps_sig(w.get("structured_workout")):
            ch["structure"] = True
        if ch:
            changed.append({**brief, "changes": ch})
        else:
            unchanged += 1
    for wid, w in in_window_before.items():
        if wid not in now:
            deleted.append({"id": wid, "date": _day(w.get("date")), "sport": w.get("sport"), "title": w.get("title")})
    stale_expl = [{"id": c["id"], "date": c["date"], "title": c["title"],
                   "numbers": c["changes"]["stale_explanation_numbers"]}
                  for c in changed if c["changes"].get("stale_explanation_numbers")]
    out = {"added": added, "deleted": deleted, "changed": changed, "unchanged": unchanged}
    if stale_expl:
        out["stale_explanations"] = stale_expl
    return out


def explanation_drafts(before: dict[str, dict[str, Any]], rows: list[dict[str, Any]],
                       diff: dict[str, Any], stale: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """FORK 2026-11-06: one draft per changed workout whose explanation likely needs an
    update (body numbers changed, graph changed so the body is stale, or the date moved)."""
    from tp_mcp.tools.lo_expl_sync import compose_description, draft_explanation

    now = {str(w.get("id")): w for w in rows}
    out = []
    for c in diff.get("changed") or []:
        wid, ch = c["id"], c["changes"]
        old, new = before.get(wid) or {}, now.get(wid) or {}
        ob, _ = split_description(old.get("description"))
        nb, ne = split_description(new.get("description"))
        if not ne.strip():
            continue
        st = stale.get(wid)
        body_changed = "body" in ch
        target_body = nb if body_changed or not st else st["suggested_body"]
        if not (body_changed or st or "date" in ch):
            continue
        d = draft_explanation(ob, target_body, ne,
                              date_from=(ch.get("date") or {}).get("from"),
                              date_to=(ch.get("date") or {}).get("to"),
                              stale_numbers=ch.get("stale_explanation_numbers"))
        body_needs_write = bool(st) and not body_changed
        if not (d["changed"] or d["unresolved"] or d["check_phrases"] or body_needs_write):
            continue
        out.append({
            "id": wid, "date": c["date"], "title": c["title"],
            "replacements": d["replacements"], "unresolved": d["unresolved"],
            "check_phrases": d["check_phrases"],
            "body_source": "coach_body" if body_changed or not st else "rendered_from_graph",
            "draft_description": compose_description(target_body, d["draft"], nb),
            "note": ("草稿：數字替換＋日期位移推算，人工審過再用 lo_update_workout_verified 寫入；"
                     "unresolved＝說明段仍引用、但配不到新值的舊數字；check_phrases＝日期動過要確認的星期用詞"),
        })
    return out


def _human_change(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """A difference a person made (not TP recomputing load for a pace run)."""
    d = diff_rows({"x": {**old, "id": "x"}}, [{**new, "id": "x"}], "0000-00-00", "9999-99-99")
    for c in d.get("changed") or []:
        if set(c["changes"]) - {"tss_planned"}:
            return True
    return bool(d.get("deleted"))


# ---------------------------------------------------------------------------
# FORK 2026-10-03: learning log. Since 6f47736 every lo_ write refreshes the
# snapshot, so what lo_diff_week reports is (almost always) a HUMAN edit — the
# coach in the TP calendar, occasionally the athlete moving a session. Those
# edits are the most valuable training signal this system has ("TP stores what
# I changed but not why"). Each one is appended to coach_edits.jsonl with an
# empty reason; the session then asks the coach for the reason (menu) and
# tp-ai-layer/tools/learning.py tags it. Nothing here asks or judges anything.
# ---------------------------------------------------------------------------
def learning_dir() -> Path | None:
    env = os.environ.get("TP_LO_LEARNING_DIR")
    if env:
        return Path(env).expanduser()
    default = Path.home() / "Claude" / "Projects" / "TP 訓練助理" / "tp-ai-layer" / "learning"
    return default if default.parent.exists() else None


def _compact_change(ch: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in ch.items():
        if k in ("body", "explanation") and isinstance(v, list):
            out[k] = v[:20]
        else:
            out[k] = v
    return out


def log_coach_edits(diff: dict[str, Any], athlete: str, window: tuple[str, str],
                    extra: dict[str, Any] | None = None) -> list[str]:
    """Append one record per added/deleted/changed workout; returns new edit ids.
    Idempotent: the same change on the same workout is never logged twice.
    `extra` (2026-12-11, lo_sth_diff_week) is merged into every record and is not
    part of the fingerprint — e.g. {"platform": "STH", "load_unit": "STL"}."""
    d = learning_dir()
    if d is None:
        return []
    import hashlib

    d.mkdir(parents=True, exist_ok=True)
    path = d / "coach_edits.jsonl"
    seen: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                seen.add(json.loads(line).get("fingerprint"))
            except ValueError:
                continue
    now = datetime.now().isoformat(timespec="seconds")
    new_ids: list[str] = []
    records = []
    for kind in ("added", "deleted", "changed"):
        for item in diff.get(kind) or []:
            payload = {"kind": kind, "workout_id": item.get("id"),
                       "changes": _compact_change(item.get("changes") or {}) if kind == "changed" else None,
                       "tss_planned": item.get("tss_planned")}
            fp = hashlib.sha256(json.dumps([athlete, payload], ensure_ascii=False, sort_keys=True,
                                           default=str).encode("utf-8")).hexdigest()[:12]
            if fp in seen:
                continue
            seen.add(fp)
            eid = f"E{now[:10].replace('-', '')}-{fp[:6]}"
            records.append({"edit_id": eid, "logged_at": now, "athlete": athlete, "window": list(window),
                            "date": item.get("date"), "sport": item.get("sport"), "title": item.get("title"),
                            **payload, "fingerprint": fp, "reasons": [], "note": None, **(extra or {})})
            new_ids.append(eid)
    if records:
        with path.open("a", encoding="utf-8") as fh:
            for r in records:
                fh.write(json.dumps(r, ensure_ascii=False, default=str) + "\n")
    return new_ids


def swim_mismatches(rows: list[dict[str, Any]], th: dict[str, Any]) -> list[dict[str, Any]]:
    """Swims whose body metres disagree with TP's distance field by ≥50 m, each with a ready ``fix``.

    Test swims (CSS測驗 …) are skipped: the rest between the two timed efforts is an optional
    easy swim, so distance / duration / TSS are set by hand and the body cannot be the source
    (12/18: a whole-week apply would have cut Allison's CSS test from 70 min / TSS 38 to 60 / 22).
    """
    from tp_mcp.tools.lo_render import is_test_title
    from tp_mcp.tools.lo_review import planned_distance_m
    from tp_mcp.tools.lo_swim import estimate_swim

    out = []
    for w in rows:
        if str(w.get("sport")) != "Swim" or is_test_title(w.get("title")):
            continue
        body_m = planned_distance_m(w.get("description"))
        tp_km = w.get("distance_planned_km")
        if body_m and isinstance(tp_km, (int, float)) and tp_km and abs(body_m - tp_km * 1000) >= 50:
            fix: dict[str, Any] = {"workout_id": str(w.get("id")), "distance_km": round(body_m / 1000, 3)}
            # FORK 2026/10/16: the coach lengthened a swim → time and load move with it
            # (黃之震 10/23 1800→2300 m was patched by hand). Estimate from CSS when known.
            est = estimate_swim(w.get("description"), th.get("swim_css_sec")) if th.get("swim_css_sec") else None
            if est:
                fix["duration_minutes"] = est["duration_minutes"]
                fix["tss_planned"] = est["tss_planned"]
            out.append({"id": str(w.get("id")), "date": _day(w.get("date")), "title": w.get("title"),
                        "body_m": body_m, "distance_planned_km": tp_km,
                        "tp_duration_minutes": w.get("duration_minutes") or (
                            round(w["duration_planned"] * 60) if w.get("duration_planned") else None),
                        "tp_tss_planned": w.get("tss_planned"),
                        "estimate": est, "fix": fix})
    return out


async def _settings_thresholds() -> tuple[dict[str, Any], str | None]:
    from tp_mcp.tools.settings import tp_get_athlete_settings

    s = await tp_get_athlete_settings()
    if isinstance(s, dict) and s.get("isError"):
        return {}, f"settings read failed: {s.get('message')}"
    return thresholds_from_settings(s), None


async def lo_diff_week(start_date: str, end_date: str, save_snapshot_after: bool = True,
                       render: bool = True, save_to: str | None = None) -> dict[str, Any]:
    from tp_mcp.tools.lo_tools import lo_get_week_for_validate

    snap = load_snapshot()
    before = dict(snap.get("workouts") or {})
    # TECH-56: edits a read-back absorbed since the last diff are compared against
    # the row as it was BEFORE that read-back, not against the absorbed version.
    absorbed = {i: r for i, r in (snap.get("pending_before") or {}).items()
                if start_date <= _day(r.get("date")) <= end_date
                or start_date <= _day((before.get(i) or {}).get("date")) <= end_date}
    for i, r in absorbed.items():
        before[i] = {k: v for k, v in r.items() if k != "_absorbed_at"}
    had_snapshot = any(start_date <= _day(w.get("date")) <= end_date for w in before.values())
    tmp = save_to or str(snapshot_dir() / f"_diff_{_athlete_key()}_{start_date}_{end_date}.json")
    Path(tmp).expanduser().parent.mkdir(parents=True, exist_ok=True)
    week = await lo_get_week_for_validate(start_date=start_date, end_date=end_date, save_to=tmp,
                                          _snapshot=False)
    if isinstance(week, dict) and week.get("isError"):
        return week
    rows = week.get("rows") or []
    out: dict[str, Any] = {"success": True, "date_range": {"start": start_date, "end": end_date},
                           "baseline": snap.get("updated") if had_snapshot else None}
    if not had_snapshot:
        out["warning"] = ("No snapshot covers this window yet — everything is reported as 'added'. "
                          "Snapshots are written by every planned-week read-back from now on.")
    out.update(diff_rows(before, rows, start_date, end_date))
    caught = sorted({c["id"] for k in ("changed", "deleted") for c in out.get(k) or []} & set(absorbed))
    if caught:
        out["caught_from_readbacks"] = [
            {"id": i, "absorbed_at": absorbed[i].get("_absorbed_at")} for i in caught]
    # FORK 2026/10/16: a planned workout the athlete has since COMPLETED drops out of the planned
    # read-back and looked like a coach deletion (3742891 10/14 輕鬆騎). Re-list with "all" and move
    # those ids to `completed_since` — they are not edits and must not reach the edit log.
    if out.get("deleted"):
        try:
            from tp_mcp.tools.workouts import tp_get_workouts

            listed = await tp_get_workouts(start_date=start_date, end_date=end_date, workout_filter="all")
            alive = {str(x.get("id")): x for x in (listed.get("workouts") or [])} if isinstance(listed, dict) else {}
            done = [d for d in out["deleted"] if d["id"] in alive]
            if done:
                out["completed_since"] = done
                out["deleted"] = [d for d in out["deleted"] if d["id"] not in alive]
        except Exception as e:  # noqa: BLE001 — keep the raw diff if the re-list fails
            out["completed_check_warning"] = str(e)
    if had_snapshot and (out.get("added") or out.get("deleted") or out.get("changed")):
        try:
            ids = log_coach_edits(out, _athlete_key(), (start_date, end_date))
        except OSError as e:  # the log is a side channel; never fail the diff
            ids, out["learning_log_warning"] = [], str(e)
        if ids:
            out["edit_log_ids"] = ids
            out["edit_log_next"] = ("Ask the coach WHY (menu, ≤4 workouts per question set, options tailored "
                                    "to each change) and tag with tp-ai-layer/tools/learning.py edits tag "
                                    "(PROC-86, sop-learning.md).")
    th: dict[str, Any] = {}
    if render:
        th, err = await _settings_thresholds()
        if err:
            out["render_warning"] = err
        stale = []
        for w in rows:
            r = render_for_workout(w, th)
            if r.get("renderable") and not r.get("in_sync"):
                stale.append({"id": str(w.get("id")), "date": _day(w.get("date")), "sport": w.get("sport"),
                              "title": w.get("title"), "changed_lines": r["changed_lines"],
                              "suggested_body": r["suggested_body"]})
        out["thresholds"] = th
        out["stale_bodies"] = stale
        changed_ids = {c["id"] for c in out.get("changed") or []} | {a["id"] for a in out.get("added") or []}
        unexplained = [s["id"] for s in stale if s["id"] not in changed_ids]
        if unexplained:
            out["stale_unexplained"] = unexplained
            out["stale_unexplained_note"] = (
                "Body text and graph disagree on these, but nothing changed since the baseline: "
                "either an older edit nobody synced, or a body we built wrong. Ask the coach "
                "which before rewriting, and log the reason if it was his edit.")
    # FORK 2026-11-06: draft the explanation update for each coach edit (PROC-80). Never writes.
    try:
        drafts = explanation_drafts(before, rows, out, {s["id"]: s for s in out.get("stale_bodies") or []})
    except Exception as e:  # noqa: BLE001 — drafts are a convenience; never fail the diff
        drafts, out["explanation_drafts_warning"] = [], str(e)
    if drafts:
        out["explanation_drafts"] = drafts
    # swims have no graph: check the body's metres against TP's distance field
    swim_mis = swim_mismatches(rows, th)
    if swim_mis:
        out["swim_distance_mismatch"] = swim_mis
    if save_snapshot_after:
        out["snapshot"] = save_snapshot(rows, start_date, end_date,
                                        track_pending=False, clear_pending=True)
    out["readback_json_path"] = str(Path(tmp).expanduser())
    out["week_load"] = week.get("week_load")
    out["next"] = ("stale_bodies[].suggested_body is the graph rendered as text (your own labels kept "
                   "where the numbers match). explanation_drafts[] are review-only drafts of the full "
                   "description (body + explanation with numbers / race-day counts updated) — nothing is "
                   "written; review, fix `unresolved`, write with lo_update_workout_verified, then validate "
                   "(R80 checks explanation numbers against the body).")
    return out


# ---------------------------------------------------------------------------
# FORK 2026-12-18 (自動排課首跑檢討，教練核准設計稿): the whole round in one call
# ---------------------------------------------------------------------------

MAX_DIFF_BATCH = 9   # 教練 12/18 裁示：每批 9 位


def roster_ids(path: str) -> list[str]:
    """TP athlete ids from a roster file: a JSON list, or the text ``autoplan.py done``
    prints (``slug｜TP｜<id>`` per line; non-TP lines are skipped)."""
    text = Path(str(path)).expanduser().read_text(encoding="utf-8")
    try:
        data = json.loads(text)
        if isinstance(data, list):
            return [str(x.get("id") if isinstance(x, dict) else x).strip() for x in data if x]
    except ValueError:
        pass
    out = []
    for ln in text.splitlines():
        parts = [p.strip() for p in re.split(r"[｜|]", ln) if p.strip()]
        if len(parts) >= 3 and parts[1].upper() == "TP":
            out.append(parts[2])
        elif len(parts) == 1 and parts[0].isdigit():
            out.append(parts[0])
    return out


def _diff_row(athlete: str, res: dict[str, Any], file: str | None) -> dict[str, Any]:
    n = {k: len(res.get(k) or []) for k in ("added", "deleted", "changed", "completed_since",
                                            "stale_bodies", "stale_unexplained", "swim_distance_mismatch")}
    touched = n["added"] + n["deleted"] + n["changed"]
    row: dict[str, Any] = {"athlete": athlete, "status": "changed" if touched else "unchanged", **n,
                           "edit_log_ids": res.get("edit_log_ids") or [], "file": file}
    if res.get("warning"):
        row["warning"] = "no snapshot covered this week"
    return row


async def lo_diff_weeks_batch(athletes: list[Any], start_date: str, end_date: str, save_dir: str,
                              roster_file: str | None = None, skip_existing: bool = True,
                              time_budget_s: float = 55.0, save_snapshot_after: bool = True) -> dict[str, Any]:
    """``lo_diff_week`` for a whole round of athletes; full results go to files.

    One athlete at a time (each diff already reads a week of details). At most
    ``MAX_DIFF_BATCH`` athletes are diffed per call and no new one starts after
    ``time_budget_s``; the rest come back under ``remaining`` — the same call again continues,
    because an athlete whose result file is already in ``save_dir`` is not diffed twice
    (a second diff would find nothing: the first one refreshed the snapshot). Use a fresh
    ``save_dir`` for every round.
    """
    ids: list[str] = []
    try:
        extra = roster_ids(roster_file) if roster_file else []
    except OSError as e:
        return {"isError": True, "error_code": "INVALID_ARGS", "message": f"roster_file: {e}"}
    for a in list(athletes or []) + extra:
        a = str(a).strip()
        if a and a not in ids:
            ids.append(a)
    if not ids:
        return {"isError": True, "error_code": "INVALID_ARGS", "message": "athletes or roster_file is required"}
    if not save_dir:
        return {"isError": True, "error_code": "INVALID_ARGS", "message": "save_dir is required"}
    sd = Path(str(save_dir)).expanduser()
    try:
        sd.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return {"isError": True, "error_code": "SAVE_DIR_UNWRITABLE", "message": f"{sd}: {e}"}

    started = time.monotonic()
    rows: list[dict[str, Any]] = []
    remaining: list[str] = []
    done = 0
    for ath in ids:
        token = athlete_override.set(ath)
        try:
            key = _athlete_key()
            f = sd / f"diff_{key}_{start_date}_{end_date}.json"
            if skip_existing and f.exists():
                try:
                    rows.append({**_diff_row(ath, json.loads(f.read_text(encoding="utf-8")), str(f)),
                                 "cached": True})
                    continue
                except ValueError:
                    pass
            if done >= MAX_DIFF_BATCH or time.monotonic() - started > max(1.0, float(time_budget_s)):
                remaining.append(ath)
                continue
            try:
                res = await lo_diff_week(start_date, end_date, save_snapshot_after=save_snapshot_after,
                                         save_to=str(sd / f"readback_{key}.json"))
            except Exception as e:  # noqa: BLE001 — one athlete must not sink the round
                res = {"isError": True, "error_code": "EXCEPTION", "message": f"{type(e).__name__}: {e}"}
            done += 1
            if not isinstance(res, dict) or res.get("isError"):
                # not written to disk: the snapshot was not refreshed either, so the next call retries
                rows.append({"athlete": ath, "status": "error",
                             "error_code": (res or {}).get("error_code") or "ERROR",
                             "message": str((res or {}).get("message") or "")[:160]})
                continue
            try:
                f.write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
                rows.append(_diff_row(ath, res, str(f)))
            except OSError as e:
                rows.append({**_diff_row(ath, res, None), "save_warning": str(e)[:160]})
        finally:
            athlete_override.reset(token)

    ok = [r for r in rows if r["status"] != "error"]
    totals = {k: sum(int(r.get(k) or 0) for r in ok)
              for k in ("added", "deleted", "changed", "stale_bodies", "stale_unexplained", "swim_distance_mismatch")}
    counts = {s: sum(1 for r in rows if r["status"] == s) for s in ("changed", "unchanged", "error")}
    n_cached = sum(1 for r in rows if r.get("cached"))
    # 12/18 實測：33 位分 4 次呼叫，每次都把之前跑過的人整列重貼一遍。只回「這次跑的」與
    # 「有事的」；沒事的人只留 athlete＋status，之前跑過又沒事的只計數。
    shown, quiet = [], 0
    for r in rows:
        busy = r["status"] != "unchanged" or any(
            r.get(k) for k in ("stale_bodies", "swim_distance_mismatch", "completed_since", "warning"))
        if r.get("cached") and not busy:
            quiet += 1
        elif busy:
            shown.append({k: v for k, v in r.items() if v not in (0, [], None)})
        else:
            shown.append({"athlete": r["athlete"], "status": r["status"]})
    rows = shown
    return {
        "success": True, "date_range": {"start": start_date, "end": end_date},
        "requested": len(ids), "done": done,
        "counts": counts, "cached": n_cached, "cached_quiet_not_listed": quiet,
        "totals": totals, "remaining": remaining,
        "retry": [r["athlete"] for r in rows if r["status"] == "error"],
        "complete": not remaining and not counts["error"],
        "rows": rows, "save_dir": str(sd), "elapsed_s": round(time.monotonic() - started, 1),
        "note": ("每位一檔 diff_<athlete>_<start>_<end>.json（lo_diff_week 的完整結果）＋ readback_<athlete>.json。"
                 f"一次最多 {MAX_DIFF_BATCH} 位（12/18 實測每位約 7 秒，55 秒通常跑 7~9 位）；"
                 "remaining／retry 不是空的就用同樣參數再呼叫一次。rows 只列這次跑的與有事的人，totals 是整輪累計。"
                 "同一位不會 diff 兩次（第一次已刷新快照），每一輪請用新的 save_dir。"
                 "有 stale_bodies 的人接著跑 lo_sync_from_structure。"),
    }


async def lo_sync_from_structure(start_date: str, end_date: str, workout_ids: list[Any] | None = None,
                                 mode: str = "apply", fix_swim: bool = True) -> dict[str, Any]:
    """Make the text follow the graph for a week (PROC-80): body re-rendered from the structure,
    the explanation's numbers swapped to match, swims' distance/time/TSS set from the body.

    ``mode='apply'`` (default, 教練 12/18 裁示) writes each row with read-back verification;
    ``'dry_run'`` only reports. A workout whose explanation still quotes a number the new body
    no longer has is NOT written — it comes back under ``needs_review`` with the draft.
    Sentences are never rewritten: ``changed_lines`` shows what moved so the caller can fix
    wording (e.g. a cadence cue the coach removed) by hand.
    """
    from tp_mcp.tools.lo_expl_sync import compose_description, draft_explanation
    from tp_mcp.tools.lo_tools import _update_verified, lo_get_week_for_validate

    if mode not in ("apply", "dry_run"):
        return {"isError": True, "error_code": "INVALID_ARGS", "message": "mode must be apply or dry_run"}
    only = {str(i).strip() for i in (workout_ids or []) if str(i).strip()}
    tmp = str(snapshot_dir() / f"_sync_{_athlete_key()}_{start_date}_{end_date}.json")
    Path(tmp).expanduser().parent.mkdir(parents=True, exist_ok=True)
    week = await lo_get_week_for_validate(start_date=start_date, end_date=end_date, save_to=tmp,
                                          _snapshot=False)
    if isinstance(week, dict) and week.get("isError"):
        return week
    rows = [w for w in (week.get("rows") or []) if not only or str(w.get("id")) in only]
    th, err = await _settings_thresholds()
    out: dict[str, Any] = {"success": True, "mode": mode, "date_range": {"start": start_date, "end": end_date},
                           "thresholds": th}
    if err:
        out["render_warning"] = err
    synced: list[dict[str, Any]] = []
    review: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    in_sync = skipped = 0
    for w in rows:
        r = render_for_workout(w, th)
        if not r.get("renderable"):
            skipped += 1
            continue
        if r.get("in_sync"):
            in_sync += 1
            continue
        wid = str(w.get("id"))
        cur_body, expl = split_description(w.get("description"))
        target = r["suggested_body"]
        d = draft_explanation(cur_body, target, expl)
        row: dict[str, Any] = {"id": wid, "date": _day(w.get("date")), "sport": w.get("sport"),
                               "title": w.get("title"), "changed_lines": r["changed_lines"],
                               "replacements": d["replacements"]}
        left = stale_explanation_numbers(cur_body, target, d["draft"])
        new_desc = compose_description(target, d["draft"], cur_body)
        if left:
            review.append({**row, "unresolved": left, "draft_description": new_desc})
            continue
        if mode == "apply":
            res = await _update_verified(wid, description=new_desc)
            res.pop("_after", None)
            if not res.get("success"):
                failed.append({**row, "error_code": res.get("error_code") or "WRITE_NOT_LANDED",
                               "message": str(res.get("message") or "")[:160]})
                continue
            row["written"] = True
        synced.append(row)

    swim_fixed: list[dict[str, Any]] = []
    if fix_swim:
        for m in swim_mismatches(rows, th):
            fix = dict(m["fix"])
            wid = fix.pop("workout_id")
            row = {"id": wid, "date": m["date"], "title": m["title"], "fix": fix}
            if mode == "apply":
                res = await _update_verified(wid, **fix)
                res.pop("_after", None)
                if not res.get("success"):
                    failed.append({**row, "error_code": res.get("error_code") or "WRITE_NOT_LANDED",
                                   "message": str(res.get("message") or "")[:160]})
                    continue
                row["written"] = True
            swim_fixed.append(row)

    out.update({"synced": synced, "swim_fixed": swim_fixed, "needs_review": review, "failed": failed,
                "counts": {"synced": len(synced), "swim_fixed": len(swim_fixed), "needs_review": len(review),
                           "failed": len(failed), "already_in_sync": in_sync, "not_renderable": skipped}})
    if failed:
        out["success"] = False
    out["next"] = ("synced[].changed_lines＝本體哪幾行照圖換了；說明段只換數字，敘述句（踏頻、前後天、為什麼這樣排）"
                   "沒動，逐堂看一眼。needs_review＝說明段還引用新本體已經沒有的數字，沒寫入，"
                   "改好 draft_description 再用 lo_update_workout_verified 寫。之後整週讀回跑 validate（R80）。")
    return out


# ---------------------------------------------------------------------------
# render one workout
# ---------------------------------------------------------------------------


async def lo_render_body(workout_id: str, apply: bool = False) -> dict[str, Any]:
    from tp_mcp.tools.lo_tools import _update_verified
    from tp_mcp.tools.workouts import tp_get_workout
    from tp_mcp.tools.workouts_batch import _flatten_readback

    detail = await tp_get_workout(workout_id=str(workout_id))
    if isinstance(detail, dict) and detail.get("isError"):
        return detail
    flat = _flatten_readback(detail)
    th, err = await _settings_thresholds()
    r = render_for_workout(flat, th)
    out: dict[str, Any] = {"workout_id": str(workout_id), "date": _day(flat.get("date")),
                           "sport": flat.get("sport"), "title": flat.get("title"), "thresholds": th}
    if err:
        out["warning"] = err
    if not r.get("renderable"):
        return {**out, "isError": True, "error_code": "NOT_RENDERABLE", "message": r.get("reason")}
    out.update({k: r[k] for k in ("in_sync", "rendered_body", "suggested_body", "changed_lines")})
    if apply and not r["in_sync"]:
        body = r["suggested_body"].rstrip("\n") + "\n"
        new_desc = body + (r["explanation"] if r["explanation"] else "")
        res = await _update_verified(str(workout_id), description=new_desc)
        res.pop("_after", None)
        out["applied"] = bool(res.get("success"))
        out["update"] = res
        if r["explanation"]:
            out["reminder"] = "Body updated from the graph; the explanation below －－ was NOT touched."
        if not res.get("success"):
            out["isError"] = True
            out["error_code"] = "WRITE_NOT_LANDED"
    elif apply:
        out["applied"] = False
        out["note"] = "Already in sync — nothing written."
    out["success"] = not out.get("isError")
    return out


# ---------------------------------------------------------------------------
# batch delete
# ---------------------------------------------------------------------------


async def lo_delete_workouts_batch(workout_ids: list[Any], expect_athlete_name: str | None = None,
                                   dry_run: bool = False, allow_completed: bool = False) -> dict[str, Any]:
    from tp_mcp.tools.profile import tp_get_profile
    from tp_mcp.tools.workouts import tp_delete_workout, tp_get_workout

    ids = [str(i) for i in (workout_ids or []) if str(i).strip()]
    if not ids:
        return {"isError": True, "error_code": "INVALID_ARGS", "message": "workout_ids must be a non-empty list"}
    if expect_athlete_name:
        prof = await tp_get_profile()
        got = str((prof or {}).get("name") or "").strip().lower()
        want = expect_athlete_name.strip().lower()
        if not got or (want not in got and got not in want):
            got_name = (prof or {}).get("name")
            return {"isError": True, "error_code": "ATHLETE_MISMATCH",
                    "message": (f"身分不符：expect_athlete_name='{expect_athlete_name}'，"
                                f"實際 '{got_name}'。一堂都沒刪。")}
    rows: list[dict[str, Any]] = []
    for wid in ids:
        d = await tp_get_workout(workout_id=wid)
        if isinstance(d, dict) and d.get("isError"):
            rows.append({"id": wid, "status": "not_found", "message": d.get("message")})
            continue
        brief = {"id": wid, "date": _day(d.get("date")), "sport": d.get("sport"), "title": d.get("title")}
        completed = bool(d.get("completed")) or bool((d.get("metrics") or {}).get("duration_actual"))
        if completed and not allow_completed:
            rows.append({**brief, "status": "skipped_completed",
                         "message": "has actual data; pass allow_completed=true to delete it"})
            continue
        if dry_run:
            rows.append({**brief, "status": "would_delete"})
            continue
        res = await tp_delete_workout(workout_id=wid)
        if isinstance(res, dict) and res.get("isError"):
            rows.append({**brief, "status": "delete_failed", "message": res.get("message")})
            continue
        chk = await tp_get_workout(workout_id=wid)
        gone = isinstance(chk, dict) and bool(chk.get("isError"))
        rows.append({**brief, "status": "deleted" if gone else "still_present"})
    summary: dict[str, int] = {}
    for r in rows:
        summary[r["status"]] = summary.get(r["status"], 0) + 1
    bad = {"not_found", "delete_failed", "still_present"}
    if not dry_run:
        drop_snapshot_ids([r["id"] for r in rows if r.get("status") == "deleted" and r.get("id")])
    out: dict[str, Any] = {"success": not any(r["status"] in bad for r in rows), "dry_run": dry_run,
                           "summary": summary, "results": rows}
    if not out["success"]:
        out["isError"] = True
        out["error_code"] = "DELETE_NOT_VERIFIED"
        out["message"] = "Some workouts were not deleted (see results[].status)."
    return out


# ---------------------------------------------------------------------------
# registration
# ---------------------------------------------------------------------------


def register_lo_sync(tools: list[Any], handlers: dict[str, Any]) -> None:
    from mcp.types import Tool

    tools.append(Tool(
        name="lo_diff_week",
        description=(
            "What changed in a week since the last read-back: added / deleted / moved / changed "
            "workouts (title, sport, TSS, duration, distance, body text, explanation text, "
            "structure), matched by workout id. Also renders every Bike/Run structure as text and "
            "lists `stale_bodies` whose 課表本體 no longer matches the graph, with a suggested body "
            "(coach's own labels kept where numbers match). Use this first when the coach says "
            "'我改計劃了'. Baseline = snapshot written by every planned-week read-back "
            "(lo_get_week_for_validate / batch tools with readback_week_*); the snapshot is "
            "refreshed after the diff unless save_snapshot=false."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "save_snapshot": {"type": "boolean", "default": True},
                "render": {"type": "boolean", "default": True,
                           "description": "Render structures and report stale bodies."},
                "save_to": {"type": "string",
                            "description": "Optional path (on the Mac) for the validate-ready read-back."},
            },
            "required": ["start_date", "end_date"],
        },
    ))
    tools.append(Tool(
        name="lo_render_body",
        description=(
            "Rebuild the 課表本體 lines (above －－) of one Bike/Run workout from its "
            "structured_workout, using the athlete's bike FTP / run threshold from settings "
            "(sport-specific zone groups first). Returns in_sync, rendered_body, suggested_body "
            "(keeps existing lines whose numbers match) and changed_lines. apply=true writes the "
            "suggested body with read-back verification; the explanation below －－ is never touched."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_id": {"type": "string"},
                "apply": {"type": "boolean", "default": False},
            },
            "required": ["workout_id"],
        },
    ))
    tools.append(Tool(
        name="lo_delete_workouts_batch",
        description=(
            "Delete several workouts in one call. Each one is read first (date/sport/title are "
            "reported), deleted, then read again to confirm it is gone. Workouts with actual data "
            "are skipped unless allow_completed=true. dry_run lists what would be deleted. "
            "Deleting is irreversible — only after the coach approved it."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "workout_ids": {"type": "array", "items": {"type": "string"}},
                "expect_athlete_name": {"type": "string",
                                        "description": "Safety check; mismatch = nothing deleted."},
                "dry_run": {"type": "boolean", "default": False},
                "allow_completed": {"type": "boolean", "default": False},
            },
            "required": ["workout_ids"],
        },
    ))

    tools.append(Tool(
        name="lo_diff_weeks_batch",
        description=(
            "lo_diff_week for a whole round of athletes in one call (改課收帳整輪跑): full results are "
            "written to save_dir (diff_<athlete>_<start>_<end>.json + readback_<athlete>.json) and the "
            "response is one summary row per athlete — counts of added / deleted / changed, stale bodies, "
            "edit_log_ids. Up to 9 athletes per call, one at a time, none started after time_budget_s; "
            "`remaining` / `retry` non-empty → call again with the same arguments (an athlete whose file is "
            "already in save_dir is not diffed twice — the first diff refreshed the snapshot). Use a fresh "
            "save_dir for every round. Pass `athletes` (TP ids) and/or `roster_file` (the text printed by "
            "tp-ai-layer/tools/autoplan.py done, or a JSON list)."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "athletes": {"type": "array", "items": {"type": "string"},
                             "description": "TP athlete ids or names. Omit when roster_file is given."},
                "roster_file": {"type": "string",
                                "description": ("File ON THE MACHINE RUNNING THIS SERVER: `autoplan.py done` "
                                                "output (slug｜TP｜id per line) or a JSON list of ids.")},
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "save_dir": {"type": "string",
                             "description": "Directory ON THE MACHINE RUNNING THIS SERVER; fresh for each round."},
                "skip_existing": {"type": "boolean", "default": True},
                "time_budget_s": {"type": "number", "default": 55,
                                  "description": "No new athlete starts after this many seconds (bridge waits ~80 s)."},
                "save_snapshot": {"type": "boolean", "default": True},
            },
            "required": ["start_date", "end_date", "save_dir"],
        },
    ))
    tools.append(Tool(
        name="lo_sync_from_structure",
        description=(
            "Make the text follow the graph for one athlete's week (PROC-80, after the coach edited in the "
            "TP builder): every Bike/Run body that no longer matches its structure is re-rendered (coach's "
            "own lines kept where the numbers match, auxiliary lines such as 彈力帶喚醒 kept in place), the "
            "explanation's numbers are swapped to match, and a swim whose body metres disagree with the "
            "distance field gets distance / duration / TSS from the body. mode='apply' (default) writes each "
            "row with read-back verification; 'dry_run' only reports. A workout whose explanation still "
            "quotes a number the new body no longer has is NOT written and comes back under needs_review "
            "with a draft. Sentences are never rewritten — check changed_lines for wording the edit made "
            "wrong (cadence cues, 前後天). Test workouts (測驗 / Ramp) are left alone."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "start_date": {"type": "string", "description": "YYYY-MM-DD"},
                "end_date": {"type": "string", "description": "YYYY-MM-DD"},
                "workout_ids": {"type": "array", "items": {"type": "string"},
                                "description": "Only these workouts of the week (default: all that are out of sync)."},
                "mode": {"type": "string", "enum": ["apply", "dry_run"], "default": "apply"},
                "fix_swim": {"type": "boolean", "default": True,
                             "description": "Also set swim distance / duration / TSS from the body."},
            },
            "required": ["start_date", "end_date"],
        },
    ))

    async def _h_diff_batch(args: dict[str, Any]) -> dict[str, Any]:
        return await lo_diff_weeks_batch(
            athletes=list(args.get("athletes") or []), start_date=args["start_date"], end_date=args["end_date"],
            save_dir=str(args.get("save_dir") or ""), roster_file=args.get("roster_file"),
            skip_existing=bool(args.get("skip_existing", True)),
            time_budget_s=float(args.get("time_budget_s", 55)),
            save_snapshot_after=bool(args.get("save_snapshot", True)))

    async def _h_sync(args: dict[str, Any]) -> dict[str, Any]:
        return await lo_sync_from_structure(
            start_date=args["start_date"], end_date=args["end_date"],
            workout_ids=list(args.get("workout_ids") or []), mode=str(args.get("mode", "apply")),
            fix_swim=bool(args.get("fix_swim", True)))

    handlers["lo_diff_weeks_batch"] = _h_diff_batch
    handlers["lo_sync_from_structure"] = _h_sync

    async def _h_diff(args: dict[str, Any]) -> dict[str, Any]:
        return await lo_diff_week(start_date=args["start_date"], end_date=args["end_date"],
                                  save_snapshot_after=bool(args.get("save_snapshot", True)),
                                  render=bool(args.get("render", True)), save_to=args.get("save_to"))

    async def _h_render(args: dict[str, Any]) -> dict[str, Any]:
        return await lo_render_body(workout_id=args["workout_id"], apply=bool(args.get("apply", False)))

    async def _h_delete(args: dict[str, Any]) -> dict[str, Any]:
        return await lo_delete_workouts_batch(workout_ids=args.get("workout_ids") or [],
                                              expect_athlete_name=args.get("expect_athlete_name"),
                                              dry_run=bool(args.get("dry_run", False)),
                                              allow_completed=bool(args.get("allow_completed", False)))

    handlers["lo_diff_week"] = _h_diff
    handlers["lo_render_body"] = _h_render
    handlers["lo_delete_workouts_batch"] = _h_delete
