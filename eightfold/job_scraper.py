#!/usr/bin/env python3
"""
Entry-level job scraper for defense primes on the Eightfold AI platform.

Scrapes each company configured in companies.py (currently Northrop Grumman
and Lockheed Martin, both Eightfold tenants) for entry-level job postings,
fetches each detail page, and filters to those that don't require security
clearance to start.

Companies signal clearance differently even on the same platform:
  - NGC embeds a structured line in the job description:
        "CLEARANCE REQUIRED FOR START: Yes"  (or "No")
    with a "CLEARANCE TYPE: <value>" fallback for postings that omit it.
  - Lockheed exposes it as a custom field on the detail response instead
    (e.g. efcustomTextCustclearancepriortostart: ["None"] or ["Interim Secret"]).
See companies.py for the per-company clearance_strategy that picks between
these.

Output (combined across all companies, with a "company" column):
    entry_level_no_clearance.csv      - jobs classified "No"
    entry_level_unknown_clearance.csv - jobs where the signal was missing/ambiguous
    entry_level_forbidden.csv         - jobs whose detail endpoint 403'd

Stdlib-only; no pip install needed.
"""

import argparse
import csv
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from html import unescape

from companies import COMPANIES, COMPANIES_BY_KEY

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------

PAGE_SIZE   = 10                          # Eightfold caps these tenants at 10/page
MAX_WORKERS = 3                           # Eightfold rate-limits aggressively; keep low
REQUEST_TIMEOUT_SEC = 30
LISTING_WORKERS = 4                       # listing pages are lighter than detail fetches
DETAIL_JITTER_MIN_SEC = 0.25              # per-worker delay before each detail fetch
DETAIL_JITTER_MAX_SEC = 0.60

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
NO_CSV         = os.path.join(OUT_DIR, "entry_level_no_clearance.csv")
UNKNOWN_CSV    = os.path.join(OUT_DIR, "entry_level_unknown_clearance.csv")
FORBIDDEN_CSV  = os.path.join(OUT_DIR, "entry_level_forbidden.csv")
CACHE_ROOT     = os.path.join(OUT_DIR, ".job_cache")  # per-company subdir, lets reruns resume

HEADERS_BASE = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (compatible; job-scraper/1.0)",
}

# NGC uses two parallel clearance boilerplates depending on the posting:
#
#   1. "CLEARANCE REQUIRED FOR START: Yes/No" — used on most US postings.
#      This is the authoritative signal when present.
#
#   2. "CLEARANCE TYPE: <value>" — used on Australian/UK postings and some
#      US SAP/contingent contracts. Used INSTEAD of the line above when
#      NGC wants to specify the type of clearance involved.
#
# Strategy: prefer (1) when present; fall back to (2). For (2), a non-empty
# clearance type (Secret, SC, SAP, AU-Protected, etc.) means clearance is
# involved → classify as "Yes". Only "None"/"N/A"/"Public Trust" etc. count
# as no-clearance. The same "no clearance" value allowlist is reused for
# companies (like Lockheed) that expose clearance as a structured field
# instead of description text.
CLEARANCE_REQUIRED_RE = re.compile(
    r"CLEARANCE\s+REQUIRED\s+FOR\s+START\s*[:\-]\s*(Yes|No)",
    re.IGNORECASE,
)
CLEARANCE_TYPE_RE = re.compile(
    r"CLEARANCE\s+TYPE\s*[:\-]\s*([^\n\r]+)",
    re.IGNORECASE,
)
# Values that mean "no actual security clearance required"
NO_CLEARANCE_TYPE_VALUES_RE = re.compile(
    r"^\s*(none|nil|n/?a|not\s+required|not\s+applicable|public\s+trust)\s*$",
    re.IGNORECASE,
)


# ----------------------------------------------------------------------------
# HTTP helpers
# ----------------------------------------------------------------------------

def fetch_json(url, extra_headers=None, retries=6):
    """GET url, return parsed JSON. Handles 429 with Retry-After + backoff."""
    headers = dict(HEADERS_BASE)
    if extra_headers:
        headers.update(extra_headers)
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                # Respect Retry-After if present; otherwise back off hard
                retry_after = e.headers.get("Retry-After", "")
                if retry_after.isdigit():
                    wait = int(retry_after) + random.uniform(0, 1)
                else:
                    wait = min(60.0, 5.0 * (2 ** attempt)) + random.uniform(0, 2)
                time.sleep(wait)
            elif e.code == 403:
                # Could be WAF/soft rate-limit OR a genuine "internal-only" posting.
                # Retry with backoff; if still 403 after retries, caller treats it
                # as Forbidden (separate bucket from network errors).
                time.sleep(min(30.0, 3.0 * (2 ** attempt)) + random.uniform(0, 1))
            elif 500 <= e.code < 600:
                time.sleep(1.0 * (2 ** attempt))
            else:
                # Non-retryable HTTP error (404, etc.) — fail fast
                raise RuntimeError(f"HTTP {e.code} for {url}: {e}")
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            time.sleep(0.5 * (2 ** attempt))
    raise RuntimeError(f"fetch failed after {retries} attempts: {last_err}")


def fetch_search_page(company, start):
    params = {
        "domain": company.domain,
        "query": "",
        "location": "",
        "start": start,
        "sort_by": "match",
        "filter_experience_level": "Entry",
    }
    url = f"{company.base_url}/api/pcsx/search?{urllib.parse.urlencode(params)}"
    return fetch_json(url)


def cache_dir_for(company):
    return os.path.join(CACHE_ROOT, company.key)


def fetch_position_details(company, pid):
    """Returns the position_details JSON. Caches successful responses to disk
    so reruns skip work and recover from rate-limit failures."""
    cache_path = os.path.join(cache_dir_for(company), f"{pid}.json")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass  # corrupt cache entry; refetch

    url = (
        f"{company.base_url}/api/pcsx/position_details"
        f"?position_id={pid}&domain={company.domain}&hl=en"
    )
    # This endpoint requires Referer + Origin matching the careers domain
    headers = {
        "Referer": f"{company.base_url}/careers?pid={pid}",
        "Origin":  company.base_url,
    }
    data = fetch_json(url, headers)

    # Write cache atomically (write to tmp, then rename) so a Ctrl-C mid-write
    # doesn't leave a half-baked file that breaks the next run.
    tmp_path = cache_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp_path, cache_path)
    return data


# ----------------------------------------------------------------------------
# Parsing helpers
# ----------------------------------------------------------------------------

def html_to_text(html):
    """Crude but adequate HTML -> plain text for regex purposes."""
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
    text = re.sub(r"</p>", "\n\n", text, flags=re.I)
    # Make list items their own lines — without this <ul><li>a</li><li>b</li></ul>
    # collapses to "ab" which obliterates qualification bullets.
    text = re.sub(r"<li[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"</li>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    # Normalize Unicode punctuation postings use inconsistently across
    # companies (smart quotes/apostrophes, en/em dashes) so heading/clearance
    # regexes don't break on "You'll" vs "You'll".
    text = text.translate(str.maketrans({
        "‘": "'", "’": "'",  # left/right single quote -> '
        "“": '"', "”": '"',  # left/right double quote -> "
        "–": "-", "—": "-",  # en/em dash -> -
    }))
    # Collapse non-breaking spaces (\xa0 from &nbsp;) and other spaces, but
    # keep newlines.
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def fmt_posted_date(ts):
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).strftime("%Y-%m-%d")
    except (ValueError, OSError):
        return ""


# ----------------------------------------------------------------------------
# Pipeline stages
# ----------------------------------------------------------------------------

def collect_all_listings(company):
    """Paginate the search endpoint (concurrently) until all entry-level
    postings are gathered."""
    print(f"[1/3] [{company.display_name}] Fetching listing pages...")
    first = fetch_search_page(company, 0)
    total = first["data"]["count"]
    print(f"      total entry-level jobs: {total}")

    positions = list(first["data"]["positions"])
    num_pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    print(f"      paginating {num_pages} pages of {PAGE_SIZE} "
          f"(concurrency={LISTING_WORKERS})...")

    def fetch_page(page_idx):
        start = page_idx * PAGE_SIZE
        data = fetch_search_page(company, start)
        return data["data"]["positions"]

    failed_pages = []
    completed = 0
    with ThreadPoolExecutor(max_workers=LISTING_WORKERS) as ex:
        future_to_page = {ex.submit(fetch_page, i): i for i in range(1, num_pages)}
        for fut in as_completed(future_to_page):
            page_idx = future_to_page[fut]
            try:
                positions.extend(fut.result())
            except Exception as e:
                print(f"      [WARN] page {page_idx} failed: {e}", file=sys.stderr)
                failed_pages.append(page_idx)
            completed += 1
            if completed % 50 == 0 or completed == len(future_to_page):
                print(f"      ... {completed}/{len(future_to_page)} remaining pages fetched "
                      f"({len(positions)} positions collected)")

    # A cluster of page failures is usually a short-lived WAF block, not a
    # permanent one — by the time the rest of the pages are done, it's
    # likely cleared. One sequential retry pass recovers those pages instead
    # of silently losing them.
    if failed_pages:
        print(f"      retrying {len(failed_pages)} failed page(s) sequentially...")
        still_failed = []
        for page_idx in failed_pages:
            try:
                positions.extend(fetch_page(page_idx))
            except Exception as e:
                print(f"      [WARN] page {page_idx} failed again on retry: {e}",
                      file=sys.stderr)
                still_failed.append(page_idx)
        recovered = len(failed_pages) - len(still_failed)
        print(f"      recovered {recovered}/{len(failed_pages)} page(s) on retry"
              + (f"; {len(still_failed)} permanently lost" if still_failed else ""))

    # Deduplicate by Eightfold id (in case the list shifted mid-scrape)
    seen, deduped = set(), []
    for p in positions:
        if p["id"] not in seen:
            seen.add(p["id"])
            deduped.append(p)
    print(f"      collected {len(deduped)} unique positions "
          f"(server reported {total})")
    return deduped


def fetch_clearance_verdicts(company, positions):
    """For each position, fetch the detail page and classify clearance."""
    print(f"\n[2/3] [{company.display_name}] Fetching details for "
          f"{len(positions)} positions (concurrency={MAX_WORKERS})...")

    def process(p):
        try:
            # Skip jitter on cache hits — only throttle when we actually go to the network
            cache_path = os.path.join(cache_dir_for(company), f"{p['id']}.json")
            if not os.path.exists(cache_path):
                time.sleep(random.uniform(DETAIL_JITTER_MIN_SEC, DETAIL_JITTER_MAX_SEC))
            d = fetch_position_details(company, p["id"])
            detail_data = d["data"]
            desc_html = detail_data.get("jobDescription", "") or ""
            desc_text = html_to_text(desc_html)
            verdict = extract_clearance(company, detail_data, desc_text)
            return (p, verdict, {"full_description": desc_text}, None)
        except Exception as e:
            msg = str(e)
            # Distinguish persistent 403s (likely internal-only or withdrawn jobs)
            # from real errors (network, parsing, etc.)
            bucket = "Forbidden" if "HTTP Error 403" in msg or "HTTP 403" in msg else "Error"
            return (p, bucket, {"full_description": ""}, msg)

    results = []
    completed = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = [ex.submit(process, p) for p in positions]
        for fut in as_completed(futures):
            results.append(fut.result())
            completed += 1
            if completed % 25 == 0 or completed == len(positions):
                print(f"      ... {completed}/{len(positions)} processed")
    return results


def _read_existing_rows(path, run_company_names):
    """Reads a previously-written combined CSV and returns the rows whose
    company is NOT one we just (re)scraped — i.e. the rows a partial
    --companies run must not clobber."""
    if not os.path.exists(path):
        return []
    with open(path, "r", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    return [r for r in rows if r.get("company") not in run_company_names]


def _write_or_remove(path, fieldnames, rows):
    if not rows:
        if os.path.exists(path):
            os.remove(path)
        return
    rows.sort(key=lambda r: r.get("posted_date", ""), reverse=True)
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        w.writerows(rows)


def write_outputs(all_results, selected):
    """all_results: list of (company, position, verdict, sections, err) tuples
    for every company scraped THIS run. selected: the Company objects that
    were run this time — used to merge with (rather than clobber) any other
    companies' rows already sitting in the combined CSVs from a prior run."""
    print(f"\n[3/3] Writing combined output CSVs...")

    counts = {"Yes": 0, "No": 0, "Unknown": 0, "Forbidden": 0, "Error": 0}
    for _, _, c, _, _ in all_results:
        counts[c] = counts.get(c, 0) + 1

    print(f"      clearance summary ({', '.join(c.display_name for c in selected)}):")
    for k in ("No", "Yes", "Unknown", "Forbidden", "Error"):
        print(f"        {k:9s}: {counts.get(k, 0)}")

    run_company_names = {c.display_name for c in selected}

    # --- main output: clearance == No ---
    no_fields = ["company", "req_id", "title", "department", "location",
                 "work_location_option", "posted_date", "url", "full_description"]
    new_no_rows = []
    for co, p, c, sec, _ in all_results:
        if c != "No":
            continue
        url = f"{co.base_url}{p.get('positionUrl', '')}"
        locs = p.get("standardizedLocations") or p.get("locations") or []
        new_no_rows.append({
            "company": co.display_name,
            "req_id": p.get("displayJobId", ""),
            "title": p.get("name", ""),
            "department": p.get("department", ""),
            "location": "; ".join(locs),
            "work_location_option": p.get("workLocationOption", ""),
            "posted_date": fmt_posted_date(p.get("postedTs")),
            "url": url,
            "full_description": sec.get("full_description", ""),
        })
    no_rows = _read_existing_rows(NO_CSV, run_company_names) + new_no_rows
    _write_or_remove(NO_CSV, no_fields, no_rows)
    print(f"      wrote {len(no_rows)} jobs -> {os.path.basename(NO_CSV)} "
          f"({len(new_no_rows)} from this run)")

    # --- secondary output: jobs where the clearance signal was missing/ambiguous ---
    unknown_fields = ["company", "req_id", "title", "department", "url", "full_description"]
    new_unknown_rows = []
    for co, p, c, sec, _ in all_results:
        if c != "Unknown":
            continue
        url = f"{co.base_url}{p.get('positionUrl', '')}"
        new_unknown_rows.append({
            "company": co.display_name,
            "req_id": p.get("displayJobId", ""),
            "title": p.get("name", ""),
            "department": p.get("department", ""),
            "url": url,
            "full_description": sec.get("full_description", ""),
        })
    unknown_rows = _read_existing_rows(UNKNOWN_CSV, run_company_names) + new_unknown_rows
    _write_or_remove(UNKNOWN_CSV, unknown_fields, unknown_rows)
    if unknown_rows:
        print(f"      wrote {len(unknown_rows)} jobs -> "
              f"{os.path.basename(UNKNOWN_CSV)} (manual review; "
              f"{len(new_unknown_rows)} from this run)")

    # --- tertiary output: jobs the detail endpoint returned 403 for ---
    forbidden_fields = ["company", "req_id", "title", "department", "location",
                         "posted_date", "url"]
    new_forbidden_rows = []
    for co, p, c, _, _ in all_results:
        if c != "Forbidden":
            continue
        locs = p.get("standardizedLocations") or p.get("locations") or []
        new_forbidden_rows.append({
            "company": co.display_name,
            "req_id": p.get("displayJobId", ""),
            "title": p.get("name", ""),
            "department": p.get("department", ""),
            "location": "; ".join(locs),
            "posted_date": fmt_posted_date(p.get("postedTs")),
            "url": f"{co.base_url}/careers/job/{p.get('id')}",
        })
    forbidden_rows = _read_existing_rows(FORBIDDEN_CSV, run_company_names) + new_forbidden_rows
    _write_or_remove(FORBIDDEN_CSV, forbidden_fields, forbidden_rows)
    if forbidden_rows:
        print(f"      wrote {len(forbidden_rows)} jobs -> "
              f"{os.path.basename(FORBIDDEN_CSV)} (403 — likely internal-only or "
              f"withdrawn; {len(new_forbidden_rows)} from this run)")

    errors = [(co, p, err) for co, p, c, _, err in all_results if c == "Error"]
    if errors:
        print(f"      {len(errors)} detail fetches failed with real errors; first 5:")
        for co, p, err in errors[:5]:
            print(f"        - [{co.display_name}] {p.get('displayJobId')}: {err}")


def extract_clearance(company, detail_data, desc_text):
    """Returns 'Yes', 'No', or 'Unknown'."""
    if company.clearance_strategy == "custom_field":
        values = detail_data.get(company.clearance_field) or []
        if not values:
            return "Unknown"
        value = str(values[0]).strip()
        if not value:
            return "Unknown"
        return "No" if NO_CLEARANCE_TYPE_VALUES_RE.match(value) else "Yes"

    # "description_text" strategy
    # Primary signal — most reliable when present
    m = CLEARANCE_REQUIRED_RE.search(desc_text)
    if m:
        return m.group(1).capitalize()
    # Fallback — CLEARANCE TYPE indicates whether clearance is involved
    m = CLEARANCE_TYPE_RE.search(desc_text)
    if m:
        ctype = m.group(1).strip()
        if NO_CLEARANCE_TYPE_VALUES_RE.match(ctype):
            return "No"
        return "Yes"
    return "Unknown"


def run_company(company):
    """Runs the collect -> fetch -> classify pipeline for one company.
    Returns a list of (company, position, verdict, sections, err) tuples."""
    os.makedirs(cache_dir_for(company), exist_ok=True)
    cached_at_start = len([
        f for f in os.listdir(cache_dir_for(company)) if f.endswith(".json")
    ])
    if cached_at_start:
        print(f"(resume) [{company.display_name}] {cached_at_start} job details "
              f"already cached — will skip re-fetching those")

    listings = collect_all_listings(company)
    results = fetch_clearance_verdicts(company, listings)

    cached_at_end = len([
        f for f in os.listdir(cache_dir_for(company)) if f.endswith(".json")
    ])
    print(f"      [{company.display_name}] "
          f"{cached_at_end - cached_at_start} new fetches, {cached_at_end} total cached.")

    return [(company, p, c, sec, err) for p, c, sec, err in results]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--companies",
        help=f"Comma-separated company keys to scrape (default: all). "
             f"Available: {', '.join(COMPANIES_BY_KEY)}",
    )
    args = parser.parse_args()

    if args.companies:
        keys = [k.strip() for k in args.companies.split(",") if k.strip()]
        unknown = [k for k in keys if k not in COMPANIES_BY_KEY]
        if unknown:
            parser.error(f"unknown company key(s): {', '.join(unknown)} "
                         f"(available: {', '.join(COMPANIES_BY_KEY)})")
        selected = [COMPANIES_BY_KEY[k] for k in keys]
    else:
        selected = COMPANIES

    os.makedirs(CACHE_ROOT, exist_ok=True)
    start_time = time.time()

    all_results = []
    for company in selected:
        all_results.extend(run_company(company))

    write_outputs(all_results, selected)

    elapsed = time.time() - start_time
    print(f"\nDone in {elapsed:.1f}s across {len(selected)} "
          f"compan{'y' if len(selected) == 1 else 'ies'}.")


if __name__ == "__main__":
    main()
