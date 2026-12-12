"""Read Google Alerts RSS and Atom feeds without credentials."""

from itertools import islice
import time
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

import httpx

from startup_agent.discovery.public_posts import PUBLIC_EMAIL, PublicPostsSource, https_url, plain_text
from startup_agent.utils.http_client import HttpClient


def is_google_alerts_feed(url: str) -> bool:
    if not https_url(url):
        return False
    parsed = urlsplit(url)
    return (parsed.hostname == "www.google.com" and parsed.path.startswith("/alerts/feeds/")
            and len(parsed.path.split("/")) == 5 and all(parsed.path.split("/")[-2:]))


def unwrap_alert_url(url: str) -> str:
    if not https_url(url):
        return ""
    parsed = urlsplit(url)
    if parsed.hostname in {"www.google.com", "google.com"} and parsed.path == "/url":
        query = parse_qs(parsed.query)
        url = (query.get("url") or query.get("q") or [""])[0]
    return https_url(url)


def parse_alerts_feed(payload: bytes, max_items: int):
    if len(payload) > 1_500_000 or b"\x00" in payload or b"<!DOCTYPE" in payload or b"<!ENTITY" in payload:
        raise ValueError("Unsupported alerts feed XML")
    root = ET.fromstring(payload)
    entries = (node for node in root.iter() if node.tag.rsplit("}", 1)[-1] in {"entry", "item"})
    for entry in islice(entries, max_items):
        fields = {}
        link = ""
        for child in entry:
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "link" and child.get("rel", "alternate") == "alternate":
                link = link or child.get("href") or child.text or ""
            fields.setdefault(tag, "".join(child.itertext()))
        snippet = plain_text(fields.get("content") or fields.get("description") or fields.get("summary") or "")
        emails = {email.lower() for email in PUBLIC_EMAIL.findall(snippet)}
        yield {
            "title": plain_text(fields.get("title", "")), "url": unwrap_alert_url(link.strip()),
            "posted_date_raw": fields.get("published") or fields.get("pubDate") or fields.get("updated") or "",
            "summary": snippet,
            "verified_contact_email": next(iter(emails)) if len(emails) == 1 else None,
        }


class GoogleAlertsSource(PublicPostsSource):
    def __init__(self, feeds, employers, max_age_days, max_items=25, http_client=None):
        super().__init__("google_alerts", employers, max_age_days)
        self.feeds = list(dict.fromkeys(feeds))[:12]
        self.max_items = min(100, max(1, int(max_items)))
        self.http_client = http_client or HttpClient(timeout=4, max_retries=0, public_only=True)

    def discover(self):
        records = []
        successful = 0
        for feed in self.feeds:
            if self.http_client.deadline and time.monotonic() >= self.http_client.deadline:
                self.partial_error = "Alerts time budget reached"
                break
            if not is_google_alerts_feed(feed):
                self.rejections["invalid_alert_feed_url"] += 1
                continue
            try:
                response = self.http_client.get(feed, allow_redirects=False, private_url=True)
                records.extend(parse_alerts_feed(response.content, self.max_items))
                successful += 1
            except (httpx.HTTPError, ET.ParseError, ValueError):
                self.partial_error = "One or more Google Alerts feeds could not be read"
        if self.feeds and not successful:
            raise RuntimeError("No valid Google Alerts feed could be read")
        return self.normalize(records)
