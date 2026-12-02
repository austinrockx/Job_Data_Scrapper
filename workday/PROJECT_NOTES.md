# Workday-platform scraper — Project Notes

One of two independent scraper versions in this repo, split by ATS
platform — see `../PROJECT_NOTES.md` for the overview and how this
relates to `../eightfold/`. This version scrapes companies whose careers
sites run on Workday, via its public CXS JSON API, and writes the
no-clearance results to a combined CSV.

## Companies supported

| Company | Tenant | Pod | Site | Clearance strategy |
|---|---|---|---|---|
| Boeing | `boeing` | `wd1` | `EXTERNAL_CAREERS` | `security_clearance_field` |
| RTX (Raytheon/Collins/Pratt & Whitney) | `globalhr` | `wd5` | `REC_RTX_Ext_Gateway` | `security_clearance_type_field` |
| GDIT (General Dynamics IT) | `gdit` | `wd5` | `External_Career_Site` | `clearance_level_fields` |

RTX's own Workday tenant slug is `globalhr`, not `rtx` — confirmed live
against the public CXS API; `key="rtx"` in `companies.py` is just our
internal id (cache dir + CSV `company` column), unrelated to the tenant
slug. RTX is also ~5.6x the scale of Boeing (~4,290 total postings vs.
~760), so expect listing pagination and rate-limiting to take
proportionally longer.

**GDIT needs much more caution than Boeing/RTX — read this before
re-scraping it.** Its tenant doesn't throttle like the others: instead of
clean HTTP 429s with `Retry-After`, it was observed silently degrading
responses after a handful of requests at Boeing/RTX-normal pace — HTTP
200, but `total` dropped sharply (e.g. 841 → 127) and every `jobPostings`
entry shrank to just `{"bulletFields": [...]}` with `title`/`externalPath`/
etc. missing. This persisted through a 20s cooldown and a realistic
browser `User-Agent`, so treat it as a longer-duration throttle/WAF state,
not a per-request block. A full scrape (60 listing pages + ~29 detail
fetches) completed cleanly at `LISTING_WORKERS=1`, `MAX_WORKERS=1`,
`DETAIL_JITTER_*_SEC=(2.0, 4.0)` — these are *not* the module's shared
defaults (which stay tuned for Boeing/RTX); GDIT was run via a small
wrapper script that monkey-patches those constants rather than lowering
them globally. If re-scraping GDIT, do the same (or add a per-company
pacing override to `companies.py` if this becomes permanent), and treat a
response with `total` far below a previously-seen value, or postings
missing `title`/`externalPath`, as a throttle signal — not as real data.

GDIT also needed its own entry-level signal, not just its own clearance
wording: unlike Boeing/RTX, most GDIT titles don't use words like
"associate" or "entry level" at all — they use trailing Roman-numeral
tiers instead (e.g. *"Information Systems Security Officer (ISSO) I"* vs.
`... II` / `... III`, confirmed by pulling the full ~1,186-title listing
and sampling). `entry_level_keywords` alone only caught 5/1,186 postings —
suspiciously low next to Boeing's 22% and RTX's 1.6% — so `companies.py`
gained a second, optional `entry_level_title_regex` field: a case-sensitive
regex matched against the *raw* (non-lowercased) title, for exactly this
kind of non-word signal. GDIT's is `r"\bI\b"` (word-boundaried so it can't
match inside `II`/`III`/`IV`); after adding it, matches went to 29/1,186,
all plausible on inspection. Don't assume this regex is the right one for
a future Workday company — it's specific to GDIT's title convention.

Don't assume Boeing's or RTX's regex/keywords transfer to a new company
without checking live postings first — that's exactly what differed
between Boeing, RTX, and GDIT (three different clearance-field wordings,
two different entry-level signal types, and now two different
rate-limiting behaviors).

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
  **title** client-side (word-boundaried, case-insensitive). Boeing often
  bundles multiple levels into one req title (e.g. *"Design Engineer
  (Associate, Experienced, or Senior)"*), which the "associate" keyword
  happens to catch, but this is fundamentally fuzzier than Eightfold's
  filter — it can both miss genuinely entry-level postings that don't use
  any of these words and include senior-leaning roles that happen to say
  "Associate Director" or similar (a `SENIOR_TITLE_EXCLUDE_RE` in
  `job_scraper.py` filters out that specific "Associate
  Director/VP/General Counsel/Principal/Partner/Fellow" pattern, caught by
  RTX spot-checking — 28/57 of its first no-clearance run were exactly
  this). GDIT needed a second mechanism entirely: a per-company, optional
  `entry_level_title_regex` — a case-*sensitive* regex against the raw
  title, for companies whose junior signal isn't a word at all (GDIT uses
  trailing Roman-numeral tiers, `entry_level_title_regex=r"\bI\b"`).
  **If results look off for a new company, tune these first** — check a
  sample of what got included/excluded against the live postings, and
  don't assume either mechanism (keyword list or title regex) carries over
  as-is.
- **Clearance signal**: a labeled field embedded in the job description —
  but each tenant words it differently, so `extract_clearance()` dispatches
  on `company.clearance_strategy`:
  - Boeing (`security_clearance_field`): `Security Clearance: <value>`,
    confirmed against two live postings:
    - `"Security Clearance: This position does not require a Security Clearance."` → No
    - `"Security Clearance: This position requires the ability to obtain a U.S. Security Clearance..."` → Yes
    Captures text between `Security Clearance:` and the next labeled field
    (`Visa Sponsorship:` or `Shift:`), then checks for "does not require".
  - RTX (`security_clearance_type_field`): a *different* structured block —
    `Security Clearance Type: <value>` followed by `Security Clearance
    Status: <value>` — confirmed against two live postings:
    - `"Security Clearance Type: None/Not Required"` → No
    - `"Security Clearance Type: DoD Clearance: Secret"` → Yes
    Captures text between `Security Clearance Type:` and
    `Security Clearance Status:`, then checks the value against
    none/not required/n/a.
  - GDIT (`clearance_level_fields`): a *third* distinct shape — a pair of
    fields, `Clearance Level Must Currently Possess: <value>` /
    `Clearance Level Must Be Able to Obtain: <value>`, immediately
    followed by a separate `Public Trust/Other Required: <value>` field —
    confirmed against live postings:
    - Both `"None"` → No, **even when** `Public Trust/Other Required`
      names a real background-check tier (e.g. `"NACLC (T3)"`,
      `"BI Full 6C (T4)"`) — same treatment as NGC/Lockheed's "Public
      Trust" allowlist entry in the Eightfold version.
    - Both `"Top Secret/SCI"` → Yes
    Captures both "Clearance Level" values (stopping at `Public Trust`),
    then checks whether *both* match none/n/a/not applicable.
  Any strategy: no match at all → `Unknown`.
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
