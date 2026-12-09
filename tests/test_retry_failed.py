from datetime import date, datetime, timezone

from scanner import retry_failed as rf

TODAY = date(2026, 12, 9)
NOW = datetime(2026, 12, 9, 6, tzinfo=timezone.utc)


def job(company, title, source="workday", **kw):
    j = {"company": company, "title": title, "location": "Pune", "location_tags": ["Pune"], "posted": "2026-12-01",
         "days_ago": 8, "url": f"https://x/{company}/{title}", "source": source, "flags": []}
    j.update(kw)
    return j


def test_failed_companies_longest_failing_first_and_capped():
    reports = [{"company": "A", "status": "error", "fail_streak": 1}, {"company": "B", "status": "error", "fail_streak": 3},
               {"company": "C", "status": "ok"}, {"company": "D", "status": "error", "fail_streak": 2}]
    cfg = [{"name": n} for n in "ABCD"]
    assert [c["name"] for c in rf.failed_companies(reports, cfg, 2)] == ["B", "D"]


def test_recovered_company_replaces_carried_roles_and_resets_streak():
    old_jobs = [job("A", "Old carried", carried_from="2026-12-07T00:00:00+00:00"), job("Z", "Other")]
    data = {"meta": {}, "jobs": old_jobs}
    report = {"meta": {}, "companies": [{"company": "A", "status": "error", "fail_streak": 2,
                                          "carried": {"from": "x", "roles": 1}, "linkedin": {"matched": 0}},
                                         {"company": "Z", "status": "ok"}]}
    results = {"A": ([job("A", "Data Engineer")], {"company": "A", "status": "ok", "matched": 1, "notes": []})}
    seen = {}
    rec = rf.apply_results(data, report, results, seen, {}, TODAY, NOW)
    assert rec == ["A"]
    titles = sorted(j["title"] for j in data["jobs"])
    assert titles == ["Data Engineer", "Other"]
    new = next(j for j in data["jobs"] if j["title"] == "Data Engineer")
    assert new["fresh"] is True and new["new"] is True and "carried_from" not in new
    a = report["companies"][0]
    assert a["status"] == "ok" and a["fail_streak"] == 0 and "carried" not in a and a["linkedin"] == {"matched": 0}


def test_company_still_failing_keeps_its_carried_roles():
    old = job("A", "Old carried", carried_from="t")
    data = {"meta": {}, "jobs": [old]}
    report = {"meta": {}, "companies": [{"company": "A", "status": "error", "fail_streak": 2}]}
    results = {"A": ([], {"company": "A", "status": "error", "errors": ["429"]})}
    assert rf.apply_results(data, report, results, {}, {}, TODAY, NOW) == []
    assert data["jobs"] == [old] and report["companies"][0]["fail_streak"] == 2


def test_update_meta_recounts_and_clears_recovered_alerts():
    meta = {"scanner_alerts": [{"company": "A", "why": "x"}, {"company": "B", "why": "y"}]}
    jobs = [job("A", "t", fresh=True), job("B", "u", flags=["check"])]
    reports = [{"company": "A", "status": "ok"}, {"company": "B", "status": "error"}]
    rf.update_meta(meta, jobs, reports, ["A"], "stamp")
    assert meta["jobs"] == 2 and meta["fresh"] == 1 and meta["uncertain"] == 1
    assert meta["companies_failed"] == ["B"] and meta["scanner_alerts"] == [{"company": "B", "why": "y"}]
    assert meta["retried_ok"] == ["A"] and meta["retried_at"] == "stamp"
