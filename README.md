# job-scanner

Daily scan of target companies' own careers sites for data-engineering roles in **Pune, Mumbai,
Navi Mumbai and Remote (India)**, published as a filterable job board.

```
GitHub Actions (6 AM + 3 PM IST, retries 7:00 + 3:30)  ──commits──▶  data/jobs.json, data/scan_report.json, data/descriptions.json, board/index.html
linkedin-refresh (every hour)                          ──commits──▶  data/linkedin_cache.json, data/descriptions.json (LinkedIn fallback + cross-check)
  └─ starts retry-failed (about hourly, while sites fail) ──commits──▶  data/jobs.json, data/scan_report.json, data/workday_cache.json, board/index.html
Scheduled Claude task (daily 8 AM + 4 PM IST)          ──reads──▶  reviews flagged rows, publishes the board, sends a summary
```

Both workflows are also started by a free external cron (cron-job.org), because GitHub's own
schedule runs late or not at all when it is busy; whichever trigger comes second skips itself.
The retry workflow needs no cron of its own: linkedin-refresh starts it. Setup:
[docs/scheduling.md](docs/scheduling.md).

### Rate limits

- **Workday** (about 65 companies) limits requests per IP address, and GitHub's runners are often
  blocked outright, so Workday requests go through a Cloudflare relay ([docs/cloudflare-relay.md](docs/cloudflare-relay.md))
  and are scanned in 2 waves of 8 parallel jobs. Workday sites are scanned two at a time per job, all
  their requests share one pacer (0.8 s apart), and a 429 pauses every Workday request for about 15 s
  before one more try (`scanner/http.py`, `polite=True`). Workday gets 10 minutes in all; sites not
  reached by then are skipped.
- **Asking Workday as little as possible** (`scanner/adapters/workday.py`, `data/workday_cache.json`):
  each site's India filter is worked out once and cached (checked again weekly, or at once if it
  suddenly finds nothing), so scans skip that probe request. A company whose India list has at most
  150 postings is read once in full and filtered here. A longer list is narrowed to its Pune, Mumbai
  and remote-India locations and that short list is read once (up to 500 postings), instead of 9
  search terms each paged; only if even that is longer, the term searches run inside the city filter.
  A posting's exact date and cities (opened only for data roles that say "30+ Days Ago" or
  "3 Locations") are cached too, so each posting is opened once, not every scan. A filter can also
  be set by hand: `facet: {param: [ids]}` on the Workday source in `config/companies.yaml` (the scan
  report lists a site's location filters when it finds no India one). `meta.workday_requests` is the
  total per scan (about 600 before these changes).
- **When a Workday site still fails:** it gets a second try 90 seconds after the first pass
  (5 minutes at most), then the hourly `retry-failed` workflow keeps trying it (below). Meanwhile it
  keeps the roles of its last successful read for up to 7 days (`carried_from` on the role, `carried`
  in the scan report, `companies_carried` in the meta), and LinkedIn adds only roles those don't cover.
- **LinkedIn** stops at the first 429 and keeps what it found. The daily scan searches at most
  6 companies itself (oldest check first); the hourly refresh does the rest.

## What's where

| Path | What it is |
| --- | --- |
| `config/companies.yaml` | The target companies and which careers platform each one's jobs come from |
| `scanner/run.py` | Runs every company, applies the filters, writes `data/` |
| `scanner/filters.py` | Title, location and recency rules (Part 1 of the prompt): roles posted in the last 365 days (`RECENCY_DAYS`) |
| `scanner/dates.py` | Fills in dates the careers-site list didn't give, from the posting page's hidden `datePosted` |
| `scanner/adapters/` | One reader per careers platform (Workday, Greenhouse, Lever, Ashby, Oracle, Eightfold, SuccessFactors, Avature, Rippling, …) |
| `scanner/linkedin.py` | LinkedIn's public job search, matched by company name: the only source for companies whose own site gave nothing, and a cross-check for every other company (roles their site scan missed are added as "missed by careers site"); plus a remote-India search |
| `scanner/linkedin_refresh.py`, `.github/workflows/linkedin-refresh.yml` | Searches LinkedIn for 8 companies every hour and keeps `data/linkedin_cache.json` fresh for the next scan: fallback companies about twice a day, at least a third of the searches for the cross-check, and the remote-India search twice a day; also looks up a few job descriptions the careers sites didn't give (same company and title only) |
| `scanner/descriptions.py` | Saves each board role's full job description to `data/descriptions.json`, once per role: careers site first (in the daily scan), LinkedIn as the fallback (in linkedin-refresh, up to 3 tries). The scheduled Claude task reads it to pick each role's top 10 skills |
| `scanner/board.py`, `board/template.html` | Builds the job-board page (Parts 2–3 of the prompt) |
| `prompt/job_board_prompt.md` | The full spec: sources, filters, page structure, design |
| `data/jobs.json` | Today's matching roles (with `new` and `flags`) |
| `data/scan_report.json` | Per-company status: ok / partial / error / not scanned, with counts, examples of near misses, `alerts` and the LinkedIn cross-check result |
| `data/rejected.json` | Every role with a data title that was dropped, and why (city, older than 365 days with its date, …): the answer to "why isn't this role on the board?" |
| `data/history.json` | Each company's posting count for its last 14 successful reads (scans and retries); a big drop (or Workday paging cut short) shows up in `meta.scanner_alerts` and the board footer. Also tells a failed site how old its last good read is (carried roles, blind spots) |
| `data/workday_cache.json` | Per Workday site: the India / Pune-Mumbai filter to use (`plans`); per posting: its exact date and cities once opened (`details`). Written by the scan and retry-failed |
| `docs/scheduling.md` | One-time setup of the free external cron that starts both workflows on time |
| `data/seen.json` | When each role was first seen (drives the NEW tag) |
| `data/descriptions.json` | Full description per role URL: status `ok`, `needs_linkedin` (waiting for the LinkedIn lookup) or `failed` (not found anywhere) |
| `probe/` | Maintenance helper for checking new careers endpoints from GitHub Actions |

## Run it

- **Now:** Actions tab → *daily-job-scan* → *Run workflow*.
- **Locally:** `pip install -r requirements.txt && python -m scanner.run && python -m scanner.board`
  (`--only "Citi,Barclays" --debug` to test a few companies).
- **Tests:** `python -m pytest tests`

## Add or fix a company

Edit `config/companies.yaml`. The header of that file shows how to read platform ids off a careers
URL. A company with no `sources` is still listed on the board under "not scanned automatically" with a
link, so it is never silently skipped. Check `data/scan_report.json` after the next run: `fetched` is
how many India postings were read, `title_matches` how many had a data title, and
`rejected_examples` shows near misses (wrong city or older than 365 days); `data/rejected.json` has all of them.

## Retrying failed sites, relay check, multi-location roles

- `retry-failed` workflow (about hourly, between the scans): `python -m scanner.retry_failed` scans again the sites
  that failed in the last scan (longest-failing first, up to 15 at a time). It is started by the linkedin-refresh
  workflow (job `retry-sites`), which the external cron starts on time every hour, whenever the latest scan still has
  failed sites; GitHub's own schedule is only a backup (a scheduled run skips itself if a retry started in the last
  40 minutes). No retry is started between 00:00-01:45 and 09:00-10:45 UTC, around the scans. A site that answers
  replaces its carried or missing roles in `data/jobs.json` and `data/scan_report.json` and is logged in
  `data/history.json` as a successful read; `meta.retried_at` / `meta.retried_ok` say what it did and
  `meta.generated_at` (the scan time) is left alone.
- **Blind spots** (`meta.blind_spots`, recomputed by every scan and retry): companies that neither their careers
  site (`data/history.json`) nor LinkedIn (`data/linkedin_cache.json`) has been read for in 36 hours
  (`BLIND_HOURS` in `scanner/run.py`). A site that failed today but was read within 36 hours is not one: its
  roles are carried forward and the retries keep trying it. This is the list worth acting on; the summary
  shows it instead of every site that failed once.
- `python -m scanner.relay_check` calls the Cloudflare relay without a target: 400 = healthy, 403 = key mismatch,
  connection error / 5xx = relay down. The scan runs it first (warning in the run summary) and relay failures are
  recorded in `scan_report.json` as `relay unreachable: ...` instead of a bare retry error.
- A role whose site only says "Multiple Locations" is checked against the "Location(s)" list on its posting page
  (once `data/descriptions.json` has it): it gets the real city tags, or is dropped when none is Pune, Mumbai,
  Navi Mumbai or remote India.

