"""Coverage changes: age limit (365 days; the older tests switch it to 60), exact dates, dropped-roles log,
LinkedIn cross-check, scanner alerts."""
from datetime import date, datetime, timezone

import pytest

from scanner import dates, filters, linkedin, run
from scanner.adapters.workday import needs_detail
from scanner.run import apply_filters, crosscheck, fill_dates_from_linkedin, scanner_alerts, title_key

T = date(2026, 11, 13)
NOW = datetime(2026, 11, 13, 6, 0, tzinfo=timezone.utc)


def raw(title, loc="Pune, India", posted="2026-11-01", url=None, **kw):
    return {"title": title, "locations": [loc], "posted": posted, "url": url or f"https://x/{title}/{loc}", **kw}


@pytest.fixture
def limit60(monkeypatch):
    """Use a 60-day limit (the default is 365 days)."""
    monkeypatch.setattr(filters, "RECENCY_DAYS", 60)
    monkeypatch.setattr(run, "RECENCY_DAYS", 60)


def test_default_limit_is_365_days():
    assert filters.RECENCY_DAYS == 365 and linkedin.POSTED_WITHIN == "r31536000"
    assert linkedin._since({"keywords": "x"})["f_TPR"] == "r31536000"
    jobs, _, rej = apply_filters("Acme", [raw("Data Engineer", posted="2026-06-05"),          # 161 days: kept
                                          raw("Senior Data Engineer", posted="Posted 60+ Days Ago"),  # unknown: kept
                                          raw("Lead Data Engineer", posted="2025-10-01")], T, "rippling")  # 408 days
    assert [j["title"] for j in jobs] == ["Data Engineer", "Senior Data Engineer"]
    assert jobs[0]["days_ago"] == 161 and jobs[1]["posted"] is None
    assert [x["reason"] for x in rej] == ["older than 365 days"]
    k = {**site("Data Engineer"), "posted": None, "days_ago": None}
    jobs, rejected = [k], []
    fill_dates_from_linkedin([k], [card("Data Engineer", posted="2026-08-01")], T, jobs, rejected)
    assert jobs == [k] and k["posted"] == "2026-08-01" and rejected == []


def test_window_is_60_days_and_rejects_are_logged(limit60):
    jobs, n, rej = apply_filters("Acme", [
        raw("Senior Data Engineer", posted="2026-09-20"),          # 54 days: kept
        raw("Data Engineer", posted="2026-09-01"),                 # 73 days: dropped, logged
        raw("Lead Data Engineer", loc="Hyderabad, India"),         # wrong city: logged
        raw("Data Analyst"),                                       # data title outside the rules, in Pune: logged
        raw("Accountant"),                                         # not logged at all
    ], T, "workday")
    assert [j["title"] for j in jobs] == ["Senior Data Engineer"] and n == 3
    reasons = {x["title"]: x["reason"] for x in rej}
    assert reasons == {"Data Engineer": "older than 60 days", "Lead Data Engineer": "location",
                       "Data Analyst": "title not a data-engineering role"}
    old = next(x for x in rej if x["title"] == "Data Engineer")
    assert old["posted"] == "2026-09-01" and old["tags"] == ["Pune"]


def test_vague_date_is_unknown_not_31_days(limit60):
    jobs, _, _ = apply_filters("Acme", [raw("Senior Data Engineer", posted="Posted 30+ Days Ago")], T, "workday")
    assert jobs[0]["posted"] is None and jobs[0]["date_note"] == "site only says Posted 30+ Days Ago"
    jobs, _, rej = apply_filters("Acme", [raw("Senior Data Engineer", posted="Posted 60+ Days Ago")], T, "x")
    assert not jobs and rej[0]["reason"] == "older than 60 days"


def test_workday_opens_detail_only_for_roles_we_might_keep():
    j = {"title": "Senior Data Engineer", "locations": ["Pune, India"], "posted": "Posted 30+ Days Ago"}
    assert needs_detail(j)
    assert not needs_detail({**j, "posted": "Posted 3 Days Ago"})
    assert not needs_detail({**j, "locations": ["Hyderabad, India"]})
    assert not needs_detail({**j, "title": "Accountant"})
    assert needs_detail({**j, "locations": ["3 Locations"], "posted": "Posted Today"})


def test_date_posted_from_page():
    page = '<script type="application/ld+json">{"@context":"https://schema.org","@type":"JobPosting",' \
           '"title":"Data Engineer","datePosted":"2026-10-02"}</script>'
    assert dates.ld_date(page) == "2026-10-02"
    assert dates.ld_date('{"x":1,"datePosted": "2026-10-05T00:00:00Z"}') == "2026-10-05T00:00:00Z"
    assert dates.ld_date("<html>nothing</html>") is None

    class H:
        def get(self, url, **kw):
            return type("R", (), {"text": page})()
    js = [{"url": "u", "posted": None, "days_ago": None}]
    assert dates.fill_missing(js, H(), T) == 1 and js[0]["posted"] == "2026-10-02" and js[0]["days_ago"] == 42


def test_title_key():
    assert title_key("Senior Data Engineer-4") == title_key("Sr. Data Engineer")
    assert title_key("Data Engineer II") != title_key("Data Engineer III")


def site(title, tags=("Pune",)):
    return {"company": "Acme", "title": title, "location_tags": list(tags), "posted": "2026-11-01",
            "days_ago": 12, "location": "Pune", "url": "https://site/" + title, "source": "workday", "flags": []}


def card(title, loc="Pune, Maharashtra, India", posted="2026-11-10"):
    return raw(title, loc=loc, posted=posted, url="https://www.linkedin.com/jobs/view/" + title.replace(" ", "-"),
               company="Acme")


def test_crosscheck_adds_only_what_the_site_missed():
    site_jobs = [site("Senior Data Engineer")]
    drops = [{"title": "Lead Data Engineer", "tags": ["Pune"], "reason": "older than 60 days"},
             {"title": "Data Engineer II", "tags": [], "reason": "location"}]
    cards = [card("Senior Data Engineer"),            # on the board already
             card("Lead Data Engineer"),              # the site dated it too old: site wins, logged
             card("Data Engineer II"),                # site had it elsewhere (Hyderabad): missed in Pune
             card("Principal Data Engineer"),         # not on the site at all: missed
             card("Senior Data Engineer", loc="Bengaluru, Karnataka, India")]  # wrong city: dropped
    added, rej = crosscheck("Acme", cards, site_jobs, drops, T)
    assert sorted(j["title"] for j in added) == ["Data Engineer II", "Principal Data Engineer"]
    assert all(j["crosscheck"] and j["source"] == "linkedin" and not j["flags"] for j in added)
    assert any(x["reason"].startswith("on LinkedIn, but the careers site dropped it (older than 60 days)") for x in rej)


def test_linkedin_date_fills_undated_site_role(limit60):
    j = {**site("Senior Data Engineer"), "posted": None, "days_ago": None}
    jobs, rejected = [j], []
    fill_dates_from_linkedin([j], [card("Sr Data Engineer", posted="2026-10-30")], T, jobs, rejected)
    assert j["posted"] == "2026-10-30" and j["date_source"] == "LinkedIn" and jobs == [j]
    k = {**site("Data Engineer"), "posted": None, "days_ago": None}
    jobs = [k]
    fill_dates_from_linkedin([k], [card("Data Engineer", posted="2026-08-01")], T, jobs, rejected)
    assert jobs == [] and rejected[-1]["reason"] == "older than 60 days"


def test_scanner_alerts_and_history():
    history = {"Acme": [["t", 40]] * 5, "New": [["t", 40]]}
    reports = [{"company": "Acme", "status": "ok", "fetched": 9},
               {"company": "New", "status": "ok", "fetched": 1},          # too little history to judge
               {"company": "Capped", "status": "ok", "fetched": 300, "capped": ["workday 'data' stopped at 300 of 420"]},
               {"company": "Feedless", "status": "not scanned"}]
    alerts = scanner_alerts(reports, history, "2026-11-13T00:40:00+00:00")
    assert [a["company"] for a in alerts] == ["Acme", "Capped"]
    assert alerts[0]["why"] == "read 9 postings, usually about 40" and reports[0]["alerts"]
    assert history["Acme"][-1] == ["2026-11-13T00:40:00+00:00", 9] and "Feedless" not in history


def test_remote_cache_entry():
    cache = {linkedin.REMOTE_KEY: {"checked_at": "2026-11-13T01:00:00+00:00",
                                   "jobs": [{"id": "1", "target": "Acme"}, {"id": "2", "target": "Beta"}]},
             "Acme": {"checked_at": "2026-11-01T00:00:00+00:00", "jobs": []}}
    by, when = linkedin.remote_jobs(cache, NOW)
    assert set(by) == {"Acme", "Beta"} and when == "2026-11-13T01:00:00+00:00"
    assert linkedin.fresh_entry(cache, "Acme", NOW) is None  # older than CACHE_DAYS
    assert linkedin.add_unique([{"id": "1"}], [{"id": "1"}, {"id": "3"}]) == [{"id": "1"}, {"id": "3"}]


def test_dedupe_keeps_two_openings_with_the_same_title():
    from scanner.run import dedupe
    a = {**site("Data Engineer"), "posted": "2026-11-12", "url": "https://site/1"}
    b = {**site("Data Engineer"), "posted": "2026-10-05", "url": "https://site/2"}
    c = {**a, "url": "https://site/1?again"}  # the same opening reached twice
    assert [j["url"] for j in dedupe([a, b, c])] == ["https://site/1", "https://site/2"]


def test_alert_for_repeated_site_failures():
    reports = [{"company": "A", "status": "error", "fail_streak": 3, "carried": {"from": "2026-11-20T10:00:00+00:00", "roles": 4}},
               {"company": "B", "status": "error", "fail_streak": 2},
               {"company": "C", "status": "error", "fail_streak": 1}]
    alerts = scanner_alerts(reports, {}, "2026-11-24T00:00:00+00:00")
    assert [a["company"] for a in alerts] == ["A", "B"]
    assert "3 scans in a row" in alerts[0]["why"] and "last verified 2026-11-20" in alerts[0]["why"]
    assert alerts[1]["why"].endswith("no roles kept")


SIEMENS_TEXT = "Senior Data Engineer\nJob ID\n1\nLocation(s)\n-\nGuadalajara - Jalisco - Mexico\n-\nZapopan - Jalisco - Mexico\nTurn complex challenges into solutions."


def test_posting_locations_parses_the_location_block():
    from scanner.filters import posting_locations
    text = SIEMENS_TEXT.replace("\\\n", "\n")
    assert posting_locations(text) == ["Guadalajara - Jalisco - Mexico", "Zapopan - Jalisco - Mexico"]
    assert posting_locations("no block here") == []


def test_recheck_multi_locations_drops_foreign_and_retags_india():
    from scanner.run import recheck_multi_locations
    mexico = "Location(s)\n-\nGuadalajara - Jalisco - Mexico\nText"
    both = "Location(s)\n-\nAmadora - Lisboa - Portugal\n-\nPune - Maharashtra - India\nText"
    jobs = [{"company": "S", "title": "A", "url": "u1", "flags": ["multiple locations - check"], "location": "Multiple Locations", "location_tags": []},
            {"company": "S", "title": "B", "url": "u2", "flags": ["multiple locations - check"], "location": "Multiple Locations", "location_tags": []},
            {"company": "S", "title": "C", "url": "u3", "flags": ["multiple locations - check"], "location": "Multiple Locations", "location_tags": []}]
    desc = {"u1": {"status": "ok", "text": mexico}, "u2": {"status": "ok", "text": both}}
    rejected = []
    out = recheck_multi_locations(jobs, desc, rejected)
    assert [j["title"] for j in out] == ["B", "C"]          # A dropped; C has no description yet, so it stays
    assert out[0]["location_tags"] == ["Pune"] and out[0]["flags"] == [] and "Pune" in out[0]["location"]
    assert out[1]["flags"] == ["multiple locations - check"]
    assert rejected[0]["title"] == "A" and "no Pune" in rejected[0]["reason"]
