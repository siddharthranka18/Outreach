"""Zero-key HiringCafe public MCP discovery adapter.

Uses HiringCafe's documented Streamable HTTP JSON-RPC endpoint
(https://hiringcafe.com/api/mcp) exposing `search_jobs` and `get_job_details`.
No API key or sign-in is required for public listings.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import html
import json
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlsplit, urlunsplit

from startup_agent.discovery.andhra_startup_map import _is_target_role
import httpx

from startup_agent.discovery.base import BaseDiscoverySource, DiscoveryResult
from startup_agent.discovery.direct_ats import extract_ats_target
from startup_agent.discovery.employer_lookup import known_employer
from startup_agent.discovery.portfolio import india_location
from startup_agent.matching.startup_filter import is_recruitment_agency
from startup_agent.models.company import Company
from startup_agent.models.job import Job
from startup_agent.utils.http_client import HttpClient
from startup_agent.utils.normalizers import normalize_job_url, normalize_name

logger = logging.getLogger("startup_agent.discovery.hiringcafe_mcp")

HIRINGCAFE_MCP_URL = "https://hiringcafe.com/api/mcp"
MCP_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}
DEFAULT_INDIA_QUERIES = (
    "software",
    "backend",
    "AI",
    "ML",
    "full stack",
    "product engineer",
)
DEFAULT_REMOTE_QUERIES = (
    "software engineer intern",
    "backend intern",
    "ai intern",
    "ml intern",
    "full stack intern",
    "product engineering intern",
)
EXTRA_INTERN_MARKERS = re.compile(
    r"\b(?:ai\s+intern|ml\s+intern|ai\s+agent\s+engineer|ai\s*&\s*innovation|fullstack|full[- ]stack|product\s+engineer(?:ing)?\s+intern)\b",
    re.IGNORECASE,
)
DOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9-]+)+$", re.IGNORECASE)
CARD_HEADER_RE = re.compile(r"^###\s+\[([^\]]+)\]\((https://hiringcafe\.com/job/[^)\s]+)\)")
FIELD_RE = re.compile(r"^-\s+\*\*([^:*]+):\*\*\s*(.+)$")
COMPANY_RE = re.compile(r"^\*\*([^*]+)\*\*\s*$")
URL_RE = re.compile(r"https://[^\s)>\"']+")


def _strip_tracking(url: str) -> str:
    """Return canonical HTTPS HiringCafe URL without UTM tracking parameters."""
    parsed = urlsplit((url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname:
        return ""
    if parsed.hostname.removeprefix("www.") == "hiringcafe.com":
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))
    return url.strip()


def _domain_from_logo_url(logo_url: str) -> str:
    """Extract employer domain from HiringCafe's favicon URL (`?domain=...`)."""
    if not logo_url:
        return ""
    parsed = urlsplit(logo_url)
    domain = (parse_qs(parsed.query).get("domain") or [""])[0].strip().lower().removeprefix("www.")
    if not DOMAIN_RE.fullmatch(domain) or domain in {"hiringcafe.com", "googleusercontent.com", "google.com"}:
        return ""
    return domain


def _parse_mcp_payload(response: httpx.Response) -> Dict[str, Any]:
    """Decode either JSON or SSE (`text/event-stream`) MCP response bodies."""
    content_type = (response.headers.get("content-type") or "").lower()
    text = response.text or ""
    if "text/event-stream" in content_type or text.lstrip().startswith("event:") or text.lstrip().startswith("data:"):
        for line in reversed(text.splitlines()):
            line = line.strip()
            if line.startswith("data:"):
                raw = line[5:].strip()
                if raw and raw != "[DONE]":
                    return json.loads(raw)
        raise ValueError("Empty SSE MCP response payload.")
    return response.json()


def _parse_search_cards(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Parse structured job cards from `search_jobs` markdown + `_meta`."""
    content = result.get("content") or []
    markdown = "\n".join(
        block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
    )
    meta_jobs = (
        (result.get("_meta") or {})
        .get("hiringcafe.com/job-cards", {})
        .get("jobs", [])
    )
    meta_by_id: Dict[str, Dict[str, Any]] = {}
    if isinstance(meta_jobs, list):
        for item in meta_jobs:
            if isinstance(item, dict) and item.get("id"):
                meta_by_id[str(item["id"])] = item

    cards: List[Dict[str, Any]] = []
    if not markdown.strip():
        return cards

    sections = re.split(r"\n---\s*\n", markdown)
    for section in sections:
        lines = [line.strip() for line in section.splitlines() if line.strip()]
        header_idx = next((i for i, ln in enumerate(lines) if CARD_HEADER_RE.match(ln)), None)
        if header_idx is None:
            continue
        match = CARD_HEADER_RE.match(lines[header_idx])
        assert match is not None
        title = html.unescape(match.group(1)).strip()
        url = _strip_tracking(match.group(2))
        company = ""
        fields: Dict[str, str] = {}
        summary_lines: List[str] = []

        for ln in lines[header_idx + 1:]:
            if not company and (cm := COMPANY_RE.match(ln)):
                company = html.unescape(cm.group(1)).strip()
                continue
            if fm := FIELD_RE.match(ln):
                fields[fm.group(1).strip().lower()] = fm.group(2).strip()
                continue
            if ln.startswith("#"):
                continue
            summary_lines.append(ln)

        job_id = fields.get("job id", "").strip()
        if not job_id:
            job_id = urlsplit(url).path.rstrip("/").rsplit("-", 1)[-1]
        meta = meta_by_id.get(job_id, {})
        domain = _domain_from_logo_url(str(meta.get("logo") or ""))

        cards.append(
            {
                "job_id": job_id,
                "title": title,
                "company": company or str(meta.get("company") or "").strip(),
                "url": url,
                "location": fields.get("location", ""),
                "workplace": fields.get("workplace", ""),
                "employment_type": fields.get("employment type", ""),
                "seniority": fields.get("seniority", ""),
                "posted": fields.get("posted", ""),
                "summary": " ".join(summary_lines).strip(),
                "domain": domain,
            }
        )
    return cards


def _parse_job_details(result: Dict[str, Any]) -> Tuple[str, List[str]]:
    """Extract full description text and any direct employer ATS URLs."""
    content = result.get("content") or []
    markdown = "\n".join(
        block.get("text", "") for block in content if isinstance(block, dict) and block.get("type") == "text"
    )
    if not markdown.strip():
        return "", []
    ats_urls = [u for u in URL_RE.findall(markdown) if "hiringcafe.com" not in u]
    # Keep text starting from Requirements summary / Full description when present.
    marker = re.search(r"##\s+(?:Requirements summary|Full description)\b", markdown, re.I)
    body = markdown[marker.start():] if marker else markdown
    plain = re.sub(r"^#+\s*", "", body, flags=re.M).strip()
    return plain, ats_urls


def _parse_posted_date(value: str) -> Optional[datetime]:
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_relevant_role(title: str) -> bool:
    if not title:
        return False
    return _is_target_role(title) or bool(EXTRA_INTERN_MARKERS.search(title))


class HiringCafeMcpSource(BaseDiscoverySource):
    """Discovers structured early-career startup jobs via HiringCafe public MCP."""

    def __init__(
        self,
        employers: Optional[Dict[str, Tuple[str, Dict[str, Any]]]] = None,
        name: str = "hiringcafe_mcp",
        url: str = HIRINGCAFE_MCP_URL,
        options: Optional[Dict[str, Any]] = None,
        enabled: bool = True,
        http_client: Optional[HttpClient] = None,
    ) -> None:
        super().__init__(name=name, enabled=enabled)
        self.employers = employers or {}
        self.url = url or HIRINGCAFE_MCP_URL
        self.options = options or {}
        self.http_client = http_client or HttpClient(
            timeout=20.0, max_retries=2, rate_limit_delay=0.5, public_only=True
        )
        self.fetched_count = 0
        self.parsed_count = 0
        self.deduped_count = 0
        self.kept_count = 0
        self.rejections: Counter[str] = Counter()
        self.partial_error = ""
        self._rpc_id = 0

    def _rpc_call(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        self._rpc_id += 1
        payload = {"jsonrpc": "2.0", "id": self._rpc_id, "method": method, "params": params}
        resp = self.http_client.post(self.url, json_data=payload, headers=MCP_HEADERS)
        data = _parse_mcp_payload(resp)
        if not isinstance(data, dict) or "error" in data or "result" not in data:
            raise ValueError(f"Unexpected MCP response shape for {method}.")
        result = data["result"]
        if not isinstance(result, dict):
            raise ValueError(f"Unexpected MCP result type for {method}.")
        return result

    def list_tools(self) -> List[Dict[str, Any]]:
        """Query `tools/list` to inspect the live MCP parameter schema."""
        result = self._rpc_call("tools/list", {})
        tools = result.get("tools") or []
        return [t for t in tools if isinstance(t, dict)]

    def _build_queries(self) -> List[Dict[str, Any]]:
        max_employees = int(self.options.get("max_employees", 200))
        limit = min(25, max(1, int(self.options.get("limit_per_query", 10))))
        posted_days = self.options.get("posted_within_days")
        india_queries = self.options.get("india_queries") or DEFAULT_INDIA_QUERIES
        remote_queries = self.options.get("remote_queries") or DEFAULT_REMOTE_QUERIES

        queries: List[Dict[str, Any]] = []
        # Note: HiringCafe's `location: "India"` matches Indiana, US.
        # Use `company_hq_countries: ["IN"]` for India + strict client-side location checks.
        for term in india_queries:
            args: Dict[str, Any] = {
                "search": term,
                "company_hq_countries": ["IN"],
                "employment_types": ["Internship"],
                "max_employees": max_employees,
                "limit": limit,
            }
            if posted_days:
                args["posted_within_days"] = int(posted_days)
            queries.append(args)

        for term in remote_queries:
            args = {
                "search": term,
                "location": "remote",
                "workplace_types": ["Remote"],
                "employment_types": ["Internship"],
                "max_employees": max_employees,
                "limit": limit,
            }
            if posted_days:
                args["posted_within_days"] = int(posted_days)
            queries.append(args)
        return queries

    def discover(self) -> DiscoveryResult:
        """Query HiringCafe MCP and return normalized Company/Job entities."""
        if not self.is_enabled():
            return DiscoveryResult()

        self.fetched_count = 0
        self.parsed_count = 0
        self.deduped_count = 0
        self.kept_count = 0
        self.rejections = Counter()
        self.partial_error = ""

        seen_keys = set()
        companies: Dict[str, Company] = {}
        jobs: Dict[str, Job] = {}
        detail_budget = min(15, max(0, int(self.options.get("max_details", 8))))
        successful_queries = 0

        for args in self._build_queries():
            try:
                result = self._rpc_call("tools/call", {"name": "search_jobs", "arguments": args})
                cards = _parse_search_cards(result)
                successful_queries += 1
            except (httpx.HTTPError, OSError, ValueError, json.JSONDecodeError) as exc:
                logger.warning("HiringCafe MCP query failed (%s): %s", type(exc).__name__, exc)
                self.partial_error = f"One or more HiringCafe MCP queries failed ({type(exc).__name__})."
                continue

            self.fetched_count += len(cards)
            for card in cards:
                self.parsed_count += 1
                title = card["title"]
                company_name = card["company"]
                job_url = card["url"]
                if not title or not company_name or not job_url:
                    self.rejections["missing_required_fields"] += 1
                    continue

                dedup_key = (normalize_name(company_name), normalize_name(title))
                if dedup_key in seen_keys:
                    self.deduped_count += 1
                    continue
                seen_keys.add(dedup_key)

                if is_recruitment_agency(company_name, card["domain"]):
                    self.rejections["excluded_agency"] += 1
                    continue
                if not _is_relevant_role(title):
                    self.rejections["non_target_role"] += 1
                    continue

                raw_loc = " / ".join(p for p in (card["location"], card["workplace"]) if p)
                location = india_location(raw_loc)
                if not location:
                    self.rejections["outside_india_or_worldwide"] += 1
                    continue

                domain = card["domain"]
                employer = known_employer(company_name, self.employers, domain or None)
                evidence: Dict[str, Any] = {}
                if employer:
                    domain, evidence = employer
                if not domain:
                    self.rejections["missing_employer_domain"] += 1
                    continue

                website = f"https://{domain}"
                description = card["summary"]
                raw_text = description
                ats_urls: List[str] = []

                if detail_budget > 0 and card["job_id"]:
                    detail_budget -= 1
                    try:
                        detail_result = self._rpc_call(
                            "tools/call",
                            {"name": "get_job_details", "arguments": {"job_id": card["job_id"]}},
                        )
                        detail_text, found_urls = _parse_job_details(detail_result)
                        if detail_text:
                            description = detail_text
                            raw_text = detail_text
                        for candidate in found_urls:
                            if extract_ats_target(candidate, company_name, website, evidence.get("employee_count")):
                                ats_urls.append(candidate)
                    except (httpx.HTTPError, OSError, ValueError, json.JSONDecodeError) as exc:
                        logger.debug("HiringCafe details unavailable for %s (%s)", card["job_id"], type(exc).__name__)

                companies[domain] = Company(
                    company_name=company_name,
                    website=website,
                    source_name=self.name,
                    source_url=job_url,
                    employee_count=evidence.get("employee_count"),
                    careers_url=evidence.get("careers_url") or (ats_urls[0] if ats_urls else None),
                    ats_urls=ats_urls,
                    location=location,
                )
                norm_url = normalize_job_url(job_url)
                jobs[norm_url] = Job(
                    job_title=title,
                    job_url=job_url,
                    source_name=self.name,
                    company_name=company_name,
                    company_website=website,
                    description=description,
                    raw_text=raw_text,
                    location=location,
                    employment_type=card["employment_type"] or "Internship",
                    experience_level=card["seniority"] or None,
                    source_job_id=card["job_id"] or norm_url,
                    posted_at=_parse_posted_date(card["posted"]),
                    status="open",
                )

        if not successful_queries:
            logger.warning("HiringCafe MCP returned no usable responses; returning empty result.")
            return DiscoveryResult()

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
