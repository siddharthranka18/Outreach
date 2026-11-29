"""Read employer-published job descriptions and original publication metadata."""

from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from startup_agent.discovery.liveness import liveness_probe
from startup_agent.discovery.structured_jobs import jobposting_nodes
from startup_agent.utils.normalizers import normalize_job_url


@dataclass(frozen=True)
class FreshPosting:
    title: str
    description: str
    location: str
    published_at: datetime | None
    source: str
    questions: tuple[str, ...] = ()


def _date(value):
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return date.replace(tzinfo=timezone.utc) if date.tzinfo is None else date.astimezone(timezone.utc)


def _text(value):
    if not isinstance(value, str):
        return ""
    soup = BeautifulSoup(unescape(value), "html.parser")
    for node in soup.find_all(["script", "style", "noscript"]):
        node.decompose()
    for node in soup.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "br"]):
        node.insert_before("\n")
        node.insert_after("\n")
    return "\n".join(" ".join(line.split()) for line in soup.get_text().splitlines() if line.strip())


def _job_identity(url):
    normalized = normalize_job_url(url)
    if urlsplit(normalized).hostname == "jobs.ashbyhq.com":
        return normalized.split("?", 1)[0].removesuffix("/apply")
    return normalized


def read_fresh_posting(job, client, snapshots):
    url = job.job_url
    probe = liveness_probe(job)
    if probe:
        platform, endpoint = probe
        if platform == "greenhouse":
            endpoint += "?questions=true"
        host = urlsplit(endpoint).hostname
        if endpoint not in snapshots:
            snapshots[endpoint] = client.get(endpoint, allowed_domain=host).json()
        data = snapshots[endpoint]
        if platform == "ashby":
            for row in data["jobs"]:
                published_urls = [row[key] for key in ("jobUrl", "applyUrl") if row.get(key)]
                if row.get("isListed") is False or not any(_job_identity(item) == _job_identity(url) for item in published_urls):
                    continue
                places = [row.get("location"), *(item.get("location") for item in row.get("secondaryLocations") or [])]
                # Ashby defines publishedAt as the last publication.
                page = read_employer_page(job, client, ats_host="jobs.ashbyhq.com")
                return FreshPosting(row["title"], _text(row.get("descriptionHtml") or row.get("descriptionPlain")),
                                    " / ".join(filter(None, places)), page.published_at if page else None,
                                    page.source if page else endpoint)
            return None
        if platform == "greenhouse":
            # updated_at is modified time. Never substitute it for initial publication.
            expires = _date(data.get("application_deadline"))
            if expires and expires < datetime.now(timezone.utc):
                return None
            questions = tuple(item["label"] for item in data.get("questions", []) if item.get("label"))
            return FreshPosting(data["title"], _text(data.get("content")),
                                (data.get("location") or {}).get("name", ""),
                                _date(data.get("first_published")), endpoint, questions)
        if platform == "lever":
            categories = data.get("categories") or {}
            sections = [data.get("description") or data.get("descriptionPlain")]
            sections.extend(f"{item.get('text', '')}\n{_text(item.get('content'))}" for item in data.get("lists") or [])
            sections.append(data.get("additional") or data.get("additionalPlain"))
            page = read_employer_page(job, client, ats_host=urlsplit(url).hostname)
            return FreshPosting(data["text"], "\n".join(_text(part) for part in sections if part),
                                categories.get("location", ""), page.published_at if page else None,
                                page.source if page else endpoint)
        if platform == "workday":
            data = data["jobPostingInfo"]
            published = _date(data.get("datePosted"))
            if not published:
                page = read_employer_page(job, client, ats_host=urlsplit(url).hostname)
                published = page.published_at if page else None
            return FreshPosting(data["title"], _text(data.get("jobDescription")),
                                data.get("location", ""), published, endpoint)
    return read_employer_page(job, client)


def read_employer_page(job, client, *, ats_host=None):
    url = job.job_url
    parsed = urlsplit(url)
    company_url = job.company.website
    if "://" not in company_url:
        company_url = "https://" + company_url
    employer = (urlsplit(company_url).hostname or "").removeprefix("www.")
    host = parsed.hostname or ""
    allowed = ats_host or employer
    if parsed.scheme != "https" or not allowed or (host != allowed and not host.endswith("." + allowed)):
        return None
    from startup_agent.database.repositories import _is_indirect_company_url

    if not ats_host and _is_indirect_company_url(company_url):
        return None
    page = client.get(url, allowed_domain=allowed)
    nodes = jobposting_nodes(BeautifulSoup(page.text, "html.parser"))
    matching = [row for row in nodes if row.get("url") and _job_identity(row["url"]) == _job_identity(url)]
    if not matching and len(nodes) == 1 and not nodes[0].get("url"):
        matching = nodes
    if len(matching) != 1:
        return None
    row = matching[0]
    if (expires := _date(row.get("validThrough"))) and expires < datetime.now(timezone.utc):
        return None
    places = row.get("jobLocation") or []
    if isinstance(places, dict):
        places = [places]
    locations = []
    for place in places:
        address = place.get("address") or {}
        if isinstance(address, dict):
            address = ", ".join(str(address[key]) for key in ("addressLocality", "addressRegion", "addressCountry") if address.get(key))
        if address:
            locations.append(address)
    regions = row.get("applicantLocationRequirements") or []
    if isinstance(regions, dict):
        regions = [regions]
    locations.extend(region["name"] for region in regions if isinstance(region.get("name"), str))
    return FreshPosting(row.get("title") or job.job_title, _text(row.get("description")), " / ".join(locations),
                        _date(row.get("datePosted")), str(page.url))
