from datetime import datetime, timedelta, timezone
import json

import httpx
import pytest

from startup_agent.config.settings import Settings
from startup_agent.discovery.gemini_web_search import GeminiWebSearchSource
from startup_agent.discovery.google_alerts import GoogleAlertsSource, is_google_alerts_feed, parse_alerts_feed, unwrap_alert_url
from startup_agent.discovery.pipeline import DiscoveryPipeline
from startup_agent.email_drafts import generate_email_draft
from startup_agent.funnel import source_funnel
from startup_agent.matching.profile import CandidateProfile
from startup_agent.matching.startup_filter import FOUNDER_POST_UNVERIFIED, FounderPostGate, StartupEligibilityStatus
from startup_agent.models.company import Company
from startup_agent.models.job import Job
from startup_agent.routing import OutreachRoute, build_outreach_routes
from startup_agent.utils.dates import parse_flexible_date


NOW = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)
POST = "https://www.linkedin.com/posts/example_software-intern-hiring-123"
FEED = "https://www.google.com/alerts/feeds/user/feed"
ATOM = f"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>Backend Software Engineer Intern at Tiny Studio | LinkedIn</title>
<link href="https://www.google.com/url?sa=t&amp;url={POST}"/>
<published>2026-12-04T10:00:00Z</published>
<content type="html">&lt;p&gt;Hiring in Bengaluru for an internship using FastAPI and Python.
Please apply at jobs@tiny.example.&lt;/p&gt;</content></entry></feed>""".encode()


@pytest.mark.parametrize("url", [
    "https://google.com/alerts/feeds/user/feed", "http://www.google.com/alerts/feeds/user/feed",
    "https://www.google.com.example/alerts/feeds/user/feed", "https://www.google.com/other",
    "https://evil@www.google.com/alerts/feeds/user/feed",
])
def test_rejects_wrong_feed_origin(url):
    assert not is_google_alerts_feed(url)


def test_alerts_normalize_and_persist_published_contact(tmp_path, db_session):
    class FeedClient:
        deadline = None

        def get(self, url, **options):
            assert url == FEED
            assert options["allow_redirects"] is False
            return httpx.Response(200, content=ATOM)

    assert is_google_alerts_feed(FEED)
    assert unwrap_alert_url(f"https://google.com/url?url={POST}") == POST
    assert list(parse_alerts_feed(ATOM, 1))[0]["verified_contact_email"] == "jobs@tiny.example"
    source = GoogleAlertsSource(["https://elsewhere.example/feed", FEED], {}, 10, http_client=FeedClient())
    source.now = NOW
    settings = Settings(base_dir=tmp_path, zero_key_discovery={"enabled": True})
    pipeline = DiscoveryPipeline(settings=settings, session=db_session, custom_adapters=[source], auto_expand_ats=False)
    assert pipeline.run().jobs_inserted == 1
    routes = build_outreach_routes(db_session, settings, internship_review=True)
    assert len(routes) == 1
    assert routes[0].size_note == FOUNDER_POST_UNVERIFIED
    assert routes[0].contact == "jobs@tiny.example"
    assert source.rejections["invalid_alert_feed_url"] == 1


def test_founder_gate_requires_stack_and_checks_reviewed_and_stored_sizes(db_session, company_repo, tmp_path):
    def company(name, website, size=None):
        return company_repo.upsert_company(Company(name, website, "founder_post", POST, employee_count=size))

    startup = company("Tiny Studio", POST)
    agency = company("Tiny Staffing", "https://tiny-staffing.example")
    enterprise = company("Large Studio", "https://large.example", "501-1000")
    reviewed = company("Reviewed Enterprise", "https://reviewed.example")
    settings = Settings(base_dir=tmp_path)
    settings.config_dir.mkdir()
    (settings.config_dir / "company_sizes.yaml").write_text(
        "reviewed.example: {company_name: Reviewed Enterprise, employee_count: '201-500'}", encoding="utf-8",
    )
    gate = FounderPostGate(db_session, settings, CandidateProfile.load())
    job = Job("Backend intern", POST, "founder_post", description="Work with FastAPI.")
    assert gate.evaluate(job, startup).reason == FOUNDER_POST_UNVERIFIED
    for employer in (agency, enterprise, reviewed):
        assert gate.evaluate(job, employer).status == StartupEligibilityStatus.INELIGIBLE
    job.description = "No matching stack."
    assert gate.evaluate(job, startup).status == StartupEligibilityStatus.UNKNOWN


def test_grounded_search_rotates_and_ignores_uncited_or_generated_contacts(tmp_path, monkeypatch):
    seen = []
    base = {"title": "Backend Intern", "company": "Tiny Studio", "url": POST, "posted_date_raw": "3 days ago",
            "location": "India", "contact_email": "guess@tiny.example", "summary": "FastAPI internship"}

    def request(req):
        payload = json.loads(req.content)
        assert payload["tools"] == [{"google_search": {}}]
        seen.append(payload["contents"][0]["parts"][0]["text"].splitlines()[0].split()[-1])
        return httpx.Response(200, json={"candidates": [
            {"content": {"parts": [{"text": json.dumps([dict(base, url=POST + "-uncited"), base])}]},
             "groundingMetadata": {"groundingChunks": [{"web": {"uri": POST}}]}},
        ]})

    client = httpx.Client(transport=httpx.MockTransport(request))
    monkeypatch.setattr("startup_agent.discovery.gemini_web_search.httpx.Client", lambda **kw: client)
    options = {"queries": ["one", "two", "three"], "queries_per_run": 1}
    for _ in range(2):
        client = type(client)(transport=httpx.MockTransport(request))
        adapter = GeminiWebSearchSource(options, {}, 10, tmp_path / "cursor.json", "test")
        adapter.now = NOW
        job, = adapter.discover().jobs
        assert job.source_name == "founder_post"
        assert job.public_contact_email is None
    assert seen == ["one", "two"]


@pytest.mark.parametrize("code", [429, 503])
def test_gemini_retries_and_validates_fallback(monkeypatch, code):
    monkeypatch.setenv("GEMINI_API_KEY", "mock")
    calls = []
    sleeps = []

    def request(url, **kw):
        model = url.split("/")[-1].split(":")[0]
        calls.append(model)
        if model == "gemini-3.1-flash-lite":
            return httpx.Response(code)
        payload = kw["json"]
        assert payload["generationConfig"]["thinkingConfig"] == {"thinkingBudget": 0}
        body = ("Your PCB tools serve manufacturers. I've used Redis to process events in the background. "
                "Are you considering software engineering interns?")
        return httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {
            "parts": [{"text": json.dumps({"subject": "Software internship", "body": body})}],
        }}]})

    monkeypatch.setattr("startup_agent.email_drafts.httpx.post", request)
    monkeypatch.setattr("startup_agent.email_drafts.time.sleep", sleeps.append)
    settings = Settings(zero_key_discovery={"enabled": True, "gemini_resilience": {
        "max_retries": 2, "backoff_seconds": [2, 6], "fallback_models": ["gemini-2.5-flash-lite", "gemini-2.5-flash"],
    }})
    draft = generate_email_draft(OutreachRoute("Tiny Studio", "Enquiry", "Intern"), CandidateProfile.load(),
                                settings=settings, enquiry_context="Tiny Studio builds PCB tools.")
    assert "used Redis" in draft.body
    assert calls == ["gemini-3.1-flash-lite"] * 3 + ["gemini-2.5-flash-lite"]
    assert sleeps == [2, 6]


@pytest.mark.parametrize("raw, expected", [
    ("3 days ago", NOW - timedelta(days=3)), ("1 week ago", NOW - timedelta(days=7)),
    ("4 Dec 2026", NOW.replace(day=4, hour=0)), ("04/12/2026", NOW.replace(day=4, hour=0)),
    ("2026-12-04T10:00:00Z", NOW.replace(day=4)), ("yesterday", NOW - timedelta(days=1)),
    ("unknown", None),
])
def test_flexible_dates(raw, expected):
    assert parse_flexible_date(raw, NOW) == expected


def test_digest_rejects_old_post_even_if_seen_again(db_session, company_repo, job_repo, tmp_path):
    now = datetime.now(timezone.utc)
    employer = company_repo.upsert_company(Company(
        "Tiny Studio", "https://tiny.example", "test", "https://tiny.example", employee_count="11-50",
    ))
    for slug, age, role in (("stale", 11, "Backend"), ("current", 2, "Full Stack")):
        job_repo.upsert_job(Job(
            f"{role} Software Engineer Intern", f"https://tiny.example/{slug}", "test",
            company_id=employer.id, location="Bengaluru, India",
            description="Work with our engineering team on Python and FastAPI services. Open to current undergraduate computer science students.",
            posted_at=now - timedelta(days=age),
        ))
    settings = Settings(base_dir=tmp_path, zero_key_discovery={"enabled": True, "post_expiry": {"max_post_age_days": 10}})
    routes = build_outreach_routes(db_session, settings)
    assert [route.url for route in routes] == ["https://tiny.example/current"]
    assert source_funnel(db_session, settings, routes=routes)["sources"]["test"]["expired_by_age"] == 1
    stats = settings.data_dir / "processed/source_counts.json"
    assert json.loads(stats.read_text(encoding="utf-8"))["test"]["expired_by_age"] == 1
