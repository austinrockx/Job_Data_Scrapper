# Job Data Scraper — Overview

Two independent, self-contained scraper versions, split by which ATS
(applicant tracking system) platform a company's careers site runs on.
Each folder has its own `companies.py` config, `job_scraper.py`, cache
dir, and output CSVs — run each from inside its own folder.

By design, there are only ever these two versions. A company on a third
platform (SAP SuccessFactors, iCIMS, etc.) is future work, not an
automatic third folder.

| Folder | Platform | Companies | Status |
|---|---|---|---|
| `eightfold/` | Eightfold AI | Northrop Grumman, Lockheed Martin | Mature — see `eightfold/PROJECT_NOTES.md` |
| `workday/` | Workday (CXS API) | Boeing, RTX, GDIT | New — see `workday/PROJECT_NOTES.md` |

## Shared design, independently implemented per platform

Both versions converged on the same patterns (worth keeping in sync if one
gets improved):

- A `Company` dataclass in `companies.py` per platform, holding only the
  fields that platform's API needs (Eightfold: tenant domain + base URL;
  Workday: tenant/pod/site). Adding a company on an already-supported
  platform is a config entry, not new code.
- Per-company response caching under `.job_cache/<key>/`, written
  atomically (temp file + rename) so a killed run never corrupts the
  cache, and letting re-runs resume without re-hitting the network for
  postings already seen.
- Listing pagination fetched *concurrently* (small thread pool) with a
  sequential retry pass for any pages a transient WAF/rate-limit block
  drops — both platforms' public APIs throttle aggressively enough that
  this matters, not just a performance nicety.
- `write_outputs` merges new results with whatever's already in the
  combined CSVs for companies *not* included in the current run, so
  `--companies <subset>` never clobbers other companies' rows.
- Three output buckets: `entry_level_no_clearance.csv` (the useful one),
  `entry_level_unknown_clearance.csv` (ambiguous signal, manual review),
  `entry_level_forbidden.csv` (403s).

## Known cross-cutting limitation

Clearance detection is bespoke per company (regex over embedded
description text, or a structured field, depending on what that
company's postings actually expose) — there's no universal signal across
companies, let alone platforms. Whenever a new company is added, sample a
few real postings (both "requires clearance" and "doesn't") before trusting
the classifier, the way the Lockheed "Nil" miss and the Boeing wording
were both caught by spot-checking live data during development.
