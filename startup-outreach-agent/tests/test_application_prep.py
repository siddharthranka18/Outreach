from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest

from startup_agent.application_prep import prepare_applications
from startup_agent.application_telegram import publish_prep_telegram_review
from startup_agent.config.settings import Settings
from startup_agent.discovery.fresh_posting import FreshPosting, read_fresh_posting
from startup_agent.matching.application_fit import evaluate_fit
from startup_agent.matching.profile import CandidateProfile
from startup_agent.models.company import Company
from startup_agent.models.job import Job


NOW = datetime(2026, 11, 29, 5, tzinfo=timezone.utc)
DESCRIPTION = ("Build and test backend APIs alongside the software engineering team.\n"
               "Requirements\nPython and FastAPI\nPreferred qualifications\nRedis")


def test_greenhouse_uses_first_publication_and_preserves_requirements():
    url = "https://job-boards.greenhouse.io/studio/jobs/123"
    job = SimpleNamespace(job_url=url)
    payload = {
        "title": "Backend Intern", "updated_at": NOW.isoformat(),
        "content": "&lt;h2&gt;Requirements&lt;/h2&gt;&lt;ul&gt;&lt;li&gt;Python&lt;/li&gt;&lt;/ul&gt;",
        "location": {"name": "India"}, "questions": [{"label": "Why this role?"}],
    }
    client = SimpleNamespace(get=lambda *a, **kw: httpx.Response(200, json=payload))
    assert read_fresh_posting(job, client, {}).published_at is None
    payload["first_published"] = (NOW - timedelta(days=10)).isoformat()
    posting = read_fresh_posting(job, client, {})
    assert posting.published_at == NOW - timedelta(days=10)
    assert posting.description == "Requirements\nPython"
    assert posting.questions == ("Why this role?",)


@pytest.mark.parametrize(("extra", "verdict"), [
    ("", "Apply"),
    (" and Terraform", "Skip"),
    ("\n3 years of professional experience", "Skip"),
    ("\nSecurity clearance required", "Skip"),
    ("\n1 year of experience preferred", "Stretch"),
])
def test_fit_checks_evidence_and_experience_gaps(extra, verdict):
    description = DESCRIPTION.replace("Python and FastAPI", "Python and FastAPI" + extra)
    posting = FreshPosting("Backend Intern", description, "Delhi, India", NOW, "ATS")
    fit = evaluate_fit(posting, CandidateProfile.load(),
                       ["Built APIs with Python and FastAPI."], {"verified_experience_months": 8})
    assert fit.verdict == verdict


def test_prep_filters_freshness_and_is_idempotent(db_session, company_repo, job_repo, tmp_path, monkeypatch):
    openpyxl = pytest.importorskip("openpyxl")
    company = company_repo.create_company(Company(
        company_name="Studio", website="https://studio.example", employee_count="11-50",
        source_name="test", source_url="https://studio.example",
    ))
    urls = {}
    for index, age in enumerate([2, 82], 1):
        job = job_repo.create_job(Job(
            company_id=company.id, job_title=f"Backend Intern {index}", job_url=f"https://studio.example/jobs/{index}",
            source_name="test", location="India", last_seen_at=NOW,
        ))
        urls[job.job_url] = age
    monkeypatch.setattr("startup_agent.application_prep.read_fresh_posting", lambda job, *args: FreshPosting(
        job.job_title, DESCRIPTION, "India", NOW - timedelta(hours=urls[job.job_url]), job.job_url,
    ))
    settings = Settings.load()
    path = prepare_applications(db_session, settings, tmp_path, now=NOW)
    report = path.read_text(encoding="utf-8")
    assert "Apply · Backend Intern 1" in report
    assert "Original publication is outside" in report
    assert "Résumé source pending" in report
    assert len(list(path.parent.glob("*/JD.txt"))) == 1
    assert prepare_applications(db_session, settings, tmp_path, now=NOW) == path
    workbook = openpyxl.load_workbook(tmp_path / "Job_Tracker.xlsx")
    assert workbook.sheetnames == ["Applications", "Outreach", "Skipped"]
    assert [workbook[sheet].max_row for sheet in workbook.sheetnames] == [2, 2, 2]
    sends = []

    def request(method, payload):
        assert method == "sendMessage"
        sends.append(payload)
        if len(sends) == 2:
            raise RuntimeError("Telegram unavailable")
        return {"result": {"message_id": len(sends)}}

    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setattr("startup_agent.application_telegram._request", request)
    with pytest.raises(RuntimeError, match="Telegram unavailable"):
        publish_prep_telegram_review(path)
    assert publish_prep_telegram_review(path) == 1
    assert publish_prep_telegram_review(path) == 0
    assert "1 Apply or Stretch" in sends[0]["text"]
    assert "1 skipped during verification" in sends[0]["text"]
    assert sends[1] == sends[2]
    assert sends[2]["reply_markup"]["inline_keyboard"][0][0]["url"] == "https://studio.example/jobs/1"
    assert not any("callback_data" in button for row in sends[2]["reply_markup"]["inline_keyboard"] for button in row)


def test_empty_existing_report_posts_one_summary(tmp_path, monkeypatch):
    path = tmp_path / "review.md"
    path.write_text("# Application review\n\n## Skip · A role\n\n## Verification skips\n\n- One listing\n", encoding="utf-8")
    sends = []

    def request(method, payload):
        sends.append(payload)
        return {"result": {"message_id": 12}}

    monkeypatch.setenv("TELEGRAM_CHAT_ID", "12345")
    monkeypatch.setattr("startup_agent.application_telegram._request", request)
    assert publish_prep_telegram_review(path) == 1
    assert publish_prep_telegram_review(path) == 0
    assert len(sends) == 1
    assert "No Apply or Stretch roles qualified" in sends[0]["text"]
    assert "1 skipped after fit review · 1 skipped during verification" in sends[0]["text"]
