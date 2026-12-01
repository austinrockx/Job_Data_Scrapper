# Eightfold-platform scraper — Project Notes

One of two independent scraper versions in this repo, split by ATS platform
— see `../PROJECT_NOTES.md` for the overview and how this relates to
`../workday/`. This version scrapes companies whose careers sites run on
Eightfold AI, classifies postings by clearance requirement, and writes the
no-clearance results to a combined CSV across every configured company.

## Companies supported

Both currently run on the same ATS platform — Eightfold AI — just different
tenants, so one scraping engine (`job_scraper.py`) covers both. They signal
clearance differently, which is why each has its own `clearance_strategy`
in `companies.py`:

| Company | Tenant | Clearance signal |
|---|---|---|
| Northrop Grumman | `jobs.northropgrumman.com` | Embedded in the job description text: `CLEARANCE REQUIRED FOR START: Yes/No`, with a `CLEARANCE TYPE: <value>` fallback. |
| Lockheed Martin | `lockheedmartin.eightfold.ai` | Structured custom field on the detail response, `efcustomTextCustclearancepriortostart` (e.g. `"None"`, `"Nil"`, `"Interim Secret"`, `"Secret"`...). |

Both strategies end up checking the resolved value against the same
"no clearance" allowlist (`NO_CLEARANCE_TYPE_VALUES_RE` in `job_scraper.py`):
none, nil, n/a, not required, not applicable, public trust. Lockheed alone
has surfaced 22 distinct clearance-field values across ~6,800 postings —
worth re-auditing (`python3 -c` scan over `.job_cache/lockheed/*.json` for
unique `efcustomTextCustclearancepriortostart` values) if a company gets
added whose values don't fit this allowlist cleanly.

**Companies on other ATS platforms are not supported yet** — they'd need a
different scraping engine, not just a new `companies.py` entry:
- Boeing, RTX (Raytheon/Collins/Pratt & Whitney), GDIT — Workday, via its
  public `/wday/cxs/{tenant}/{site}/jobs` JSON API.
- L3Harris — SAP SuccessFactors behind a Radancy TalentBrew front-end.
- GD Missions Systems, Electric Boat — iCIMS.

## What it does

`job_scraper.py` runs end-to-end per company (sequentially, to keep
rate-limiting simple per tenant), then writes one combined set of outputs:

1. **Crawls the search API** at `/api/pcsx/search`, paginating through every
   posting visible to a logged-out user, filtered to `Entry` experience
   level client-side via the API's own filter param.
2. **Fetches the full detail record** for each candidate via
   `/api/pcsx/position_details`, with responses cached to
   `.job_cache/<company_key>/` so re-runs cost nothing on the network for
   already-seen postings.
3. **Classifies clearance** per the company's `clearance_strategy` (see
   table above).
4. **Writes three combined CSVs**, each with a `company` column:
   - `entry_level_no_clearance.csv` — the working list
   - `entry_level_unknown_clearance.csv` — ambiguous/missing clearance
     signal, worth a manual click-through
   - `entry_level_forbidden.csv` — postings whose detail endpoint 403'd
     (likely internal-only or withdrawn)

   A bucket's CSV is only rewritten when that run finds at least one row in
   it — delete the file manually if a previous run's bucket is now empty.

## Output columns (no-clearance CSV)

`company`, `req_id`, `title`, `department`, `location`,
`work_location_option`, `posted_date`, `url`, `full_description`.

The full job description is kept as one column rather than parsed into
sub-sections (roles/basic quals/preferred quals) — section-heading parsing
was previously ~38% unreliable because many postings never use a
recognizable duties heading at all. Keeping the full text avoids that
failure mode entirely; use the `url` column or search within
`full_description` instead.

## Scale notes

Lockheed's "Entry" filter alone returns ~6,800 postings (vs. NGC's ~580) —
a full cold run (empty `.job_cache/`) takes on the order of 2+ hours at the
default `MAX_WORKERS=3` / per-request jitter, due to Eightfold's aggressive
rate limiting (frequent 429s with multi-second-to-minute backoff, especially
on Lockheed's tenant). Warm-cache re-runs (classifier tweaks, etc.) are fast
— only the listing pagination hits the network, detail fetches are all
cache reads.

Use `--companies ngc` or `--companies lockheed` to scrape just one company
while iterating.

## Files

| File | Purpose |
|------|---------|
| `companies.py` | Per-company config (tenant URL/domain, clearance strategy). Extension point for new Eightfold-hosted companies. |
| `job_scraper.py` | The scraper. Run with `python job_scraper.py [--companies ngc,lockheed]`. |
| `.job_cache/<key>/` | One JSON per posting per company, cached `position_details` responses. Safe to delete a company's subfolder to force a re-fetch for that company only. |
| `entry_level_no_clearance.csv` | Main output — entry-level, no-clearance roles across all companies. |
| `entry_level_unknown_clearance.csv` | Ambiguous clearance signal — manual review. |
| `entry_level_forbidden.csv` | 403s from the detail endpoint. |

## Known limitations

- NGC postings where duties are written as prose with no heading still have
  no separately-parsed "roles" text — not an issue anymore since we keep
  the full description, but worth knowing if full-text search misses a
  posting that uses unusual phrasing.
- A handful of listing entries 404 on detail fetch between the listing call
  and the detail call (postings closing mid-scrape) — expected churn at
  this volume, not a bug. These show up in the run's stdout as `Error`
  entries, not written to any CSV.
- The scraper is read-only on both APIs — no auth, no submissions.
