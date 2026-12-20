"""Recover recruiting addresses published in an employer's job description."""

import json
import re
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

ADDRESS = re.compile(r"[a-z0-9][a-z0-9._+%-]*@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.I)
ROLE_INBOXES = {"careers", "career", "hiring", "jobs", "recruiting", "recruitment", "talent", "founders", "hr"}
UNRELATED = {"noreply", "no-reply", "donotreply", "do-not-reply", "privacy", "legal", "security", "support",
             "billing", "unsubscribe", "abuse", "sales", "press", "accessibility", "accommodations", "dpo"}
EXCLUDED_DOMAINS = {"example.com", "example.org", "example.net"}
RECRUITING = re.compile(r"\b(?:reach out|apply|hiring|recruit\w*|resum[eé]|cv|career\w*|internship|email)\b", re.I)


def extract_jd_contacts(description: str, employer_url: str) -> list[dict[str, str]]:
    domain = (urlsplit(employer_url).hostname or "").removeprefix("www.")
    if not domain or not description:
        return []
    soup = BeautifulSoup(description, "html.parser")
    mailto = {unquote(link["href"][7:].split("?", 1)[0]).lower().strip()
              for link in soup.select('a[href^="mailto:" i]')}
    content = soup.get_text(" ", strip=True)
    addresses = set(mailto)
    for match in ADDRESS.finditer(content):
        address = match[0].lower()
        if address.split("@", 1)[0] in ROLE_INBOXES or RECRUITING.search(content[max(0, match.start()-95):match.end()+55]):
            addresses.add(address)
    contacts = []
    for address in sorted(addresses):
        local, _, host = address.partition("@")
        if (not ADDRESS.fullmatch(address) or host != domain or host in EXCLUDED_DOMAINS
                or local.split("+", 1)[0] in UNRELATED):
            continue
        if local in {"hello", "contact", "info", "team", "admin", "office"}:
            continue  # These still follow the employer-site generic inbox policy.
        kind = "role_inbox" if local in ROLE_INBOXES else "named_personal"
        contacts.append({"email": address, "kind": kind, "source": "jd_embedded"})
    return sorted(contacts, key=lambda contact: (contact["kind"] != "named_personal", contact["email"]))[:6]


def save_jd_contacts(stored_job, observed_job, employer_url: str) -> None:
    """Refresh evidence from an observed description, including removed addresses."""
    raw = getattr(observed_job, "raw_text", None)
    description = observed_job.description or ""
    if raw or description:
        combined = raw + "\n" + description if raw and raw != description else description or raw
        contacts = extract_jd_contacts(combined, employer_url)
        for contact in contacts:
            contact["source_url"] = observed_job.job_url
        stored_job.jd_contacts_json = json.dumps(contacts) if contacts else None
