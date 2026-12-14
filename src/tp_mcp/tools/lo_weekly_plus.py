"""羅教練 fork-only: 週檢優化（2026/12/14 教練選單核可設計稿 outputs/週檢優化/週檢優化設計稿-20261214.md）.

Pure helpers + small async readers used by ``lo_weekly_check`` / ``lo_sth_prep_weeks``:

* ④ ``main_set_spec`` / ``count_main_done`` — a quality session's completion is judged
  on its main set, not on total distance (12/11: Bullet 600 m×8 all done, read as 80 %
  because the warm-up ran short).
* ⑤ ``ramp_validity`` / ``distance_test_validity`` — a test's data is checked before it
  is interpreted (12/12: Alison Lin's Ramp read as 88 % done; every step was 20–80 W).
* ① ``rotation_history`` — target week + N-1 weeks back, Bike/Run details in the shape
  ``validate_week.py`` / ``variant_ladder.py`` read, with a per-workout cache so a week
  already in the past is fetched once (12/11: 19 single-athlete reads for one check).
* ⑦ ``recheck_changes`` — what changed against the first check of the week.
"""

from __future__ import annotations

import json
import os
import re
import statistics
from pathlib import Path
from typing import Any

QUALITY_RE = re.compile(r"間歇|閾值|節奏|變速|有氧力量|VO2|over|速度")
_SKIP_BLOCK_RE = re.compile(r"喚醒|激活|短衝|加速跑|衝刺")
_WATT_NAME_RE = re.compile(r"^(\d{2,4})\s*W$", re.I)


# ---------------------------------------------------------------------------
# ④ main set
# ---------------------------------------------------------------------------
def _step_len(st: dict[str, Any]) -> tuple[str | None, float]:
    ln = st.get("length") or {}
    try:
        return ln.get("unit"), float(ln.get("value") or 0)
    except (TypeError, ValueError):
        return ln.get("unit"), 0.0


def _lo(st: dict[str, Any]) -> float:
    t = (st.get("targets") or [{}])[0] or {}
    try:
        return float(t.get("minValue") or 0)
    except (TypeError, ValueError):
        return 0.0


def main_set_spec(structured_workout: dict[str, Any] | None) -> dict[str, Any] | None:
    """The main set of a quality session: the repetition block whose work step has the
    largest total length among blocks with a work step ≥85 % threshold, ignoring
    activation blocks (喚醒／激活／短衝／加速跑). Returns {name, unit, length, reps}."""
    sw = structured_workout or {}
    best: dict[str, Any] | None = None
    best_total = 0.0
    for block in sw.get("structure") or []:
        if not isinstance(block, dict):
            continue
        ln = block.get("length") or {}
        reps = int(ln.get("value") or 1) if ln.get("unit") == "repetition" else 1
        for st in block.get("steps") or []:
            if not isinstance(st, dict) or st.get("intensityClass") != "active":
                continue
            name = str(st.get("name") or "")
            if _SKIP_BLOCK_RE.search(name) or _lo(st) < 85:
                continue
            unit, val = _step_len(st)
            if val <= 0 or unit not in ("second", "meter", "minute", "kilometer"):
                continue
            if unit == "minute":
                unit, val = "second", val * 60
            elif unit == "kilometer":
                unit, val = "meter", val * 1000
            # compare blocks on a rough common axis: 1 m ≈ 0.25 s at speed-session pace
            total = reps * (val if unit == "second" else val * 0.25)
            if total > best_total:
                best_total = total
                best = {"name": name, "unit": unit, "length": val, "reps": reps}
    return best


def count_main_done(verify: dict[str, Any] | None, spec: dict[str, Any] | None) -> dict[str, Any] | None:
    """How many main-set reps were done, from a ``lo_verify_intervals`` answer.

    Aligned answers (laps / shift): count segments of the main step with data.
    Elapsed fallback with device laps: count laps whose length matches the rep (±15 %).
    """
    if not verify or not spec or verify.get("isError"):
        return None
    of = int(spec["reps"])
    align = verify.get("align")
    if align in ("laps", "shift", "scale"):
        base = spec["name"]
        segs = [s for s in verify.get("segments") or []
                if re.sub(r"\s*#\d+$", "", str(s.get("name") or "")) == base]
        if segs:
            need = spec["length"] * 0.5 if spec["unit"] == "second" else 1
            done = sum(1 for s in segs if (s.get("samples") or 0) >= need)
            return {"done": min(done, of), "of": of, "basis": align}
    laps = verify.get("device_laps") or []
    if laps:
        L = spec["length"]
        if spec["unit"] == "meter":
            done = sum(1 for lp in laps if isinstance(lp.get("km"), (int, float))
                       and abs(lp["km"] * 1000 - L) <= 0.15 * L)
        else:
            done = sum(1 for lp in laps if isinstance(lp.get("len_s"), (int, float))
                       and abs(lp["len_s"] - L) <= 0.15 * L)
        return {"done": min(done, of), "of": of, "basis": "device_laps"}
    return None


# ---------------------------------------------------------------------------
# ⑤ test validity
# ---------------------------------------------------------------------------
def ramp_validity(verify: dict[str, Any] | None) -> dict[str, Any]:
    """Ramp Test data check. Step targets come from step names like '200W'.
    無效: no power, or ≥ half of the first four steps under 50 % of their target, or
    median cadence of those steps < 40 rpm. Valid: best full minute × 0.75.
    待人工判: cadence on the best minute < 70 rpm (BIKE-23／24)."""
    if not verify or verify.get("isError"):
        return {"validity": "待人工判", "reason": "逐段驗收失敗"}
    steps = []
    for s in verify.get("segments") or []:
        m = _WATT_NAME_RE.match(str(s.get("name") or "").strip())
        if m:
            steps.append((int(m.group(1)), s))
    if not steps:
        return {"validity": "待人工判", "reason": "認不出階梯段（段名不是 xxxW）"}
    first = steps[:4]
    pw = [s.get("avg_power") for _, s in first]
    if all(not isinstance(p, (int, float)) or p <= 0 for p in pw):
        return {"validity": "無效", "reason": "沒有功率資料"}
    low = sum(1 for (tw, s) in first if not isinstance(s.get("avg_power"), (int, float))
              or s["avg_power"] < 0.5 * tw)
    cads = [s.get("avg_cadence") for _, s in first if isinstance(s.get("avg_cadence"), (int, float))]
    med_cad = statistics.median(cads) if cads else None
    if low * 2 >= len(first) or (med_cad is not None and med_cad < 40):
        detail = "、".join(f"{tw}W→{(s.get('avg_power') or 0):.0f}" for tw, s in first)
        return {"validity": "無效",
                "reason": f"前 {len(first)} 階實際功率 {detail}"
                          + (f"、踏頻中位數 {med_cad:.0f}rpm" if med_cad is not None else "")
                          + "＝功率計／踏頻未記錄或沒有照階梯踩"}
    full = [(tw, s) for tw, s in steps if (s.get("samples") or 0) >= 55
            and isinstance(s.get("avg_power"), (int, float))]
    if not full:
        return {"validity": "待人工判", "reason": "沒有完整一分鐘的階"}
    tw, best = max(full, key=lambda x: x[1]["avg_power"])
    out = {"validity": "有效", "best_1min_w": round(best["avg_power"], 1),
           "best_1min_cadence": best.get("avg_cadence"), "best_step": f"{tw}W",
           "ftp_estimate": round(best["avg_power"] * 0.75)}
    cad = best.get("avg_cadence")
    if isinstance(cad, (int, float)) and cad < 70:
        out["validity"] = "待人工判"
        out["reason"] = f"最高一分鐘踏頻 {cad:.0f}rpm（BIKE-23／24 肌力受限判讀）"
    return out


def distance_test_validity(row: dict[str, Any]) -> dict[str, Any]:
    """5K / 3200 m / 10K run test (and swim CSS) from the list row only."""
    title = str(row.get("title") or "")
    if row.get("sport") == "Swim" or "CSS" in title.upper():
        return {"validity": "待人工判", "reason": "CSS 要 400／200 兩段分圈或留言"}
    m = re.search(r"(\d+(?:\.\d+)?)\s*(公里|km|公尺|m)", title)
    want = None
    if m:
        v = float(m.group(1))
        want = v if m.group(2) in ("公里", "km") else v / 1000
    got = row.get("distance_actual_km")
    planned = row.get("distance_planned_km")
    if got is None and row.get("unit") == "km":      # summarize_workouts row
        got, planned = row.get("actual"), row.get("planned")
    if not isinstance(got, (int, float)):
        return {"validity": "待人工判", "reason": "沒有實際距離"}
    if want is not None and got < 0.98 * want:
        return {"validity": "無效", "reason": f"實際 {got:.2f} km，比測驗距離 {want:g} km 短"}
    if want is None and isinstance(planned, (int, float)) and got < 0.9 * planned:
        return {"validity": "待人工判", "reason": f"實際 {got:.2f} km／課表 {planned:.2f} km"}
    return {"validity": "有效", "distance_km": round(got, 2)}


# ---------------------------------------------------------------------------
# ① rotation history (with a per-workout detail cache)
# ---------------------------------------------------------------------------
def cache_dir() -> Path:
    env = os.environ.get("TP_LO_DETAIL_CACHE")
    return Path(env).expanduser() if env else Path.home() / "trainingpeaks-mcp" / "_scratch" / "detail_cache"


_STRUCT_SPORTS = ("Bike", "Run", "Brick", "MtnBike")


async def rotation_history(athlete_key: str, start: str, end: str, today: str, save_to: Path) -> dict[str, Any]:
    """List [start, end], fetch Bike/Run details (cached when the day is before today),
    write {"workouts": [...]} in validate_week shape to ``save_to``."""
    from tp_mcp.tools.workouts import tp_get_workout, tp_get_workouts
    from tp_mcp.tools.workouts_batch import _flatten_readback

    listed = await tp_get_workouts(start_date=start, end_date=end, workout_filter="all")
    if isinstance(listed, dict) and listed.get("isError"):
        return {"error": f"{listed.get('error_code')} {listed.get('message')}"}
    cdir = cache_dir() / str(athlete_key)
    rows, fetched, hits = [], 0, 0
    for w in listed.get("workouts") or []:
        wid = str(w.get("id"))
        day = str(w.get("date") or "")[:10]
        if w.get("sport") not in _STRUCT_SPORTS:
            r = dict(w)
            r.setdefault("type", "planned")
            rows.append(r)
            continue
        cp = cdir / f"{wid}.json"
        if day < today and cp.exists():
            try:
                rows.append(json.loads(cp.read_text(encoding="utf-8")))
                hits += 1
                continue
            except ValueError:
                pass
        detail = await tp_get_workout(workout_id=wid)
        if isinstance(detail, dict) and not detail.get("isError"):
            flat = _flatten_readback(detail)
            fetched += 1
            if day < today:
                try:
                    cdir.mkdir(parents=True, exist_ok=True)
                    cp.write_text(json.dumps(flat, ensure_ascii=False), encoding="utf-8")
                except OSError:
                    pass
            rows.append(flat)
        else:
            r = dict(w)
            r.setdefault("type", "planned")
            rows.append(r)
    save_to.parent.mkdir(parents=True, exist_ok=True)
    save_to.write_text(json.dumps({"workouts": rows, "date_range": {"start": start, "end": end}},
                                  ensure_ascii=False), encoding="utf-8")
    return {"saved_to": str(save_to), "count": len(rows), "detail_calls": fetched, "cache_hits": hits}


# ---------------------------------------------------------------------------
# ⑦ recheck against the first check of the week
# ---------------------------------------------------------------------------
def load_baseline(baseline_dir: str | Path) -> dict[str, dict[str, Any]]:
    """{requested athlete key: check row} from a previous save_dir."""
    out: dict[str, dict[str, Any]] = {}
    for p in sorted(Path(baseline_dir).expanduser().glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        if isinstance(data, dict) and isinstance(data.get("check"), dict) and data.get("athlete"):
            out[str(data["athlete"])] = data["check"]
    return out


def recheck_changes(old: dict[str, Any] | None, new: dict[str, Any], tsb_delta: float = 5.0) -> list[str]:
    """Human-readable list of what changed since the first check (empty = nothing new)."""
    if not old:
        return ["（第一次週檢沒有這位的紀錄）"]
    out: list[str] = []
    ov, nv = old.get("review") or {}, new.get("review") or {}
    for item in old.get("recheck") or []:
        tag = item
        if any(tag in str(x) for x in nv.get("missed") or []):
            out.append(f"{tag}：沒做")
        elif any(tag in str(x) for x in nv.get("incomplete") or []):
            hit = next(str(x) for x in nv["incomplete"] if tag in str(x))
            out.append(f"{tag}：未做滿（{hit.split()[-1]}）")
        elif tag in (new.get("recheck") or []):
            continue                      # still not due — nothing new to report
        else:
            out.append(f"{tag}：已做")
    for key, label in (("missed", "新漏課"), ("unplanned", "新自加"), ("incomplete", "新未完成")):
        fresh = [x for x in nv.get(key) or [] if x not in (ov.get(key) or [])]
        if fresh:
            out.append(f"{label}：" + "；".join(map(str, fresh)))
    ot = (old.get("fitness") or {}).get("tsb")
    nt = (new.get("fitness") or {}).get("tsb")
    if isinstance(ot, (int, float)) and isinstance(nt, (int, float)) and abs(nt - ot) >= tsb_delta:
        out.append(f"TSB {ot} → {nt}")
    if (new.get("target_diff") or {}).get("n"):
        out.append(f"目標週教練改 {new['target_diff']['n']} 堂")
    if old.get("level") != new.get("level"):
        out.append(f"燈號 {old.get('level')} → {new.get('level')}")
    return out
