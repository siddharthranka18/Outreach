"""Find public ATS boards when an employer has not linked one from its site."""

import json
import re
from urllib.parse import urlsplit

import httpx

from startup_agent.utils.http_client import HttpClient

ATS_PUBLIC_BOARDS = {
    "greenhouse": "https://job-boards.greenhouse.io/{slug}",
    "lever": "https://jobs.lever.co/{slug}",
    "ashby": "https://jobs.ashbyhq.com/{slug}",
}
ATS_ENDPOINTS = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
}


def candidate_slugs(domain: str) -> tuple[str, ...]:
    label, _, suffix = domain.removeprefix("www.").partition(".")
    if not suffix or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,60}", label):
        return ()
    return (label, label.replace("-", "") + suffix) if suffix in {"ai", "io"} else (label,)


class AtsProber:
    def __init__(self, deadline: float, client=None):
        self.client = client or HttpClient(timeout=3.5, max_retries=0, public_only=True)
        self.client.deadline = deadline
        self.remaining = 15
        self.blocked = set()

    def probe(self, domain: str, *, alternate: bool = False) -> list[str]:
        slugs = candidate_slugs(domain)
        if self.remaining <= 0 or not slugs:
            return []
        self.remaining -= 1
        slug = slugs[-1] if alternate else slugs[0]
        domain_in_posting = re.compile(rf"(?<![\w.-])(?:www\.)?{re.escape(domain)}(?![\w.-])", re.I)
        for platform, template in ATS_ENDPOINTS.items():
            if platform in self.blocked:
                continue
            url = template.format(slug=slug)
            try:
                response = self.client.get(url, allowed_domain=urlsplit(url).hostname, allow_redirects=False)
                data = response.json()
                jobs = data if platform == "lever" else data.get("jobs") if isinstance(data, dict) else None
                if not isinstance(jobs, list) or not jobs:
                    continue
                # A successful slug can belong to another company. Use an employer backlink to disambiguate.
                if domain_in_posting.search(json.dumps(data if isinstance(data, dict) else jobs[:15])):
                    return [ATS_PUBLIC_BOARDS[platform].format(slug=slug)]
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 403, 429}:
                    self.blocked.add(platform)
            except (httpx.HTTPError, OSError, ValueError):
                continue
        return []
