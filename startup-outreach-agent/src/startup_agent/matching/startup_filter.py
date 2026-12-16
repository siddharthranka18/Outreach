"""Deterministic company-size targeting for small-startup opportunities."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from enum import Enum
import re
from typing import Optional
from urllib.parse import urlsplit

from sqlalchemy import select
import yaml

from startup_agent.database.models import CompanyModel
from startup_agent.database.repositories import _is_indirect_company_url
from startup_agent.utils.normalizers import normalize_name


EXCLUDED_AGENCY = "excluded_agency"
SEED_SIZE_SOURCE = "verified_seed_provenance"
EARLY_ROUND = re.compile(r"(?:pre[- ]?seed|seed|angel)(?: round)?", re.I)
FOUNDER_POST_UNVERIFIED = "founder_post_unverified"
STUDENT_POST = re.compile(r"\b(?:interns?|internships?|students?)\b", re.I)
AGENCY_PATTERN = re.compile(
    r"\b(recruit|recruiters?|recruitments?|staffing|manpower|consultancy|consulting|"
    r"placements?|headhunt(?:ing)?|talent\s+acquisition|hr\s+solutions)\b", re.I,
)
AGENCY_DOMAIN_SUFFIX = re.compile(
    r"(?:recruiters?|recruitments?|staffing|manpower|consultancy|consulting|placements?|"
    r"headhunt(?:ing)?|talentacquisition|hrsolutions)$", re.I,
)


def is_recruitment_agency(company_name: str | None, website: str | None) -> bool:
    name = re.sub(r"[^\w]+|_", " ", company_name or "")
    if AGENCY_PATTERN.search(name):
        return True
    address = (website or "").strip()
    try:
        host = urlsplit(address if "://" in address else f"//{address}").hostname or ""
    except ValueError:
        return False
    if _is_indirect_company_url(host):
        return False
    labels = host.removeprefix("www.").split(".")
    if len(labels) > 1:
        labels = labels[:-2] if len(labels) > 2 and labels[-2] in {"co", "com", "org", "net"} else labels[:-1]
    return any(AGENCY_PATTERN.search(label.replace("-", " ")) or AGENCY_DOMAIN_SUFFIX.search(label)
               for label in labels)


def early_funding_size_unknown(company):
    """Recognize sourced early funding for review without inferring headcount."""
    if company.employee_count or not company.funding_stage:
        return False
    host = (urlsplit(company.source_url or "").hostname or "").removeprefix("www.")
    if host not in {"ycombinator.com", "bharat.digital", "inc42.com", "yourstory.com"} and not (
        company.source_name.startswith("vc_") and host
    ):
        return False
    return bool(re.fullmatch(r"(?:pre[- ]?seed|seed)(?: round)?(?: \([A-Z]\d{2}\))?",
                             company.funding_stage.strip(), re.I))


def seed_funding_date(stage: str, amount: str, reported: date) -> date | None:
    """Accept recent early rounds with an undisclosed amount or a supported USD amount."""
    if not EARLY_ROUND.fullmatch(stage.strip()):
        return None
    amount = amount.strip().casefold().replace(",", "")
    if amount in {"", "undisclosed", "not disclosed", "n/a", "-"}:
        return reported
    match = re.fullmatch(r"(?:us\$|\$|usd\s*)?\s*(\d+(?:\.\d+)?)\s*(million|mn|m|billion|bn|b|k)?", amount)
    if not match:
        return None
    value, unit = match.groups()
    factor = {None: 1, "k": 1_000, "m": 1_000_000, "mn": 1_000_000, "million": 1_000_000,
              "b": 1_000_000_000, "bn": 1_000_000_000, "billion": 1_000_000_000}[unit]
    return reported if float(value) * factor <= 8_000_000 else None


def enquiry_size(sizes, seed_verified_on: date | None, *, company_name: str, website: str,
                 max_employees: int = 200, today: date | None = None) -> tuple[str | None, str | None]:
    """Apply the seed exception only to outreach, without storing an inferred headcount."""
    if is_recruitment_agency(company_name, website):
        return None, None
    size_filter = StartupEligibilityFilter(min(200, max_employees))
    known = [str(size) for size in sizes if size and size_filter._parse_employee_count(str(size))[0] is not None]
    if known:
        if any(size_filter.evaluate(size).status != StartupEligibilityStatus.ELIGIBLE for size in known):
            return None, None
        # Use the broadest band so conflicting evidence cannot unlock a generic inbox.
        return max(known, key=lambda size: (size_filter._parse_employee_count(size)[1],
                                            -size_filter._parse_employee_count(size)[0])), None
    today = today or datetime.now(timezone.utc).date()
    if seed_verified_on and today - timedelta(days=30) <= seed_verified_on <= today and max_employees >= 50:
        return "2-50", SEED_SIZE_SOURCE
    return None, None


class StartupEligibilityStatus(str, Enum):
    """Whether a company fits the configured small-startup boundary."""

    ELIGIBLE = "Eligible small startup"
    UNKNOWN = "Unknown company size"
    INELIGIBLE = "Outside small-startup target"


@dataclass(frozen=True)
class StartupEligibilityResult:
    """Explainable company-size targeting result."""

    status: StartupEligibilityStatus
    reason: str
    estimated_min_employees: Optional[int] = None
    estimated_max_employees: Optional[int] = None


class FounderPostGate:
    """Apply the strict size ceiling with a narrow exception for founder posts."""

    def __init__(self, session, settings, profile):
        self.size_filter = StartupEligibilityFilter(min(200, profile.preferences.small_startup_max_employees))
        ignored = {"git", "github", "agile", "linux", "rest", "api", "apis"}
        skills = sorted({skill.strip().casefold() for skill in (
            *profile.skills.languages, *profile.skills.frameworks, *profile.skills.databases, *profile.skills.ai_ml,
        ) if skill.strip() and skill.strip().casefold() not in ignored})
        self.stack = re.compile(r"(?<!\w)(?:" + "|".join(map(re.escape, skills)) + r")(?!\w)", re.I) if skills else None
        self.by_name, self.by_domain = {}, {}
        for name, website, size in session.execute(
            select(CompanyModel.normalized_name, CompanyModel.normalized_website, CompanyModel.employee_count)
            .where(CompanyModel.employee_count.is_not(None))
        ):
            self.by_name.setdefault(name, set()).add(size)
            self.by_domain.setdefault(website.split("/", 1)[0], set()).add(size)
        path = settings.config_dir / "company_sizes.yaml"
        reviewed = yaml.safe_load(path.read_text(encoding="utf-8")) or {} if path.is_file() else {}
        for domain, evidence in reviewed.items():
            if size := evidence.get("employee_count"):
                self.by_domain.setdefault(domain, set()).add(size)
                self.by_name.setdefault(normalize_name(evidence.get("company_name")), set()).add(size)

    def evaluate(self, job, company):
        domain = company.normalized_website.split("/", 1)[0]
        contact_domain = (job.public_contact_email or "").rpartition("@")[2]
        if is_recruitment_agency(company.company_name, company.website) or is_recruitment_agency(None, contact_domain):
            return StartupEligibilityResult(StartupEligibilityStatus.INELIGIBLE, EXCLUDED_AGENCY)
        sizes = {company.employee_count} | self.by_name.get(company.normalized_name, set())
        sizes |= self.by_domain.get(domain, set()) | self.by_domain.get(contact_domain, set())
        decisions = [self.size_filter.evaluate(size) for size in sorted(size for size in sizes if size)]
        for decision in decisions:
            if (decision.status == StartupEligibilityStatus.INELIGIBLE
                    or (decision.estimated_max_employees or 0) > self.size_filter.max_employees):
                return StartupEligibilityResult(StartupEligibilityStatus.INELIGIBLE, "Outside founder-post size ceiling")
        verified = next((item for item in decisions if item.status == StartupEligibilityStatus.ELIGIBLE), None)
        if verified:
            return verified
        evidence = f"{job.job_title} {job.description or ''}"
        if self.stack and STUDENT_POST.search(evidence) and self.stack.search(evidence):
            return StartupEligibilityResult(StartupEligibilityStatus.ELIGIBLE, FOUNDER_POST_UNVERIFIED)
        return self.size_filter.evaluate(None)


class StartupEligibilityFilter:
    """Classify public employee-count labels without guessing missing data."""

    def __init__(self, max_employees: int = 200, allow_unknown: bool = False) -> None:
        self.max_employees = max_employees
        self.allow_unknown = allow_unknown

    @staticmethod
    def _parse_employee_count(value: Optional[str]) -> tuple[Optional[int], Optional[int]]:
        if not value or not value.strip():
            return None, None

        normalized = value.lower().replace(",", "").strip()
        numbers = [int(item) for item in re.findall(r"\d+", normalized)]
        if not numbers:
            return None, None

        if len(numbers) >= 2:
            return numbers[0], numbers[1]

        number = numbers[0]
        if "+" in normalized or any(token in normalized for token in ["over", "more than", "above"]):
            return number, None
        if any(token in normalized for token in ["under", "less than", "up to", "<"]):
            return 1, number
        return number, number

    def evaluate(self, employee_count: Optional[str], *, company_name: str | None = None,
                 website: str | None = None) -> StartupEligibilityResult:
        if is_recruitment_agency(company_name, website):
            return StartupEligibilityResult(StartupEligibilityStatus.INELIGIBLE, EXCLUDED_AGENCY)
        minimum, maximum = self._parse_employee_count(employee_count)

        if minimum is None:
            status = (
                StartupEligibilityStatus.ELIGIBLE
                if self.allow_unknown
                else StartupEligibilityStatus.UNKNOWN
            )
            return StartupEligibilityResult(
                status=status,
                reason="Company size is not publicly known; no small-startup assumption was made.",
            )

        if minimum > self.max_employees:
            return StartupEligibilityResult(
                status=StartupEligibilityStatus.INELIGIBLE,
                reason=(
                    f"Company has at least {minimum} employees, above the configured "
                    f"small-startup ceiling of {self.max_employees}."
                ),
                estimated_min_employees=minimum,
                estimated_max_employees=maximum,
            )

        if maximum is None:
            return StartupEligibilityResult(
                status=StartupEligibilityStatus.UNKNOWN,
                reason=(
                    f"Company size is listed as {minimum}+ employees, so it cannot be "
                    "confirmed below the small-startup ceiling."
                ),
                estimated_min_employees=minimum,
            )

        if maximum <= self.max_employees:
            return StartupEligibilityResult(
                status=StartupEligibilityStatus.ELIGIBLE,
                reason=(
                    f"Published company size ({minimum}-{maximum}) is within the configured "
                    f"ceiling of {self.max_employees}."
                ),
                estimated_min_employees=minimum,
                estimated_max_employees=maximum,
            )

        return StartupEligibilityResult(
            status=StartupEligibilityStatus.UNKNOWN,
            reason=(
                f"Published size band ({minimum}-{maximum}) crosses the configured "
                f"small-startup ceiling of {self.max_employees}."
            ),
            estimated_min_employees=minimum,
            estimated_max_employees=maximum,
        )
