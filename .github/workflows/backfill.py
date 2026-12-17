#!/usr/bin/env python3
"""Garmin history backfill: walks backward from the oldest archived day, a chunk per run.

Same encrypted layout as pull.py's archive (data/raw/days, activities, fit).
State lives in data/raw/backfill_state.json (dates and counts only).
Runs are throttled because Garmin returns 429 on bursts.
"""
import datetime, json, pathlib, subprocess, sys, time
sys.path.insert(0, ".github/workflows")
import pull

# Separate token cache and archive index from the daily pull, so the two jobs
# never edit the same file and can run side by side.
pull.TOKEN_CACHE = pathlib.Path("data/token_backfill.enc")
pull.INDEX_PATH = pathlib.Path("data/raw/index_backfill.json")
pull._index = json.loads(pull.INDEX_PATH.read_text()) if pull.INDEX_PATH.exists() else {}
RUN_SECONDS = 5 * 3600

DAYS_PER_RUN = 14
ACTS_PER_RUN = 10
FLOOR = datetime.date(2023, 1, 1)
STATE = pathlib.Path("data/raw/backfill_state.json")
ROOT = pathlib.Path("data/raw")


class Slow(pull.Client):
    def get(self, name, path, params=None):
        time.sleep(2)
        return super().get(name, path, params)


def chunk(api):
    today = datetime.date.today()
    st = json.loads(STATE.read_text()) if STATE.exists() else {
        "next_day": (today - datetime.timedelta(days=pull.DAYS)).isoformat(),
        "days_done": False, "act_offset": 0, "acts_done": False,
        "days_saved": 0, "days_with_data": 0, "acts_saved": 0, "fit_saved": 0}
    if st["days_done"] and st["acts_done"]:
        print("backfill complete; nothing to do")
        return False

    if not st["days_done"]:
        end = datetime.date.fromisoformat(st["next_day"])
        start = max(FLOOR, end - datetime.timedelta(days=DAYS_PER_RUN - 1))
        s_iso, e_iso = start.isoformat(), end.isoformat()
        rng = {"startDate": s_iso, "endDate": e_iso}
        ranged = {k: pull.by_date(v) for k, v in {
            "daily_summaries": api.get("bf_daily_summaries", "/usersummary-service/v2/dailysummaries", rng),
            "sleep_summaries": api.get("bf_sleep_summaries", "/sleep-service/sleep/dailySleepSummariesByDate", rng),
            "body_battery": api.get("bf_body_battery", "/wellness-service/wellness/bodyBattery/reports/daily", rng),
            "stress": api.get("bf_stress", f"/usersummary-service/stats/stress/daily/{s_iso}/{e_iso}"),
            "steps": api.get("bf_steps", f"/usersummary-service/stats/steps/daily/{s_iso}/{e_iso}"),
            "hydration": api.get("bf_hydration", f"/usersummary-service/stats/hydration/daily/{s_iso}/{e_iso}"),
            "hrv_summaries": api.get("bf_hrv_summaries", f"/hrv-service/hrv/daily/{s_iso}/{e_iso}"),
            "wellness_activity": api.get("bf_wellness_activity",
                                         f"/wellnessactivity-service/activity/summary/range/{s_iso}/{e_iso}"),
        }.items()}
        d = end
        while d >= start:
            ds = d.isoformat()
            day = {k: v.get(ds) for k, v in ranged.items()}
            has = day["daily_summaries"] is not None
            day.update({
                "sleep": api.get("bf_sleep", "/sleep-service/sleep/dailySleep", {"date": ds}),
                "hrv": api.get("bf_hrv", f"/hrv-service/hrv/{ds}"),
                "heart_rate": api.get("bf_heart_rate", "/wellness-service/wellness/dailyHeartRate", {"date": ds}),
                "spo2": api.get("bf_spo2", f"/wellness-service/wellness/daily/spo2acclimation/{ds}"),
                "food_logs": api.get("bf_food_logs", f"/nutrition-service/food/logs/{ds}"),
            })
            pull.save_enc(ROOT / "days" / f"{ds}.json.enc", {"date": ds, **day})
            st["days_saved"] += 1
            st["days_with_data"] += int(has)
            d -= datetime.timedelta(days=1)
        st["next_day"] = (start - datetime.timedelta(days=1)).isoformat()
        st["days_done"] = start <= FLOOR

    if not st["acts_done"]:
        acts = pull.rows(api.get("bf_activities", "/activitylist-service/activities/search/activities",
                                 {"start": st["act_offset"], "limit": ACTS_PER_RUN}))
        acts = [a for a in acts if isinstance(a, dict) and a.get("activityId")]
        recent = (today - datetime.timedelta(days=pull.DAYS + 1)).isoformat()
        for a in acts:
            aid = a["activityId"]
            if (a.get("startTimeLocal") or "")[:10] >= recent:
                continue  # the daily pull archives recent workouts
            jp = ROOT / "activities" / f"{aid}.json.enc"
            if not jp.exists():
                pull.save_enc(jp, {"summary": a,
                                   "details": api.get("bf_activity", f"/activity-service/activity/{aid}"),
                                   "workouts": api.get("bf_workouts", f"/activity-service/activity/{aid}/workouts")})
                st["acts_saved"] += 1
            fp = ROOT / "fit" / f"{aid}.zip.enc"
            if not fp.exists():
                time.sleep(1.5)
                r = api.s.get(f"{pull.BASE}/download-service/files/activity/{aid}", timeout=60,
                              headers={"Accept": "application/zip, application/octet-stream, */*"})
                if r.ok and r.content:
                    pull.save_enc(fp, r.content)
                    st["fit_saved"] += 1
        st["act_offset"] += len(acts)
        st["acts_done"] = len(acts) < ACTS_PER_RUN

    st["last_run_utc"] = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    st["errors"] = {k: [x for x in v if str(x) != "200" and str(x) != "204"][-5:]
                    for k, v in pull.coverage["sources"].items()
                    if any(str(x) not in ("200", "204") for x in v)}
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(st, indent=1) + "\n")
    print(json.dumps(st, indent=1))
    return not (st["days_done"] and st["acts_done"])


def commit():
    subprocess.run(["git", "add", "data/raw", "data/token_backfill.enc"], check=False)
    if subprocess.run(["git", "diff", "--cached", "--quiet"]).returncode == 0:
        return
    subprocess.run(["git", "commit", "-q", "-m", "history backfill"], check=False)
    for _ in range(3):
        subprocess.run(["git", "pull", "--rebase", "-q"], check=False)
        if subprocess.run(["git", "push", "-q"]).returncode == 0:
            return
        time.sleep(10)


def main():
    t0 = time.time()
    while time.time() - t0 < RUN_SECONDS:
        api = Slow(pull.get_token())
        more = chunk(api)
        commit()
        if not more:
            break
        time.sleep(30)


if __name__ == "__main__":
    main()
