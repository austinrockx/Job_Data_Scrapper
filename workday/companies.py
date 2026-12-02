"""Company configs for the Workday-platform entry-level job scraper.

Every entry here targets a Workday CXS tenant (the public
/wday/cxs/{tenant}/{site}/jobs search API + /wday/cxs/{tenant}/{site}{path}
detail API). Workday tenants have no server-side experience-level facet
like Eightfold's filter_experience_level, so entry_level_keywords is a
client-side title match instead — weaker than Eightfold's filter, so if
results look off (missing postings that are clearly entry-level, or
including ones that aren't), tune this list first.

Each Workday tenant also words its clearance field differently — RTX's
"Security Clearance Type: <value>" is not Boeing's "Security Clearance:
<value>". See clearance_strategy and extract_clearance() in job_scraper.py;
don't assume one company's regex transfers to a new one without checking
live postings first.
"""

from dataclasses import dataclass, field


@dataclass
class Company:
    key: str                   # short id — used in cache path + CSV "company" column key
    display_name: str          # shown in the CSV "company" column
    tenant: str                 # Workday tenant slug, e.g. "boeing"
    wd_host: str                 # Workday pod subdomain, e.g. "wd1"
    site: str                    # Workday career-site id, e.g. "EXTERNAL_CAREERS"
    entry_level_keywords: list = field(default_factory=list)  # case-insensitive title match
    entry_level_title_regex: str = ""  # optional extra, case-SENSITIVE regex on the raw
        # title (unlike entry_level_keywords) — for a company whose junior-tier signal
        # isn't a word at all, e.g. GDIT's trailing Roman-numeral "I" tier marker, where
        # lowercasing first would risk matching a stray lowercase "i".
    clearance_strategy: str = "security_clearance_field"  # see extract_clearance() in job_scraper.py

    @property
    def base_url(self):
        return f"https://{self.tenant}.{self.wd_host}.myworkdayjobs.com"


COMPANIES = [
    Company(
        key="boeing",
        display_name="Boeing",
        tenant="boeing",
        wd_host="wd1",
        site="EXTERNAL_CAREERS",
        entry_level_keywords=[
            "entry level", "entry-level", "associate", "early career",
            "new grad", "intern",
        ],
        clearance_strategy="security_clearance_field",
    ),
    Company(
        key="rtx",
        display_name="RTX",
        tenant="globalhr",
        wd_host="wd5",
        site="REC_RTX_Ext_Gateway",
        entry_level_keywords=[
            "entry level", "entry-level", "associate", "early career",
            "new grad", "intern",
        ],
        clearance_strategy="security_clearance_type_field",
    ),
    Company(
        key="gdit",
        display_name="GDIT",
        tenant="gdit",
        wd_host="wd5",
        site="External_Career_Site",
        entry_level_keywords=[
            "entry level", "entry-level", "associate", "early career",
            "new grad", "intern",
        ],
        # GDIT titles mostly use Roman-numeral tiers instead of words, e.g.
        # "Information Systems Security Officer (ISSO) I" vs. "... II"/"... III".
        # "I" is the junior-most tier — confirmed by sampling the live title list.
        entry_level_title_regex=r"\bI\b",
        clearance_strategy="clearance_level_fields",
    ),
]

COMPANIES_BY_KEY = {c.key: c for c in COMPANIES}
