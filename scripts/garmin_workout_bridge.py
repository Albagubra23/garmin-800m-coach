"""Mirror the COM workout calendar to CN, without touching activity history.

Authentication uses the tested garminconnect version and region-specific credentials.
Only calendar entries created by this bridge are eligible for cancellation.
The persistent state contains keyed hashes of schedule IDs, not credentials or workouts.
"""
import contextlib
import copy
import hashlib
import hmac
import io
import json
import logging
import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
import time

from garminconnect import Garmin

logging.disable(logging.CRITICAL)
ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / "data" / "workout-bridge-state.json"
DROP = {
    "workoutId", "ownerId", "author", "createdDate", "updatedDate",
    "workoutProvider", "workoutSourceId", "shared", "stepId", "segmentId",
    "workoutSegmentId", "exerciseCategoryId", "exerciseNameId",
}
PAYLOAD_KEYS = (
    "workoutName", "description", "sportType", "workoutSegments",
    "estimatedDurationInSecs", "estimatedDistanceInMeters",
    "poolLength", "poolLengthUnit",
)
# Region-generated IDs, presentation metadata, and redundant step numbering
# are not training instructions. Ordered child steps themselves are compared.
SEMANTIC_DROP = DROP | {
    "childStepId", "stepOrder", "segmentOrder", "displayOrder", "displayable",
    "estimatedDurationInSecs", "estimatedDistanceInMeters", "workoutName",
    "workoutDescription", "createdDate", "updatedDate",
}
ENUM_KEYS = (
    "sportTypeKey", "stepTypeKey", "conditionTypeKey", "workoutTargetTypeKey",
    "unitKey", "strokeTypeKey", "equipmentTypeKey",
)

def quiet(fn, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        return fn(*args, **kwargs)

def login(region):
    def mfa(*args, **kwargs):
        raise RuntimeError("Interactive authentication required")
    api = Garmin(
        email=os.environ["GARMIN_" + region + "_EMAIL"],
        password=os.environ["GARMIN_" + region + "_PASSWORD"],
        is_cn=region == "CN", retry_attempts=0, prompt_mfa=mfa,
    )
    quiet(api.login)
    print("Authenticated", region, flush=True)
    return api

def clean(x):
    if isinstance(x, dict):
        return {k: clean(v) for k, v in x.items() if k not in DROP}
    if isinstance(x, list):
        return [clean(v) for v in x]
    return x

def payload(w):
    p = clean({k: copy.deepcopy(w[k]) for k in PAYLOAD_KEYS if k in w})
    if not p.get("workoutName") or not p.get("sportType") or not p.get("workoutSegments"):
        raise RuntimeError("Source workout structure incomplete")
    return p

def canonical(x):
    if isinstance(x, dict):
        for key in ENUM_KEYS:
            if x.get(key) is not None:
                return str(x[key])
        out = {}
        for k, v in x.items():
            if k in SEMANTIC_DROP or v is None or v == "" or v == [] or v == {}:
                continue
            # Garmin may explicitly insert boolean false for optional flags.
            if v is False:
                continue
            out[k] = canonical(v)
        return out
    if isinstance(x, list):
        return [canonical(v) for v in x]
    if isinstance(x, float):
        return round(x, 6)
    return x

def signature(w):
    p = payload(w)
    return json.dumps(canonical(p), sort_keys=True, ensure_ascii=False, separators=(",", ":"))

def same(a, b):
    return a.get("workoutName") == b.get("workoutName") and signature(a) == signature(b)

def wid(w):
    n = w.get("workoutId")
    if not n or not str(n).isdigit():
        raise RuntimeError("Missing workout ID")
    return str(n)

def calendar(api, start, end):
    months = sorted({(d.year, d.month) for d in
                     (start + timedelta(days=i) for i in range((end-start).days+1))})
    result = {}
    for year, month in months:
        page = quiet(api.get_scheduled_workouts, year, month)
        if not isinstance(page, dict) or not isinstance(page.get("calendarItems"), list):
            raise RuntimeError("Unexpected calendar response schema")
        for item in page["calendarItems"]:
            day = str(item.get("date", ""))[:10]
            if item.get("itemType") != "workout" or not start.isoformat() <= day <= end.isoformat():
                continue
            sid = item.get("id")
            if not sid or not str(sid).isdigit():
                raise RuntimeError("Missing schedule ID")
            item = dict(item)
            if not item.get("workoutId"):
                detail = quiet(api.get_scheduled_workout_by_id, sid)
                if isinstance(detail, dict):
                    item["workoutId"] = detail.get("workoutId")
            wid(item)
            sid = str(sid)
            entry = (day, wid(item), bool(item.get("protectedWorkoutSchedule")))
            if sid in result and result[sid] != entry:
                raise RuntimeError("Inconsistent duplicate calendar entry")
            result[sid] = entry
    return result

def library(api):
    result = []
    for start in range(0, 10000, 100):
        page = quiet(api.get_workouts, start, 100)
        if not isinstance(page, list):
            raise RuntimeError("Unexpected workout library response")
        result.extend(page)
        if len(page) < 100:
            return result
    raise RuntimeError("Workout pagination limit exceeded")

def key(sid):
    return hmac.new(os.environ["GARMIN_CN_PASSWORD"].encode(), str(sid).encode(),
                    hashlib.sha256).hexdigest()

def load_owned():
    if not STATE.exists():
        return set()
    data = json.loads(STATE.read_text(encoding="utf-8"))
    if data.get("version") != 1 or not isinstance(data.get("owned"), list):
        raise RuntimeError("Invalid bridge state")
    return set(data["owned"])

def save_owned(owned):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "owned": sorted(owned)}, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, STATE)

def one_day(api, day):
    d = datetime.fromisoformat(day).date()
    return calendar(api, d, d)

def confirm_schedule(api, day, tid, before):
    for delay in (0, 1, 3, 6):
        if delay:
            time.sleep(delay)
        after = one_day(api, day)
        matching = {sid for sid, (date, workout, protected) in after.items()
                    if workout == tid and sid not in before}
        if len(matching) == 1:
            return next(iter(matching))
        if len(matching) > 1:
            raise RuntimeError("Ambiguous new schedules; no automatic deletion")
    raise RuntimeError("Schedule write not confirmed by calendar readback")

def run():
    for region in ("CN", "COM"):
        if not all(os.environ.get("GARMIN_" + region + "_" + k) for k in ("EMAIL", "PASSWORD")):
            raise RuntimeError("Account secrets missing")
    src, dst = login("COM"), login("CN")
    today = datetime.now(timezone(timedelta(hours=8))).date()
    end = today + timedelta(days=27)
    source = calendar(src, today, end)
    target = calendar(dst, today, end)
    print(f"Window {today} to {end}: COM={len(source)}, CN={len(target)} calendar entries", flush=True)
    owned = load_owned()
    dry = os.environ.get("BRIDGE_APPLY", "false").lower() != "true"
    if not source:
        print("No source workouts. No writes or cancellations made.", flush=True)
        return
    # Read all source details before making any target changes.
    full = {sid: quiet(src.get_workout_by_id, sid) for sid in sorted({e[1] for e in source.values()})}
    for w in full.values():
        payload(w)
    # Inspect the actual executable steps from the international calendar.
    # No account identifiers or raw workout IDs are emitted.
    def inspect_step(step):
        out = {}
        for field, enum in (("stepType","stepTypeKey"), ("endCondition","conditionTypeKey"),
                            ("targetType","workoutTargetTypeKey")):
            if isinstance(step.get(field), dict):
                out[field] = step[field].get(enum)
        for field in ("endConditionValue","targetValueOne","targetValueTwo","numberOfIterations"):
            value = step.get(field)
            if isinstance(value, (int, float)):
                out[field] = value
        for field in ("workoutSteps","steps"):
            if isinstance(step.get(field), list):
                out[field] = [inspect_step(child) for child in step[field]]
        return out
    for day, sid, _ in sorted(source.values()):
        w = full[sid]
        print("SOURCE CHECK", day, json.dumps({
            "estimatedSeconds": w.get("estimatedDurationInSecs"),
            "estimatedMeters": w.get("estimatedDistanceInMeters"),
            "steps": [inspect_step(st) for seg in w.get("workoutSegments", [])
                      for st in seg.get("workoutSteps", [])]
        }, ensure_ascii=False, separators=(",", ":")), flush=True)
    names = {w["workoutName"] for w in full.values()}
    by_name = defaultdict(list)
    for w in library(dst):
        if w.get("workoutName") in names:
            by_name[w["workoutName"]].append(wid(w))
    cache = {}
    mapped = {}
    created = reused = 0
    # Prefer a matching template already scheduled in CN; then any exact match.
    scheduled_ids = {e[1] for e in target.values()}
    for sid, w in full.items():
        candidates = sorted(by_name[w["workoutName"]], key=lambda i: (i not in scheduled_ids, int(i)))
        matches = []
        for tid in candidates:
            if tid not in cache:
                cache[tid] = quiet(dst.get_workout_by_id, tid)
            if same(w, cache[tid]):
                matches.append(tid)
        if matches:
            tid = matches[0]
            reused += 1
        elif dry:
            tid = "preview:" + sid
            created += 1
        else:
            result = quiet(dst.upload_workout, payload(w))
            tid = wid(result)
            # Never schedule an unverified template. No blind retry of POST.
            checked = quiet(dst.get_workout_by_id, tid)
            if not same(w, checked):
                print("Template content readback mismatch; no schedule for this template.", flush=True)
                raise RuntimeError("Template verification failed")
            cache[tid] = checked
            by_name[w["workoutName"]].append(tid)
            created += 1
        mapped[sid] = tid
    desired = {(day, mapped[sid]) for day, sid, _ in source.values()}
    print(f"Templates: reused={reused}, {'would create' if dry else 'created and verified'}={created}; desired distinct dates/workouts={len(desired)}", flush=True)
    added = already = removed = 0
    for day, tid in sorted(desired):
        current = one_day(dst, day)
        existing = [sid for sid, (_, workout, _) in current.items() if workout == tid]
        if existing:
            already += 1
            continue
        if dry:
            added += 1
            continue
        before = set(current)
        quiet(dst.schedule_workout, tid, day)
        new_sid = confirm_schedule(dst, day, tid, before)
        owned.add(key(new_sid))
        save_owned(owned)
        added += 1
        print("Confirmed new CN calendar entry:", day, flush=True)
    # Only delete bridge-owned schedules, never unowned Glink/manual entries.
    # Only after all desired entries have been independently verified.
    if not dry:
        actual = calendar(dst, today, end)
        actual_pairs = {(day, tid) for day, tid, _ in actual.values()}
        if not desired <= actual_pairs:
            raise RuntimeError("Final CN calendar missing desired entries")
        by_pair = defaultdict(list)
        for sid, (day, tid, protected) in actual.items():
            by_pair[(day, tid)].append((sid, protected))
        for pair, entries in by_pair.items():
            keep = 1 if pair in desired else 0
            # Prefer preserving a non-bridge or protected schedule.
            entries.sort(key=lambda x: (key(x[0]) in owned and not x[1], int(x[0])))
            for sid, protected in entries[keep:]:
                if protected or key(sid) not in owned:
                    continue
                quiet(dst.unschedule_workout, sid)
                if sid in one_day(dst, pair[0]):
                    raise RuntimeError("Cancellation readback failed")
                owned.discard(key(sid))
                save_owned(owned)
                removed += 1
        final = calendar(dst, today, end)
        final_pairs = {(day, tid) for day, tid, _ in final.values()}
        if not desired <= final_pairs:
            raise RuntimeError("Final reconciliation failed")
        extras = sum(1 for e in final.values() if (e[0],e[1]) not in desired)
        duplicate_count = len(final) - len(final_pairs)
        print(f"VERIFIED {len(desired)}/{len(desired)} desired CN calendar entries; added={added}, already present={already}, removed owned={removed}, unrelated entries={extras}, remaining duplicate schedules={duplicate_count}", flush=True)
        print("Verified dates:", ", ".join(sorted({day for day, _ in desired})), flush=True)
    else:
        print(f"PREVIEW: would add={added}, already present={already}; no changes", flush=True)

if __name__ == "__main__":
    try:
        run()
    except Exception as exc:
        # Do not expose response bodies, account data or credentials in public logs.
        print("FAILED:", type(exc).__name__, flush=True)
        if type(exc) is RuntimeError:
            # Only display our own fixed messages, never remote exception bodies.
            import traceback
            frame = traceback.extract_tb(exc.__traceback__)[-1]
            if frame.filename == __file__:
                print("Bridge stage:", frame.name, "line", frame.lineno, flush=True)
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if isinstance(status, int):
            print("HTTP status:", status, flush=True)
        sys.exit(1)
