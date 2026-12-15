from bs4 import BeautifulSoup
import pytest

from startup_agent.config.settings import Settings
from startup_agent.database.models import CompanyModel
from startup_agent.database.repositories import CompanyRepository
from startup_agent.email_drafts import generate_email_draft, validate_cold_email_draft
from startup_agent.hosted_delivery import cold_enquiry_cards, enquiry_candidates
from startup_agent.matching.company_track import classify_company_track
from startup_agent.matching.profile import CandidateProfile
from startup_agent.models.company import Company
from startup_agent.routing import OutreachRoute


@pytest.mark.parametrize("text,expected", [
    ("CircuitHub builds PCB manufacturing and supply chain software. Email us for details.", "backend_systems"),
    ("Modus builds AI sales agents for studios and spas.", "ai"),
    ("Intryc builds an AI-driven QA platform using LLMs for customer support.", "ai"),
    ("Acme is a B2B SaaS dashboard and workflow tool built with React and Next.js.", "fullstack"),
    ("Reliable outbound alerts and webhooks.", "backend_notifications"),
    ("AI ai AI", "backend_systems"),
    ("Chatbot support, email us at jobs@company.ai", "backend_systems"),
    ("AI for chatbot support", "ai"),
    ("React React React", "backend_systems"),
    ("Next.js and NextJS", "backend_systems"),
    ("SaaS dashboard for realtime notifications", "fullstack"),
    ("RAG with React dashboard and webhooks", "ai"),
])
def test_company_track_priority_and_distinct_keywords(text, expected):
    assert classify_company_track(text) == expected


@pytest.mark.parametrize("phrase", [
    "BUMPING", "bump", "Floating this", "circling back", "Touching base", "Worth a quick look?", "Just checking in", "—",
])
def test_draft_rejects_sales_phrases_and_em_dash(phrase):
    assert validate_cold_email_draft("Software internship enquiry", f"Hi team,\n\n{phrase}", [])


def test_first_touch_uses_track_evidence_over_candidate_interests(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test")
    seen = []

    def generate(key, facts, system, timeout):
        seen.append(facts)
        body = (
            "CircuitHub builds software for PCB supply chains. "
            "I've used Node.js and Redis workers to process events. "
            "Are you considering software engineering interns?"
        )
        return "Internship enquiry", body

    monkeypatch.setattr("startup_agent.email_drafts._request_gemini_draft", generate)
    draft = generate_email_draft(OutreachRoute("CircuitHub", "Enquiry", "Software intern"),
                                 CandidateProfile.load(), enquiry_context="CircuitHub builds PCB supply chain software.",
                                 company_track="backend_systems")
    assert seen[0]["verified_work"] == [
        {"description": project.description, "technologies": project.technologies}
        for project in CandidateProfile.load().projects
        if project.title in {"Smart Airport Ride Pooling Backend", "Notification Engine"}
    ]
    assert "SehatSaathi" not in draft.body and "—" not in draft.body


def test_combined_company_crawl_saves_track_and_passes_it_to_cards(db_session, tmp_path, monkeypatch):
    company = CompanyRepository(db_session).upsert_company(Company(
        company_name="Studio", website="https://studio.example", source_name="vc_test",
        source_url="https://directory.example/studio", employee_count="11-50",
        careers_url="https://studio.example/careers",
    ))
    monkeypatch.setattr("startup_agent.hosted_delivery.gallery_leads", lambda *args, **kwargs: [
        {"company_name": "Studio", "website": "https://studio.example",
         "careers_url": "https://studio.example/careers", "description": "SaaS for local merchants",
         "source_url": "https://directory.example/studio", "employee_count": "11-50"},
    ])
    monkeypatch.setattr("startup_agent.hosted_delivery.funded_employers", lambda *args: [])
    monkeypatch.setattr("startup_agent.hosted_delivery.board_jobs", lambda *args: [])
    pages = {
        "https://studio.example": "<main>Point of sale tools for retailers</main>",
        "https://studio.example/about": "<main>Dashboard for local merchants</main>",
        "https://studio.example/careers": "<p>Send your resume to alex@studio.example</p>",
    }
    monkeypatch.setattr("startup_agent.hosted_delivery.employer_page", lambda url, *_: (
        url, BeautifulSoup(pages[url], "html.parser")) if url in pages else None)
    profile, settings = CandidateProfile.load(), Settings(base_dir=tmp_path)
    leads = enquiry_candidates(db_session, settings, profile)
    assert len(leads) == 1 and leads[0]["company_track"] == "fullstack"
    assert db_session.get(CompanyModel, company.id).company_track == "fullstack"

    monkeypatch.setenv("GEMINI_API_KEY", "test")
    monkeypatch.setattr("startup_agent.email_drafts._request_gemini_draft", lambda *args: (
        "Internship enquiry", "Your dashboard helps local merchants. I've built inventory tools with React. "
        "Do you have any software engineering internships coming up?",
    ))
    card, = cold_enquiry_cards(leads, profile, set(), [], settings=settings)
    assert card["draft"]["company_track"] == "fullstack"
    assert "inventory tools with React" in card["draft"]["body"]
