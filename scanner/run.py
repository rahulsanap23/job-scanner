"""Run the scan: every company in config/companies.yaml -> data/*.json.

    python -m scanner.run                 # full scan
    python -m scanner.run --only Citi,Amazon --debug
"""
import argparse
import csv
import hashlib
import json
import os
import re
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

import yaml

from .adapters import ADAPTERS
from .filters import RECENCY_DAYS, is_recent, location_tags, norm, parse_posted, posting_locations, title_match, today_utc
from . import dates, linkedin
from .http import Http

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
NEW_DAYS = 2  # a job counts as NEW for this many days after we first see it
HISTORY_KEEP = 14   # scans of per-company posting counts kept in data/history.json
DROP_SHARE = 0.4    # flag a company whose postings fall under 40% of its recent average
DROP_MIN_AVG = 5    # ...but only when that average is at least this many postings
VAGUE_RE = re.compile(r"(\d+)\s*\+")  # "30+ Days Ago": the site only says it is older than N days
WORKDAY_WORKERS = 2   # Workday sites are scanned two at a time (their requests share one pacer, see http.py)
WORKDAY_BUDGET = 600  # seconds for all Workday sites in the first pass; the rest are skipped (and keep
                      # their last good roles, see carry_forward) so blocked sites can't stretch the run
RETRY_WAIT = 90       # seconds to wait before a second try at the sites that failed
RETRY_BUDGET = 300    # seconds for the second try
FAIL_ALERT = 2         # alert when a site has failed this many scans in a row
CARRY_HOURS = 168     # a site that fails keeps its roles from a successful scan up to this old (7 days);
                      # carried roles show "last verified <date>" on the board
BLIND_HOURS = 36      # a company is a blind spot when neither its careers site nor LinkedIn has been read this long
WORKDAY_CACHE = os.path.join(DATA, "workday_cache.json")
DETAILS_KEEP_DAYS = 400  # a cached posting date/location is dropped after this long (postings older than 365 days are filtered out anyway)


def load_companies():
    with open(os.path.join(ROOT, "config", "companies.yaml"), encoding="utf-8") as f:
        return yaml.safe_load(f)["companies"]


def reject(company, r, reason, source, tags=(), posted=None):
    return {"company": company, "title": " ".join((r.get("title") or "").split()),
            "location": "; ".join(l for l in r.get("locations") or [] if l)[:120],
            "posted": posted.isoformat() if hasattr(posted, "isoformat") else (r.get("posted") if posted is None else posted),
            "reason": reason, "tags": sorted(tags), "url": r.get("url"), "source": source}


def apply_filters(company, raw, today, source):
    """Part 1 filters. Returns (jobs, title_match_count, rejects).

    rejects are dicts (see reject()) for every posting that had a data title but was dropped,
    plus titles with the word "data" in Pune/Mumbai/remote that the title rules left out.
    They go to data/rejected.json so a missing role can always be explained.
    """
    jobs, rejects, title_matches = [], [], 0
    for r in raw:
        ok, how, borderline = title_match(r.get("title"))
        if not ok:
            if re.search(r"\bdata\b", norm(r.get("title"))):
                tags, _ = location_tags(r.get("locations"), r.get("remote"), r.get("country"))
                if tags:
                    rejects.append(reject(company, r, "title not a data-engineering role", source, tags))
            continue
        title_matches += 1
        tags, notes = location_tags(r.get("locations"), r.get("remote"), r.get("country"))
        raw_posted = r.get("posted")
        vague = VAGUE_RE.search(raw_posted) if isinstance(raw_posted, str) else None
        if vague and (RECENCY_DAYS is None or int(vague.group(1)) < RECENCY_DAYS):
            posted = None  # "30+ days" could be 31 or 300 days: unknown, not 31
        else:
            posted = parse_posted(raw_posted, today)
        if not tags and not notes:
            rejects.append(reject(company, r, "location", source))
            continue
        if not is_recent(posted, today):
            rejects.append(reject(company, r, f"older than {RECENCY_DAYS} days", source, tags, posted))
            continue
        flags = list(notes)
        if borderline:
            flags.append("title borderline")
        if r.get("name_match") == "loose":
            flags.append(f"company listed as '{r.get('company')}'")
        loc_text = "; ".join(dict.fromkeys(l.strip() for l in r.get("locations") or [] if l and l.strip()))
        job = {
            "company": company, "title": " ".join((r.get("title") or "").split()),
            "location": loc_text, "location_tags": sorted(tags),
            "posted": posted.isoformat() if posted else None,
            "days_ago": (today - posted).days if posted else None,
            "url": r.get("url"), "source": source, "match": how, "flags": flags,
        }
        if vague and not posted:
            job["date_note"] = f"site only says {raw_posted.strip()}"
        jobs.append(job)
    return jobs, title_matches, rejects


def example(rj):
    """Short text for scan_report.json's rejected_examples."""
    if rj["reason"] == "location":
        return f"location: {rj['title']} | {rj['location'][:80]}"
    return f"{rj['reason']}: {rj['title']} | {rj['posted'] or rj['location'][:80]}"


def is_workday(c):
    return any(s.get("type") == "workday" for s in c.get("sources") or [])


def shard_companies(companies, index, count):
    """The Workday companies one shard job scans: every `count`-th Workday company, in config order.
    Each shard runs on its own GitHub runner (its own IP address), because Workday rate-limits per IP."""
    wd = [c for c in companies if is_workday(c)]
    return [c for i, c in enumerate(wd) if i % count == index]


def save_shard(path, companies, results):
    out = {c["name"]: [results[c["name"]][0], results[c["name"]][1]] for c in companies if c["name"] in results}
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False)


def load_shards(folder):
    """Results saved by the shard jobs: {company: (jobs, report)}. A missing or broken file is skipped,
    and its companies are then scanned by the main job as before."""
    out = {}
    if not folder or not os.path.isdir(folder):
        return out
    answered = lambda rep: rep.get("status") != "error"  # noqa: E731
    for name in sorted(os.listdir(folder)):
        if not (name.startswith("shard-") and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(folder, name), encoding="utf-8") as f:
                for company, (js, rep) in json.load(f).items():
                    # waves run one after another: a later wave only replaces a failure
                    if company not in out or (not answered(out[company][1]) and answered(rep)):
                        out[company] = (js, rep)
        except (ValueError, OSError, TypeError):
            continue
    return out


def scan_all(companies, today, workers=10, debug=False, log=print):
    """Scan every company: Workday sites WORKDAY_WORKERS at a time (they rate-limit per IP address),
    everything else `workers` at a time, both groups side by side. Returns {name: (jobs, report)}."""
    results = {}

    def done(fut, c):
        try:
            js, rep, _ = fut.result()
        except Exception as e:  # noqa: BLE001
            js, rep = [], {"company": c["name"], "status": "error", "errors": [str(e)[:200]]}
        results[c["name"]] = (js, rep)
        log(f"{rep['company'][:28]:28} {rep['status']:11} fetched={rep.get('fetched', 0):4} "
            f"matched={rep.get('matched', 0):3} {'; '.join(rep.get('errors', []))[:120]}")

    Http.polite_deadline(WORKDAY_BUDGET)
    with ThreadPoolExecutor(max_workers=workers) as ex, ThreadPoolExecutor(max_workers=WORKDAY_WORKERS) as wx:
        futs = {(wx if is_workday(c) else ex).submit(scan_company, c, today, debug): c for c in companies}
        for fut in as_completed(futs):
            done(fut, futs[fut])
    Http.polite_deadline(None)
    return results


def retry_failed(companies, results, today, debug=False, log=print, wait=RETRY_WAIT, budget=RETRY_BUDGET):
    """Second try, one site at a time, for the sites that failed (most often a 429 from Workday),
    after a pause that lets the rate limit reset. At most `budget` seconds in all. A site that
    answers now replaces its failure."""
    failed = [c for c in companies if results.get(c["name"], ([], {}))[1].get("status") == "error"]
    if not failed:
        return []
    log(f"second try for {len(failed)} failed sites in {wait} s: " + ", ".join(c["name"] for c in failed))
    time.sleep(wait)
    end = time.time() + budget
    Http.polite_deadline(budget)
    recovered = []
    for c in failed:
        if time.time() > end:
            log(f"second try stopped: {budget // 60} min used")
            break
        try:
            js, rep, _ = scan_company(c, today, debug)
        except Exception:  # noqa: BLE001
            continue
        if rep["status"] != "error":
            rep["notes"].append("answered on the second try")
            results[c["name"]] = (js, rep)
            recovered.append(c["name"])
        log(f"{rep['company'][:28]:28} {rep['status']:11} (second try) fetched={rep.get('fetched', 0):4} "
            f"{'; '.join(rep.get('errors', []))[:120]}")
    Http.polite_deadline(None)
    return recovered


def carry_forward(reports, prev_jobs, history, today, now, log=print):
    """Sites that failed today keep the roles of their last successful scan, if that scan is at most
    CARRY_HOURS old (history.json logs successful scans only). Each carried role gets carried_from.
    Returns {company: [jobs]}."""
    cutoff = (now - timedelta(hours=CARRY_HOURS)).isoformat(timespec="seconds")
    carried = {}
    for rep in reports:
        name = rep["company"]
        if rep.get("status") != "error":
            continue
        last = (history.get(name) or [[""]])[-1][0]
        if not last or last < cutoff:
            continue
        keep = []
        for j in prev_jobs:
            if j.get("company") != name or j.get("source") == "linkedin":
                continue
            j = {k: v for k, v in j.items() if k not in ("fresh", "new", "first_seen")}
            if j.get("posted"):
                j["days_ago"] = (today - datetime.fromisoformat(j["posted"]).date()).days
                if not is_recent(datetime.fromisoformat(j["posted"]).date(), today):
                    continue
            j["carried_from"] = j.get("carried_from") or last
            keep.append(j)
        if keep:
            carried[name] = keep
            rep["carried"] = {"from": last, "roles": len(keep)}
            rep.setdefault("notes", []).append(f"site failed today; showing {len(keep)} roles from the scan at {last}")
            rep["matched"] = rep.get("matched", 0) + len(keep)
            log(f"{name}: site failed; keeping {len(keep)} roles from the scan at {last}")
    return carried


def date_of(j):
    return datetime.fromisoformat(j["posted"]).date()


def wd_key(src):
    return f"{src.get('host')}/{src.get('tenant')}/{src.get('site')}"


_wd_cache = None


def workday_cache(path=None):
    """data/workday_cache.json, loaded once per process: {"plans": {site: filter}, "details": {url: info}}
    (see scanner/adapters/workday.py). The scan and retry-failed update it; shard jobs only read it."""
    global _wd_cache
    if _wd_cache is None or path:
        got = load_json(path or WORKDAY_CACHE, {})
        _wd_cache = {"plans": got.get("plans") or {}, "details": got.get("details") or {}}
    return _wd_cache


def merge_workday_cache(reports, path=WORKDAY_CACHE, today=None, write=True):
    """Fold what each Workday scan learned (rep["_workday"], also present in shard files) into
    data/workday_cache.json, and drop it from the reports. Returns the merged cache."""
    cache = load_json(path, {})
    plans, details = cache.get("plans") or {}, cache.get("details") or {}
    for rep in reports:
        got = rep.pop("_workday", None) or {}
        plans.update(got.get("plans") or {})
        details.update(got.get("details") or {})
    cutoff = ((today or today_utc()) - timedelta(days=DETAILS_KEEP_DAYS)).isoformat()
    details = {u: d for u, d in details.items() if (d.get("at") or "") >= cutoff}
    out = {"plans": dict(sorted(plans.items())), "details": dict(sorted(details.items()))}
    if write:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=0, ensure_ascii=False)
    return out


def scan_company(c, today, debug=False):
    started = time.time()
    rep = {"company": c["name"], "platforms": [], "status": "ok", "fetched": 0,
           "title_matches": 0, "matched": 0, "errors": [], "notes": [],
           "careers_url": c.get("careers_url")}
    sources = c.get("sources") or []
    if not sources:
        rep["status"] = "not scanned"
        rep["notes"].append(c.get("note") or "no public job API found")
        return [], rep, []

    http = Http(max_requests=c.get("max_requests", 400), polite=is_workday(c))
    raw, ok_sources = [], 0
    for src in sources:
        if src.get("fallback") and raw:
            continue  # primary source worked; fallback not needed
        rep["platforms"].append(src["type"])
        s = dict(src)
        if src["type"] == "workday":
            wc = workday_cache()
            s["_cache"], s["_details"] = wc["plans"].get(wd_key(src)), wc["details"]
        try:
            got = ADAPTERS[src["type"]](s, http)
            raw.extend(got)
            ok_sources += 1
            if src["type"] == "workday":
                # which filter produced this count: history.json compares counts read the same way only
                f = src.get("facet") or (s.get("_plan") or {}).get("applied")
                if f is not None:
                    rep["filter_id"] = hashlib.sha1(json.dumps(f, sort_keys=True).encode()).hexdigest()[:8]
            if s.get("_plan") or s.get("_details_new"):
                learned = rep.setdefault("_workday", {"plans": {}, "details": {}})
                if s.get("_plan"):
                    learned["plans"][wd_key(src)] = s["_plan"]
                learned["details"].update(s.get("_details_new") or {})
            if s.get("_note"):
                rep["notes"].append(f"{src['type']}: {s['_note']}")
            if s.get("_capped"):  # paging stopped before the site's total: postings were never read
                rep.setdefault("capped", []).extend(f"{src['type']} {x}" for x in s["_capped"])
            if src.get("fallback"):
                rep["notes"].append(f"used fallback source {src['type']}")
        except Exception as e:  # noqa: BLE001
            rep["errors"].append(f"{src['type']}: {type(e).__name__}: {str(e)[:200]}")
            if debug:
                traceback.print_exc()
    rep["fetched"] = len(raw)

    source = "+".join(dict.fromkeys(rep["platforms"]))
    found, rep["title_matches"], rejects = apply_filters(c["name"], raw, today, source)
    # roles with no date: read datePosted from the posting page; drop it if that's too old
    if any(not j["posted"] for j in found):
        if dates.fill_missing(found, http, today):
            for j in [j for j in found if j["posted"] and not is_recent(date_of(j), today)]:
                found.remove(j)
                rejects.append({**reject(c["name"], {"title": j["title"], "locations": [j["location"]], "url": j["url"]},
                                         f"older than {RECENCY_DAYS} days", source, j["location_tags"]),
                                "posted": j["posted"]})
            for j in found:
                if j.get("date_source"):
                    j.pop("date_note", None)
    kept = [j for j in found if not j["flags"]]
    uncertain = [j for j in found if j["flags"]]

    rep["matched"] = len(kept) + len(uncertain)
    rep["rejected_examples"] = [example(x) for x in rejects if x["reason"] != "title not a data-engineering role"][:8]
    rep["_rejected"] = rejects  # all of them go to data/rejected.json (popped before the report is written)
    if rep["errors"]:
        rep["status"] = "error" if not ok_sources else "partial"
    rep["requests"] = http.count
    rep["secs"] = round(time.time() - started, 1)
    return kept + uncertain, rep, uncertain


def title_key(title):
    """Comparable title: words sorted, abbreviations expanded, cities and bare numbers dropped
    ("Senior Data Engineer-4" == "Senior Data Engineer"; levels such as II vs III still differ)."""
    from .descriptions import title_words
    return tuple(w for w in title_words(title) if not w.isdigit())


def crosscheck(name, cards, site_jobs, site_drops, today):
    """LinkedIn roles for a company whose careers site was scanned today.

    A LinkedIn role that passes the filters is already covered when the careers site gave a role
    with the same title in an overlapping location (Pune / Mumbai / Navi Mumbai / Remote). If the
    careers site gave that role but dropped it (for example older than the window by its exact
    date), the careers site wins and the LinkedIn copy is logged, not added. Anything else is a
    role the careers-site scan missed: returned with crosscheck=True.
    """
    js, _, rej = apply_filters(name, cards, today, "linkedin")
    seen = [(title_key(j["title"]), set(j["location_tags"]), None) for j in site_jobs] + \
           [(title_key(x["title"]), set(x.get("tags") or []), x["reason"]) for x in site_drops
            if x["reason"] != "title not a data-engineering role"]
    added = []
    for j in js:
        k, tags = title_key(j["title"]), set(j["location_tags"])
        same = [why for key, t, why in seen if key == k and ((t & tags) if tags else t)]
        if same:
            if all(same):  # only dropped copies on the careers site
                rej.append({**reject(name, {"title": j["title"], "locations": [j["location"]], "url": j["url"]},
                                     f"on LinkedIn, but the careers site dropped it ({same[0]})", "linkedin",
                                     j["location_tags"]), "posted": j["posted"]})
            continue
        j["crosscheck"] = True
        added.append(j)
    return added, rej


def fill_dates_from_linkedin(site_jobs, cards, today, jobs, rejected):
    """Careers-site roles still without a date take LinkedIn's date for the same title and city."""
    for j in [j for j in site_jobs if not j.get("posted")]:
        for card in cards or []:
            tags, _ = location_tags(card.get("locations"), card.get("remote"), card.get("country"))
            d = parse_posted(card.get("posted"), today)
            if d and title_key(card.get("title")) == title_key(j["title"]) and set(tags) & set(j["location_tags"]):
                j["posted"], j["days_ago"], j["date_source"] = d.isoformat(), (today - d).days, "LinkedIn"
                j.pop("date_note", None)
                if not is_recent(d, today):
                    jobs.remove(j)
                    rejected.append({**reject(j["company"], {"title": j["title"], "locations": [j["location"]],
                                                             "url": j["url"]}, f"older than {RECENCY_DAYS} days",
                                              j["source"], j["location_tags"]), "posted": j["posted"]})
                break


def history_entry(stamp, n, rep):
    """One history.json entry: [when, postings read] plus, for Workday, the id of the filter used."""
    return [stamp, n] + ([rep["filter_id"]] if rep.get("filter_id") else [])


def history_counts(entries, filter_id=None):
    """Past counts comparable with today's: with a filter id, only counts read with that same filter
    (a site newly narrowed to Pune/Mumbai reads far fewer postings, which is not a drop)."""
    return [e[1] for e in entries if not filter_id or (len(e) > 2 and e[2] == filter_id)]


def scanner_alerts(reports, history, stamp):
    """Flag companies whose scan looks broken: postings far below their recent average, or
    paging that stopped before the site's total. Also appends this scan's counts to history."""
    alerts = []
    for r in reports:
        name = r["company"]
        if r.get("status") == "not scanned":
            continue
        past = history_counts(history.get(name, []), r.get("filter_id"))[-7:]
        n = r.get("fetched", 0)
        if r.get("status") == "error":
            # already shown as "couldn't be reached"; flag it once it keeps failing
            if r.get("fail_streak", 0) >= FAIL_ALERT:
                kept = (r.get("carried") or {}).get("roles")
                alerts.append({"company": name, "why": f"site failed {r['fail_streak']} scans in a row; " + (
                    f"showing {kept} roles last verified {r['carried']['from'][:10]}" if kept else "no roles kept")})
        elif len(past) >= 3:
            avg = sum(past) / len(past)
            if avg >= DROP_MIN_AVG and n < DROP_SHARE * avg:
                alerts.append({"company": name, "why": f"read {n} postings, usually about {round(avg)}"})
        if r.get("capped"):
            alerts.append({"company": name, "why": "stopped paging early: " + "; ".join(r["capped"])[:150]})
        if r.get("status") != "error":
            history[name] = (history.get(name, []) + [history_entry(stamp, n, r)])[-HISTORY_KEEP:]
    for a in alerts:
        next(r for r in reports if r["company"] == a["company"]).setdefault("alerts", []).append(a["why"])
    return alerts


def blind_spots(companies, reports, history, cache, now, hours=BLIND_HOURS):
    """Companies nothing has been read for in `hours`: no successful careers-site read (history.json logs
    successful scans and retries) and no LinkedIn check (linkedin_cache.json). A site that failed today
    but answered within `hours` is not a blind spot: its roles are carried forward, and retry-failed
    keeps trying it. Companies deliberately left out of both (no feed and skip_linkedin) are skipped."""
    cutoff = (now - timedelta(hours=hours)).isoformat(timespec="seconds")
    rep_by = {r["company"]: r for r in reports}
    out = []
    for c in companies:
        name = c["name"]
        rep = rep_by.get(name) or {}
        status = rep.get("status")
        if status in ("ok", "partial") or (not c.get("sources") and c.get("skip_linkedin")):
            continue
        site = (history.get(name) or [[""]])[-1][0] if c.get("sources") else ""
        li = "" if c.get("skip_linkedin") else ((cache.get(name) or {}).get("checked_at") or "")
        if site >= cutoff or li >= cutoff:
            continue
        parts = []
        if c.get("sources"):
            parts.append(f"careers site failing, last read {site[:10] if site else 'never'}")
        else:
            parts.append("no careers feed")
        parts.append("LinkedIn " + (f"last checked {li[:10]}" if li else "not checked" if not c.get("skip_linkedin")
                                    else "not used"))
        out.append({"company": name, "why": "; ".join(parts)})
    return out


def recheck_multi_locations(jobs, descriptions, rejected):
    """A role whose careers site only says "Multiple Locations" is checked against the locations on its
    posting page (from data/descriptions.json, once its description has been fetched): it gets the real
    city tags, or is dropped when none of its locations is Pune, Mumbai, Navi Mumbai or remote India."""
    out = []
    for j in jobs:
        if "multiple locations - check" not in (j.get("flags") or []):
            out.append(j)
            continue
        d = descriptions.get(j.get("url")) or {}
        locs = posting_locations(d.get("text")) if d.get("status") == "ok" else []
        if not locs:
            out.append(j)
            continue
        tags, _ = location_tags(locs)
        if not tags:
            rejected.append(reject(j["company"], {"title": j["title"], "locations": locs, "url": j.get("url"),
                                                  "posted": j.get("posted")},
                                   "posting page lists no Pune, Mumbai or remote India location", j.get("source")))
            continue
        j["location_tags"] = [t for t in ("Pune", "Mumbai", "Navi Mumbai", "Remote") if t in tags]
        j["location"] = "; ".join(locs)[:120]
        j["flags"] = [f for f in j["flags"] if f != "multiple locations - check"]
        out.append(j)
    return out


def write_csv(jobs, path):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["company", "title", "location", "location_tags", "posted", "days_ago",
                    "new", "flags", "url", "via"])
        for j in jobs:
            w.writerow([j["company"], j["title"], j["location"], "|".join(j["location_tags"]),
                        j["posted"] or "", "" if j["days_ago"] is None else j["days_ago"],
                        "Y" if j["new"] else "", "; ".join(j["flags"]), j["url"],
                        "LinkedIn (missed by careers site)" if j.get("crosscheck") else
                        "LinkedIn" if j["source"] == "linkedin" else "careers site"])


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def job_key(j):
    return f"{norm(j['company'])}|{norm(j['title'])}|{j.get('url') or ''}"


def dedupe(jobs):
    """Drop repeats of one posting (reached through two search terms or two sources). Two openings
    with the same title and city but different posting dates are different jobs and both stay."""
    out, seen = [], set()
    for j in jobs:
        k = (norm(j["company"]), norm(j["title"]), tuple(j["location_tags"]), norm(j["location"]),
             j.get("posted") or j.get("url"))
        if k in seen:
            continue
        seen.add(k)
        out.append(j)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="comma-separated company names")
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--debug", action="store_true")
    ap.add_argument("--no-write", action="store_true")
    ap.add_argument("--no-linkedin", action="store_true", help="skip the LinkedIn fallback")
    ap.add_argument("--shard", help="I/N: scan only this share of the Workday companies and save them to --shard-out "
                                    "(run as parallel jobs, each on its own runner IP)")
    ap.add_argument("--shard-out", default="shards/shard.json")
    ap.add_argument("--skip-answered", help="folder of earlier shard files: companies they already got an answer for are not scanned again")
    ap.add_argument("--preloaded", help="folder of shard-*.json files from the shard jobs; those companies are not scanned again")
    args = ap.parse_args()

    today = today_utc()
    companies = load_companies()
    if args.only:
        wanted = {norm(x) for x in args.only.split(",")}
        companies = [c for c in companies if norm(c["name"]) in wanted]

    log = lambda m: print(m, flush=True)  # noqa: E731
    if args.shard:
        i, n = (int(x) for x in args.shard.split("/"))
        answered = {k for k, (_, rep) in load_shards(args.skip_answered).items() if rep.get("status") != "error"}
        mine = shard_companies([c for c in companies if c["name"] not in answered], i, n)
        log(f"shard {i}/{n}: {len(mine)} Workday companies: " + ", ".join(c["name"] for c in mine))
        results = scan_all(mine, today, args.workers, args.debug, log)  # no second try: the next wave runs on a new IP
        save_shard(args.shard_out, mine, results)
        log(f"shard {i}/{n}: {sum(1 for r in results.values() if r[1]['status'] != 'error')} of {len(mine)} answered")
        return
    pre = {k: v for k, v in load_shards(args.preloaded).items() if k in {c['name'] for c in companies}}
    todo = [c for c in companies if c["name"] not in pre]
    if pre:
        log(f"{len(pre)} Workday companies came from the shard jobs; scanning the other {len(todo)} here")
    results = scan_all(todo, today, args.workers, args.debug, log)
    retry_failed(todo, results, today, args.debug, log)
    results.update(pre)
    jobs, reports = [], []
    for c in companies:
        js, rep = results[c["name"]]
        jobs.extend(js)
        reports.append(rep)
    workday_requests = sum(r.get("requests", 0) for r in reports if "workday" in (r.get("platforms") or []))
    merge_workday_cache(reports, today=today, write=not args.no_write)

    carried = {}
    if not args.only:
        # how many scans in a row each site has failed (0 = answered today)
        old = {r["company"]: r.get("fail_streak", 1 if r.get("status") == "error" else 0)
               for r in load_json(os.path.join(DATA, "scan_report.json"), {}).get("companies") or []}
        for rep in reports:
            rep["fail_streak"] = old.get(rep["company"], 0) + 1 if rep.get("status") == "error" else 0
        prev = load_json(os.path.join(DATA, "jobs.json"), {}).get("jobs") or []
        carried = carry_forward(reports, prev, load_json(os.path.join(DATA, "history.json"), {}),
                                today, datetime.now(timezone.utc), log)
        for js in carried.values():
            jobs.extend(js)

    rejected = []
    for rep in reports:
        rejected.extend(rep.pop("_rejected", None) or [])

    # LinkedIn: (1) the only source for companies whose own site gave us nothing today;
    # (2) a cross-check for every other company: roles LinkedIn has that the careers site
    # didn't give us are added with crosscheck=true ("missed by careers site" on the board)
    linkedin_note, crosscheck_note = "skipped", "skipped"
    if not args.no_linkedin:
        now = datetime.now(timezone.utc)
        cache_path = os.path.join(DATA, "linkedin_cache.json")
        by_name = {c["name"]: c for c in companies}
        rep_by = {r["company"]: r for r in reports}
        targets = [by_name[r["company"]] for r in reports
                   if r["company"] in by_name and not by_name[r["company"]].get("skip_linkedin")
                   and linkedin.needs_linkedin(r)]
        keep = [c["name"] for c in load_companies()]
        found, when = {}, {}
        if targets:
            li_http = Http(max_requests=len(targets) * linkedin.PAGES * 3 + 10)
            found, when, linkedin_note = linkedin.run_fallback(targets, li_http, cache_path, now, keep=keep)
        cache = linkedin.load_cache(cache_path)
        remote, remote_at = linkedin.remote_jobs(cache, now)
        for c in targets:
            name = c["name"]
            cards = linkedin.add_unique(found.get(name), remote.get(name))
            if name not in when and not remote.get(name):
                continue
            rep = rep_by[name]
            if name in carried:  # roles kept from the last good scan: LinkedIn adds only what they lack
                js, rej = crosscheck(name, cards, carried[name], [], today)
            else:
                js, tm, rej = apply_filters(name, cards, today, "linkedin")
            rep["linkedin"] = {"checked_at": when.get(name) or remote_at, "fetched": len(cards),
                               "matched": len(js), "rejected_examples": [example(x) for x in rej][:5]}
            rep["matched"] = rep.get("matched", 0) + len(js)
            rejected.extend(rej)
            jobs.extend(js)
        print(f"LinkedIn: {linkedin_note}; {sum(1 for j in jobs if j['source'] == 'linkedin')} roles", flush=True)

        fallback = {c["name"] for c in targets}
        site_jobs = {}
        for j in jobs:
            if j["source"] != "linkedin":
                site_jobs.setdefault(j["company"], []).append(j)
        site_drops = {}
        for x in rejected:
            if x["source"] != "linkedin":
                site_drops.setdefault(x["company"], []).append(x)
        checked, added = 0, []
        for c in companies:
            name = c["name"]
            if name in fallback or c.get("skip_linkedin") or c.get("skip_crosscheck"):
                continue
            own = linkedin.fresh_entry(cache, name, now)
            cards = linkedin.add_unique((own or {}).get("jobs"), remote.get(name))
            if own:
                checked += 1
            # a role with no date on the careers site: use LinkedIn's date for the same title
            fill_dates_from_linkedin(site_jobs.get(name, []), cards, today, jobs, rejected)
            if not own and not remote.get(name):
                continue
            new, rej = crosscheck(name, cards, site_jobs.get(name, []), site_drops.get(name, []), today)
            rejected.extend(rej)
            jobs.extend(new)
            added.extend(new)
            rep_by[name]["linkedin_crosscheck"] = {
                "checked_at": (own or {}).get("checked_at") or remote_at, "fetched": len(cards),
                "missed_by_site": len(new)}
            rep_by[name]["matched"] = rep_by[name].get("matched", 0) + len(new)
        crosscheck_note = (f"{checked} of {len(companies) - len(fallback)} scanned companies cross-checked on "
                           f"LinkedIn in the last {linkedin.CACHE_DAYS} days; {len(added)} roles the careers sites missed")
        print(f"LinkedIn cross-check: {crosscheck_note}", flush=True)

    jobs = dedupe(jobs)
    jobs = recheck_multi_locations(jobs, load_json(os.path.join(DATA, "descriptions.json"), {}), rejected)

    # first-seen tracking -> NEW badge
    seen_path = os.path.join(DATA, "seen.json")
    try:
        with open(seen_path, encoding="utf-8") as f:
            seen = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        seen = {}
    # roles found by the very first scan are the baseline, not "new"
    baseline = seen.pop("_baseline", None) or (min(seen.values()) if seen else today.isoformat())
    had_history = bool(seen)
    for j in jobs:
        k = job_key(j)
        j["fresh"] = had_history and k not in seen  # first appeared in this run (never on the first-ever run)
        seen.setdefault(k, today.isoformat())
        j["first_seen"] = seen[k]
        j["new"] = seen[k] != baseline and (today - datetime.fromisoformat(seen[k]).date()).days < NEW_DAYS
    cutoff = (today - timedelta(days=120)).isoformat()
    live = {job_key(j) for j in jobs}
    seen = {k: v for k, v in seen.items() if k in live or v >= cutoff}
    seen["_baseline"] = baseline

    jobs.sort(key=lambda j: (j["company"], j["days_ago"] if j["days_ago"] is not None else 999, j["title"]))
    reports.sort(key=lambda r: r["company"])
    generated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    history_path = os.path.join(DATA, "history.json")
    history = load_json(history_path, {})
    alerts = scanner_alerts(reports, history, generated_at) if not args.only else []
    blind = blind_spots(companies, reports, history, linkedin.load_cache(os.path.join(DATA, "linkedin_cache.json")),
                        datetime.now(timezone.utc)) if not args.only else []
    meta = {
        "generated_at": generated_at,
        "date": today.isoformat(), "recency_days": RECENCY_DAYS,
        "companies_total": len(reports),
        "companies_scanned_ok": sum(1 for r in reports if r["status"] in ("ok", "partial")),
        "companies_failed": sorted(r["company"] for r in reports if r["status"] == "error"),
        "companies_not_scanned": sorted(r["company"] for r in reports if r["status"] == "not scanned"),
        "companies_carried": sorted(r["company"] for r in reports if r.get("carried")),
        "jobs": len(jobs), "companies_with_jobs": len({j["company"] for j in jobs}),
        "uncertain": sum(1 for j in jobs if j["flags"]),
        "fresh": sum(1 for j in jobs if j.get("fresh")),
        "linkedin": linkedin_note,
        "companies_checked_on_linkedin": sorted(r["company"] for r in reports if "linkedin" in r),
        "linkedin_crosscheck": crosscheck_note,
        "missed_by_site": sum(1 for j in jobs if j.get("crosscheck")),
        "scanner_alerts": alerts,
        "blind_spots": blind,
        "workday_requests": workday_requests,
        "rejected": len(rejected),
    }
    if args.no_write:
        print(json.dumps(meta, indent=1))
        return

    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, "jobs.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "jobs": jobs}, f, indent=1, ensure_ascii=False)
    with open(os.path.join(DATA, "scan_report.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": meta, "companies": reports}, f, indent=1, ensure_ascii=False)
    with open(seen_path, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(seen.items())), f, indent=0, ensure_ascii=False)
    # every role with a data title that was dropped, and why (so a missing role can be explained)
    rejected.sort(key=lambda x: (x["company"], x["reason"], x["title"]))
    with open(os.path.join(DATA, "rejected.json"), "w", encoding="utf-8") as f:
        json.dump({"meta": {"generated_at": generated_at, "date": today.isoformat(),
                            "recency_days": RECENCY_DAYS, "count": len(rejected)},
                   "rejected": rejected}, f, indent=0, ensure_ascii=False)
    if not args.only:
        with open(history_path, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(history.items())), f, separators=(",", ":"), ensure_ascii=False)
    write_csv(jobs, os.path.join(DATA, "jobs.csv"))
    print(json.dumps(meta, indent=1))


if __name__ == "__main__":
    main()
