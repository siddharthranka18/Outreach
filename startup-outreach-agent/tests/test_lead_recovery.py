from startup_agent.config.settings import Settings
from startup_agent.digest import format_digest
from startup_agent.discovery.career_ops_importer import import_registry, registry_targets
from startup_agent.models.company import Company
from startup_agent.models.job import Job
from startup_agent.routing import build_outreach_routes


def test_stretch_backfill_is_capped_and_explains_the_full_time_posting(db_session, company_repo, job_repo, tmp_path):
    settings = Settings(base_dir=tmp_path, career_ops_upgrades={
        "enabled": True, "stretch_backfill": {"enabled": True, "application_target": 2},
    })
    for index, (title, size, location) in enumerate([
        ("Software Engineering Intern", "11-50", "India"),
        ("Junior Backend Engineer", "51-100", "India"),
        ("Junior Backend Engineer", "51-200", "India"),
        ("Junior Backend Engineer", "11-50", "United States only"),
        ("Entry-Level Software Engineer", "11-50", "India"),
    ]):
        website = f"https://studio{index}.example"
        company = company_repo.create_company(Company(
            company_name=f"Studio {index}", website=website, source_name="test", source_url=website, employee_count=size,
        ))
        job_repo.create_job(Job(
            company_id=company.id, job_title=title, job_url=website + "/job", source_name="test", location=location,
            description="Build Python and FastAPI backend services with our engineering team. Applicants with 0–1 years of experience are welcome.",
        ))
    routes = build_outreach_routes(db_session, settings, internship_review=True)
    assert [route.stretch for route in routes] == [False, True]
    assert "[Stretch • Pitch Internship]" in format_digest(routes)
    assert "Full-time posting:" in format_digest(routes)
    pool = build_outreach_routes(db_session, settings, internship_review=True, collect_stretch=True)
    assert sum(route.stretch for route in pool) == 2


def test_imports_posting_urls_and_sarthzk_ats_config_with_verified_size(db_session, tmp_path):
    evidence = {"tiny.example": {"company_name": "Tiny", "employee_count": "11-50"}}
    registry = tmp_path / "companies.yaml"
    registry.write_text("""companies:
  - name: Tiny
    careers_url: https://tiny.example/careers
    ats: ashby
    ats_config: {site: tiny}
  - name: Unknown
    ats: lever
    ats_config: {site: unknown}
""", encoding="utf-8")
    postings = tmp_path / "listings.json"
    postings.write_text('[{"company_name":"Tiny","active":true,"url":"https://job-boards.greenhouse.io/tiny/jobs/1"}]',
                        encoding="utf-8")
    assert import_registry(db_session, str(registry), evidence) == {"eligible": 1, "unknown": 1}
    db_session.flush()
    assert import_registry(db_session, str(postings), evidence) == {"eligible": 1}
    db_session.flush()
    assert {row["platform"] for row in registry_targets(db_session, evidence, {"ashby", "greenhouse", "lever"})} == {
        "ashby", "greenhouse",
    }
