"""Zero-key Jobspresso RSS discovery adapter.

Reads the moderated Jobspresso remote jobs RSS feed (primary + fallback URL),
filters non-engineering roles via the existing JobClassifier / target-role rules,
and enforces the existing India / Worldwide location gate.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from bs4 import BeautifulSoup
import httpx

from startup_agent.discovery.andhra_startup_map import _is_target_role
from startup_agent.discovery.base import BaseDiscoverySource, DiscoveryResult
from startup_agent.discovery.employer_lookup import known_employer
from startup_agent.discovery.portfolio import india_location
from startup_agent.matching.classifier import JobCategory, JobClassifier
from startup_agent.matching.startup_filter import is_recruitment_agency
from startup_agent.models.company import Company
from startup_agent.models.job import Job
from startup_agent.utils.http_client import HttpClient
from startup_agent.utils.normalizers import normalize_job_url, normalize_name

logger = logging.getLogger("startup_agent.discovery.jobspresso_rss")

JOBSPRESSO_PRIMARY_FEED = "https://jobspresso.co/feed/job_feed/?posts_per_page=100"
JOBSPRESSO_FALLBACK_FEED = "https://jobspresso.co/feed/?post_type=job_listing"
ALLOWED_HOSTS = {"jobspresso.co", "www.jobspresso.co"}
NON_TECH_CATEGORY_RE = re.compile(
    r"\b(?:sales|marketing|success|support|finance|hr|design|writing|legal|clinical|mental health)\b",
    re.IGNORECASE,
)


def _parse_pubdate(raw: str) -> Optional[datetime]:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, IndexError):
        return None


def _parse_creator_meta(creator_raw: str) -> Tuple[str, str]:
    """Extract (company, location) from fallback feed `<dc:creator>` markup."""
    if not creator_raw:
        return "", ""
    parts = re.split(r"<br\s*/?>", creator_raw, maxsplit=1, flags=re.IGNORECASE)
    company = BeautifulSoup(parts[0], "html.parser").get_text(" ", strip=True)
    location = ""
    if len(parts) > 1:
        location = BeautifulSoup(parts[1], "html.parser").get_text(" ", strip=True)
        location = location.lstrip("⚲•·| ").strip()
    return company, location


def parse_jobspresso_feed(content: str) -> List[Dict[str, str]]:
    """Parse Jobspresso RSS `<item>` nodes (supports both primary and fallback schemas)."""
    soup = BeautifulSoup(content, "xml")
    if not soup.find("rss"):
        raise ValueError("Expected Jobspresso RSS document.")

    entries: List[Dict[str, str]] = []
    for item in soup.find_all("item"):
        title = item.find("title").get_text(" ", strip=True) if item.find("title") else ""
        link = item.find("link").get_text(" ", strip=True) if item.find("link") else ""
        if not title or not link:
            continue
        parsed_link = urlsplit(link)
        if parsed_link.scheme != "https" or (parsed_link.hostname or "").lower() not in ALLOWED_HOSTS:
            continue

        company = item.find("company").get_text(" ", strip=True) if item.find("company") else ""
        location = item.find("location").get_text(" ", strip=True) if item.find("location") else ""
        creator_node = item.find("creator")
        if (not company or not location) and creator_node is not None:
            fallback_company, fallback_location = _parse_creator_meta(creator_node.get_text())
            company = company or fallback_company
            location = location or fallback_location

        encoded_node = item.find("encoded")
        desc_node = item.find("description")
        raw_html = (encoded_node.get_text() if encoded_node else "") or (desc_node.get_text() if desc_node else "")
        description = BeautifulSoup(raw_html, "html.parser").get_text(" ", strip=True)
        employment_type = item.find("job_category").get_text(" ", strip=True) if item.find("job_category") else ""
        job_type = item.find("job_type").get_text(" ", strip=True) if item.find("job_type") else ""
        pub_date = item.find("pubDate").get_text(" ", strip=True) if item.find("pubDate") else ""

        entries.append(
            {
                "title": title,
                "url": link,
                "company": company,
                "location": location,
                "employment_type": employment_type,
                "job_type": job_type,
                "description": description,
                "raw_html": raw_html,
                "pub_date": pub_date,
            }
        )
    return entries


class JobspressoRssSource(BaseDiscoverySource):
    """Discovers moderated remote engineering listings from Jobspresso RSS."""

    def __init__(
        self,
        employers: Optional[Dict[str, Tuple[str, Dict[str, Any]]]] = None,
        name: str = "jobspresso_rss",
        url: str = JOBSPRESSO_PRIMARY_FEED,
        options: Optional[Dict[str, Any]] = None,
        enabled: bool = True,
        http_client: Optional[HttpClient] = None,
    ) -> None:
        super().__init__(name=name, enabled=enabled)
        self.employers = employers or {}
        self.url = url or JOBSPRESSO_PRIMARY_FEED
        self.options = options or {}
        self.fallback_url = str(self.options.get("fallback_url") or JOBSPRESSO_FALLBACK_FEED)
        self.http_client = http_client or HttpClient(
            timeout=20.0, max_retries=2, rate_limit_delay=0.5, public_only=True
        )
        self.classifier = JobClassifier()
        self.fetched_count = 0
        self.parsed_count = 0
        self.deduped_count = 0
        self.kept_count = 0
        self.rejections: Counter[str] = Counter()
        self.partial_error = ""

    def _fetch_entries(self) -> List[Dict[str, str]]:
        urls = [self.url]
        if self.fallback_url and self.fallback_url != self.url:
            urls.append(self.fallback_url)
        last_exc: Optional[Exception] = None
        for feed_url in urls:
            try:
                response = self.http_client.get(feed_url, allowed_domain="jobspresso.co")
                entries = parse_jobspresso_feed(response.text)
                if entries:
                    return entries
            except (httpx.HTTPError, OSError, ValueError) as exc:
                last_exc = exc
                logger.warning("Jobspresso RSS fetch failed for %s (%s)", feed_url, type(exc).__name__)
        if last_exc:
            raise last_exc
        return []

    def discover(self) -> DiscoveryResult:
        """Fetch, filter, and normalize Jobspresso RSS entries."""
        if not self.is_enabled():
            return DiscoveryResult()

        self.fetched_count = 0
        self.parsed_count = 0
        self.deduped_count = 0
        self.kept_count = 0
        self.rejections = Counter()
        self.partial_error = ""

        try:
            entries = self._fetch_entries()
        except Exception as exc:
            self.partial_error = f"Jobspresso RSS unavailable ({type(exc).__name__})."
            logger.warning("%s; returning empty result.", self.partial_error)
            return DiscoveryResult()

        self.fetched_count = len(entries)
        seen_keys = set()
        companies: Dict[str, Company] = {}
        jobs: Dict[str, Job] = {}

        for entry in entries:
            self.parsed_count += 1
            title = entry["title"]
            company_name = entry["company"]
            url = entry["url"]

            dedup_key = (normalize_name(company_name), normalize_name(title))
            if dedup_key in seen_keys:
                self.deduped_count += 1
                continue
            seen_keys.add(dedup_key)

            if is_recruitment_agency(company_name, None):
                self.rejections["excluded_agency"] += 1
                continue

            category = self.classifier.classify_category(title, entry["description"])
            if category == JobCategory.UNRELATED or not _is_target_role(title):
                self.rejections["non_engineering_role"] += 1
                continue
            if entry["job_type"] and NON_TECH_CATEGORY_RE.search(entry["job_type"]) and "engineer" not in entry["job_type"].lower():
                self.rejections["non_engineering_category"] += 1
                continue

            # Keep India / Worldwide / global remote strictly without loosening global rules.
            location = india_location(entry["location"])
            if not location:
                self.rejections["outside_india_or_worldwide"] += 1
                continue

            employer = known_employer(company_name, self.employers)
            if not employer:
                self.rejections["employer_not_reviewed"] += 1
                continue

            domain, evidence = employer
            website = f"https://{domain}"
            companies[domain] = Company(
                company_name=company_name,
                website=website,
                source_name=self.name,
                source_url=self.url,
                employee_count=evidence.get("employee_count"),
                careers_url=evidence.get("careers_url"),
            )
            norm_url = normalize_job_url(url)
            jobs[norm_url] = Job(
                job_title=title,
                job_url=url,
                source_name=self.name,
                company_name=company_name,
                company_website=website,
                description=entry["description"],
                raw_text=entry["raw_html"],
                location=location,
                employment_type=entry["employment_type"] or None,
                source_job_id=norm_url,
                posted_at=_parse_pubdate(entry["pub_date"]),
                status="open",
            )

        self.kept_count = len(jobs)
        logger.info(
            "%s: fetched=%d parsed=%d deduped=%d kept=%d; rejected=%s",
            self.name,
            self.fetched_count,
            self.parsed_count,
            self.deduped_count,
            self.kept_count,
            dict(self.rejections),
        )
        return DiscoveryResult(companies=list(companies.values()), jobs=list(jobs.values()))

