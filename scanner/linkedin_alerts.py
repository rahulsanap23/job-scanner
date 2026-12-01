"""LinkedIn job alert emails: a LinkedIn source that rate limits can't block.

    python -m scanner.linkedin_alerts            # read new alert emails into data/linkedin_cache.json
    python -m scanner.linkedin_alerts --dry-run  # print what the emails contain, change nothing

LinkedIn's public search and Workday both refuse GitHub's servers (they sit in Microsoft
Azure data centres, which are on their bot lists), so scraping from GitHub Actions can never
be made reliable. Job alert emails come the other way: LinkedIn sends them, and a Gmail
inbox can be read from anywhere over IMAP. This reads the LinkedIn emails of the last
LOOKBACK_DAYS from the inbox named by GMAIL_USER / GMAIL_APP_PASSWORD (repository secrets,
see docs/linkedin-alerts.md), keeps the roles at target companies, and stores them in
data/linkedin_cache.json under ALERTS_KEY. The daily scan uses them exactly like the
remote-India search: as the LinkedIn source for companies whose careers site failed, and as
a cross-check for the rest. Without the secrets it does nothing.
"""
import argparse
import email
import html
import imaplib
import os
import re
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from . import linkedin
from .run import DATA, load_companies

ALERTS_KEY = linkedin.ALERTS_KEY
LOOKBACK_DAYS = 14       # emails this recent are read on every run
KEEP_DAYS = 21           # a role from an alert email is kept this long after the email came
IMAP_HOST = "imap.gmail.com"
SENDERS = ("linkedin.com",)  # jobalerts-noreply@linkedin.com, jobs-noreply@linkedin.com, ...
CACHE = os.path.join(DATA, "linkedin_cache.json")
JOB_URL = re.compile(r"https?://[a-z]+\.linkedin\.com/(?:comm/)?jobs/view/(?:[^/?\s\"'<>]*?-)?(\d{6,})")
NOISE = re.compile(
    r"(?i)^(easy apply|actively recruiting|promoted|new|be an early applicant|apply now|view job|"
    r"see all jobs|\d+ (?:school )?alumni|\d+ connections?|.*\bconnections? work here\b|.*\balumni work here\b|"
    r"your job alert|jobs? similar to|.*\bapplicants?\b|.*\bresponds? (?:within|quickly)\b|"
    r"₹.*|\$.*|.*\b(?:per year|/yr|/mo|lpa)\b.*|\d+ (?:day|week|hour|minute|month)s? ago)$")


def canonical(jid):
    return f"https://www.linkedin.com/jobs/view/{jid}"


def _clean(line):
    return " ".join(html.unescape(line).replace("‌", "").split()).strip(" -·|•")


def parse_text(body):
    """Jobs from the plain-text part of a LinkedIn alert email.

    Each job is a block of lines (title, company, location, then badges such as "Easy Apply")
    followed by a line holding its /jobs/view/ link. Returns [{id, title, company, location}]."""
    jobs, block = [], []
    for raw in body.splitlines():
        line = _clean(raw)
        m = JOB_URL.search(raw)
        if m:
            words = [l for l in block if not NOISE.match(l) and not l.lower().startswith(("view job", "http"))]
            before = _clean(JOB_URL.split(raw)[0].replace("View job:", "").replace("View Job:", ""))
            if before and not NOISE.match(before):
                words.append(before)
            if len(words) >= 3:
                title, company, location = words[-3:]
            elif len(words) == 2:
                title, company, location = words[0], words[1], ""
            else:
                block = []
                continue
            jobs.append({"id": m.group(1), "title": title, "company": company, "location": location})
            block = []
        elif re.fullmatch(r"[-=_*\s]{3,}", raw or "") or not line:
            if not line and block:
                continue  # blank lines inside a block are normal
            block = []
        else:
            block.append(line)
    return jobs


def parse_html(body):
    """Fallback for emails without a usable text part: each job link's own text, then the next
    two text runs (company, location)."""
    jobs, seen = [], set()
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', body, re.S | re.I):
        u = JOB_URL.search(html.unescape(m.group(1)))
        title = _clean(re.sub(r"<[^>]+>", " ", m.group(2)))
        if not u or not title or NOISE.match(title) or u.group(1) in seen:
            continue
        after = re.sub(r"<[^>]+>", "\n", body[m.end():m.end() + 3000])
        rest = [l for l in (_clean(x) for x in after.split("\n")) if l and not NOISE.match(l)][:2]
        if len(rest) < 1:
            continue
        seen.add(u.group(1))
        jobs.append({"id": u.group(1), "title": title, "company": rest[0],
                     "location": rest[1] if len(rest) > 1 else ""})
    return jobs


def parse_message(msg):
    text, htm = "", ""
    for part in msg.walk() if msg.is_multipart() else [msg]:
        ctype = part.get_content_type()
        try:
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            s = payload.decode(part.get_content_charset() or "utf-8", "replace")
        except Exception:  # noqa: BLE001
            continue
        if ctype == "text/plain" and not text:
            text = s
        elif ctype == "text/html" and not htm:
            htm = s
    jobs = parse_text(text) if text else []
    if not jobs and htm:
        jobs = parse_html(htm)
    return jobs


def to_cards(jobs, sent, names):
    """Alert jobs at target companies, as LinkedIn search cards (see linkedin.parse) with a target."""
    cards = []
    for j in jobs:
        for name, alts in names.items():
            how = linkedin.name_match(alts, j["company"])
            if how:
                cards.append({"id": canonical(j["id"]), "title": j["title"], "company": j["company"],
                              "locations": [j["location"]], "url": canonical(j["id"]),
                              "posted": sent.date().isoformat(), "remote": None, "country": None,
                              "name_match": how, "target": name, "via": "alert email"})
                break
    return cards


def fetch(user, password, since, log=print):
    """[(sent datetime, email.message)] for LinkedIn emails since `since`, read-only."""
    box = imaplib.IMAP4_SSL(IMAP_HOST)
    try:
        box.login(user, password)
        box.select("INBOX", readonly=True)
        out, ids = [], set()
        for sender in SENDERS:
            typ, data = box.search(None, "FROM", f'"{sender}"', "SINCE", since.strftime("%d-%b-%Y"))
            if typ == "OK":
                ids.update((data[0] or b"").split())
        for i in sorted(ids, key=int):
            typ, data = box.fetch(i, "(RFC822)")
            if typ != "OK" or not data or not isinstance(data[0], tuple):
                continue
            msg = email.message_from_bytes(data[0][1])
            try:
                sent = parsedate_to_datetime(msg.get("Date")).astimezone(timezone.utc)
            except Exception:  # noqa: BLE001
                sent = datetime.now(timezone.utc)
            out.append((sent, msg))
        log(f"alert emails: {len(out)} LinkedIn emails since {since.date()}")
        return out
    finally:
        try:
            box.logout()
        except Exception:  # noqa: BLE001
            pass


def merge(old_cards, new_cards, now):
    """Keep every role seen in the last KEEP_DAYS (newest email wins for a role seen twice)."""
    cutoff = (now - timedelta(days=KEEP_DAYS)).date().isoformat()
    by = {}
    for c in list(old_cards or []) + list(new_cards):
        if (c.get("posted") or "") < cutoff:
            continue
        if c["id"] not in by or c.get("posted", "") >= by[c["id"]].get("posted", ""):
            by[c["id"]] = c
    return sorted(by.values(), key=lambda c: (c["target"], c["title"]))


def run(dry_run=False, log=print, now=None):
    user, password = os.environ.get("GMAIL_USER"), os.environ.get("GMAIL_APP_PASSWORD")
    if not user or not password:
        log("alert emails: GMAIL_USER / GMAIL_APP_PASSWORD not set; skipping (see docs/linkedin-alerts.md)")
        return None
    now = now or datetime.now(timezone.utc)
    names = linkedin.all_names([c for c in load_companies() if not c.get("skip_linkedin")])
    found, emails, total = [], 0, 0
    for sent, msg in fetch(user, password.replace(" ", ""), now - timedelta(days=LOOKBACK_DAYS), log):
        jobs = parse_message(msg)
        emails += 1 if jobs else 0
        total += len(jobs)
        found.extend(to_cards(jobs, sent, names))
    log(f"alert emails: {total} roles in {emails} emails; {len(found)} at target companies")
    if dry_run:
        for c in found:
            log(f"  {c['target']:28.28} | {c['title'][:60]:60} | {c['locations'][0][:40]}")
        return found
    cache = linkedin.load_cache(CACHE)
    cards = merge((cache.get(ALERTS_KEY) or {}).get("jobs"), found, now)
    cache[ALERTS_KEY] = {"checked_at": now.isoformat(timespec="seconds"), "jobs": cards}
    linkedin.save_cache(CACHE, cache)
    log(f"alert emails: {len(cards)} target-company roles kept from the last {KEEP_DAYS} days")
    return cards


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="print the roles found, write nothing")
    args = ap.parse_args()
    try:
        run(args.dry_run)
    except imaplib.IMAP4.error as e:
        print(f"alert emails: Gmail refused the login or search ({e}); check the app password")
    except Exception as e:  # noqa: BLE001 - an email problem must never break the workflow
        print(f"alert emails: skipped ({type(e).__name__}: {str(e)[:150]})")


if __name__ == "__main__":
    main()
