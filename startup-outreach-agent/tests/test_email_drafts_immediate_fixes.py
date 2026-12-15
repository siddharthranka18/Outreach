from unittest.mock import patch

import pytest

from startup_agent.email_drafts import DraftFactError, generate_email_draft, validate_cold_email_draft
from startup_agent.matching.profile import CandidateProfile
from startup_agent.matching.startup_filter import EXCLUDED_AGENCY, StartupEligibilityFilter, StartupEligibilityStatus
from startup_agent.routing import OutreachRoute


SUBJECT = "Software internship enquiry"
BODY = (
    "Hi Tiny Studio team,\n\n"
    "Your developer tools make it easier to query internal documents. "
    "In SehatSaathi I used FastAPI and Qdrant to retrieve relevant passages before generating an answer. "
    "I am looking for a software internship where I can build backend services, web features, or AI tooling. "
    "Would it help if I took on a small retrieval test over the next 48 hours?\n\n"
    "Siddharth\ngithub.com/siddharthranka18"
)


@pytest.mark.parametrize("phrase", ["Given your work", "eager to", "I've attached my resume"])
def test_cold_email_rejects_cliches(phrase):
    assert any(phrase.casefold() in violation for violation in
               validate_cold_email_draft(SUBJECT, BODY + " " + phrase, ["SehatSaathi"]))


@pytest.mark.parametrize("opener", ["I am a third-year B.Tech student.", "I’m a B.Tech student."])
def test_cold_email_rejects_education_opener(opener):
    body = BODY.replace("\n\n", f"\n\n{opener} ", 1)
    assert any("Open with a company detail" in issue for issue in
               validate_cold_email_draft(SUBJECT, body, ["SehatSaathi"]))


def test_cold_email_requires_project_and_checks_limits():
    assert 65 <= len(BODY.split()) <= 75
    assert validate_cold_email_draft(SUBJECT, BODY, ["SehatSaathi"]) == []
    assert any("Missing named project" in issue for issue in
               validate_cold_email_draft(SUBJECT, BODY.replace("SehatSaathi", "a project"), ["SehatSaathi"]))
    assert len(validate_cold_email_draft("a" * 121, BODY + " extra" * 35, ["SehatSaathi"])) == 2


@pytest.mark.parametrize("name, domain", [
    ("Saral Recruitments", "saralrecruitments.com"),
    ("Apex Staffing Solutions", "apex.example"),
    ("XYZ Manpower Consultancy", "xyz.example"),
    ("Saral", "https://www.saralrecruitments.co.in/careers"),
    ("Apex", "https://apex-hr-solutions.example"),
])
def test_agency_excluded(name, domain):
    result = StartupEligibilityFilter().evaluate("11-50", company_name=name, website=domain)
    assert result.status == StartupEligibilityStatus.INELIGIBLE
    assert result.reason == EXCLUDED_AGENCY


@pytest.mark.parametrize("name", ["Modus", "Intryc", "TrueFoundry"])
def test_product_startup_passes(name):
    result = StartupEligibilityFilter().evaluate("11-50", company_name=name, website=f"{name}.com")
    assert result.status == StartupEligibilityStatus.ELIGIBLE


def test_company_on_a_recruiting_platform_is_not_an_agency():
    result = StartupEligibilityFilter().evaluate(
        "11-50", company_name="Tiny Studio", website="https://jobs.smartrecruiters.com/TinyStudio",
    )
    assert result.status == StartupEligibilityStatus.ELIGIBLE


@pytest.mark.parametrize("corrects_draft", [True, False])
def test_first_touch_retries_once(monkeypatch, corrects_draft):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    route = OutreachRoute("Tiny Studio", "Internship enquiry", "Software internship enquiry")
    body = ("I'm a third-year CSE student, and I wanted to ask about software engineering internships.\n\n"
            "Your developer tools make it easier to query internal documents. I've used FastAPI and Qdrant "
            "to retrieve relevant passages, and I'd be glad to chat if there's a fit.")
    bad = ("Internship", "Given your work, I built SehatSaathi. Would a 48-hour test task help?")
    with patch("startup_agent.email_drafts._request_gemini_draft",
               side_effect=[bad, (SUBJECT, body) if corrects_draft else bad]) as request:
        def generate():
            return generate_email_draft(route, CandidateProfile.load(),
                                        enquiry_context="Tiny Studio builds RAG tools for querying internal documents with Qdrant.")

        if corrects_draft:
            assert body in generate().body
        else:
            with pytest.raises(DraftFactError, match="Leave out timed tests"):
                generate()
    assert request.call_count == 2
    retry_prompt = request.call_args.args[2]
    assert "Contained banned phrase 'given your work'." in retry_prompt
    assert "Describe relevant work without naming portfolio projects." in retry_prompt
