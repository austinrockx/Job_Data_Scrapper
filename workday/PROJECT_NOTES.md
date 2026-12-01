# Workday-platform scraper — Project Notes

One of two independent scraper versions in this repo, split by ATS
platform — see `../PROJECT_NOTES.md` for the overview and how this
relates to `../eightfold/`. This version scrapes companies whose careers
sites run on Workday, via its public CXS JSON API, and writes the
no-clearance results to a combined CSV.

## Companies supported

| Company | Tenant | Pod | Site |
|---|---|---|---|
| Boeing | `boeing` | `wd1` | `EXTERNAL_CAREERS` |

Other Workday-based primes identified but **not yet added**: RTX
(Raytheon/Collins/Pratt & Whitney), GDIT (General Dynamics IT) — each is a
different Workday tenant with its own facets and likely its own
clearance-field wording; don't assume Boeing's regex/keywords transfer
without checking live postings first.

## How it works

- **Listing**: `POST {base_url}/wday/cxs/{tenant}/{site}/jobs` with body
  `{"appliedFacets": {}, "limit": 20, "offset": N, "searchText": ""}`.
  `limit` is hard-capped at 20 — Workday returns HTTP 400 for anything
  higher, not a silent clamp. Paginated concurrently with a retry pass,
  same pattern as the Eightfold version.
- **Detail**: `GET {base_url}/wday/cxs/{tenant}/{site}{externalPath}`
  (the `externalPath` from each listing item, appended directly). Cached
  to `.job_cache/boeing/<jobReqId>.json`.
- **Entry-level filter — the main known weak point.** Workday has no
  server-side experience-level facet like Eightfold's
  `filter_experience_level=Entry`. `companies.py`'s
  `entry_level_keywords` list (`"entry level"`, `"associate"`, `"early
  career"`, `"new grad"`, `"intern"`) is matched against each posting's
  **title** client-side. Boeing often bundles multiple levels into one
  req title (e.g. *"Design Engineer (Associate, Experienced, or
  Senior)"*), which the "associate" keyword happens to catch, but this is
  fundamentally fuzzier than Eightfold's filter — it can both miss
  genuinely entry-level postings that don't use any of these words and
  include senior-leaning roles that happen to say "Associate Director" or
  similar. **If results look off, tune this list first** — check a sample
  of what got included/excluded against the live postings.
- **Clearance signal**: a labeled field embedded in the job description
  (`Security Clearance: <value>`), confirmed against two live postings:
  - `"Security Clearance: This position does not require a Security Clearance."` → No
  - `"Security Clearance: This position requires the ability to obtain a U.S. Security Clearance..."` → Yes
  `extract_clearance()` in `job_scraper.py` flattens whitespace, captures
  the text between `Security Clearance:` and the next labeled field
  (`Visa Sponsorship:` or `Shift:`), then checks for "does not require".
  No match at all → `Unknown`.
- **No `department` field** anywhere in Workday's listing or detail
  payload, unlike Eightfold — the output CSV simply doesn't have that
  column for this version.
- **`posted_date`** is derived from Workday's relative `postedOn` text
  (`"Posted Today"`, `"Posted N Days Ago"`) via `parse_posted_date()`,
  since there's no raw timestamp like Eightfold's `postedTs`. Approximate
  by design.

## Scale / rate-limiting notes

Boeing's full catalog is ~730 postings total (way under Workday's
documented 2,000-result ceiling, so no facet-splitting workaround needed
for this company). Even so, a cold run of the ~160 entry-level-keyword
matches took about 20 minutes — Boeing's Workday tenant throttles detail
fetches noticeably (429s), similar to Eightfold's WAF behavior. One
posting failed permanently after 6 retries in the first real run; it's
bucketed as an `Error` in stdout, not silently dropped, and simply isn't
in any output CSV for that run — a re-run will retry it from scratch
since detail-fetch failures aren't cached.

## Files

| File | Purpose |
|---|---|
| `companies.py` | Per-company Workday config (tenant/pod/site, entry-level keywords). |
| `job_scraper.py` | The scraper. Run with `python job_scraper.py [--companies boeing]`. |
| `.job_cache/<key>/` | Cached detail responses per company, keyed by `jobReqId`. |
| `entry_level_no_clearance.csv` | Main output. |
| `entry_level_unknown_clearance.csv` | Ambiguous clearance signal — manual review. |
| `entry_level_forbidden.csv` | 403s from the detail endpoint (none observed yet for Boeing). |
