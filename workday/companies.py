"""Company configs for the Workday-platform entry-level job scraper.

Every entry here targets a Workday CXS tenant (the public
/wday/cxs/{tenant}/{site}/jobs search API + /wday/cxs/{tenant}/{site}{path}
detail API). Workday tenants have no server-side experience-level facet
like Eightfold's filter_experience_level, so entry_level_keywords is a
client-side title match instead — weaker than Eightfold's filter, so if
results look off (missing postings that are clearly entry-level, or
including ones that aren't), tune this list first.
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
    ),
]

COMPANIES_BY_KEY = {c.key: c for c in COMPANIES}
