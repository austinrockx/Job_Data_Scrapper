"""Company configs for the entry-level job scraper.

Every entry here currently targets an Eightfold AI tenant (the same search
and position_details API shape as jobs.northropgrumman.com), just on a
different domain. To add another Eightfold-hosted employer, add a Company
below with its tenant's base_url/domain and whichever clearance_strategy
matches how it signals clearance requirements.

Companies on other ATS platforms (Workday, SuccessFactors, iCIMS, etc.) need
a different scraping engine entirely and are not supported by job_scraper.py.
"""

from dataclasses import dataclass


@dataclass
class Company:
    key: str                  # short id — used in cache path + CSV "company" column key
    display_name: str         # shown in the CSV "company" column
    base_url: str             # e.g. "https://jobs.northropgrumman.com"
    domain: str                # Eightfold tenant domain param
    clearance_strategy: str    # "description_text" | "custom_field"
    clearance_field: str = ""  # detail-response field name, only for "custom_field"


COMPANIES = [
    Company(
        key="ngc",
        display_name="Northrop Grumman",
        base_url="https://jobs.northropgrumman.com",
        domain="ngc.com",
        clearance_strategy="description_text",
    ),
    Company(
        key="lockheed",
        display_name="Lockheed Martin",
        base_url="https://lockheedmartin.eightfold.ai",
        domain="lockheedmartin.com",
        clearance_strategy="custom_field",
        clearance_field="efcustomTextCustclearancepriortostart",
    ),
]

COMPANIES_BY_KEY = {c.key: c for c in COMPANIES}
