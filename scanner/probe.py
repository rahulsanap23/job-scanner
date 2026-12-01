"""Look for a job feed for companies that have no source in config/companies.yaml.

    python -m scanner.probe [--out data/probe_report.json]

For each company with `sources: []` it loads the careers page (and a few common job-page
addresses on the same site), looks for the address of a known hiring platform in the HTML
(Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Workday, Oracle, Eightfold, Phenom,
SuccessFactors, iCIMS, Darwinbox, Keka, Zoho Recruit, ...), and for the platforms with an open
JSON API it checks that the board answers and counts the postings. Nothing is changed in the
config: the report lists, per company, what was found and the `sources:` entry to paste.
"""
import argparse
import json
import re
import sys
from urllib.parse import urlparse

import requests
import yaml

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
      "Accept-Language": "en-IN,en;q=0.9"}

# (platform, regex over the page HTML, group 1 = id)
FINGERPRINTS = [
    ("greenhouse", r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)"),
    ("greenhouse", r"boards-api\.greenhouse\.io/v1/boards/([\w-]+)"),
    ("lever", r"jobs\.lever\.co/([\w-]+)"),
    ("ashby", r"jobs\.ashbyhq\.com/([\w.-]+)"),
    ("workable", r"apply\.workable\.com/([\w-]+)"),
    ("smartrecruiters", r"(?:jobs|careers)\.smartrecruiters\.com/([\w-]+)"),
    ("smartrecruiters", r"api\.smartrecruiters\.com/v1/companies/([\w-]+)"),
    ("recruitee", r"([\w-]+)\.recruitee\.com"),
    ("teamtailor", r"([\w-]+)\.teamtailor\.com"),
    ("bamboohr", r"([\w-]+)\.bamboohr\.com/(?:careers|jobs)"),
    ("freshteam", r"([\w-]+)\.freshteam\.com"),
    ("zoho_recruit", r"([\w-]+)\.zohorecruit\.(?:com|in)"),
    ("keka", r"([\w-]+)\.keka\.com/careers"),
    ("darwinbox", r"([\w-]+)\.darwinbox\.(?:in|com)"),
    ("workday", r"([\w-]+\.wd\d+\.myworkdayjobs\.com/(?:[\w-]+/)?[\w-]+)"),
    ("oracle", r"([\w-]+\.fa\.[\w-]+\.oraclecloud\.com)"),
    ("eightfold", r"([\w-]+\.eightfold\.ai)"),
    ("phenom", r"(phenompeople\.com|phenom\.com)"),
    ("successfactors", r"(career\d*\.successfactors\.(?:com|eu)[^\"' <]*|jobs\.sap\.com|[\w.-]+\.jobs2web\.com)"),
    ("icims", r"([\w-]+\.icims\.com)"),
    ("taleo", r"([\w-]+\.taleo\.net)"),
    ("jobvite", r"jobs\.jobvite\.com/([\w-]+)"),
    ("brassring", r"(sjobs\.brassring\.com|krb-sjobs\.brassring\.com)"),
    ("avature", r"([\w-]+\.avature\.net)"),
    ("jibe", r"([\w-]+\.jibeapply\.com)"),
]
COMMON_PATHS = ["", "/careers", "/careers/", "/jobs", "/about/careers", "/company/careers"]


def get(url, **kw):
    try:
        return requests.get(url, headers=UA, timeout=20, **kw)
    except requests.RequestException as e:
        return type("R", (), {"status_code": 0, "text": "", "url": url, "error": type(e).__name__})()


def find_platforms(html):
    found = {}
    for platform, pattern in FINGERPRINTS:
        for m in re.finditer(pattern, html, re.I):
            ident = m.group(1)
            if ident.lower() in {"embed", "jobs", "careers", "static", "api", "www", "v1"}:
                continue
            found.setdefault(platform, [])
            if ident not in found[platform]:
                found[platform].append(ident)
    return found


def check(platform, ident):
    """Return (postings, source entry) if a platform's open API answers for this id, else None."""
    try:
        if platform == "greenhouse":
            r = get(f"https://boards-api.greenhouse.io/v1/boards/{ident}/jobs")
            if r.status_code == 200:
                return len(r.json().get("jobs", [])), {"type": "greenhouse", "token": ident}
        elif platform == "lever":
            r = get(f"https://api.lever.co/v0/postings/{ident}?mode=json")
            if r.status_code == 200:
                return len(r.json()), {"type": "lever", "site": ident}
        elif platform == "ashby":
            r = get(f"https://api.ashbyhq.com/posting-api/job-board/{ident}")
            if r.status_code == 200:
                return len(r.json().get("jobs", [])), {"type": "ashby", "org": ident}
        elif platform == "workable":
            r = requests.post(f"https://apply.workable.com/api/v3/accounts/{ident}/jobs", headers=UA, timeout=20,
                              json={"query": "", "location": [], "department": [], "worktype": [], "remote": []})
            if r.status_code == 200:
                return len(r.json().get("results", [])), {"type": "workable", "account": ident}
        elif platform == "smartrecruiters":
            r = get(f"https://api.smartrecruiters.com/v1/companies/{ident}/postings?limit=1")
            if r.status_code == 200:
                return r.json().get("totalFound", 0), {"type": "smartrecruiters", "company_id": ident}
        elif platform == "recruitee":
            r = get(f"https://{ident}.recruitee.com/api/offers/")
            if r.status_code == 200:
                return len(r.json().get("offers", [])), None
    except Exception:  # noqa: BLE001 - a probe never stops on one odd answer
        return None
    return None


def probe(company):
    base = company.get("careers_url") or ""
    p = urlparse(base)
    root = f"{p.scheme}://{p.netloc}" if p.netloc else ""
    urls = [base] + [root + path for path in COMMON_PATHS if root and root + path != base]
    out = {"company": company["name"], "careers_url": base, "pages": {}, "platforms": {}, "verified": []}
    for u in urls[:7]:
        r = get(u, allow_redirects=True)
        out["pages"][u] = r.status_code or getattr(r, "error", 0)
        if r.status_code == 200:
            for k, v in find_platforms(r.text).items():
                for i in v:
                    if i not in out["platforms"].setdefault(k, []):
                        out["platforms"][k].append(i)
    for platform, ids in out["platforms"].items():
        for ident in ids[:3]:
            res = check(platform, ident)
            if res:
                out["verified"].append({"platform": platform, "id": ident, "postings": res[0], "source": res[1]})
    reached = [s for s in out["pages"].values() if s == 200]
    out["verdict"] = ("feed found" if out["verified"] else
                      "platform spotted (no open API)" if out["platforms"] else
                      "site answers, nothing recognised" if reached else "site refuses or fails from this IP")
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="data/probe_report.json")
    ap.add_argument("--config", default="config/companies.yaml")
    args = ap.parse_args()
    companies = yaml.safe_load(open(args.config, encoding="utf-8"))["companies"]
    todo = [c for c in companies if not c.get("sources")]
    report = []
    for c in todo:
        r = probe(c)
        report.append(r)
        print(f"{r['company']}: {r['verdict']}", {k: v[:3] for k, v in r["platforms"].items()}, flush=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1, ensure_ascii=False)
    print(f"{sum(1 for r in report if r['verified'])} of {len(report)} have a working feed")


if __name__ == "__main__":
    sys.exit(main())
