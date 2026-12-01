from datetime import datetime, timezone
from email.message import EmailMessage

from scanner import linkedin, linkedin_alerts as la
from scanner.linkedin_refresh import last_search

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)
SENT = datetime(2026, 11, 30, 4, 0, tzinfo=timezone.utc)

TEXT = """Your job alert for data engineer in Pune
New jobs match your preferences.

Senior Data Engineer
Mastercard
Pune, Maharashtra, India
Actively recruiting
View job: https://www.linkedin.com/comm/jobs/view/4494556637/?trackingId=abc%3D&refId=x

---------------------------------------------------------

Data Engineer
Citi
Pune, Maharashtra, India (On-site)
3 school alumni work here
Easy Apply
View job: https://www.linkedin.com/comm/jobs/view/4491111111/?trackingId=def

---------------------------------------------------------

Data Engineer
Some Unrelated Startup
Mumbai, Maharashtra, India
View job: https://www.linkedin.com/comm/jobs/view/4492222222/

See all jobs: https://www.linkedin.com/comm/jobs/search/?keywords=data
"""

NAMES = linkedin.all_names([{"name": "Mastercard"}, {"name": "Citi"}])


def test_parse_text_reads_each_job_block():
    jobs = la.parse_text(TEXT)
    assert [(j["id"], j["title"], j["company"], j["location"]) for j in jobs] == [
        ("4494556637", "Senior Data Engineer", "Mastercard", "Pune, Maharashtra, India"),
        ("4491111111", "Data Engineer", "Citi", "Pune, Maharashtra, India (On-site)"),
        ("4492222222", "Data Engineer", "Some Unrelated Startup", "Mumbai, Maharashtra, India"),
    ]


def test_parse_html_fallback():
    body = ('<table><tr><td><a href="https://www.linkedin.com/comm/jobs/view/4494556637/?trk=1">'
            '<b>Senior Data Engineer</b></a></td></tr><tr><td><p>Mastercard</p><p>Pune, Maharashtra, India</p>'
            '</td></tr><tr><td><a href="https://www.linkedin.com/comm/jobs/view/4494556637/">View job</a></td></tr></table>')
    assert la.parse_html(body) == [{"id": "4494556637", "title": "Senior Data Engineer",
                                    "company": "Mastercard", "location": "Pune, Maharashtra, India"}]


def test_parse_message_and_target_matching():
    msg = EmailMessage()
    msg["From"] = "LinkedIn Job Alerts <jobalerts-noreply@linkedin.com>"
    msg.set_content(TEXT)
    msg.add_alternative("<p>html version</p>", subtype="html")
    cards = la.to_cards(la.parse_message(msg), SENT, NAMES)
    assert [(c["target"], c["url"], c["posted"]) for c in cards] == [
        ("Mastercard", "https://www.linkedin.com/jobs/view/4494556637", "2026-11-30"),
        ("Citi", "https://www.linkedin.com/jobs/view/4491111111", "2026-11-30"),
    ]  # the unrelated company is left out


def test_merge_keeps_recent_roles_once():
    old = [{"id": "a", "target": "Citi", "title": "x", "posted": "2026-11-01"},   # older than KEEP_DAYS
           {"id": "b", "target": "Citi", "title": "y", "posted": "2026-11-25"}]
    new = [{"id": "b", "target": "Citi", "title": "y", "posted": "2026-11-30"},
           {"id": "c", "target": "Citi", "title": "z", "posted": "2026-11-30"}]
    out = la.merge(old, new, NOW)
    assert sorted((c["id"], c["posted"]) for c in out) == [("b", "2026-11-30"), ("c", "2026-11-30")]


def test_scan_uses_alert_roles_and_dedupes_with_search_cards():
    alert = {"id": "https://www.linkedin.com/jobs/view/4494556637", "url": "https://www.linkedin.com/jobs/view/4494556637",
             "target": "Mastercard", "title": "Senior Data Engineer"}
    cache = {linkedin.ALERTS_KEY: {"checked_at": "2026-12-01T05:00:00+00:00", "jobs": [alert]},
             linkedin.REMOTE_KEY: {"checked_at": "2026-11-20T05:00:00+00:00", "jobs": [{"target": "Citi"}]}}
    by, at = linkedin.remote_jobs(cache, NOW)
    assert by == {"Mastercard": [alert]} and at == "2026-12-01T05:00:00+00:00"  # stale remote search ignored
    search = {"id": "https://in.linkedin.com/jobs/view/senior-data-engineer-at-mastercard-4494556637",
              "url": "https://in.linkedin.com/jobs/view/senior-data-engineer-at-mastercard-4494556637"}
    assert linkedin.add_unique([search], [alert]) == [search]  # same LinkedIn job, two link forms


def test_alert_reads_dont_count_as_linkedin_searches():
    cache = {"Citi": {"checked_at": "2026-12-01T01:00:00+00:00"},
             linkedin.ALERTS_KEY: {"checked_at": "2026-12-01T05:00:00+00:00"}}
    assert last_search(cache) == "2026-12-01T01:00:00+00:00"


def test_no_secrets_means_no_change(monkeypatch):
    monkeypatch.delenv("GMAIL_USER", raising=False)
    monkeypatch.delenv("GMAIL_APP_PASSWORD", raising=False)
    assert la.run(log=lambda m: None) is None
