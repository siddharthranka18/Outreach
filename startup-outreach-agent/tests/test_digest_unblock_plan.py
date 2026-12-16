from datetime import date, datetime, timedelta, timezone
import json

from bs4 import BeautifulSoup
import httpx
import pytest

from startup_agent.config.settings import Settings, SourceConfig
from startup_agent.database.models import AtsBoardModel
from startup_agent.database.repositories import CompanyRepository
from startup_agent.discovery import ats_registry_seed
from startup_agent.discovery.ats_prober import AtsProber
from startup_agent.discovery.base import BaseDiscoverySource, DiscoveryResult
from startup_agent.discovery.community_feeds import GithubBoardLeadSource
from startup_agent.discovery.career_ops_importer import registry_targets
from startup_agent.discovery.direct_ats import DirectAtsDiscoverySource
from startup_agent.discovery.jd_contacts import extract_jd_contacts
from startup_agent.discovery.pipeline import DiscoveryPipeline
from startup_agent.discovery.portfolio import PortfolioDiscoverySource
from startup_agent.discovery.public_ats import schema_remote_location
from startup_agent.hosted_delivery import cold_enquiry_cards, enquiry_candidates
from startup_agent.matching.profile import CandidateProfile
from startup_agent.matching.startup_filter import SEED_SIZE_SOURCE, enquiry_size, seed_funding_date
from startup_agent.models.company import Company
from startup_agent.models.job import Job


@pytest.mark.parametrize("sizes,name,expected", [
    ((None,), "Acme", ("2-50", SEED_SIZE_SOURCE)),
    (("51-200",), "Acme", ("51-200", None)),
    (("2-10", "500+"), "Acme", (None, None)),
    ((None,), "Acme Staffing", (None, None)),
])
def test_only_recent_seed_evidence_unblocks_unknown_size(sizes, name, expected):
    today = date(2026, 12, 16)
    reported = seed_funding_date("Seed", "$8 million", today)
    assert enquiry_size(sizes, reported, company_name=name, website="https://acme.ai", today=today) == expected
    assert seed_funding_date("Seed", "$8.1 million", today) is None
    assert seed_funding_date("Series A", "", today) is None
    assert enquiry_size((None,), today - timedelta(days=31), company_name="Acme",
                        website="https://acme.ai", today=today) == (None, None)


def test_jd_contacts_prioritize_named_recruiting_email():
    result = extract_jd_contacts(
        '<p>Reach out to priya@acme.ai or careers@acme.ai with your CV. '
        'Ignore noreply@acme.ai, support@acme.ai and recruiting@another.ai. '
        '<a href="mailto:lee%40acme.ai">Contact the hiring team</a></p>', "https://acme.ai",
    )
    assert [(item["email"], item["kind"], item["source"]) for item in result] == [
        ("lee@acme.ai", "named_personal", "jd_embedded"),
        ("priya@acme.ai", "named_personal", "jd_embedded"),
        ("careers@acme.ai", "role_inbox", "jd_embedded"),
    ]


def test_experienced_ats_role_yields_enquiry_candidate(db_session, tmp_path, monkeypatch):
    company = Company("Acme", "https://acme.ai", "ashby:acme", "https://jobs.ashbyhq.com/acme",
                      employee_count="11-50", careers_url="https://acme.ai/careers")
    posting = Job("Backend Engineer (1–2 years)", "https://jobs.ashbyhq.com/acme/abc", "ashby:acme",
                  company_name="Acme", company_website=company.website, location="Bengaluru, India",
                  employment_type="Full-time", description="Build Python APIs. Reach out to priya@acme.ai to apply.")

    class Feed(BaseDiscoverySource):
        def discover(self):
            return DiscoveryResult(companies=[company], jobs=[posting])

    settings = Settings(base_dir=tmp_path)
    DiscoveryPipeline(session=db_session, settings=settings, custom_adapters=[Feed("fixture")],
                      auto_expand_ats=False).run()
    monkeypatch.setattr("startup_agent.hosted_delivery.gallery_leads", lambda *args, **kwargs: [])
    monkeypatch.setattr("startup_agent.hosted_delivery.funded_employers", lambda *args: [])
    monkeypatch.setattr("startup_agent.hosted_delivery.employer_page", lambda url, *args: (
        url, BeautifulSoup("<p>Build developer tools. careers@acme.ai</p>", "html.parser")))
    monkeypatch.setattr("startup_agent.hosted_delivery.board_jobs", lambda *args: [])
    profile = CandidateProfile.load()
    lead, = enquiry_candidates(db_session, settings, profile)
    assert lead["recipient"] == "priya@acme.ai" and lead["source"] == posting.job_url
    assert lead["contact_kind"] == "jd_embedded"
    assert cold_enquiry_cards([lead], profile, {"acme.ai"}, []) == []


def test_seed_enquiry_probes_and_persists_owned_board(db_session, tmp_path, monkeypatch):
    class Client:
        def get(self, url, **kwargs):
            if "greenhouse" in url:
                return httpx.Response(200, json={"jobs": [{"company_url": "https://unrelated.ai"}]})
            if "lever" in url:
                httpx.Response(404, request=httpx.Request("GET", url)).raise_for_status()
            return httpx.Response(200, json={"jobs": [{"company_url": "https://acme.ai"}]})

    company = Company("Acme", "https://acme.ai", "funding_inc42", "https://inc42.com/example",
                      seed_verified_on=datetime.now(timezone.utc).date(), careers_url="https://acme.ai/careers")
    stored = CompanyRepository(db_session).upsert_company(company)
    settings = Settings(base_dir=tmp_path, career_ops_upgrades={"enabled": True, "lead_recovery": {"enabled": True}},
                        sources=[SourceConfig("enquiry_research", "Enquiries", "enquiry_options", True, "fixture",
                                              options={"allow_generic_small_inboxes": True})])
    monkeypatch.setattr("startup_agent.hosted_delivery.AtsProber", lambda deadline: AtsProber(deadline, Client()))
    monkeypatch.setattr("startup_agent.hosted_delivery.gallery_leads", lambda *args, **kwargs: [])
    monkeypatch.setattr("startup_agent.hosted_delivery.funded_employers", lambda *args: [])
    monkeypatch.setattr("startup_agent.hosted_delivery.employer_page", lambda url, *args: (
        url, BeautifulSoup("<p>hello@acme.ai</p>", "html.parser")))
    lead, = enquiry_candidates(db_session, settings, CandidateProfile.load())
    assert lead["size_source"] == SEED_SIZE_SOURCE and lead["recipient"] == "hello@acme.ai"
    assert stored.employee_count is None
    assert "https://jobs.ashbyhq.com/acme" in stored.ats_boards
    assert "greenhouse" not in stored.ats_boards


def test_ashby_recovers_explicit_india_from_jobposting_schema():
    schema = {"jobLocationType": "TELECOMMUTE", "applicantLocationRequirements": {
        "@type": "Country", "address": {"addressCountry": "IN"}}}
    assert schema_remote_location(schema) == "Remote / India"
    assert schema_remote_location({**schema, "applicantLocationRequirements": {"name": "United States"}}) is None
    assert schema_remote_location({**schema, "jobLocationType": "ON_SITE"}) is None

    class Client:
        def get(self, url, **kwargs):
            if url.startswith("https://api.ashbyhq.com"):
                return httpx.Response(200, json={"jobs": [{"title": "Backend Engineering Intern", "location": "Remote",
                                                           "jobUrl": "https://jobs.ashbyhq.com/acme/abc"}]})
            return httpx.Response(200, text='''<script type="application/ld+json">
                {"@type": "JobPosting", "jobLocationType": "TELECOMMUTE",
                 "applicantLocationRequirements": [{"name": "India"}]}</script>''')

    adapter = DirectAtsDiscoverySource(http_client=Client())
    job, = adapter.fetch_board_jobs({"platform": "ashby", "board_token": "acme", "company_name": "Acme",
                                      "website": "https://acme.ai"})
    assert job.location == "Remote / India"


def test_registry_weekly_cadence_eligibility_and_rotation(db_session, monkeypatch):
    today = date(2026, 12, 16)
    calls = []
    evidence = {f"studio{i}.ai": {"company_name": f"Studio{i}", "employee_count": "500" if i == 41 else "40"}
                for i in range(42)}

    def rows(client, day):
        calls.append(day)
        return [{"name": value["company_name"], "website": domain, "provider": "ashby",
                 "board_token": value["company_name"].lower()} for domain, value in evidence.items()]

    monkeypatch.setattr(ats_registry_seed, "career_ops_rows", rows)
    monkeypatch.setattr(ats_registry_seed, "job_board_rows", lambda *args: [])
    class Client:
        pass

    for offset in [0, 6, 7]:
        ats_registry_seed.seed_weekly_registry(db_session, evidence, today=today + timedelta(days=offset), client=Client())
    assert calls == [today, today + timedelta(days=7)]
    assert db_session.get(AtsBoardModel, ("ashby", "studio41")) is None
    first = list(registry_targets(db_session, evidence, {"ashby"}))
    assert len(first) == 40
    marked = db_session.get(AtsBoardModel, ("ashby", first[0]["board_token"]))
    marked.last_polled_at = datetime.now(timezone.utc)
    next_targets = {target["board_token"] for target in registry_targets(db_session, evidence, {"ashby"})}
    assert len(next_targets) == 40 and marked.board_token not in next_targets


def test_public_consider_portfolio_uses_parent_identity():
    slug = "nexus-venture-partners"
    calls = []

    class Client:
        def get(self, url):
            return httpx.Response(200, text="window.serverInitialData = " + json.dumps({
                "csrfToken": "test", "parents": {"items": {slug: {"id": "Nexus", "slug": slug, "name": "Nexus"}}},
            }))

        def post(self, url, headers, json_data):
            calls.append((url, json_data))
            return httpx.Response(200, json={"jobs": []})

    PortfolioDiscoverySource("vc_nexus", f"https://consider.com/boards/vc/{slug}",
                             {"provider": "consider"}, http_client=Client()).discover()
    endpoint, payload = calls[0]
    assert endpoint == "https://consider.com/api-boards/search-jobs"
    assert payload["parentSlug"] == slug and payload["board"]["isParent"] is True
    assert payload["query"]["locations"] == ["India"]


def test_us_community_listing_contributes_board_without_internship_card():
    url = "https://jobs.ashbyhq.com/acme/abc"

    class Client:
        def get(self, url, **kwargs):
            return httpx.Response(200, json=[{"active": True, "title": "Backend Engineer", "company_name": "Acme",
                                             "locations": ["San Francisco, CA"],
                                             "url": "https://jobs.ashbyhq.com/acme/abc"}])

    source = GithubBoardLeadSource("simplify_new_grad", "https://raw.githubusercontent.com/example/feed.json",
                                  {"acme": ("acme.ai", {"employee_count": "40"})}, http_client=Client())
    result = source.discover()
    assert result.jobs == []
    company, = result.companies
    assert company.ats_urls == [url]
