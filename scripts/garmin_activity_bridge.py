"""Copy actual CN activities into the user's COM account using original FIT.
Never persist FIT, raw IDs, location, credentials or timestamps in the repository/logs.
No deletes, no synthetic activities. Verify via COM list before/after each upload.
"""
import contextlib
import io
import logging
import os
import tempfile
import time
import zipfile
from datetime import datetime, timedelta, timezone, date
from pathlib import Path
from garminconnect import Garmin
from garmin_workout_bridge import login, quiet

logging.disable(logging.CRITICAL)
START = date(2026,12,3)
END = date(2027,3,31)
RUN_TYPES = {"running","trail_running","treadmill_running","track_running","indoor_running","virtual_run","ultra_run"}
STRENGTH_TYPES = {"strength_training","fitness_equipment","training"}
MAX_UPLOADS = 12

def typ(a):
    return (a.get("activityType") or {}).get("typeKey","")

def family(a):
    t=typ(a)
    return "run" if t in RUN_TYPES else "strength" if t in STRENGTH_TYPES else t

def valid(a):
    t=family(a)
    try:
        duration=float(a.get("duration") or 0)
        dist=float(a.get("distance") or 0)
    except (TypeError,ValueError):
        return False
    return (t=="run" and duration>=60 and dist>=100) or (t=="strength" and duration>=300)

def stamp(a):
    s=a.get("startTimeGMT")
    if not isinstance(s,str) or len(s)<19:
        raise RuntimeError("Missing UTC start time; cannot safely deduplicate")
    d=datetime.fromisoformat(s.replace("Z","+00:00"))
    return d.replace(tzinfo=timezone.utc) if d.tzinfo is None else d.astimezone(timezone.utc)

def near(a,b):
    return abs((stamp(a)-stamp(b)).total_seconds())<=120

def match(a,b):
    if family(a)!=family(b) or not near(a,b):
        return False
    t=float(a.get("duration") or 0); u=float(b.get("duration") or 0)
    if abs(t-u)>max(12,0.03*t):
        return False
    if family(a)=="run":
        d=float(a.get("distance") or 0); e=float(b.get("distance") or 0)
        return abs(d-e)<=max(35,0.025*d)
    return True

def activities(api,start,end):
    rows=quiet(api.get_activities_by_date,start.isoformat(),end.isoformat())
    if not isinstance(rows,list) or any(not isinstance(a,dict) or not a.get("activityId") for a in rows):
        raise RuntimeError("Unexpected activity list schema")
    unique={str(a["activityId"]):a for a in rows}
    return list(unique.values())

def extract_fit(raw):
    if len(raw)>60*1024*1024:
        raise RuntimeError("Original download too large")
    if zipfile.is_zipfile(io.BytesIO(raw)):
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            fits=[x for x in z.infolist() if not x.is_dir() and x.filename.lower().endswith(".fit")]
            if len(fits)!=1 or fits[0].file_size>50*1024*1024:
                raise RuntimeError("Ambiguous or oversized FIT archive")
            raw=z.read(fits[0])
    if len(raw)<12 or raw[8:12]!=b".FIT" or len(raw)>50*1024*1024:
        raise RuntimeError("Not an original FIT file")
    return raw

def run():
    today=datetime.now(timezone(timedelta(hours=8))).date()
    if today>END: return
    start=max(START,today-timedelta(days=27))
    src,dst=login("CN"),login("COM")
    # Adjacent dates account for different profile time zones.
    ds=start-timedelta(days=1); de=today+timedelta(days=1)
    source=[a for a in activities(src,start,today) if valid(a)]
    target=activities(dst,ds,de)
    print(f"Eligible CN activities: {len(source)}; COM activity list: {len(target)}",flush=True)
    for a in source+target: stamp(a)
    copied=existing=ambiguous=failed=0
    for a in sorted(source,key=stamp,reverse=True):
        matches=[b for b in target if match(a,b)]
        if len(matches)==1:
            existing+=1; continue
        if len(matches)>1 or any(near(a,b) for b in target):
            ambiguous+=1; print("Ambiguous nearby COM record; skipped without modification",flush=True); continue
        if copied>=MAX_UPLOADS:
            print("Batch limit reached; remaining items deferred",flush=True); break
        try:
            raw=quiet(src.download_activity,str(a["activityId"]),Garmin.ActivityDownloadFormat.ORIGINAL)
            fit=extract_fit(raw)
        except Exception as e:
            failed+=1; print("Original download failed:",type(e).__name__,flush=True); continue
        # Standard Garmin activity-file upload; no spoofed device or client headers.
        upload_error=None
        try:
            with tempfile.TemporaryDirectory() as tmp:
                p=Path(tmp)/"activity.fit"
                p.write_bytes(fit)
                quiet(dst.upload_activity,str(p))
        except Exception as e:
            upload_error=type(e).__name__
        verified=False
        for delay in (0,4,12,20):
            if delay: time.sleep(delay)
            target=activities(dst,ds,de)
            matches=[b for b in target if match(a,b)]
            if len(matches)==1:
                verified=True; break
            if len(matches)>1:
                break
        if not verified:
            failed+=1
            print("Upload not independently verified:",upload_error or "readback missing or ambiguous",flush=True)
            # Never retry an uncertain upload in the same run.
            break
        copied+=1
        print("COM activity verified by readback:",family(a),flush=True)
    print(f"ACTIVITY_BRIDGE_RESULT eligible={len(source)} copied={copied} existing={existing} ambiguous={ambiguous} failed={failed}",flush=True)
    if failed or ambiguous: raise SystemExit(1)

if __name__=="__main__":
    try: run()
    except Exception as e:
        print("Activity bridge failed:",type(e).__name__,flush=True)
        raise SystemExit(1) from None
