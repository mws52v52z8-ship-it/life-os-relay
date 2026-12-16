#!/usr/bin/env python3
"""Life OS Garmin relay — Garmin Connect Personal API (API key, no password or MFA).

Exchanges the Personal API key (secret GARMIN_API_KEY) for a 24-hour bearer
token on every run, pulls the last DAYS days, and writes data/latest.json.enc
in the same shape as before so the Drive mirror and The Daily You keep working.

It also writes data/coverage.json: for each source, whether the call worked and
which output fields came back. It holds field names and counts only, never
values, so it is safe to keep unencrypted and makes gaps easy to spot.
"""
import datetime, hashlib, time, io, json, os, pathlib, sys, zipfile
import requests
from cryptography.fernet import Fernet

BASE = os.environ.get("GARMIN_PERSONAL_API_BASE_URL", "https://personal.connectapi.garmin.com")
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
DAYS = 7
TIMEOUT = 30
FERNET = Fernet(os.environ["ENC_KEY"].encode())

coverage = {"sources": {}, "fields": {}}


TOKEN_CACHE = pathlib.Path("data/token.enc")


def _jwt_exp(tok):
    import base64
    try:
        part = tok.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["exp"])
    except Exception:
        return time.time() + 20 * 3600


def get_token():
    """Reuse the cached 24-hour bearer token (encrypted in the repo) until it is within
    2 hours of expiry, so Garmin's token endpoint is called about once a day."""
    key = (os.environ.get("GARMIN_API_KEY") or "").strip()
    if not key:
        sys.exit("GARMIN_API_KEY secret is missing.")
    fp = hashlib.sha256(key.encode()).hexdigest()[:16]
    if TOKEN_CACHE.exists():
        try:
            c = json.loads(FERNET.decrypt(TOKEN_CACHE.read_bytes()))
            if c.get("key_fp") == fp and c["exp"] - time.time() > 2 * 3600:
                print("login: cached bearer token")
                return c["token"]
        except Exception:
            pass
    for attempt in range(3):
        r = requests.post(BASE + TOKEN_PATH, timeout=TIMEOUT,
                          headers={"Accept": "*/*", "Authorization": f"ApiKey {key}"})
        if r.ok or r.status_code in (400, 401, 403):
            break
        time.sleep(30 * (attempt + 1))
    if not r.ok:
        sys.exit(f"Token request failed: HTTP {r.status_code}. If 401/403, the key may "
                 "have expired or been deleted: create a new one on Garmin Connect "
                 "(Settings > Personal API Key) and update the GARMIN_API_KEY secret.")
    tok = r.text.strip()
    TOKEN_CACHE.parent.mkdir(exist_ok=True)
    TOKEN_CACHE.write_bytes(FERNET.encrypt(json.dumps(
        {"token": tok, "exp": _jwt_exp(tok), "key_fp": fp}).encode()))
    print("login: personal API key -> new bearer token")
    return tok


class Client:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json", "Authorization": f"Bearer {token}"})

    def get(self, name, path, params=None):
        try:
            for attempt in range(4):
                r = self.s.get(BASE + path, params=params, timeout=TIMEOUT)
                if r.status_code != 429:
                    break
                coverage["sources"].setdefault(name, []).append(429)
                wait = r.headers.get("Retry-After")
                time.sleep(min(int(wait) if wait and wait.isdigit() else 20 * (attempt + 1), 120))
            coverage["sources"].setdefault(name, []).append(r.status_code)
            if r.status_code == 204 or not r.content:
                return None
            r.raise_for_status()
            return r.json()
        except Exception as e:
            coverage["sources"].setdefault(name, []).append(type(e).__name__)
            print(f"{name}: {type(e).__name__} {str(e)[:120]}")
            return None


def find(obj, *keys):
    """First non-null value for any of keys, searching nested dicts/lists."""
    if isinstance(obj, dict):
        for k in keys:
            if obj.get(k) is not None:
                return obj[k]
        for v in obj.values():
            hit = find(v, *keys)
            if hit is not None:
                return hit
    elif isinstance(obj, list):
        for v in obj:
            hit = find(v, *keys)
            if hit is not None:
                return hit
    return None


def rows(obj):
    """Unwrap a range response into a list of per-day records."""
    if isinstance(obj, list):
        return obj
    if isinstance(obj, dict):
        for k in ("data", "dailySummaries", "summaries", "values", "dailyList", "entries"):
            if isinstance(obj.get(k), list):
                return obj[k]
        lists = [v for v in obj.values() if isinstance(v, list) and v and isinstance(v[0], dict)]
        if len(lists) == 1:
            return lists[0]
        return [obj]
    return []


def date_of(rec):
    v = find(rec, "calendarDate", "date", "summaryDate", "startDate")
    return str(v)[:10] if v else None


def by_date(obj):
    out = {}
    for rec in rows(obj):
        d = date_of(rec)
        if d:
            out[d] = rec
    return out


def at(obj, *path):
    """Value at an exact nested path, or None."""
    for k in path:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(k)
    return obj


def first(*vals):
    return next((v for v in vals if v is not None), None)


def num(v):
    if isinstance(v, dict):
        v = v.get("qty") or v.get("value")
    return v


def main():
    api = Client(get_token())
    today = datetime.date.today()
    start = today - datetime.timedelta(days=DAYS - 1)
    s_iso, e_iso = start.isoformat(), today.isoformat()

    summaries = by_date(api.get("daily_summaries", "/usersummary-service/v2/dailysummaries",
                                {"startDate": s_iso, "endDate": e_iso}))
    battery = by_date(api.get("body_battery", "/wellness-service/wellness/bodyBattery/reports/daily",
                              {"startDate": s_iso, "endDate": e_iso}))
    stress = by_date(api.get("stress", f"/usersummary-service/stats/stress/daily/{s_iso}/{e_iso}"))
    steps = by_date(api.get("steps", f"/usersummary-service/stats/steps/daily/{s_iso}/{e_iso}"))
    hrv = by_date(api.get("hrv", f"/hrv-service/hrv/daily/{s_iso}/{e_iso}"))

    out = {"pulled_at_utc": datetime.datetime.now(datetime.timezone.utc)
                                    .strftime("%Y-%m-%dT%H:%M:%SZ"),
           "source": "garmin-personal-api",
           "days": {}, "activities": []}

    for i in range(DAYS):
        ds = (today - datetime.timedelta(days=i)).isoformat()
        sm, bb, sr, sp, hv = (summaries.get(ds, {}), battery.get(ds, {}), stress.get(ds, {}),
                              steps.get(ds, {}), hrv.get(ds, {}))
        mod = at(sm, "intensityMinutes", "moderate")
        vig = at(sm, "intensityMinutes", "vigorous")
        day = {
            "steps": first(at(sm, "movement", "steps", "value"), find(sp, "totalSteps")),
            "rhr": at(sm, "heartRate", "restingValue"),
            "stress_avg": first(at(sm, "stress", "avgLevel"),
                                at(sr, "values", "overallStressLevel")),
            "body_battery_high": at(sm, "bodyBattery", "maxValue"),
            "body_battery_low": at(sm, "bodyBattery", "minValue"),
            "calories": at(sm, "calories", "burnedTotal"),
            "intensity_minutes": ((mod or 0) + 2 * (vig or 0)) if (mod is not None or vig is not None) else None,
            "hrv_last_night": hv.get("lastNightAvg"),
        }
        sl = api.get("sleep", "/sleep-service/sleep/dailySleep", {"date": ds}) or {}
        dto = sl.get("dailySleepDTO", sl) if isinstance(sl, dict) else {}
        secs = find(dto, "sleepTimeSeconds")
        if secs:
            day["sleep_h"] = round(secs / 3600, 2)
            day["deep_h"] = round((find(dto, "deepSleepSeconds") or 0) / 3600, 2)
            day["rem_h"] = round((find(dto, "remSleepSeconds") or 0) / 3600, 2)
            day["awake_h"] = round((find(dto, "awakeSleepSeconds") or 0) / 3600, 2)
            day["sleep_score"] = first(at(dto, "sleepScores", "overall", "value"),
                                       dto.get("overallSleepScore"))
        day = {k: v for k, v in day.items() if v is not None}
        out["days"][ds] = day
        for k in day:
            coverage["fields"][k] = coverage["fields"].get(k, 0) + 1

    acts = api.get("activities", "/activitylist-service/activities/search/activities",
                   {"start": 0, "limit": 50, "startDate": (today - datetime.timedelta(days=DAYS)).isoformat(),
                    "endDate": e_iso})
    for a in rows(acts):
        if not isinstance(a, dict):
            continue
        out["activities"].append({
            "date": (a.get("startTimeLocal") or "")[:10],
            "type": (a.get("activityType") or {}).get("typeKey"),
            "name": a.get("activityName"),
            "duration_min": round((num(a.get("duration")) or 0) / 60, 1),
            "avg_hr": a.get("averageHR"),
            "calories": a.get("calories"),
            "distance_km": round((a.get("distance") or 0) / 1000, 2),
        })
    coverage["activities"] = len(out["activities"])

    # Field names seen in each raw response, for fixing mappings (no values).
    def paths(o, pre="", depth=3):
        if isinstance(o, list):
            return paths(o[0], pre + "[]", depth) if o and isinstance(o[0], (dict, list)) else []
        if not isinstance(o, dict) or depth == 0:
            return []
        out = []
        for k, v in o.items():
            out.append(pre + k)
            out += paths(v, pre + k + ".", depth - 1)
        return out

    def keys(o):
        r = rows(o)
        return sorted(set(paths(r[0])))[:200] if r and isinstance(r[0], dict) else []
    coverage["raw_keys"] = {
        "daily_summaries": keys(list(summaries.values())),
        "body_battery": keys(list(battery.values())),
        "stress": keys(list(stress.values())),
        "steps": keys(list(steps.values())),
        "hrv": keys(list(hrv.values())),
        "sleep_last": sorted(dto.keys())[:80] if isinstance(dto, dict) else [],
        "activity": keys(acts),
    }

    if not any(out["days"].values()) and not out["activities"]:
        print(json.dumps(coverage, indent=1))
        sys.exit("No data came back from Garmin; keeping the previous latest.json.enc.")

    data = pathlib.Path("data"); data.mkdir(exist_ok=True)
    (data / "latest.json.enc").write_bytes(FERNET.encrypt(json.dumps(out).encode()))
    (data / "last_updated.txt").write_text(out["pulled_at_utc"] + "\n")
    coverage["pulled_at_utc"] = out["pulled_at_utc"]
    (data / "coverage.json").write_text(json.dumps(coverage, indent=1) + "\n")
    print(json.dumps(coverage, indent=1))
    print(f"wrote data/latest.json.enc — {len(out['days'])} days, {len(out['activities'])} activities")
    try:
        archive(api, today)
    except Exception as e:
        coverage["archive_err"] = f"{type(e).__name__}: {str(e)[:150]}"
        print("archive failed:", coverage["archive_err"])
    (data / "coverage.json").write_text(json.dumps(coverage, indent=1) + "\n")


INDEX_PATH = pathlib.Path("data/raw/index.json")
_index = json.loads(INDEX_PATH.read_text()) if INDEX_PATH.exists() else {}


def save_enc(path, obj_or_bytes):
    """Encrypt and write, but skip unchanged content so git history doesn't bloat."""
    raw = obj_or_bytes if isinstance(obj_or_bytes, bytes) else json.dumps(obj_or_bytes, sort_keys=True).encode()
    digest = hashlib.sha256(raw).hexdigest()
    if path.exists() and _index.get(str(path)) == digest:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(FERNET.encrypt(raw))
    _index[str(path)] = digest
    INDEX_PATH.parent.mkdir(parents=True, exist_ok=True)
    INDEX_PATH.write_text(json.dumps(_index, indent=0, sort_keys=True) + "\n")
    return len(raw)


def fit_fields(zip_bytes):
    """Field names in the FIT file's per-second records (names only, for coverage)."""
    try:
        import fitdecode
        names = set()
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as z:
            for n in z.namelist():
                if n.lower().endswith(".fit"):
                    with fitdecode.FitReader(io.BytesIO(z.read(n))) as fr:
                        for frame in fr:
                            if isinstance(frame, fitdecode.FitDataMessage) and frame.name == "record":
                                names.update(f.name for f in frame.fields)
        return sorted(names)
    except Exception as e:
        return [f"error: {type(e).__name__}"]


def archive(api, today):
    """Full raw archive: everything the Personal API returns, encrypted, for later use.

    data/raw/days/YYYY-MM-DD.json.enc   every daily endpoint for that date (last DAYS days, refreshed each run)
    data/raw/profile.json.enc           profile settings, HR zones, VO2 max, weight, fitness age
    data/raw/activities/<id>.json.enc   activity summary + full details + workouts (fetched once)
    data/raw/fit/<id>.zip.enc           original .FIT file from the watch (fetched once)
    """
    root = pathlib.Path("data/raw")
    stats = {"days": 0, "activities_new": 0, "fit_new": 0, "bytes": 0}
    start = today - datetime.timedelta(days=DAYS - 1)
    s_iso, e_iso = start.isoformat(), today.isoformat()
    rng = {"startDate": s_iso, "endDate": e_iso}

    ranges = {
        "daily_summaries": api.get("raw_daily_summaries", "/usersummary-service/v2/dailysummaries", rng),
        "sleep_summaries": api.get("raw_sleep_summaries", "/sleep-service/sleep/dailySleepSummariesByDate", rng),
        "body_battery": api.get("raw_body_battery", "/wellness-service/wellness/bodyBattery/reports/daily", rng),
        "stress": api.get("raw_stress", f"/usersummary-service/stats/stress/daily/{s_iso}/{e_iso}"),
        "steps": api.get("raw_steps", f"/usersummary-service/stats/steps/daily/{s_iso}/{e_iso}"),
        "hydration": api.get("raw_hydration", f"/usersummary-service/stats/hydration/daily/{s_iso}/{e_iso}"),
        "hrv_summaries": api.get("raw_hrv_summaries", f"/hrv-service/hrv/daily/{s_iso}/{e_iso}"),
        "wellness_activity": api.get("raw_wellness_activity",
                                     f"/wellnessactivity-service/activity/summary/range/{s_iso}/{e_iso}"),
    }
    ranged = {k: by_date(v) for k, v in ranges.items()}

    for i in range(DAYS):
        ds = (today - datetime.timedelta(days=i)).isoformat()
        day = {k: v.get(ds) for k, v in ranged.items()}
        day.update({
            "sleep": api.get("raw_sleep", "/sleep-service/sleep/dailySleep", {"date": ds}),
            "hrv": api.get("raw_hrv", f"/hrv-service/hrv/{ds}"),
            "heart_rate": api.get("raw_heart_rate", "/wellness-service/wellness/dailyHeartRate", {"date": ds}),
            "spo2": api.get("raw_spo2", f"/wellness-service/wellness/daily/spo2acclimation/{ds}"),
            "food_logs": api.get("raw_food_logs", f"/nutrition-service/food/logs/{ds}"),
        })
        stats["bytes"] += save_enc(root / "days" / f"{ds}.json.enc", {"date": ds, **day})
        stats["days"] += 1

    long_start = (today - datetime.timedelta(days=90)).isoformat()
    profile = {
        "settings": api.get("raw_profile", "/userprofile-service/userprofile/settings"),
        "heart_rate_zones": api.get("raw_hr_zones", "/biometric-service/heartRateZones/v2"),
        "vo2_max_90d": api.get("raw_vo2max", f"/metrics-service/metrics/maxmet/daily/{long_start}/{e_iso}"),
        "weight_90d": api.get("raw_weight", f"/weight-service/weight/range/{long_start}/{e_iso}",
                              {"includeAll": "true"}),
        "fitness_age": api.get("raw_fitness_age", f"/fitnessage-service/fitnessage/v2/{e_iso}"),
        "pulled_at_utc": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    stats["bytes"] += save_enc(root / "profile.json.enc", profile)

    acts = api.get("raw_activities", "/activitylist-service/activities/search/activities",
                   {"start": 0, "limit": 50,
                    "startDate": (today - datetime.timedelta(days=DAYS)).isoformat(), "endDate": e_iso})
    for a in rows(acts):
        aid = a.get("activityId") if isinstance(a, dict) else None
        if not aid:
            continue
        jp = root / "activities" / f"{aid}.json.enc"
        if not jp.exists():
            rec = {"summary": a,
                   "details": api.get("raw_activity", f"/activity-service/activity/{aid}"),
                   "workouts": api.get("raw_activity_workouts", f"/activity-service/activity/{aid}/workouts")}
            stats["bytes"] += save_enc(jp, rec)
            stats["activities_new"] += 1
        fp = root / "fit" / f"{aid}.zip.enc"
        if not fp.exists():
            try:
                r = api.s.get(f"{BASE}/download-service/files/activity/{aid}", timeout=60,
                              headers={"Accept": "application/zip, application/octet-stream, */*"})
                coverage["sources"].setdefault("raw_fit", []).append(r.status_code)
                if r.ok and r.content:
                    stats["bytes"] += save_enc(fp, r.content)
                    coverage.setdefault("fit_record_fields", fit_fields(r.content))
                    stats["fit_new"] += 1
            except Exception as e:
                coverage["sources"].setdefault("raw_fit", []).append(type(e).__name__)
    coverage["archive"] = stats
    print("archive:", stats)


def write_status(msg):
    """Plain-text run status (no keys, no health values) so failures are visible in the repo."""
    data = pathlib.Path("data"); data.mkdir(exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (data / "relay_status.txt").write_text(f"{now} {msg}\n" + json.dumps(
        {"sources": coverage["sources"], "fields": coverage["fields"],
         "archive": coverage.get("archive"), "archive_err": coverage.get("archive_err")}) + "\n")


if __name__ == "__main__":
    try:
        main()
        write_status("OK")
    except SystemExit as e:
        write_status(f"FAILED: {e.code}")
        raise
    except Exception as e:
        write_status(f"FAILED: {type(e).__name__}: {str(e)[:200]}")
        raise
