"""Unit tests for HiringCafe MCP, Jobspresso RSS, and unblock guardrails."""

import json
from pathlib import Path

import httpx
import pytest

from startup_agent.config.settings import Settings
from startup_agent.database.repositories import INDIRECT_COMPANY_HOSTS
from startup_agent.discovery.hiringcafe_mcp import (
    HIRINGCAFE_MCP_URL,
    HiringCafeMcpSource,
    _domain_from_logo_url,
    _parse_mcp_payload,
    _parse_search_cards,
)
from startup_agent.discovery.jd_contacts import extract_jd_contacts
from startup_agent.discovery.jobspresso_rss import (
    JOBSPRESSO_FALLBACK_FEED,
    JOBSPRESSO_PRIMARY_FEED,
    JobspressoRssSource,
    parse_jobspresso_feed,
)
from startup_agent.discovery.pipeline import DiscoveryPipeline


SAMPLE_HIRINGCAFE_RESULT = {
    "content": [
        {
            "type": "text",
            "text": (
                "## HiringCafe job results (showing 3 of 3 matches)\n\n"
                "### [AI Engineer Intern](https://hiringcafe.com/job/ai-engineer-intern-acme-india-abc123?utm_source=claude&utm_medium=llm-app&utm_campaign=mcp)\n"
                "**Acme AI**\n"
                "- **Location:** Bengaluru, Karnataka, India\n"
                "- **Workplace:** Hybrid\n"
                "- **Employment type:** Internship\n"
                "- **Seniority:** No Prior Experience Required\n"
                "- **Posted:** 2026-12-10\n"
                "- **Job ID:** abc123\n\n"
                "Build Python and FastAPI RAG systems.\n\n"
                "---\n\n"
                "### [Software Engineer Intern](https://hiringcafe.com/job/swe-intern-indiana-def456?utm_source=claude)\n"
                "**Midwest Labs**\n"
                "- **Location:** Indianapolis, Indiana, United States\n"
                "- **Workplace:** Onsite\n"
                "- **Employment type:** Internship\n"
                "- **Seniority:** No Prior Experience Required\n"
                "- **Posted:** 2026-12-11\n"
                "- **Job ID:** def456\n\n"
                "Indiana role must be rejected by India location filter.\n\n"
                "---\n\n"
                "### [HR Intern](https://hiringcafe.com/job/hr-intern-beta-ghi789)\n"
                "**Beta Corp**\n"
                "- **Location:** Bengaluru, Karnataka, India\n"
                "- **Workplace:** Onsite\n"
                "- **Employment type:** Internship\n"
                "- **Job ID:** ghi789\n\n"
                "Recruiting and onboarding support."
            ),
        }
    ],
    "_meta": {
        "hiringcafe.com/job-cards": {
            "jobs": [
                {
                    "id": "abc123",
                    "title": "AI Engineer Intern",
                    "company": "Acme AI",
                    "logo": "https://s2.googleusercontent.com/s2/favicons?domain=acme.ai&sz=128",
                },
                {
                    "id": "def456",
                    "title": "Software Engineer Intern",
                    "company": "Midwest Labs",
                    "logo": "https://s2.googleusercontent.com/s2/favicons?domain=midwestlabs.com&sz=128",
                },
                {
                    "id": "ghi789",
                    "title": "HR Intern",
                    "company": "Beta Corp",
                    "logo": "https://s2.googleusercontent.com/s2/favicons?domain=betacorp.in&sz=128",
                },
            ]
        }
    },
}

SAMPLE_JOBSPRESSO_PRIMARY = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <title>Jobspresso</title>
    <item>
      <title>Software Engineer Intern</title>
      <link>https://jobspresso.co/job/software-engineer-intern-acme/</link>
      <pubDate>Sun, 20 Dec 2026 05:30:05 +0000</pubDate>
      <company>Acme AI</company>
      <location>Worldwide</location>
      <job_category>Internship</job_category>
      <job_type>Engineer</job_type>
      <content:encoded><![CDATA[<p>Build backend services in Python. Reach out to hiring@acme.ai.</p>]]></content:encoded>
    </item>
    <item>
      <title>Account Executive</title>
      <link>https://jobspresso.co/job/account-executive-acme/</link>
      <pubDate>Sun, 20 Dec 2026 05:30:05 +0000</pubDate>
      <company>Acme AI</company>
      <location>Worldwide</location>
      <job_category>Full Time</job_category>
      <job_type>Sales</job_type>
      <description>Outbound enterprise sales.</description>
    </item>
    <item>
      <title>Backend Engineer</title>
      <link>https://jobspresso.co/job/backend-engineer-us-only/</link>
      <pubDate>Sun, 20 Dec 2026 05:30:05 +0000</pubDate>
      <company>Acme AI</company>
      <location>United States</location>
      <job_category>Full Time</job_category>
      <job_type>Engineer</job_type>
      <description>US only backend role.</description>
    </item>
    <item>
      <title>Backend Engineer</title>
      <link>https://jobspresso.co/job/backend-engineer-unreviewed/</link>
      <pubDate>Sun, 20 Dec 2026 05:30:05 +0000</pubDate>
      <company>Unreviewed Co</company>
      <location>Worldwide</location>
      <job_category>Full Time</job_category>
      <job_type>Engineer</job_type>
      <description>Worldwide backend role at unreviewed employer.</description>
    </item>
  </channel>
</rss>
"""

SAMPLE_JOBSPRESSO_FALLBACK = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/" xmlns:dc="http://purl.org/dc/elements/1.1/">
  <channel>
    <item>
      <title>Backend Engineer</title>
      <link>https://jobspresso.co/job/backend-engineer-acme-fallback/</link>
      <dc:creator><![CDATA[Acme AI<br>⚲&nbsp;Worldwide]]></dc:creator>
      <pubDate>Sun, 20 Dec 2026 05:30:05 +0000</pubDate>
      <description><![CDATA[<p>Build Python APIs remotely.</p>]]></description>
    </item>
  </channel>
</rss>
"""


def test_hiringcafe_helpers_parse_sse_and_logo_domain():
    assert _domain_from_logo_url("https://s2.googleusercontent.com/s2/favicons?domain=www.acme.ai&sz=128") == "acme.ai"
    assert _domain_from_logo_url("https://s2.googleusercontent.com/s2/favicons?domain=hiringcafe.com&sz=128") == ""

    sse = 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"tools":[]}}\n\n'
    resp = httpx.Response(200, text=sse, headers={"content-type": "text/event-stream"})
    assert _parse_mcp_payload(resp)["result"] == {"tools": []}

    cards = _parse_search_cards(SAMPLE_HIRINGCAFE_RESULT)
    assert len(cards) == 3
    assert cards[0]["job_id"] == "abc123"
    assert cards[0]["domain"] == "acme.ai"
    assert "?" not in cards[0]["url"]


def test_hiringcafe_discover_filters_indiana_and_enriches_details():
    calls = []

    class MockClient:
        def post(self, url, json_data=None, headers=None):
            assert url == HIRINGCAFE_MCP_URL
            assert headers["Accept"] == "application/json, text/event-stream"
            calls.append(json_data)
            if json_data["method"] == "tools/list":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "search_jobs"}]}})
            tool = json_data["params"]["name"]
            if tool == "search_jobs":
                return httpx.Response(200, json={"jsonrpc": "2.0", "id": json_data["id"], "result": SAMPLE_HIRINGCAFE_RESULT})
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": json_data["id"],
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": (
                                    "## Requirements summary\nPython, FastAPI.\n"
                                    "## Full description\nApply via https://jobs.ashbyhq.com/acme/123 or careers@acme.ai"
                                ),
                            }
                        ]
                    },
                },
            )

    source = HiringCafeMcpSource(
        employers={"acme ai": ("acme.ai", {"employee_count": "11-50"})},
        options={"india_queries": ["AI"], "remote_queries": ["ai intern"], "max_details": 2},
        http_client=MockClient(),
    )
    assert source.list_tools() == [{"name": "search_jobs"}]
    result = source.discover()

    assert len(result.jobs) == 1
    assert len(result.companies) == 1
    job = result.jobs[0]
    company = result.companies[0]
    assert job.source_name == "hiringcafe_mcp"
    assert job.job_title == "AI Engineer Intern"
    assert job.company_website == "https://acme.ai"
    assert job.location.startswith("India /")
    assert "careers@acme.ai" in job.description
    assert company.ats_urls == ["https://jobs.ashbyhq.com/acme/123"]
    assert source.fetched_count == 6
    assert source.deduped_count == 3
    assert source.kept_count == 1
    assert source.rejections["outside_india_or_worldwide"] == 1
    assert source.rejections["non_target_role"] == 1
    # Verify HiringCafe queries never send broken location="India"
    for call in calls:
        if call["method"] == "tools/call" and call["params"]["name"] == "search_jobs":
            assert call["params"]["arguments"].get("location") != "India"


def test_hiringcafe_fails_gracefully_on_http_error():
    class FailingClient:
        def post(self, url, json_data=None, headers=None):
            raise httpx.ConnectError("boom")

    source = HiringCafeMcpSource(options={"india_queries": ["software"], "remote_queries": []}, http_client=FailingClient())
    result = source.discover()
    assert result.companies == []
    assert result.jobs == []
    assert source.partial_error


def test_jobspresso_primary_and_fallback_parsing():
    primary_entries = parse_jobspresso_feed(SAMPLE_JOBSPRESSO_PRIMARY)
    assert len(primary_entries) == 4
    assert primary_entries[0]["company"] == "Acme AI"
    assert primary_entries[0]["location"] == "Worldwide"

    fallback_entries = parse_jobspresso_feed(SAMPLE_JOBSPRESSO_FALLBACK)
    assert len(fallback_entries) == 1
    assert fallback_entries[0]["company"] == "Acme AI"
    assert fallback_entries[0]["location"] == "Worldwide"


def test_jobspresso_discover_filters_and_fallback():
    class PrimaryClient:
        def get(self, url, **kwargs):
            assert url == JOBSPRESSO_PRIMARY_FEED
            return httpx.Response(200, text=SAMPLE_JOBSPRESSO_PRIMARY)

    source = JobspressoRssSource(
        employers={"acme ai": ("acme.ai", {"employee_count": "11-50"})},
        http_client=PrimaryClient(),
    )
    result = source.discover()
    assert len(result.jobs) == 1
    assert result.jobs[0].source_name == "jobspresso_rss"
    assert result.jobs[0].location == "Remote / Worldwide"
    assert source.fetched_count == 4
    assert source.kept_count == 1
    assert source.rejections["non_engineering_role"] == 1
    assert source.rejections["outside_india_or_worldwide"] == 1
    assert source.rejections["employer_not_reviewed"] == 1

    class FallbackClient:
        def get(self, url, **kwargs):
            if url == JOBSPRESSO_PRIMARY_FEED:
                raise httpx.HTTPStatusError("404", request=httpx.Request("GET", url), response=httpx.Response(404))
            assert url == JOBSPRESSO_FALLBACK_FEED
            return httpx.Response(200, text=SAMPLE_JOBSPRESSO_FALLBACK)

    fallback_source = JobspressoRssSource(
        employers={"acme ai": ("acme.ai", {"employee_count": "11-50"})},
        http_client=FallbackClient(),
    )
    fallback_result = fallback_source.discover()
    assert len(fallback_result.jobs) == 1
    assert fallback_result.jobs[0].job_title == "Backend Engineer"


def test_jd_contacts_excludes_donotreply_and_example_com():
    assert extract_jd_contacts(
        "Apply to donotreply@acme.ai, do-not-reply@acme.ai, noreply@acme.ai, hiring@example.com, real.hr@acme.ai",
        "https://acme.ai",
    ) == [{"email": "real.hr@acme.ai", "kind": "named_personal", "source": "jd_embedded"}]
    assert extract_jd_contacts("Reach out to hiring@example.com", "https://example.com") == []


def test_sources_yaml_and_indirect_hosts_include_new_sources(db_session, tmp_path):
    settings = Settings.load(base_dir=Path(__file__).resolve().parent.parent)
    by_name = {s.name: s for s in settings.sources}
    assert by_name["hiringcafe_mcp"].enabled is True
    assert by_name["jobspresso_rss"].enabled is True
    assert by_name["vc_nexus"].enabled is True
    assert by_name["vc_accel"].enabled is True
    assert by_name["vc_blume"].enabled is True
    assert by_name["funding_entrackr"].enabled is True
    assert by_name["simplify_new_grad"].enabled is True
    assert by_name["zapply_internships"].enabled is True
    assert "hiringcafe.com" in INDIRECT_COMPANY_HOSTS
    assert "jobspresso.co" in INDIRECT_COMPANY_HOSTS

    # Verify pipeline resolves both new adapters and tolerates missing google_alerts_feeds.json
    settings_tmp = Settings(
        base_dir=tmp_path,
        sources=[by_name["hiringcafe_mcp"], by_name["jobspresso_rss"]],
        zero_key_discovery={"enabled": True, "google_alerts": {"enabled": True, "feeds": []}},
    )
    pipeline = DiscoveryPipeline(settings=settings_tmp, session=db_session, auto_expand_ats=False)
    resolved_names = {adapter.name for adapter in pipeline._resolve_adapters()}
    assert {"hiringcafe_mcp", "jobspresso_rss"}.issubset(resolved_names)
    assert "google_alerts" not in resolved_names

