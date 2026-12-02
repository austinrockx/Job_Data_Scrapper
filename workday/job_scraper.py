#!/usr/bin/env python3
"""
Entry-level job scraper for defense primes on the Workday platform.

Scrapes each company configured in companies.py (Boeing, RTX) via
Workday's public CXS JSON API, fetches each detail page, and filters to
postings that don't require security clearance to start.

Workday has no server-side experience-level facet (unlike Eightfold's
filter_experience_level), so "entry level" is approximated client-side by
matching company.entry_level_keywords against each posting's title. This
is weaker than Eightfold's server-side filter — see companies.py.

Clearance is read from a labeled field embedded in the job description —
each tenant words it differently, dispatched via company.clearance_strategy
(see extract_clearance()). Confirmed live:
    Boeing: "Security Clearance: This position does not require a Security Clearance."  -> No
            "Security Clearance: This position requires the ability to obtain..."        -> Yes
    RTX:    "Security Clearance Type: None/Not Required"      -> No
            "Security Clearance Type: DoD Clearance: Secret"  -> Yes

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
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from html import unescape

from companies import COMPANIES, COMPANIES_BY_KEY

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------

PAGE_SIZE   = 20                          # Workday hard-caps at 20; >20 returns HTTP 400
LISTING_WORKERS = 4                       # listing pages are lighter than detail fetches
MAX_WORKERS = 3                           # detail-fetch concurrency
REQUEST_TIMEOUT_SEC = 30
DETAIL_JITTER_MIN_SEC = 0.25
DETAIL_JITTER_MAX_SEC = 0.60

OUT_DIR = os.path.dirname(os.path.abspath(__file__))
NO_CSV         = os.path.join(OUT_DIR, "entry_level_no_clearance.csv")
UNKNOWN_CSV    = os.path.join(OUT_DIR, "entry_level_unknown_clearance.csv")
FORBIDDEN_CSV  = os.path.join(OUT_DIR, "entry_level_forbidden.csv")
CACHE_ROOT     = os.path.join(OUT_DIR, ".job_cache")

HEADERS_BASE = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "User-Agent": "Mozilla/5.0 (compatible; job-scraper/1.0)",
}

# Boeing's description embeds a structured field: "Security Clearance: <value>"
# followed by the next labeled field. The value text itself says either
# "does not require" or "requires ..." — no literal Yes/No like NGC's field.
CLEARANCE_FIELD_RE = re.compile(
    r"Security\s+Clearance\s*:\s*(.*?)(?=\s+(?:Visa\s+Sponsorship|Shift)\s*:|\Z)",
    re.IGNORECASE,
)
NO_CLEARANCE_PHRASE_RE = re.compile(r"does\s+not\s+require", re.IGNORECASE)

# RTX's description instead embeds "Security Clearance Type: <value>" followed
# by "Security Clearance Status: <value>" — confirmed live:
#   "Security Clearance Type: None/Not Required"      -> No
#   "Security Clearance Type: DoD Clearance: Secret"   -> Yes
CLEARANCE_TYPE_RE = re.compile(
    r"Security\s+Clearance\s+Type\s*:\s*(.*?)(?=\s+Security\s+Clearance\s+Status\s*:|\Z)",
    re.IGNORECASE,
)
NO_CLEARANCE_TYPE_VALUE_RE = re.compile(r"none|not\s+required|n/a", re.IGNORECASE)

# GDIT's description instead embeds a pair of fields: "Clearance Level Must
# Currently Possess: <value>" / "Clearance Level Must Be Able to Obtain:
# <value>", followed by a separate "Public Trust/Other Required: <value>"
# field. Confirmed live:
#   Both "None"                                    -> No  (even if Public
#                                                      Trust/Other Required
#                                                      names a background-
#                                                      check tier like
#                                                      "NACLC (T3)" — same
#                                                      treatment as NGC/
#                                                      Lockheed's "Public
#                                                      Trust" allowlist entry)
#   Both "Top Secret/SCI"                          -> Yes
CLEARANCE_LEVEL_RE = re.compile(
    r"Clearance\s+Level\s+Must\s+Currently\s+Possess\s*:\s*(.*?)\s*"
    r"Clearance\s+Level\s+Must\s+Be\s+Able\s+to\s+Obtain\s*:\s*(.*?)\s*"
    r"Public\s+Trust",
    re.IGNORECASE,
)
NONE_VALUE_RE = re.compile(r"^(none|n/a|not\s+applicable)$", re.IGNORECASE)

POSTED_RELATIVE_RE = re.compile(
    r"Posted\s+(Today|Yesterday|(\d+)\+?\s+Days?\s+Ago)", re.IGNORECASE
)


# ----------------------------------------------------------------------------
# HTTP helpers
# ----------------------------------------------------------------------------

def http_request(method, url, body=None, retries=6):
    """method/url/body -> parsed JSON. Handles 429/403 with backoff, same
    shape as the Eightfold scraper's fetch_json."""
    headers = dict(HEADERS_BASE)
    data = json.dumps(body).encode("utf-8") if body is not None else None
    last_err = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            last_err = e
            if e.code == 429:
                retry_after = e.headers.get("Retry-After", "")
                wait = (int(retry_after) if retry_after.isdigit() else 5.0 * (2 ** attempt)) \
                    + random.uniform(0, 2)
                time.sleep(min(60.0, wait))
            elif e.code == 403:
                time.sleep(min(30.0, 3.0 * (2 ** attempt)) + random.uniform(0, 1))
            elif 500 <= e.code < 600:
                time.sleep(1.0 * (2 ** attempt))
            else:
                raise RuntimeError(f"HTTP {e.code} for {url}: {e}")
        except (urllib.error.URLError, TimeoutError) as e:
            last_err = e
            time.sleep(0.5 * (2 ** attempt))
    raise RuntimeError(f"fetch failed after {retries} attempts: {last_err}")


def fetch_listing_page(company, offset):
    url = f"{company.base_url}/wday/cxs/{company.tenant}/{company.site}/jobs"
    body = {"appliedFacets": {}, "limit": PAGE_SIZE, "offset": offset, "searchText": ""}
    return http_request("POST", url, body=body)


def cache_dir_for(company):
    return os.path.join(CACHE_ROOT, company.key)


def job_cache_key(posting):
    bullets = posting.get("bulletFields") or []
    if bullets and bullets[0]:
        return re.sub(r"[^A-Za-z0-9_-]", "_", str(bullets[0]))
    return re.sub(r"[^A-Za-z0-9_-]", "_", posting.get("externalPath", "unknown"))


def fetch_position_details(company, posting):
    cache_key = job_cache_key(posting)
    cache_path = os.path.join(cache_dir_for(company), f"{cache_key}.json")
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass

    url = f"{company.base_url}/wday/cxs/{company.tenant}/{company.site}{posting['externalPath']}"
    data = http_request("GET", url)

    tmp_path = cache_path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(tmp_path, cache_path)
    return data


# ----------------------------------------------------------------------------
# Parsing helpers
# ----------------------------------------------------------------------------

def html_to_text(html):
    """Crude but adequate HTML -> plain text, same approach as the
    Eightfold scraper's helper of the same name."""
    text = re.sub(r"<br\s*/?>", "\n", html, flags=re.I)
    text = re.sub(r"</p>", "\n\n", text, flags=re.I)
    text = re.sub(r"<li[^>]*>", "\n", text, flags=re.I)
    text = re.sub(r"</li>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text)
    text = text.translate(str.maketrans({
        "‘": "'", "’": "'",
        "“": '"', "”": '"',
        "–": "-", "—": "-",
    }))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


def parse_posted_date(posted_on_text):
    if not posted_on_text:
        return ""
    m = POSTED_RELATIVE_RE.search(posted_on_text)
    if not m:
        return ""
    today = datetime.now(timezone.utc).date()
    token = m.group(1).lower()
    if token == "today":
        d = today
    elif token == "yesterday":
        d = today - timedelta(days=1)
    elif m.group(2):
        d = today - timedelta(days=int(m.group(2)))
    else:
        return ""
    return d.isoformat()


def extract_clearance(company, desc_text):
    """Returns 'Yes', 'No', or 'Unknown'. Dispatches on company.clearance_strategy
    since each Workday tenant words its clearance field differently."""
    flat = re.sub(r"\s+", " ", desc_text)
    if company.clearance_strategy == "security_clearance_type_field":
        m = CLEARANCE_TYPE_RE.search(flat)
        if not m:
            return "Unknown"
        value = m.group(1).strip()
        if not value:
            return "Unknown"
        return "No" if NO_CLEARANCE_TYPE_VALUE_RE.search(value) else "Yes"

    if company.clearance_strategy == "clearance_level_fields":
        m = CLEARANCE_LEVEL_RE.search(flat)
        if not m:
            return "Unknown"
        possess, obtain = m.group(1).strip(), m.group(2).strip()
        if not possess or not obtain:
            return "Unknown"
        return "No" if NONE_VALUE_RE.match(possess) and NONE_VALUE_RE.match(obtain) else "Yes"

    m = CLEARANCE_FIELD_RE.search(flat)
    if not m:
        return "Unknown"
    value = m.group(1).strip()
    if not value:
        return "Unknown"
    return "No" if NO_CLEARANCE_PHRASE_RE.search(value) else "Yes"


# RTX titles "Associate Director", "Associate Director/CFO", "...Associate
# Director" (word order varies) for senior management roles — "associate"
# there is a sub-tier of an executive title, not a junior-level signal.
# Confirmed: 28/57 of RTX's first no-clearance run were these before this
# exclusion (Boeing has no such pattern, so this doesn't affect it).
SENIOR_TITLE_EXCLUDE_RE = re.compile(
    r"associate\s+(director|vice\s+president|vp|general\s+counsel|principal|partner|fellow)"
    r"|(director|vice\s+president|vp|general\s+counsel|principal|partner|fellow)[,:\s]*associate\b",
    re.IGNORECASE,
)


def is_entry_level(company, title):
    """Word-boundary match, not substring — a plain `"intern" in title`
    check false-positives on titles containing "International"."""
    title_lower = (title or "").lower()
    if SENIOR_TITLE_EXCLUDE_RE.search(title_lower):
        return False
    if any(
        re.search(r"\b" + re.escape(kw) + r"\b", title_lower)
        for kw in company.entry_level_keywords
    ):
        return True
    if company.entry_level_title_regex:
        # Case-sensitive, against the raw (non-lowercased) title — e.g. GDIT's
        # Roman-numeral "I" tier marker, where lowercasing first would risk
        # matching a stray lowercase "i".
        return bool(re.search(company.entry_level_title_regex, title or ""))
    return False


# ----------------------------------------------------------------------------
# Pipeline stages
# ----------------------------------------------------------------------------

def collect_all_listings(company):
    """Paginate the jobs search endpoint (concurrently), with a sequential
    retry pass for any pages a transient block drops — same pattern as the
    Eightfold scraper."""
    print(f"[1/3] [{company.display_name}] Fetching listing pages...")
    first = fetch_listing_page(company, 0)
    total = first["total"]
    print(f"      total postings (all levels): {total}")

    postings = list(first["jobPostings"])
    num_pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    print(f"      paginating {num_pages} pages of {PAGE_SIZE} "
          f"(concurrency={LISTING_WORKERS})...")

    def fetch_page(page_idx):
        offset = page_idx * PAGE_SIZE
        data = fetch_listing_page(company, offset)
        return data["jobPostings"]

    failed_pages = []
    completed = 0
    with ThreadPoolExecutor(max_workers=LISTING_WORKERS) as ex:
        future_to_page = {ex.submit(fetch_page, i): i for i in range(1, num_pages)}
        for fut in as_completed(future_to_page):
            page_idx = future_to_page[fut]
            try:
                postings.extend(fut.result())
            except Exception as e:
                print(f"      [WARN] page {page_idx} failed: {e}", file=sys.stderr)
                failed_pages.append(page_idx)
            completed += 1
            if completed % 25 == 0 or completed == len(future_to_page):
                print(f"      ... {completed}/{len(future_to_page)} remaining pages fetched "
                      f"({len(postings)} postings collected)")

    if failed_pages:
        print(f"      retrying {len(failed_pages)} failed page(s) sequentially...")
        still_failed = []
        for page_idx in failed_pages:
            try:
                postings.extend(fetch_page(page_idx))
            except Exception as e:
                print(f"      [WARN] page {page_idx} failed again on retry: {e}",
                      file=sys.stderr)
                still_failed.append(page_idx)
        recovered = len(failed_pages) - len(still_failed)
        print(f"      recovered {recovered}/{len(failed_pages)} page(s) on retry"
              + (f"; {len(still_failed)} permanently lost" if still_failed else ""))

    # Deduplicate by externalPath (Workday's stable per-posting key)
    seen, deduped = set(), []
    for p in postings:
        key = p.get("externalPath")
        if key not in seen:
            seen.add(key)
            deduped.append(p)
    print(f"      collected {len(deduped)} unique postings "
          f"(server reported {total})")

    entry_level = [p for p in deduped if is_entry_level(company, p.get("title", ""))]
    print(f"      {len(entry_level)}/{len(deduped)} match entry-level keywords "
          f"{company.entry_level_keywords}")
    return entry_level


def fetch_clearance_verdicts(company, postings):
    print(f"\n[2/3] [{company.display_name}] Fetching details for "
          f"{len(postings)} postings (concurrency={MAX_WORKERS})...")

    def process(p):
        try:
            cache_key = job_cache_key(p)
            cache_path = os.path.join(cache_dir_for(company), f"{cache_key}.json")
            if not os.path.exists(cache_path):
                time.sleep(random.uniform(DETAIL_JITTER_MIN_SEC, DETAIL_JITTER_MAX_SEC))
            d = fetch_position_details(company, p)
            info = d["jobPostingInfo"]
            desc_html = info.get("jobDescription", "") or ""
            desc_text = html_to_text(desc_html)
            verdict = extract_clearance(company, desc_text)
            sections = {
                "full_description": desc_text,
                "jobReqId": info.get("jobReqId", ""),
                "location": info.get("location", ""),
                "remoteType": info.get("remoteType", ""),
                "externalUrl": info.get("externalUrl", ""),
                "postedOn": info.get("postedOn", ""),
            }
            return (p, verdict, sections, None)
        except Exception as e:
            msg = str(e)
            bucket = "Forbidden" if "HTTP Error 403" in msg or "HTTP 403" in msg else "Error"
            return (p, bucket, {"full_description": ""}, msg)

    results = []
    completed = 0
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        futures = [ex.submit(process, p) for p in postings]
        for fut in as_completed(futures):
            results.append(fut.result())
            completed += 1
            if completed % 25 == 0 or completed == len(postings):
                print(f"      ... {completed}/{len(postings)} processed")
    return results


def _read_existing_rows(path, run_company_names):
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
    print(f"\n[3/3] Writing combined output CSVs...")

    counts = {"Yes": 0, "No": 0, "Unknown": 0, "Forbidden": 0, "Error": 0}
    for _, _, c, _, _ in all_results:
        counts[c] = counts.get(c, 0) + 1

    print(f"      clearance summary ({', '.join(c.display_name for c in selected)}):")
    for k in ("No", "Yes", "Unknown", "Forbidden", "Error"):
        print(f"        {k:9s}: {counts.get(k, 0)}")

    run_company_names = {c.display_name for c in selected}

    no_fields = ["company", "req_id", "title", "location", "remote_type",
                 "posted_date", "url", "full_description"]
    new_no_rows = []
    for co, p, c, sec, _ in all_results:
        if c != "No":
            continue
        new_no_rows.append({
            "company": co.display_name,
            "req_id": sec.get("jobReqId", ""),
            "title": p.get("title", ""),
            "location": sec.get("location", ""),
            "remote_type": sec.get("remoteType", ""),
            "posted_date": parse_posted_date(sec.get("postedOn", "")),
            "url": sec.get("externalUrl", ""),
            "full_description": sec.get("full_description", ""),
        })
    no_rows = _read_existing_rows(NO_CSV, run_company_names) + new_no_rows
    _write_or_remove(NO_CSV, no_fields, no_rows)
    print(f"      wrote {len(no_rows)} jobs -> {os.path.basename(NO_CSV)} "
          f"({len(new_no_rows)} from this run)")

    unknown_fields = ["company", "req_id", "title", "url", "full_description"]
    new_unknown_rows = []
    for co, p, c, sec, _ in all_results:
        if c != "Unknown":
            continue
        new_unknown_rows.append({
            "company": co.display_name,
            "req_id": sec.get("jobReqId", ""),
            "title": p.get("title", ""),
            "url": sec.get("externalUrl", ""),
            "full_description": sec.get("full_description", ""),
        })
    unknown_rows = _read_existing_rows(UNKNOWN_CSV, run_company_names) + new_unknown_rows
    _write_or_remove(UNKNOWN_CSV, unknown_fields, unknown_rows)
    if unknown_rows:
        print(f"      wrote {len(unknown_rows)} jobs -> "
              f"{os.path.basename(UNKNOWN_CSV)} (manual review; "
              f"{len(new_unknown_rows)} from this run)")

    forbidden_fields = ["company", "req_id", "title", "location", "posted_date", "url"]
    new_forbidden_rows = []
    for co, p, c, sec, _ in all_results:
        if c != "Forbidden":
            continue
        new_forbidden_rows.append({
            "company": co.display_name,
            "req_id": sec.get("jobReqId", ""),
            "title": p.get("title", ""),
            "location": sec.get("location", ""),
            "posted_date": parse_posted_date(sec.get("postedOn", "")),
            "url": sec.get("externalUrl", "") or f"{co.base_url}{p.get('externalPath', '')}",
        })
    forbidden_rows = _read_existing_rows(FORBIDDEN_CSV, run_company_names) + new_forbidden_rows
    _write_or_remove(FORBIDDEN_CSV, forbidden_fields, forbidden_rows)
    if forbidden_rows:
        print(f"      wrote {len(forbidden_rows)} jobs -> "
              f"{os.path.basename(FORBIDDEN_CSV)} (403; {len(new_forbidden_rows)} from this run)")

    errors = [(co, p, err) for co, p, c, _, err in all_results if c == "Error"]
    if errors:
        print(f"      {len(errors)} detail fetches failed with real errors; first 5:")
        for co, p, err in errors[:5]:
            print(f"        - [{co.display_name}] {p.get('title')}: {err}")


def run_company(company):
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
