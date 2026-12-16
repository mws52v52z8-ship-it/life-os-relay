#!/usr/bin/env python3
"""Life OS Garmin relay — Garmin Connect Personal API (API key, no password or MFA).

Exchanges the Personal API key (secret GARMIN_API_KEY) for a 24-hour bearer
token on every run, pulls the last DAYS days, and writes data/latest.json.enc
in the same shape as before so the Drive mirror and The Daily You keep working.

It also writes data/coverage.json: for each source, whether the call worked and
which output fields came back. It holds field names and counts only, never
values, so it is safe to keep unencrypted and makes gaps easy to spot.
"""
import datetime, json, os, pathlib, sys
import requests
from cryptography.fernet import Fernet

BASE = os.environ.get("GARMIN_PERSONAL_API_BASE_URL", "https://personal.connectapi.garmin.com")
TOKEN_PATH = "/personalapitoken-service/personal-api/personal-api-key/token"
DAYS = 7
TIMEOUT = 30
FERNET = Fernet(os.environ["ENC_KEY"].encode())

coverage = {"sources": {}, "fields": {}}


def get_token():
    key = (os.environ.get("GARMIN_API_KEY") or "").strip()
    if not key:
        sys.exit("GARMIN_API_KEY secret is missing.")
    r = requests.post(BASE + TOKEN_PATH, timeout=TIMEOUT,
                      headers={"Accept": "*/*", "Authorization": f"ApiKey {key}"})
    if not r.ok:
        sys.exit(f"Token request failed: HTTP {r.status_code}. If 401/403, the key may "
                 "have expired or been deleted: create a new one on Garmin Connect "
                 "(Settings > Personal API Key) and update the GARMIN_API_KEY secret.")
    print("login: personal API key -> bearer token")
    return r.text.strip()


class Client:
    def __init__(self, token):
        self.s = requests.Session()
        self.s.headers.update({"Accept": "application/json", "Authorization": f"Bearer {token}"})

    def get(self, name, path, params=None):
        try:
            r = self.s.get(BASE + path, params=params, timeout=TIMEOUT)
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
        mod = find(sm, "moderateIntensityMinutes")
        vig = find(sm, "vigorousIntensityMinutes")
        day = {
            "steps": find(sm, "totalSteps") or find(sp, "totalSteps", "steps", "value"),
            "rhr": find(sm, "restingHeartRate", "restingHeartRateValue"),
            "stress_avg": find(sm, "averageStressLevel") or find(sr, "overallStressLevel",
                                                              "averageStressLevel", "value"),
            "body_battery_high": find(sm, "bodyBatteryHighestValue") or find(bb, "bodyBatteryHighestValue",
                                                                             "highestValue", "charged"),
            "body_battery_low": find(sm, "bodyBatteryLowestValue") or find(bb, "bodyBatteryLowestValue",
                                                                           "lowestValue"),
            "calories": find(sm, "totalKilocalories"),
            "intensity_minutes": ((mod or 0) + 2 * (vig or 0)) if (mod is not None or vig is not None) else None,
            "hrv_last_night": find(hv, "lastNightAvg", "lastNight", "hrvValue"),
        }
        sl = api.get("sleep", "/sleep-service/sleep/dailySleep", {"date": ds}) or {}
        dto = sl.get("dailySleepDTO", sl) if isinstance(sl, dict) else {}
        secs = find(dto, "sleepTimeSeconds")
        if secs:
            day["sleep_h"] = round(secs / 3600, 2)
            day["deep_h"] = round((find(dto, "deepSleepSeconds") or 0) / 3600, 2)
            day["rem_h"] = round((find(dto, "remSleepSeconds") or 0) / 3600, 2)
            day["awake_h"] = round((find(dto, "awakeSleepSeconds") or 0) / 3600, 2)
            sc = find(dto, "sleepScores")
            day["sleep_score"] = find(sc, "value") if isinstance(sc, (dict, list)) else find(dto, "overallSleepScore")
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


def write_status(msg):
    """Plain-text run status (no keys, no health values) so failures are visible in the repo."""
    data = pathlib.Path("data"); data.mkdir(exist_ok=True)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    (data / "relay_status.txt").write_text(f"{now} {msg}\n" + json.dumps(
        {"sources": coverage["sources"], "fields": coverage["fields"]}) + "\n")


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
