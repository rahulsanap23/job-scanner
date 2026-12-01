"""iCIMS classic career portals (<portal>.icims.com) - server-rendered search results.

Source fields: `host` (e.g. ideas-sas.icims.com). The search page is requested in iframe mode
(/jobs/search?ss=1&searchKeyword=...&in_iframe=1&pr=N) and each result is parsed from its link
(/jobs/<id>/<slug>/job) plus the "Job Locations" text that follows it. No posting date is shown.
"""
import html
import re

LINK = re.compile(r'<a[^>]+href="(https?://[^"]*?/jobs/(\d+)/[^"/]*/job[^"]*)"[^>]*>(.*?)</a>', re.S | re.I)
LOC = re.compile(r"(?:Job\s+Locations?|Location)\s*(?:</[^>]+>\s*)*(?:<[^>]+>\s*)*([^<]{2,120})", re.S | re.I)
MAX_PAGES = 5
TERMS = ["data", "etl", "spark"]


def _text(s):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s or "")).split())


def parse(page):
    """Return {id: job} for one search-results page."""
    jobs = {}
    matches = list(LINK.finditer(page))
    for i, m in enumerate(matches):
        jid = m.group(2)
        title = _text(m.group(3))
        if not title or jid in jobs:
            continue
        end = matches[i + 1].start() if i + 1 < len(matches) else len(page)
        loc = LOC.search(page[m.end():end])
        url = html.unescape(m.group(1)).split("?")[0]
        jobs[jid] = {"id": jid, "title": title, "locations": [_text(loc.group(1))] if loc else [],
                     "url": url, "posted": None, "remote": None, "country": None}
    return jobs


def scan(src, http):
    host = src["host"]
    found = {}
    for term in TERMS:
        for pr in range(MAX_PAGES):
            url = f"https://{host}/jobs/search?ss=1&searchKeyword={term}&in_iframe=1&pr={pr}"
            page = http.get(url, headers={"Accept": "text/html"}).text
            new = {k: v for k, v in parse(page).items() if k not in found}
            if not new:
                break
            found.update(new)
    return list(found.values())
