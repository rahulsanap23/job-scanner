"""Retry the careers sites that failed in the last scan, a few at a time, between the daily scans.

    python -m scanner.retry_failed [--batch 15]

Sites that fail (most often a Workday 429) are scanned again; each one that answers replaces its
carried or missing roles in data/jobs.json and its entry in data/scan_report.json. The scan time
(meta.generated_at) is left alone: this is a patch to the last scan, not a new scan.

Started about once an hour by the linkedin-refresh workflow (which the external cron starts on time),
with GitHub's own schedule as a backup. A site that answers is also logged in data/history.json as a
successful read, and what its Workday scan learned goes to data/workday_cache.json.
"""
import argparse
import json
import os
from datetime import datetime, timezone

from . import linkedin
from .filters import today_utc
from .run import (HISTORY_KEEP, NEW_DAYS, DATA, blind_spots, crosscheck, dedupe, history_entry, job_key, load_companies,
                  load_json, merge_workday_cache, scan_all, write_csv)


def failed_companies(reports, companies, batch):
    """Companies whose site failed in the last scan, longest-failing first, at most `batch`."""
    by_name = {c["name"]: c for c in companies}
    bad = [r for r in reports if r.get("status") == "error" and r["company"] in by_name]
    bad.sort(key=lambda r: (-r.get("fail_streak", 1), r["company"]))
    return [by_name[r["company"]] for r in bad[:batch]]


def apply_results(data, report, results, seen, cache, today, now):
    """Merge scan results {name: (jobs, report)} for companies that answered into the last scan's
    jobs.json / scan_report.json contents. Returns the names that were recovered."""
    jobs, reports = data["jobs"], report["companies"]
    rep_by = {r["company"]: r for r in reports}
    remote, _ = linkedin.remote_jobs(cache, now)
    recovered = []
    for name, (new_jobs, rep) in results.items():
        if rep.get("status") == "error" or name not in rep_by:
            continue
        old = rep_by[name]
        # drop the site roles (fresh or carried) and every LinkedIn row: LinkedIn is re-checked below
        jobs[:] = [j for j in jobs if j["company"] != name]
        rejected = rep.pop("_rejected", None) or []
        site = [dict(j) for j in new_jobs]
        own = linkedin.fresh_entry(cache, name, now)
        cards = linkedin.add_unique((own or {}).get("jobs"), remote.get(name))
        extra, _ = crosscheck(name, cards, site, [x for x in rejected if x.get("source") != "linkedin"], today) \
            if cards else ([], [])
        rep["fail_streak"] = 0
        rep["matched"] = rep.get("matched", 0) + len(extra)
        for k in ("linkedin", "linkedin_crosscheck"):
            if k in old:
                rep[k] = old[k]
        rep.setdefault("notes", []).append("answered on a later retry")
        rep_by[name].clear()
        rep_by[name].update(rep)
        for j in site + extra:
            k = job_key(j)
            j["fresh"] = k not in seen
            seen.setdefault(k, today.isoformat())
            j["first_seen"] = seen[k]
            j["new"] = (today - datetime.fromisoformat(seen[k]).date()).days < NEW_DAYS
            jobs.append(j)
        recovered.append(name)
    jobs[:] = dedupe(jobs)
    jobs.sort(key=lambda j: (j["company"], j["days_ago"] if j["days_ago"] is not None else 999, j["title"]))
    return recovered


def log_history(history, results, recovered, stamp):
    """A recovered site counts as a successful read in history.json (its last good read, used by the
    blind-spot check and by carry_forward)."""
    for name in recovered:
        rep = results[name][1]
        history[name] = (history.get(name, []) + [history_entry(stamp, rep.get("fetched", 0), rep)])[-HISTORY_KEEP:]


def update_meta(meta, jobs, reports, recovered, stamp, blind=None):
    if blind is not None:
        meta["blind_spots"] = blind
    meta.update({
        "jobs": len(jobs), "companies_with_jobs": len({j["company"] for j in jobs}),
        "uncertain": sum(1 for j in jobs if j["flags"]), "fresh": sum(1 for j in jobs if j.get("fresh")),
        "companies_scanned_ok": sum(1 for r in reports if r["status"] in ("ok", "partial")),
        "companies_failed": sorted(r["company"] for r in reports if r["status"] == "error"),
        "companies_carried": sorted(r["company"] for r in reports if r.get("carried")),
        "missed_by_site": sum(1 for j in jobs if j.get("crosscheck")),
        "scanner_alerts": [a for a in meta.get("scanner_alerts") or [] if a["company"] not in recovered],
        "retried_at": stamp, "retried_ok": sorted(recovered),
    })


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--batch", type=int, default=15)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    jobs_path, rep_path = os.path.join(DATA, "jobs.json"), os.path.join(DATA, "scan_report.json")
    data, report = load_json(jobs_path, None), load_json(rep_path, None)
    if not data or not report:
        print("no scan data yet")
        return
    todo = failed_companies(report["companies"], load_companies(), args.batch)
    if not todo:
        print("no failed sites to retry")
        return
    print("retrying: " + ", ".join(c["name"] for c in todo), flush=True)
    today, now = today_utc(), datetime.now(timezone.utc)
    results = scan_all(todo, today, args.workers)
    merge_workday_cache([rep for _, rep in results.values()], today=today)  # kept even when nothing recovered
    seen = load_json(os.path.join(DATA, "seen.json"), {})
    cache = linkedin.load_cache(os.path.join(DATA, "linkedin_cache.json"))
    recovered = apply_results(data, report, results, seen, cache, today, now)
    print(f"answered now: {', '.join(recovered) or 'none'}")
    if not recovered:
        return
    stamp = now.isoformat(timespec="seconds")
    history_path = os.path.join(DATA, "history.json")
    history = load_json(history_path, {})
    log_history(history, results, recovered, stamp)
    with open(history_path, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(history.items())), f, separators=(",", ":"), ensure_ascii=False)
    blind = blind_spots(load_companies(), report["companies"], history, cache, now)
    for obj in (data, report):
        update_meta(obj["meta"], data["jobs"], report["companies"], recovered, stamp, blind)
    report["companies"].sort(key=lambda r: r["company"])
    for path, obj in ((jobs_path, data), (rep_path, report)):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=1, ensure_ascii=False)
    with open(os.path.join(DATA, "seen.json"), "w", encoding="utf-8") as f:
        json.dump(dict(sorted(seen.items())), f, indent=0, ensure_ascii=False)
    write_csv(data["jobs"], os.path.join(DATA, "jobs.csv"))


if __name__ == "__main__":
    main()
