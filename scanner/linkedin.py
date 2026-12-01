"""LinkedIn's public job search: the fallback for companies whose own careers site gave us
nothing today, and a cross-check for every other company.

Uses LinkedIn's public, logged-out job search (the same results anyone sees without
signing in). One search per company, paced, and it stops at the first sign of rate
limiting. No LinkedIn account is involved.

Results are kept per company in data/linkedin_cache.json, plus one entry, REMOTE_KEY, for a
general "data engineer, remote, India" search matched against every target company. The
linkedin-refresh workflow (scanner/linkedin_refresh.py) fills the cache in small batches
through the day; the daily scan reads it. For fallback companies the scan also searches any
the cache hasn't covered in the last FRESH_HOURS; the cross-check only ever reads the cache.
"""
import html
import json
import random
import re
import time
import unicodedata
from difflib import SequenceMatcher

import requests

from .filters import RECENCY_DAYS

API = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
PAUSE_SECS = 4.0   # plus up to 4 s of jitter between requests
BACKOFF = ()       # no retry on a 429: stop and keep what we have (retrying only makes the block last longer)
PAGES = 1          # 10 results per page; the search is limited to Maharashtra, so one page is enough
CACHE_DAYS = 4     # companies LinkedIn didn't let us check this run reuse results this recent
FRESH_HOURS = 24   # a company checked this recently isn't searched again by the daily scan
TIME_BUDGET = 600  # seconds; the rest of the companies wait for the next run
SCAN_SEARCH_CAP = 6  # the daily scan searches at most this many companies itself (oldest check first);
                     # the hourly refresh does the rest, so one blocked scan doesn't spend LinkedIn's patience
# LinkedIn's "posted in the last N seconds" filter (the same 365 days as the careers sites;
# not sent if RECENCY_DAYS is None)
POSTED_WITHIN = f"r{RECENCY_DAYS * 86400}" if RECENCY_DAYS else None


def _since(params):
    if POSTED_WITHIN:
        params["f_TPR"] = POSTED_WITHIN
    return params
REMOTE_KEY = "_remote_india"  # cache entry for the general remote-India search
ALERTS_KEY = "_email_alerts"  # cache entry for roles from LinkedIn job alert emails (scanner/linkedin_alerts.py)
REMOTE_PAGES = 3   # 10 results a page, newest first
CARD = re.compile(r"<li>(.*?)</li>", re.S)
FILLER = {"india", "pvt", "private", "ltd", "limited", "inc", "llc", "plc", "corp", "corporation", "co",
          "company", "the", "group", "technologies", "technology", "solutions", "solution", "services",
          "global", "systems", "software", "ventures", "centre", "center", "com", "and", "of", "gsc"}


class RateLimited(Exception):
    pass


def core(name):
    """Company name reduced to its identifying words (accents, punctuation, legal suffixes removed)."""
    t = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode().lower()
    t = re.sub(r"\(.*?\)", " ", t.replace("&", " and "))
    words = [w for w in re.findall(r"[a-z0-9]+", t) if w not in FILLER]
    return words


def name_match(target_names, company):
    """Return 'exact', 'loose' or None for a LinkedIn company name against a target's names."""
    c = core(company)
    if not c:
        return None
    for n in target_names:
        t = core(n)
        if not t:
            continue
        if t == c or SequenceMatcher(None, " ".join(t), " ".join(c)).ratio() >= 0.92:
            return "exact"
    for n in target_names:
        t = core(n)
        if t and set(t) <= set(c) and (len(t) >= 2 or len(c) <= 2):
            return "loose"
    return None


def _t(s):
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", s or "")).split())


def parse(page):
    cards = []
    for li in CARD.findall(page):
        title = re.search(r'class="base-search-card__title"[^>]*>(.*?)</h3>', li, re.S)
        comp = re.search(r'class="base-search-card__subtitle"[^>]*>(.*?)</h4>', li, re.S)
        loc = re.search(r'class="job-search-card__location"[^>]*>(.*?)</span>', li, re.S)
        when = re.search(r'<time[^>]*datetime="([^"]+)"', li)
        link = re.search(r'class="base-card__full-link[^"]*"[^>]*href="([^"]+)"', li) or \
            re.search(r'href="(https://[a-z]+\.linkedin\.com/jobs/view/[^"]+)"', li)
        if not (title and comp and link):
            continue
        url = html.unescape(link.group(1)).split("?")[0]
        cards.append({"id": url, "title": _t(title.group(1)), "company": _t(comp.group(1)),
                      "locations": [_t(loc.group(1)) if loc else ""], "url": url,
                      "posted": when.group(1) if when else None, "remote": None, "country": None})
    return cards


def fetch_page(sess, params, http):
    """One search page, paced; raises RateLimited at the first 429 (see BACKOFF)."""
    for wait in (0,) + BACKOFF:
        time.sleep(wait or PAUSE_SECS + random.random() * 4)
        r = sess.get(API, params=params, timeout=20)
        http.count += 1
        if r.status_code not in (429, 999):
            break
    if r.status_code in (429, 999) or (r.status_code >= 400 and r.status_code != 404):
        raise RateLimited(f"LinkedIn answered {r.status_code}")
    return parse(r.text) if r.status_code == 200 else []


def _session(http):
    sess = requests.Session()  # no automatic retries: back off at the first 429
    sess.headers.update(http.s.headers)
    sess.headers["Accept"] = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
    return sess


def all_names(companies):
    return {c["name"]: [c["name"], search_name(c)] + list(c.get("aliases") or []) for c in companies}


def scan_remote(companies, http, pages=REMOTE_PAGES, log=print):
    """General search for remote data engineer roles in India, matched against every target company.
    Returns (cards with a "target" company name, note). Stops at the first rate limit."""
    names = all_names([c for c in companies if not c.get("skip_linkedin")])
    sess, out, seen = _session(http), [], set()
    try:
        for page in range(pages):
            cards = fetch_page(sess, _since({"keywords": "data engineer", "location": "India", "f_WT": "2",
                                             "start": page * 10}), http)
            for card in cards:
                if card["id"] in seen:
                    continue
                seen.add(card["id"])
                for name, alts in names.items():
                    how = name_match(alts, card["company"])
                    if how:
                        out.append({**card, "remote": True, "country": "India", "name_match": how, "target": name})
                        break
            if len(cards) < 10:
                break
    except RateLimited as e:
        log(f"LinkedIn remote search stopped: {e}")
        return out, f"stopped: {e}"
    except Exception as e:  # noqa: BLE001
        log(f"LinkedIn remote search stopped: {type(e).__name__}")
        return out, f"stopped: {type(e).__name__}"
    return out, f"{len(out)} target-company roles in {len(seen)} remote results"


def remote_jobs(cache, now):
    """{company: [cards]} from the latest remote-India search and the job alert emails, when recent
    enough (CACHE_DAYS), and when the newest of them was read."""
    from datetime import timedelta
    cutoff = (now - timedelta(days=CACHE_DAYS)).isoformat(timespec="seconds")
    by, at = {}, None
    for key in (REMOTE_KEY, ALERTS_KEY):
        entry = cache.get(key) or {}
        if entry.get("checked_at", "") < cutoff:
            continue
        at = max(at or "", entry["checked_at"])
        for card in entry.get("jobs") or []:
            by.setdefault(card.get("target"), []).append(card)
    return by, at


def fresh_entry(cache, name, now):
    """A company's cached search if it is recent enough to use (CACHE_DAYS), else None."""
    from datetime import timedelta
    entry = cache.get(name)
    if entry and entry.get("checked_at", "") >= (now - timedelta(days=CACHE_DAYS)).isoformat(timespec="seconds"):
        return entry
    return None


def job_id(card):
    """LinkedIn's job number when the card links to /jobs/view/ (search and alert links differ in form)."""
    m = re.search(r"/jobs/view/(?:[^/?]*?-)?(\d{6,})", card.get("url") or card.get("id") or "")
    return m.group(1) if m else card.get("id")


def add_unique(*lists):
    out, seen = [], set()
    for lst in lists:
        for card in lst or []:
            k = job_id(card)
            if k not in seen:
                seen.add(k)
                out.append(card)
    return out


def needs_linkedin(rep):
    """LinkedIn is the only source when there is no usable feed, the site failed, or it returned nothing."""
    return rep.get("status") in ("not scanned", "error") or rep.get("fetched", 0) == 0


def search_name(c):
    return re.sub(r"\s*\(.*?\)", "", c["name"]).strip()


def scan_targets(targets, http, log=print):
    """targets: company dicts from config. Returns ({name: [raw jobs]}, [names checked], note)."""
    found = {c["name"]: [] for c in targets}
    names = all_names(targets)
    seen = set()
    done, checked = 0, []
    sess = _session(http)
    started = time.time()
    try:
        for c in targets:
            if time.time() - started > TIME_BUDGET:
                raise RateLimited(f"time budget of {TIME_BUDGET // 60} min used")
            for page in range(PAGES):
                params = _since({"keywords": f"data engineer {search_name(c)}", "location": "Maharashtra, India",
                                 "start": page * 10})
                cards = fetch_page(sess, params, http)
                for card in cards:
                    if card["id"] in seen:
                        continue
                    for name, alts in names.items():
                        how = name_match(alts, card["company"])
                        if how:
                            seen.add(card["id"])
                            card["name_match"] = how
                            found[name].append(card)
                            break
                if len(cards) < 10:
                    break
            done += 1
            checked.append(c["name"])
    except RateLimited as e:
        note = f"stopped after {done} of {len(targets)} companies: {e}"
        log(f"LinkedIn {note}")
        return found, checked, note
    except Exception as e:  # noqa: BLE001
        note = f"stopped after {done} of {len(targets)} companies: {type(e).__name__}: {str(e)[:120]}"
        log(f"LinkedIn {note}")
        return found, checked, note
    return found, checked, f"searched {done} companies"


def load_cache(path):
    try:
        with open(path, encoding="utf-8") as f:
            cache = json.load(f)
        return cache if isinstance(cache, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def save_cache(path, cache):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(dict(sorted(cache.items())), f, indent=0, ensure_ascii=False)


def merge_caches(*caches):
    """Per company, keep the most recently checked entry (so two writers never lose each other's work)."""
    out = {}
    for cache in caches:
        for name, entry in (cache or {}).items():
            if not isinstance(entry, dict):
                continue
            if name not in out or entry.get("checked_at", "") > out[name].get("checked_at", ""):
                out[name] = entry
    return out


def record(cache, found, checked, now):
    stamp = now.isoformat(timespec="seconds")
    for name in checked:
        cache[name] = {"checked_at": stamp, "jobs": found.get(name) or []}
    return cache


def run_fallback(targets, http, cache_path, now, keep=None):
    """Fill LinkedIn results for `targets` from the cache, searching only companies it hasn't covered lately.

    The refresh workflow normally keeps every company checked within FRESH_HOURS, so this
    usually searches few or none. Companies LinkedIn didn't let us check reuse results up to
    CACHE_DAYS old. Returns ({name: [raw jobs]}, {name: checked_at iso}, note).
    """
    from datetime import timedelta
    cache = load_cache(cache_path)
    fresh = (now - timedelta(hours=FRESH_HOURS)).isoformat(timespec="seconds")
    stale = [c for c in targets if (cache.get(c["name"]) or {}).get("checked_at", "") < fresh]
    stale.sort(key=lambda c: (cache.get(c["name"]) or {}).get("checked_at", ""))
    stale = stale[:SCAN_SEARCH_CAP]
    run_note = "searched 0 companies"
    if stale:
        found, checked, run_note = scan_targets(stale, http)
        record(cache, found, checked, now)
    cutoff = (now - timedelta(days=CACHE_DAYS)).isoformat(timespec="seconds")
    results, when = {}, {}
    for c in targets:
        entry = cache.get(c["name"])
        if entry and entry.get("checked_at", "") >= cutoff:
            results[c["name"]] = entry.get("jobs") or []
            when[c["name"]] = entry["checked_at"]
    live = {c["name"] for c in targets} | set(keep or []) | {REMOTE_KEY, ALERTS_KEY}  # keep cross-check results too
    save_cache(cache_path, {k: v for k, v in cache.items() if k in live and v.get("checked_at", "") >= cutoff})
    return results, when, coverage_note(targets, cache, now, run_note)


def coverage_note(targets, cache, now, run_note):
    """e.g. '45 of 45 companies checked in the last 24 h (this scan: searched 0 companies)'."""
    from datetime import timedelta
    fresh = (now - timedelta(hours=FRESH_HOURS)).isoformat(timespec="seconds")
    missing = [c["name"] for c in targets if (cache.get(c["name"]) or {}).get("checked_at", "") < fresh]
    note = f"{len(targets) - len(missing)} of {len(targets)} companies checked in the last {FRESH_HOURS} h"
    if missing:
        more = f" and {len(missing) - 8} more" if len(missing) > 8 else ""
        note += f"; not checked in {FRESH_HOURS} h: {', '.join(missing[:8])}{more}"
    return f"{note} (this scan: {run_note})"
