"""Read recent early-stage technology leads from bharat.digital's CC BY 4.0 CSV."""

import csv
from datetime import date, datetime, timedelta
from io import StringIO
from urllib.parse import urlsplit
import logging
import time

from bs4 import BeautifulSoup
import httpx

from startup_agent.discovery.funding_feeds import resolve_funding_company
from startup_agent.utils.normalizers import normalize_name
from startup_agent.matching.startup_filter import seed_funding_date

from startup_agent.utils.http_client import HttpClient

TRACKER_URL = "https://bharat.digital/startups/funding/"
CSV_URL = "https://bharat.digital/startups/funding.csv"
LICENSE_URL = "https://bharat.digital/license/"
STAGES = {"pre-seed", "seed", "angel", "series a"}
CATEGORIES = {"ai", "deep tech", "saas", "security", "climate tech", "fintech & payments", "govtech"}
FUNDING_PUBLISHERS = {"inc42.com", "yourstory.com", "entrackr.com"}


def funded_employers(reviewed: dict, client=None, today=None) -> list[dict]:
    """Resolve recent CSV companies against stored evidence or linked funding coverage."""
    if client is None:
        client = HttpClient(timeout=5, max_retries=0, public_only=True)
        client.deadline = time.monotonic() + 25
    cutoff = (today or date.today()) - timedelta(days=30)
    known = {normalize_name(row[key]): (domain, row) for domain, row in reviewed.items()
             for key in ("company_name", "funding_tracker_name") if row.get(key)}
    result = []
    article_budget = 3
    try:
        reader = csv.DictReader(StringIO(client.get(CSV_URL).text.lstrip("\ufeff")))
        for row in reader:
            try:
                reported = date.fromisoformat(row.get("first_reported", ""))
            except ValueError:
                continue
            if not cutoff <= reported <= (today or date.today()):
                continue
            if row.get("stage", "").lower() not in STAGES or row.get("category", "").lower() not in CATEGORIES:
                continue
            name = (row.get("startup") or "").strip()
            match = known.get(normalize_name(name))
            seed_date = seed_funding_date(row["stage"], row.get("amount_first_reported") or "", reported)
            if match and match[1].get("careers_url"):
                domain, evidence = match
                result.append({"website": f"https://{domain}", **evidence, "seed_verified_on": seed_date})
            elif seed_date and name and article_budget:
                article_url = next((row[key] for key in ("url_1", "url_2", "url_3") if row.get(key)
                                    and urlsplit(row[key]).scheme == "https"
                                    and (urlsplit(row[key]).hostname or "").removeprefix("www.") in FUNDING_PUBLISHERS), None)
                if article_url:
                    article_budget -= 1
                    domain = urlsplit(article_url).hostname.removeprefix("www.")
                    try:
                        page = BeautifulSoup(client.get(article_url, allowed_domain=domain).text, "html.parser")
                        published = resolve_funding_company(f"{name} raises {row['stage']} in {row['category']}", page, {})
                        if published:
                            _, domain, _, _ = published
                            result.append({"company_name": name, "website": f"https://{domain}",
                                           "careers_url": f"https://{domain}/careers", "source_url": article_url,
                                           "location": "India", "seed_verified_on": seed_date})
                    except (httpx.HTTPError, OSError, ValueError):
                        continue
            if len(result) >= 10:
                break
    except Exception as exc:
        logging.getLogger(__name__).warning("Funding research unavailable (%s).", type(exc).__name__)
    return result


def print_funding_leads(reviewed_companies: dict, *, portfolio_companies: list[dict] | None = None,
                        today: date | None = None) -> None:
    today = today or datetime.now().astimezone().date()
    cutoff = today - timedelta(days=30)
    response = HttpClient().get(CSV_URL)
    reader = csv.DictReader(StringIO(response.text.lstrip("\ufeff")))
    if not {"startup", "first_reported", "stage", "category", "url_1"}.issubset(reader.fieldnames or ()):
        raise ValueError("The funding CSV is missing expected columns.")
    leads = []
    for row in reader:
        name = (row["startup"] or "").strip()
        stage = (row["stage"] or "").strip()
        category = (row["category"] or "").strip()
        source = (row["url_1"] or "").strip()
        if not name or stage.casefold() not in STAGES or category.casefold() not in CATEGORIES:
            continue
        try:
            reported = date.fromisoformat(row["first_reported"] or "")
        except ValueError:
            continue
        if not cutoff <= reported <= today or urlsplit(source).scheme not in {"http", "https"}:
            continue
        leads.append((reported, name, stage, category, source))

    print(f"Funding leads from bharat.digital (CC BY 4.0)\n{TRACKER_URL}\nLicense: {LICENSE_URL}\n")
    seen = set()
    for reported, name, stage, category, source in sorted(leads, reverse=True):
        key = " ".join(name.casefold().split())
        if key in seen:
            continue
        seen.add(key)
        print(f"{reported} | {name} | {stage} | {category}\n  Funding report: {source}")
        reviewed = reviewed_companies.get(key)
        if reviewed:
            print(f"  Careers: {reviewed['careers_url']}")
            print(f"  Published size: {reviewed['employee_count']} ({reviewed['source_url']})")
            if reviewed.get("hiring_email"):
                print(f"  Hiring inbox listed on careers page: {reviewed['hiring_email']}")
        else:
            print("  Employer domain, size, and openings need review.")
    print(f"\n{len(seen)} funding leads from the past 30 days.")
    if portfolio_companies:
        print("\nReviewed startup directory and portfolio leads")
        for company in portfolio_companies:
            print(f"  {company['company_name']} | {company['employee_count']} employees")
            print(f"    Discovery source: {company['discovery_url']}")
            print(f"    Careers: {company['careers_url']}")
