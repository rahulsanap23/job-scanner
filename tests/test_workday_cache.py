"""Fewer Workday requests (cached filter, Pune/Mumbai narrowing, cached posting details), the
blind-spot check, and retry-failed logging recovered sites."""
import json
from datetime import date, datetime, timedelta, timezone

from scanner import retry_failed as rf
from scanner import run
from scanner.adapters import workday

TODAY = datetime.now(timezone.utc).date()
SRC = {"host": "x.wd1.myworkdayjobs.com", "tenant": "x", "site": "ext"}
COUNTRY = {"locationCountry": [workday.INDIA_ID]}


class Site:
    """A Workday site: `india` India postings (two data roles), of which `local` are in Pune/Mumbai.
    It offers a country filter and a city filter (locations) with Pune, Mumbai, Bengaluru and Remote-India."""

    def __init__(self, india, local=0):
        self.calls, self.gets = [], []
        self.posts = []
        for i in range(india):
            city = "Pune, India" if i < local else "Bengaluru, India"
            title = "Data Engineer" if i in (1, india - 1) else f"Accountant {i}"
            self.posts.append({"title": title, "externalPath": f"/job/{i}", "locationsText": city,
                               "postedOn": "Posted Today"})

    def post_json(self, url, payload):
        self.calls.append(payload)
        f = payload["appliedFacets"]
        if not f and payload["limit"] == 1:
            return {"facets": [
                {"facetParameter": "locationCountry", "values": [{"id": workday.INDIA_ID, "descriptor": "India"}]},
                {"facetParameter": "locations", "values": [
                    {"id": "pune", "descriptor": "Pune, India"}, {"id": "mum", "descriptor": "Mumbai, India"},
                    {"id": "blr", "descriptor": "Bengaluru, India"}, {"id": "rem", "descriptor": "Remote - India"}]}]}
        hits = self.posts
        if f.get("locations"):
            hits = [p for p in hits if p["locationsText"].startswith(("Pune", "Mumbai"))]
        if payload["searchText"]:
            hits = [p for p in hits if payload["searchText"] in p["title"].lower()]
        o = payload["offset"]
        return {"total": len(hits), "jobPostings": hits[o:o + payload["limit"]]}

    def get_json(self, url):
        self.gets.append(url)
        return {"jobPostingInfo": {"location": "Pune, India", "additionalLocations": ["Mumbai, India"],
                                   "startDate": "2026-11-02"}}


def probes(site):
    return [c for c in site.calls if not c["appliedFacets"] and c["limit"] == 1]


def test_first_scan_works_out_the_filter_and_hands_it_back():
    site, src = Site(60), dict(SRC)
    workday.scan(src, site)
    assert len(probes(site)) == 1
    plan = src["_plan"]
    assert plan["applied"] == COUNTRY and plan["mode"] == "all" and plan["checked"] == TODAY.isoformat()


def test_cached_filter_skips_the_probe_request():
    site = Site(60)
    src = dict(SRC, _cache={"applied": COUNTRY, "how": "locationCountry=India", "mode": "all", "max": 150,
                            "checked": TODAY.isoformat()})
    jobs = workday.scan(src, site)
    assert probes(site) == [] and len(site.calls) == 3  # 60 postings = 3 pages, nothing else
    assert sum(j["title"] == "Data Engineer" for j in jobs) == 2
    assert "(cached filter)" in src["_note"] and "read all 60 India postings" in src["_note"]


def test_an_old_cached_filter_is_worked_out_again():
    site = Site(10)
    old = (TODAY - timedelta(days=workday.FACET_DAYS)).isoformat()
    src = dict(SRC, _cache={"applied": COUNTRY, "how": "x", "mode": "all", "max": 150, "checked": old})
    workday.scan(src, site)
    assert len(probes(site)) == 1 and src["_plan"]["checked"] == TODAY.isoformat()


def test_a_cached_filter_that_finds_nothing_is_worked_out_again():
    site = Site(10)
    src = dict(SRC, _cache={"applied": {"locationCountry": ["gone"]}, "how": "x", "mode": "all", "max": 150,
                            "checked": TODAY.isoformat()})

    real = site.post_json

    def post_json(url, payload):
        if payload["appliedFacets"] == {"locationCountry": ["gone"]}:
            site.calls.append(payload)
            return {"total": 0, "jobPostings": []}
        return real(url, payload)

    site.post_json = post_json
    jobs = workday.scan(src, site)
    assert len(probes(site)) == 1 and len(jobs) == 10 and src["_plan"]["applied"] == COUNTRY


def test_long_india_list_is_narrowed_to_pune_and_mumbai_and_read_once():
    site, src = Site(workday.FULL_LIST_MAX + 200, local=50), dict(SRC)
    jobs = workday.scan(src, site)
    assert all(not c["searchText"] for c in site.calls)  # no per-term searches
    plan = src["_plan"]
    assert plan["mode"] == "all" and set(plan["applied"]["locations"]) == {"pune", "mum", "rem"}
    assert len(jobs) == 50 and [j["title"] for j in jobs].count("Data Engineer") == 1
    # 1 probe + 1 India page (to see it's long) + 3 pages of the 50 local postings
    assert len(site.calls) == 1 + 1 + 3


def test_long_local_list_still_uses_terms_but_inside_the_city_filter():
    site, src = Site(workday.FULL_LIST_MAX + workday.LOCAL_MAX + 50, local=workday.LOCAL_MAX + 10), dict(SRC)
    workday.scan(src, site, terms=["data"])
    assert src["_plan"]["mode"] == "terms" and site.calls[-1]["searchText"] == "data"
    assert "locations" in site.calls[-1]["appliedFacets"]


def test_local_filter_needs_a_real_pune_or_mumbai_value():
    facets = [{"facetParameter": "locationCountry", "values": [{"id": "in", "descriptor": "India"}]},
              {"facetParameter": "locations", "values": [{"id": "b", "descriptor": "Bengaluru, India"},
                                                         {"id": "r", "descriptor": "Remote - India"}]}]
    assert workday.local_facets(facets) == ({}, "")
    facets[1]["values"].append({"id": "p", "descriptor": "Pune - Hinjewadi"})
    applied, how = workday.local_facets(facets)
    assert applied == {"locations": ["r", "p"]} and "Pune" in how


def test_posting_details_are_opened_once_then_cached():
    site = Site(3, local=3)  # Pune roles: only those (data titles, vague date) are opened
    for p in site.posts:
        p["postedOn"] = "Posted 30+ Days Ago"
    src = dict(SRC, _details={})
    jobs = workday.scan(src, site)
    opened = len(site.gets)
    assert opened == 2 and len(src["_details_new"]) == 2  # the two data roles only
    de = [j for j in jobs if j["title"] == "Data Engineer"]
    assert all(j["posted"] == "2026-11-02" for j in de)

    site2 = Site(3, local=3)
    for p in site2.posts:
        p["postedOn"] = "Posted 30+ Days Ago"
    src2 = dict(SRC, _details=src["_details_new"], _cache=src["_plan"])
    jobs2 = workday.scan(src2, site2)
    assert site2.gets == [] and "_details_new" not in src2
    assert [j["posted"] for j in jobs2 if j["title"] == "Data Engineer"] == ["2026-11-02", "2026-11-02"]


def test_multi_location_posting_gets_its_cities_from_the_cache():
    site = Site(2)
    site.posts[1]["locationsText"] = "3 Locations"
    url = f"https://{SRC['host']}/en-US/{SRC['site']}/job/1"
    src = dict(SRC, _details={url: {"locations": ["Pune, India", "Chennai, India"], "posted": "2026-11-20",
                                    "remote": None, "at": TODAY.isoformat()}})
    jobs = workday.scan(src, site)
    j = next(j for j in jobs if j["url"] == url)
    assert j["locations"] == ["Pune, India", "Chennai, India"] and site.gets == []


def test_config_facet_is_used_as_is_and_not_cached():
    site = Site(5)
    src = dict(SRC, facet=COUNTRY)
    workday.scan(src, site)
    assert probes(site) == [] and "_plan" not in src and "facet set in config" in src["_note"]


def test_no_india_filter_names_the_location_filters_it_saw():
    facets = [{"facetParameter": "locationRegion", "values": [{"id": "a", "descriptor": "Americas"}]},
              {"facetParameter": "timeType", "values": [{"id": "f", "descriptor": "Full time"}]}]
    assert workday.location_params(facets) == "locationRegion (1 values)"


def test_scan_company_passes_the_cache_in_and_collects_what_was_learned(monkeypatch, tmp_path):
    cache_file = tmp_path / "wc.json"
    key = "x.wd1.myworkdayjobs.com/x/ext"
    cache_file.write_text(json.dumps({"plans": {key: {"applied": COUNTRY, "how": "c", "mode": "all", "max": 150,
                                                      "checked": TODAY.isoformat()}}, "details": {}}))
    run.workday_cache(str(cache_file))
    seen = {}

    def fake(src, http):
        seen["cache"] = src.get("_cache")
        src["_plan"] = {"applied": COUNTRY, "how": "c", "mode": "all", "max": 150, "checked": "2026-12-10"}
        src["_details_new"] = {"https://u": {"posted": "2026-12-01", "at": "2026-12-10"}}
        return []

    monkeypatch.setitem(run.ADAPTERS, "workday", fake)
    c = {"name": "X", "sources": [dict(SRC, type="workday")]}
    _, rep, _ = run.scan_company(c, TODAY)
    assert seen["cache"]["how"] == "c"
    assert rep["_workday"]["plans"][key]["checked"] == "2026-12-10" and "https://u" in rep["_workday"]["details"]
    out = run.merge_workday_cache([rep], str(cache_file), today=date(2026, 12, 10))
    assert "_workday" not in rep and out["plans"][key]["checked"] == "2026-12-10"
    assert json.loads(cache_file.read_text())["details"]["https://u"]["posted"] == "2026-12-01"
    run.workday_cache(str(tmp_path / "missing.json"))  # leave an empty cache for other tests


def test_merge_drops_very_old_details(tmp_path):
    f = tmp_path / "wc.json"
    f.write_text(json.dumps({"plans": {}, "details": {"old": {"at": "2025-01-01"}, "new": {"at": "2026-12-01"}}}))
    out = run.merge_workday_cache([], str(f), today=date(2026, 12, 10))
    assert set(out["details"]) == {"new"}


NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


def iso(hours_ago):
    return (NOW - timedelta(hours=hours_ago)).isoformat(timespec="seconds")


def test_blind_spots_only_when_neither_site_nor_linkedin_was_read():
    companies = [{"name": "Fine", "sources": [{"type": "workday"}]},
                 {"name": "FailedRecently", "sources": [{"type": "workday"}]},
                 {"name": "FailedLong", "sources": [{"type": "workday"}]},
                 {"name": "FailedLongButLinkedIn", "sources": [{"type": "workday"}]},
                 {"name": "LinkedInOnlyStale", "sources": []},
                 {"name": "LinkedInOnlyFresh", "sources": []},
                 {"name": "Ignored", "sources": [], "skip_linkedin": True}]
    reports = [{"company": "Fine", "status": "ok"}, {"company": "FailedRecently", "status": "error"},
               {"company": "FailedLong", "status": "error"}, {"company": "FailedLongButLinkedIn", "status": "error"},
               {"company": "LinkedInOnlyStale", "status": "not scanned"},
               {"company": "LinkedInOnlyFresh", "status": "not scanned"}, {"company": "Ignored", "status": "not scanned"}]
    history = {"FailedRecently": [[iso(20), 5]], "FailedLong": [[iso(60), 5]], "FailedLongButLinkedIn": [[iso(60), 5]]}
    cache = {"FailedLongButLinkedIn": {"checked_at": iso(3)}, "LinkedInOnlyStale": {"checked_at": iso(50)},
             "LinkedInOnlyFresh": {"checked_at": iso(10)}}
    got = run.blind_spots(companies, reports, history, cache, NOW)
    assert [b["company"] for b in got] == ["FailedLong", "LinkedInOnlyStale"]
    assert got[0]["why"] == f"careers site failing, last read {iso(60)[:10]}; LinkedIn not checked"
    assert got[1]["why"] == f"no careers feed; LinkedIn last checked {iso(50)[:10]}"


def test_retry_logs_a_recovered_site_as_a_successful_read():
    history = {"A": [["2026-12-08T00:00:00+00:00", 3]]}
    results = {"A": ([], {"company": "A", "status": "ok", "fetched": 7}),
               "B": ([], {"company": "B", "status": "error"})}
    rf.log_history(history, results, ["A"], "2026-12-10T10:00:00+00:00")
    assert history["A"][-1] == ["2026-12-10T10:00:00+00:00", 7] and "B" not in history


def test_retry_update_meta_replaces_blind_spots():
    meta = {"blind_spots": [{"company": "A", "why": "x"}]}
    rf.update_meta(meta, [], [{"company": "A", "status": "ok"}], ["A"], "s", blind=[])
    assert meta["blind_spots"] == []


def test_a_narrowed_site_is_not_flagged_as_a_drop():
    old = [[f"2026-12-0{i}T00:00:00+00:00", 600] for i in range(1, 6)]
    history = {"Citi": list(old)}
    reports = [{"company": "Citi", "status": "ok", "fetched": 60, "filter_id": "pm"}]
    assert run.scanner_alerts(reports, history, "2026-12-10T00:00:00+00:00") == []
    assert history["Citi"][-1] == ["2026-12-10T00:00:00+00:00", 60, "pm"]
    # once three counts with the new filter exist, a real drop is flagged again
    history["Citi"] += [["a", 60, "pm"], ["b", 60, "pm"]]
    reports = [{"company": "Citi", "status": "ok", "fetched": 10, "filter_id": "pm"}]
    alerts = run.scanner_alerts(reports, history, "c")
    assert alerts and "usually about 60" in alerts[0]["why"]


def test_sites_without_a_filter_id_compare_all_counts_as_before():
    history = {"G": [["a", 100], ["b", 100], ["c", 100]]}
    reports = [{"company": "G", "status": "ok", "fetched": 10}]
    assert run.scanner_alerts(reports, history, "d")[0]["why"] == "read 10 postings, usually about 100"
    assert history["G"][-1] == ["d", 10]


def test_scan_company_records_which_filter_was_used(monkeypatch):
    def fake(src, http):
        src["_plan"] = {"applied": COUNTRY, "how": "c", "mode": "all", "max": 150, "checked": "2026-12-10"}
        return []

    monkeypatch.setitem(run.ADAPTERS, "workday", fake)
    _, rep, _ = run.scan_company({"name": "X", "sources": [dict(SRC, type="workday")]}, TODAY)
    _, rep2, _ = run.scan_company({"name": "X", "sources": [dict(SRC, type="workday")]}, TODAY)
    assert rep["filter_id"] and rep["filter_id"] == rep2["filter_id"]


def test_a_terms_plan_from_an_older_version_is_worked_out_again():
    site = Site(10)
    old = {"applied": COUNTRY, "how": "x", "mode": "terms", "max": 300, "checked": TODAY.isoformat()}
    src = dict(SRC, _cache=old)
    workday.scan(src, site)
    assert len(probes(site)) == 1 and src["_plan"]["v"] == workday.PLAN_VERSION and src["_plan"]["mode"] == "all"
    site2 = Site(10)
    workday.scan(dict(SRC, _cache=src["_plan"]), site2)
    assert probes(site2) == []  # a current plan is used as is


def test_long_list_without_a_city_filter_says_which_filters_it_saw():
    site = Site(workday.FULL_LIST_MAX + 10)
    real = site.post_json

    def post_json(url, payload):
        out = real(url, payload)
        if "facets" in out:
            out["facets"] = out["facets"][:1] + [{"facetParameter": "locationRegion",
                                                   "values": [{"id": "a", "descriptor": "APAC"}]}]
        return out

    site.post_json = post_json
    src = dict(SRC)
    workday.scan(src, site, terms=["data"])
    assert src["_plan"]["mode"] == "terms" and src["_plan"]["how"] == "locationCountry=India"
    assert "160 India postings, no Pune/Mumbai filter found among: locationCountry (1 values), locationRegion (1 values)" in src["_note"]
