"""Normalize bounded public job leads into the existing discovery pipeline."""

from collections import Counter
from datetime import datetime, timedelta, timezone
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from startup_agent.discovery.base import BaseDiscoverySource, DiscoveryResult
from startup_agent.discovery.direct_ats import extract_ats_target
from startup_agent.models.company import Company
from startup_agent.models.job import Job
from startup_agent.utils.dates import parse_flexible_date
from startup_agent.utils.normalizers import normalize_name, normalize_job_url


PUBLIC_EMAIL = re.compile(r"(?<![\w.+%-])[a-z0-9._+%-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.I)
EARLY_HIRING = re.compile(r"\b(?:interns?|internships?|students?|junior|fresher|trainee|graduate|entry.level)\b", re.I)
INDIA_LOCATION = re.compile(
    r"\b(?:india|bangalore|bengaluru|hyderabad|chennai|pune|mumbai|delhi|noida|gurugram|gurgaon|ahmedabad|kolkata)\b",
    re.I,
)


def https_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        if (parsed.scheme == "https" and parsed.hostname and "." in parsed.hostname and not parsed.username
                and parsed.port in (None, 443) and not re.search(r"[\s\\]", value)):
            return value
    except (TypeError, ValueError):
        pass
    return ""


def is_founder_post(url: str) -> bool:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    return (host == "linkedin.com" or host.endswith(".linkedin.com")) and bool(
        re.fullmatch(r"/posts/[^/]+/?", parsed.path)
    )


def plain_text(value: str) -> str:
    return " ".join(BeautifulSoup(value[:16000], "html.parser").get_text(" ", strip=True).split())


class PublicPostsSource(BaseDiscoverySource):
    def __init__(self, name, employers, max_age_days):
        super().__init__(name)
        self.employers = employers
        self.max_age_days = max_age_days
        self.rejections = Counter()
        self.fetched_count = 0
        self.partial_error = ""
        self.now = datetime.now(timezone.utc)

    def normalize(self, records):
        result = DiscoveryResult()
        seen = set()
        for row in records:
            self.fetched_count += 1
            url = https_url(row.get("url", ""))
            if not url:
                self.rejections["invalid_public_url"] += 1
                continue
            title = plain_text(row.get("title", ""))[:240]
            summary = plain_text(row.get("summary", ""))
            evidence = f"{title} {summary}"
            date = parse_flexible_date(row.get("posted_date_raw", ""), self.now)
            if date and (date < self.now - timedelta(days=self.max_age_days) or date > self.now + timedelta(days=1)):
                self.rejections["outside_discovery_date_window"] += 1
                continue
            if not title or not EARLY_HIRING.search(evidence):
                self.rejections["missing_early_career_evidence"] += 1
                continue
            founder = is_founder_post(url)
            source = "founder_post" if founder else self.name
            target = extract_ats_target(url, "", url)
            company = plain_text(row.get("company", ""))[:160]
            if not company:
                company = self._company_from_text(title, summary)
            if not company and target:
                company = target["board_token"].replace("-", " ").replace("_", " ")
            if not company:
                self.rejections["missing_employer_identity"] += 1
                continue
            known_domain, known = self.employers.get(normalize_name(company), ("", {}))
            location = row.get("location", "").strip()[:200]
            if not location:
                match = INDIA_LOCATION.search(evidence)
                if match:
                    location = "India" if match[0].lower() == "india" else f"{match[0]}, India"
            if not location and re.search(r"\b(?:worldwide|anywhere in the world|global remote)\b", evidence, re.I):
                location = "Remote / Worldwide"
            key = normalize_job_url(url)
            if key in seen:
                continue
            seen.add(key)
            website = f"https://{known_domain}" if known_domain else url
            result.companies.append(Company(
                company_name=company, website=website, source_name=source, source_url=url,
                employee_count=known.get("employee_count"), careers_url=known.get("careers_url"),
            ))
            result.jobs.append(Job(
                job_title=title, job_url=url, source_name=source, company_name=company,
                company_website=website, description=summary, location=location or None, posted_at=date,
                public_contact_email=row.get("verified_contact_email"),
            ))
        return result

    def _company_from_text(self, title, summary):
        for name in self.employers:
            if re.search(rf"(?<!\w){re.escape(name)}(?=\s+(?:is hiring|careers|jobs)\b|\s*[:|])", title, re.I):
                return name.title()
        for pattern, value in (
            (r"\bat ([A-Z][\w&.'-]*(?: [A-Z][\w&.'-]*){0,5})(?=\s*[|,–—]|$)", title),
            (r"^([A-Z][\w&.'-]*(?: [A-Z][\w&.'-]*){0,5}) (?:is hiring|is looking for|are hiring)\b", title),
            (r"\b(?:at|join) ([A-Z][\w&.'-]*(?: [A-Z][\w&.'-]*){0,5})(?=\s*[,!.]|$)", summary),
        ):
            match = re.search(pattern, value)
            if match:
                return match[1].strip(" .'")
        return ""
