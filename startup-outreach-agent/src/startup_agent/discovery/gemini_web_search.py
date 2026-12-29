"""Discover job URLs cited by Gemini's Google Search grounding."""

from datetime import timedelta
import json
from pathlib import Path
import re
import time
from urllib.parse import urlsplit

import httpx
from startup_agent.gemini_access import gemini_post

from startup_agent.discovery.direct_ats import extract_ats_target
from startup_agent.discovery.public_posts import PublicPostsSource, https_url, is_founder_post
from startup_agent.utils.dates import parse_flexible_date
from startup_agent.utils.normalizers import normalize_job_url


FIELDS = ("title", "company", "url", "posted_date_raw", "location", "contact_email", "summary")


class SearchUnavailable(RuntimeError):
    """The key or model cannot run grounded searches in this digest."""


class GeminiWebSearchSource(PublicPostsSource):
    def __init__(self, options, employers, max_age_days, cursor_path: Path, api_key: str):
        super().__init__("gemini_web_search", employers, max_age_days)
        self.options = options
        self.cursor_path = cursor_path
        self.api_key = api_key
        self.deadline = None

    def discover(self):
        queries = [query for query in self.options.get("queries", []) if isinstance(query, str) and query.strip()]
        count = min(len(queries), 6, max(0, int(self.options.get("queries_per_run", 3))))
        if not count:
            return self.normalize([])
        try:
            start = int(json.loads(self.cursor_path.read_text(encoding="utf-8"))["offset"]) % len(queries)
        except (OSError, ValueError, KeyError, TypeError):
            start = 0
        deadline = min(self.deadline or float("inf"), time.monotonic() + 48)
        records, attempted, successes = [], 0, 0
        with httpx.Client(follow_redirects=False) as client:
            for step in range(count):
                if deadline - time.monotonic() < 2:
                    self.partial_error = "Gemini search time budget reached"
                    break
                attempted += 1
                try:
                    records.extend(self._search(client, queries[(start + step) % len(queries)], deadline))
                    successes += 1
                except SearchUnavailable as error:
                    self.partial_error = str(error)
                    break
                except (httpx.HTTPError, ValueError, TypeError, AttributeError, IndexError, KeyError):
                    self.partial_error = self.partial_error or "One or more Gemini searches failed"
        self.cursor_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.cursor_path.with_suffix(".tmp")
        temp.write_text(json.dumps({"offset": (start + attempted) % len(queries)}), encoding="utf-8")
        temp.replace(self.cursor_path)
        if attempted and not successes:
            raise RuntimeError("Gemini grounded search did not return a usable response")
        return self.normalize(records)

    def _search(self, client, query, deadline):
        model = self.options.get("model", "gemini-3.5-flash-lite")
        if not re.fullmatch(r"gemini-[\w.-]+", model):
            raise ValueError("Invalid Gemini search model")
        window_start = (self.now - timedelta(days=self.max_age_days)).date().isoformat()
        prompt = (
            f"Run Google Search for this query: {query}\n"
            f"Find up to five actual job postings dated on or after {window_start}. "
            "Use the actual original post date and an exact cited LinkedIn /posts/ or employer ATS posting URL. "
            "Do not guess the employer, location, date, or contact. Copy contact_email only if explicitly printed "
            "in the posting, otherwise use null. Prefer internships available to candidates in India. "
            f"Return only a JSON array with fields {', '.join(FIELDS)}. Return [] if none qualify."
        )
        response = gemini_post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            key=self.api_key, post=client.post, retry_transient=True,
            json={"contents": [{"parts": [{"text": prompt}]}], "tools": [{"google_search": {}}],
                  "generationConfig": {"maxOutputTokens": 2500, "temperature": 0.1}},
            timeout=min(14, deadline - time.monotonic()),
        )
        if not response.is_success:
            self.partial_error = f"Gemini search returned HTTP {response.status_code}"
            if response.status_code in {401, 403, 404, 429}:
                raise SearchUnavailable(self.partial_error)
            raise ValueError(self.partial_error)
        candidate = response.json()["candidates"][0]
        rendered = "".join(part.get("text", "") for part in candidate["content"]["parts"] if not part.get("thought"))
        fenced = re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", rendered, re.S | re.I)
        records = json.loads(fenced[1] if fenced else rendered)
        if not isinstance(records, list):
            raise ValueError("Expected a JSON array")
        if not records:
            return []
        cited = self._cited_urls(client, candidate, deadline)
        accepted = []
        for row in records[:10]:
            if not isinstance(row, dict) or not all(
                isinstance(row.get(field), str) for field in FIELDS if field != "contact_email"
            ):
                continue
            if not https_url(row["url"]) or normalize_job_url(row["url"]) not in cited:
                self.rejections["uncited_job_url"] += 1
                continue
            if not (is_founder_post(row["url"]) or extract_ats_target(row["url"], "", row["url"])):
                self.rejections["unsupported_job_host"] += 1
                continue
            if not parse_flexible_date(row["posted_date_raw"], self.now):
                self.rejections["missing_post_date"] += 1
                continue
            # Citation metadata verifies the URL, not a generated mailbox. Only
            # directly fetched snippets can supply a verified contact.
            accepted.append({field: row[field] for field in FIELDS if field != "contact_email"})
        return accepted

    def _cited_urls(self, client, candidate, deadline):
        urls = set()
        for chunk in candidate.get("groundingMetadata", {}).get("groundingChunks", [])[:8]:
            uri = https_url(chunk.get("web", {}).get("uri", ""))
            if not uri:
                continue
            parsed = urlsplit(uri)
            if parsed.hostname == "vertexaisearch.cloud.google.com" and parsed.path.startswith("/grounding-api-redirect/"):
                remaining = deadline - time.monotonic()
                if remaining < 1:
                    break
                try:
                    redirect = client.get(uri, timeout=min(3, remaining))
                except httpx.HTTPError:
                    continue
                uri = https_url(redirect.headers.get("Location", "")) if redirect.is_redirect else ""
            if uri:
                urls.add(normalize_job_url(uri))
        return urls
