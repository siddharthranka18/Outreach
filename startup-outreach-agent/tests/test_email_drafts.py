import json
from unittest.mock import patch

import httpx
import pytest

from startup_agent.config.settings import Settings
from startup_agent.email_drafts import generate_email_draft, generate_llm_email_draft
from startup_agent.matching.profile import CandidateProfile
from startup_agent.routing import OutreachRoute


def test_llm_preview_sends_selected_project_but_keeps_contact_local(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    profile = CandidateProfile.load()
    route = OutreachRoute(
        company="Tiny Studio", action="Review email candidate",
        title="Full Stack Developer Intern", contact="jobs@tiny.example",
        url="https://tiny.example/jobs/full-stack",
        matching_skills=("React",),
    )
    response = httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": json.dumps({
        "subject": "Full Stack Developer Internship",
        "body": "I built KarigarFlow using React and would love to bring that experience to your team.",
    })}]}}]})
    with patch("startup_agent.email_drafts.httpx.post", return_value=response) as post:
        draft = generate_llm_email_draft(route, profile)

    facts = post.call_args.kwargs["json"]["contents"][0]["parts"][0]["text"]
    assert "KarigarFlow" in facts
    assert "SehatSaathi" not in facts
    assert route.contact not in facts
    assert profile.name not in facts
    assert route.contact in draft
    assert "KarigarFlow" in draft


def test_gemini_quota_failure_does_not_retry(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    route = OutreachRoute(company="Tiny Studio", action="Apply link", title="Backend Intern")
    with patch("startup_agent.email_drafts.httpx.post", return_value=httpx.Response(429)) as post:
        with pytest.raises(RuntimeError, match="rate limit or quota reached"):
            generate_llm_email_draft(route, CandidateProfile.load())
    post.assert_called_once()


def test_enquiry_uses_whole_profile_and_adds_signature(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    profile = CandidateProfile.load()
    route = OutreachRoute(company="Tiny Studio", action="Internship enquiry",
                          title="Full Stack Intern", category="full_stack",
                          contact="jobs@tiny.example", matching_skills=("React",))
    settings = Settings(career_ops_upgrades={"enabled": True, "voice_and_fact_gate": {"enabled": True}})
    response = httpx.Response(200, json={"candidates": [{"finishReason": "STOP", "content": {
        "parts": [{"text": json.dumps({"subject": "Internship enquiry", "body":
            "I'm a third-year CSE student, and I wanted to ask about software engineering internships.\n\n"
            "Your RAG tools caught my eye. I've built a voice assistant with FastAPI and Qdrant, and I've "
            "worked with React and Node.js. I'd be glad to chat if there's a fit."})}]
    }}]})
    with patch("startup_agent.email_drafts.httpx.post", return_value=response) as post:
        draft = generate_email_draft(route, profile, enquiry_context="We build developer tools for RAG.", settings=settings)
    request = post.call_args.kwargs["json"]
    facts = json.loads(request["contents"][0]["parts"][0]["text"])
    assert facts["role"] == "Software / CSE-related internship enquiry"
    assert "approved_evidence" not in facts
    assert "matched_resume_skills" not in facts
    assert "Node.js" in facts["verified_skills"]["frameworks"]
    assert "React.js" in facts["verified_skills"]["frameworks"]
    assert "LangChain" in facts["verified_skills"]["ai_ml"]
    assert "Keep the ask broad" in request["systemInstruction"]["parts"][0]["text"]
    assert {"description", "technologies"} == set(facts["verified_work"][0])
    assert facts["verified_internships"][0]["highlights"]
    assert len(facts["writing_samples"]) == 3
    assert "I wanted to ask" in facts["writing_samples"][0]
    assert "SehatSaathi" not in draft.body
    assert "attached my resume" not in draft.body
    assert draft.body.endswith("\n\nThanks,\nSiddharth Ranka\nGitHub: https://github.com/siddharthranka18"
                               "\nLinkedIn: https://www.linkedin.com/in/siddharth-ranka/")
