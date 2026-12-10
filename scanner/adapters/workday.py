"""Workday (*.myworkdayjobs.com) — the public CXS JSON API behind every Workday careers site.

Workday rate-limits hard (429), so each company is read with as few requests as possible:
- the India (or Pune/Mumbai) filter a company needs is worked out once and kept in
  data/workday_cache.json (src["_cache"] in, src["_plan"] out), so later scans skip the probe request;
  it is checked again every FACET_DAYS days, or at once when it suddenly finds nothing;
- companies with a long India list are narrowed to their Pune, Mumbai and remote-India locations
  (one location filter), so the short list can be read once instead of 9 search terms, each paged;
- a posting's exact date and cities (opened only for "30+ Days Ago" or "3 Locations" data roles) never
  change, so they are kept too (src["_details"] in, src["_details_new"] out) and opened only once.
"""
import re
from datetime import date, datetime, timezone

from ..filters import location_tags, title_match
from ..http import RateLimited

INDIA_ID = "c4f78be1a8f14da0ab49ce1162348a5e"  # Workday's global id for India
PAGE = 20
MAX_PAGES_PER_TERM = 50  # 1,000 postings per search term; a scan that still hits this is flagged
FULL_LIST_MAX = 150      # India postings: up to this many are all read (no search terms) and filtered here;
                         # above that, the per-term searches usually need fewer requests
LOCAL_MAX = 500          # Pune/Mumbai/remote-India postings (long India lists only): read them all up to this many
                         # (25 requests at most; the 9 term searches took ~70 for Citi's 433)
FACET_DAYS = 7           # a cached filter is worked out again after this many days
PLAN_VERSION = 2         # bump when the read-all limits change: cached 'terms' plans of older versions are worked out again
COUNTRY_RE = re.compile(r"^\s*(india|ind|in)\s*(\(.*\))?\s*$", re.I)
CITY_RE = re.compile(r"pune|mumbai|bombay|maharashtra|\bindia\b|\bind\b", re.I)
# Pune, Mumbai, Navi Mumbai and their usual office areas, as Workday location names spell them
LOCAL_RE = re.compile(r"pune|mumbai|bombay|maharashtra|thane|navi|hinjewadi|hinjawadi|kharadi|magarpatta|"
                      r"baner|yerwada|viman nagar|powai|airoli|goregaon|andheri|vikhroli|malad|bkc|bandra|"
                      r"lower parel|worli|ghansoli|belapur|vashi", re.I)
REMOTE_RE = re.compile(r"remote|work from home|\bwfh\b|virtual|home based|home-based", re.I)
INDIA_WORD_RE = re.compile(r"\bindia\b|\bind\b", re.I)
MULTI_RE = re.compile(r"^\d+\s+locations?$", re.I)
VAGUE_DATE_RE = re.compile(r"\d+\s*\+", re.I)  # "Posted 30+ Days Ago": the list doesn't say how old


def needs_detail(job):
    """Open a posting's own data only for roles we might keep: a data title, and either
    hidden cities ("3 Locations") or a vague date ("30+ Days Ago") on a Pune/Mumbai/remote role."""
    if not title_match(job["title"])[0]:
        return False
    loc = job["locations"][0] if job["locations"] else ""
    if MULTI_RE.match(loc.strip()):
        return True
    if VAGUE_DATE_RE.search(str(job.get("posted") or "")):
        tags, notes = location_tags(job["locations"], job.get("remote"), job.get("country"))
        return bool(tags or notes)
    return False


def _walk(facets):
    for f in facets or []:
        param = f.get("facetParameter", "")
        for v in f.get("values", []) or []:
            if "values" in v:  # nested facet group
                yield from _walk([v])
            else:
                yield param, v


def india_facets(facets):
    """Pick ONE facet filter that limits results to India (or failing that, to Indian cities).

    Only one facet parameter is applied: Workday ANDs different parameters together,
    so mixing a city facet with a region facet can wipe out every result.
    """
    values = list(_walk(facets))
    for param, v in values:  # Workday's own country id for India
        if v.get("id") == INDIA_ID:
            return {param: [v["id"]]}, f"{param}=India"
    for param, v in values:  # a facet value that is just "India"
        if COUNTRY_RE.match(v.get("descriptor") or "") and "location" in param.lower() or \
                ("country" in param.lower() and COUNTRY_RE.match(v.get("descriptor") or "")):
            return {param: [v["id"]]}, f"{param}={v.get('descriptor')}"
    by_param = {}
    for param, v in values:
        d = v.get("descriptor") or ""
        if "location" in param.lower() and CITY_RE.search(d) and "indiana" not in d.lower():
            by_param.setdefault(param, []).append(v)
    if by_param:
        param, vs = max(by_param.items(), key=lambda kv: len(kv[1]))
        names = ", ".join(v.get("descriptor", "") for v in vs[:6])
        return {param: [v["id"] for v in vs]}, f"{param} in [{names}{'…' if len(vs) > 6 else ''}]"
    return {}, "no India facet"


def local_facets(facets):
    """ONE location filter narrowed to Pune, Mumbai and Navi Mumbai, plus the India-wide and remote-India
    values of that same filter (they hold the remote roles). Values of one parameter are ORed together.
    Used only for companies whose India list is too long to read whole. ({}, "") when there is none."""
    by_param = {}
    for param, v in _walk(facets):
        d = v.get("descriptor") or ""
        if "location" not in param.lower() or "indiana" in d.lower():
            continue
        if LOCAL_RE.search(d) or COUNTRY_RE.match(d) or (REMOTE_RE.search(d) and INDIA_WORD_RE.search(d)):
            by_param.setdefault(param, []).append(v)
    # the parameter must hold real Pune/Mumbai values (a country parameter that only says "India" doesn't count)
    found = {p: vs for p, vs in by_param.items() if any(LOCAL_RE.search(v.get("descriptor") or "") for v in vs)}
    if not found:
        return {}, ""
    param, vs = max(found.items(), key=lambda kv: len(kv[1]))
    names = ", ".join(v.get("descriptor", "") for v in vs[:6])
    return {param: [v["id"] for v in vs]}, f"{param} in [{names}{'…' if len(vs) > 6 else ''}]"


def location_params(facets):
    """'param (n values)' for every location-like filter: shown when no India filter was found, so one can
    be set by hand in config/companies.yaml (facet: {param: [ids]})."""
    out = {}
    for param, _ in _walk(facets):
        if any(w in param.lower() for w in ("location", "country", "region")):
            out[param] = out.get(param, 0) + 1
    return ", ".join(f"{p} ({n} values)" for p, n in out.items())[:200]


def _today():
    return datetime.now(timezone.utc).date()


def cache_ok(plan, today=None):
    """A cached filter is used when it has the expected shape and was worked out in the last FACET_DAYS days."""
    try:
        checked = date.fromisoformat(plan["checked"])
        if plan["mode"] == "terms" and plan.get("v") != PLAN_VERSION:
            return False  # chosen under older limits: it may now be read in full
        return isinstance(plan["applied"], dict) and plan["mode"] in ("all", "terms") and \
            ((today or _today()) - checked).days < FACET_DAYS
    except (KeyError, TypeError, ValueError):
        return False


def work_out_filter(http, api, today=None):
    """Probe the site once and choose how to read it. Returns (plan, first page or None):
    plan = {applied, how, mode ('all' = read every posting once, 'terms' = per-term searches), max, checked}."""
    first = http.post_json(api, {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    facets = first.get("facets")
    checked = (today or _today()).isoformat()
    applied, how = india_facets(facets)
    if not applied:
        params = location_params(facets)
        return {"applied": {}, "how": how + (f"; location filters: {params}" if params else ""), "mode": "terms",
                "max": 0, "checked": checked, "v": PLAN_VERSION}, None
    page = http.post_json(api, {"appliedFacets": applied, "limit": PAGE, "offset": 0, "searchText": ""})
    if (page.get("total") or 0) <= FULL_LIST_MAX:
        return {"applied": applied, "how": how, "mode": "all", "max": FULL_LIST_MAX, "checked": checked, "v": PLAN_VERSION}, page
    local, lhow = local_facets(facets)
    if local and local != applied:
        lpage = http.post_json(api, {"appliedFacets": local, "limit": PAGE, "offset": 0, "searchText": ""})
        lt = lpage.get("total") or 0
        if lt:
            return {"applied": local, "how": lhow, "mode": "all" if lt <= LOCAL_MAX else "terms",
                    "max": LOCAL_MAX, "checked": checked, "v": PLAN_VERSION}, lpage
    params = location_params(facets)
    note = f"{page.get('total') or 0} India postings, no Pune/Mumbai filter found" + (f" among: {params}" if params else "")
    return {"applied": applied, "how": how, "mode": "terms", "max": FULL_LIST_MAX, "checked": checked, "v": PLAN_VERSION,
            "note": note}, page


def scan(src, http, terms=None):
    from . import SEARCH_TERMS
    terms = terms or src.get("terms") or SEARCH_TERMS
    host, tenant, site = src["host"], src["tenant"], src["site"]
    api = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"

    def page_of(applied, offset, text=""):
        return http.post_json(api, {"appliedFacets": applied, "limit": PAGE, "offset": offset, "searchText": text})

    # how to read this site: a filter set by hand in the config, the cached one, or worked out now
    page, cached = None, False
    if src.get("facet"):
        plan = {"applied": src["facet"], "how": "facet set in config", "mode": "all", "max": LOCAL_MAX}
    elif cache_ok(src.get("_cache")):
        plan, cached = dict(src["_cache"]), True
    else:
        plan, page = work_out_filter(http, api)
    if plan["mode"] == "all" and page is None:
        page = page_of(plan["applied"], 0)
        if cached and not (page.get("total") or 0):  # a cached filter that suddenly finds nothing: work it out again
            plan, page = work_out_filter(http, api)
            cached = False
    if not src.get("facet"):
        src["_plan"] = plan  # saved to data/workday_cache.json by the scan
    applied, how = plan["applied"], plan["how"] + (f"; {plan['note']}" if plan.get("note") else "") + \
        (" (cached filter)" if cached else "")
    src["_note"] = how

    seen, capped = {}, []

    def keep(posts):
        for p in posts:
            path = p.get("externalPath")
            if path and path not in seen:
                seen[path] = p

    # Workday rate-limits hard, so ask as little as possible. When the filtered list is short, read every
    # posting once (about total / 20 requests) and let the title filter pick the data roles, instead of
    # one search per term (9 terms, each paged).
    total = (page or {}).get("total") or 0
    if plan["mode"] == "all" and total > max(plan.get("max") or 0, FULL_LIST_MAX) * 2:
        plan["mode"] = "terms"  # the list has grown a lot since the filter was chosen: search by term instead
    if plan["mode"] == "all":
        keep(page.get("jobPostings") or [])
        offset = PAGE
        while offset < total:
            posts = page_of(applied, offset).get("jobPostings") or []
            if not posts:
                break
            keep(posts)
            offset += PAGE
        src["_note"] = f"{how}; read all {total} India postings"
        terms = []
    for term in terms:
        offset, total = 0, None
        for n in range(MAX_PAGES_PER_TERM):
            data = page_of(applied, offset, term)
            if total is None:
                total = data.get("total") or 0
            posts = data.get("jobPostings") or []
            keep(posts)
            offset += PAGE
            if not posts or offset >= total:
                break
            if n == MAX_PAGES_PER_TERM - 1:
                capped.append(f"'{term}' stopped at {offset} of {total}")
    if capped:
        src["_capped"] = capped  # paging cap hit: some postings were never read

    known, new = src.get("_details") or {}, {}
    jobs, details_ok = [], True
    for path, p in seen.items():
        loc = p.get("locationsText") or ""
        job = {
            "id": path, "title": p.get("title", ""), "locations": [loc],
            "url": f"https://{host}/en-US/{site}{path}", "posted": p.get("postedOn"),
            "remote": (p.get("remoteType") or "").lower().startswith("remote") or None,
            "country": "India" if plan["how"] == "country=India" else None,
        }
        # "3 Locations" hides the cities and "30+ Days Ago" hides the date: the posting's own
        # data has both (location + additionalLocations, and startDate, the exact posting date)
        if needs_detail(job):
            got = known.get(job["url"])
            if got is None and details_ok:
                try:
                    info = http.get_json(f"https://{host}/wday/cxs/{tenant}/{site}{path}").get("jobPostingInfo", {})
                    got = {"locations": [info.get("location", "")] + list(info.get("additionalLocations") or []),
                           "posted": info.get("startDate"),
                           "remote": info["remoteType"].lower().startswith("remote") if info.get("remoteType") else None,
                           "at": _today().isoformat()}
                    new[job["url"]] = got
                except RateLimited:  # keep what we have; don't wait out a 429 for every posting
                    details_ok = False
                except Exception:  # noqa: BLE001 - keep the posting with what we have
                    pass
            if got:
                if MULTI_RE.match(loc.strip()) and any(got.get("locations") or []):
                    job["locations"] = [x for x in got["locations"] if x]
                job["posted"] = got.get("posted") or job["posted"]
                if got.get("remote") is not None:
                    job["remote"] = got["remote"]
        jobs.append(job)
    if new:
        src["_details_new"] = new  # saved to data/workday_cache.json by the scan
    return jobs
