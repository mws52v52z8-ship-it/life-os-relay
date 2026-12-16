#!/usr/bin/env python3
"""One-off: how far back does the Personal API return data? Writes counts only, no health values."""
import datetime, json, pathlib, sys, time
sys.path.insert(0, ".github/workflows")
import pull

api = pull.Client(pull.get_token())
out = {"daily": {}, "sleep": {}, "hrv": {}, "activities_per_year": {}}
today = datetime.date.today()
time.sleep(60)  # let the main pull's rate-limit window pass
for y in range(2012, today.year + 1):
    time.sleep(3)
    d = datetime.date(y, 6, 15) if y < today.year else today - datetime.timedelta(days=30)
    ds = d.isoformat()
    sm = pull.by_date(api.get("p_sum", "/usersummary-service/v2/dailysummaries",
                              {"startDate": ds, "endDate": ds})).get(ds, {})
    out["daily"][ds] = pull.at(sm, "movement", "steps", "value") is not None
    sl = api.get("p_sleep", "/sleep-service/sleep/dailySleep", {"date": ds}) or {}
    out["sleep"][ds] = pull.find(sl, "sleepTimeSeconds") is not None
    hv = api.get("p_hrv", f"/hrv-service/hrv/{ds}") or {}
    out["hrv"][ds] = bool(hv)
    acts = api.get("p_act", "/activitylist-service/activities/search/activities",
                   {"start": 0, "limit": 200, "startDate": f"{y}-01-01", "endDate": f"{y}-12-31"})
    out["activities_per_year"][y] = len(pull.rows(acts)) if acts else 0
out["rate_limit_headers"] = {k: v for k, v in api.s.get(pull.BASE + "/userprofile-service/userprofile/settings", timeout=30).headers.items() if "limit" in k.lower() or "retry" in k.lower()}
out["http"] = {k: sorted(set(map(str, v))) for k, v in pull.coverage["sources"].items()}
pathlib.Path("data/history_probe.json").write_text(json.dumps(out, indent=1) + "\n")
print(json.dumps(out, indent=1))
