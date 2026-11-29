"""Prepare a private Fresh72-style application review from the Outreach inventory."""

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlencode, urlsplit

import httpx
from sqlalchemy import select
import yaml

from startup_agent.application_artifacts import resume_evidence, safe_file_label, tailored_resume, update_tracker
from startup_agent.application_telegram import prep_telegram_card, publish_prep_telegram_review, save_prep_telegram_review
from startup_agent.config.settings import Settings
from startup_agent.database.engine import create_db_engine
from startup_agent.database.models import CompanyModel, JobModel
from startup_agent.database.session import create_session_factory
from startup_agent.discovery.fresh_posting import FreshPosting, read_fresh_posting
from startup_agent.discovery.liveness import liveness_probe
from startup_agent.matching.application_fit import evaluate_fit
from startup_agent.matching.profile import CandidateProfile
from startup_agent.matching.startup_filter import StartupEligibilityFilter, StartupEligibilityStatus
from startup_agent.routing import HIRING_INBOX
from startup_agent.utils.http_client import HttpClient
from startup_agent.utils.normalizers import normalize_website


IST = timezone(timedelta(hours=5, minutes=30))


def _private_yaml(path):
    if not path.is_file():
        return {}
    value = yaml.safe_load(path.read_text(encoding="utf-8"))
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"{path.name} should contain a YAML mapping.")
    return value


def _profile_evidence(profile):
    education = profile.current_education
    return [
        " · ".join(filter(None, (education.degree, education.current_year, education.expected_graduation))),
        *(f"{project.title}: {project.description}" for project in profile.projects),
        *(f"{item.role} at {item.company}: {highlight}" for item in profile.experiences for highlight in item.highlights),
        *sorted(profile.all_skills),
    ]


def _drafts(job, posting, fit, profile, answers):
    first_evidence = next((item for item in fit.evidence if len(item.split()) >= 4), "")
    relevant = f" One relevant line from my background is: {first_evidence.rstrip('.')}." if first_evidence else ""
    intro = (f"I'm {profile.name}, and I'm interested in the {posting.title} role at {job.company.company_name}."
             f"{relevant} I'd welcome the chance to learn more about the work and discuss where I could contribute.")
    values = {str(question).casefold().strip(" ?:"): str(answer)
              for question, answer in answers.items() if answer is not None and str(answer).strip()}
    replies = []
    for question in dict.fromkeys(posting.questions):
        key = question.casefold().strip(" ?:")
        answer = values.get(key)
        if not answer and re.match(r"^(?:why (?:this|are you|do you)|(?:please )?tell us (?:about yourself|why))", key):
            answer = intro
        replies.append((question, answer or "[?] Fill in and verify this answer."))
    if not replies:
        replies = [("Introduce yourself or explain your interest", intro)]
        replies += [(label, values.get(label.casefold(), "[?] Fill in and verify this answer."))
                    for label in ("Work authorization", "Salary expectation", "Start date")]

    employer = normalize_website(job.company.website).split("/", 1)[0]
    published = next((address for address in HIRING_INBOX.findall(posting.description)
                      if address.lower().endswith("@" + employer)), None)
    people = "https://www.linkedin.com/search/results/people/?" + urlencode({
        "keywords": f"{job.company.company_name} software engineering recruiter",
    })
    referral = (f"Hi [Name], I’m {profile.name}. I’m preparing an application for the {posting.title} "
                f"role at {job.company.company_name}.{relevant} If you’re familiar with the team, "
                f"would you be open to sharing any advice or referring me if you think I could be a fit? {job.job_url}")
    return replies, people, published, referral, intro


def _render_review(job, posting, fit, evidence_label):
    def cell(value):
        return " ".join(value.split()).replace("|", r"\|")

    lines = [
        f"## {fit.verdict} · {posting.title} at {job.company.company_name}",
        "", fit.reason, "", f"Posting: {job.job_url}", f"Description source: {posting.source}",
        f"First published: {posting.published_at.isoformat() if posting.published_at else 'unverified'}",
        f"Location: {posting.location or 'unverified'}", "",
    ]
    if fit.flags:
        lines.extend(["### Red flags", "", *(f"- {flag}" for flag in fit.flags), ""])
    if fit.requirements:
        lines += [f"| Employer requirement | Status | {evidence_label} |", "| --- | --- | --- |"]
        lines += [f"| {cell(item.text)} | {item.status} | {cell(item.evidence) or '—'} |" for item in fit.requirements]
        lines.append("")
    return lines


def prepare_applications(session, settings, root, *, now=None, client=None, manual=None):
    now = now or datetime.now(timezone.utc)
    controls = _private_yaml(root / "profile.md")
    answers = _private_yaml(root / "standard_answers.md")
    profile = CandidateProfile.load(settings.config_dir / "candidate_profile.yaml")
    resume = Path(controls.get("resume_docx") or "Resume.docx")
    resume = resume if resume.is_absolute() else root / resume
    evidence = resume_evidence(resume) if resume.is_file() else _profile_evidence(profile)
    day = now.astimezone(IST).date().isoformat()
    hours = max(1, int(controls.get("freshness_hours", 72)))
    cutoff = now - timedelta(hours=hours)
    target = max(1, min(15, int(controls.get("daily_target", 5))))
    destination = root / "Daily" / day if not manual else root / "Manual" / f"{day}_{manual[0].id}"
    report_file = destination / "review.md"
    if report_file.is_file():
        return report_file
    destination.mkdir(parents=True, exist_ok=True)
    client = client or HttpClient(timeout=8, max_retries=0, rate_limit_delay=0.3, public_only=True)
    size = StartupEligibilityFilter(profile.preferences.small_startup_max_employees, allow_unknown=False)
    cap = max(1, min(150, int(controls.get("max_candidates", 80))))
    items, unavailable = [], []
    if manual:
        items = [manual]
    else:
        cache = {}
        checked_urls = set()
        blocked = {company.casefold() for company in controls.get("excluded_employers") or []}
        recent = session.execute(select(JobModel, CompanyModel).join(CompanyModel).where(
            JobModel.status == "open", JobModel.last_seen_at >= cutoff,
            JobModel.liveness_status.is_distinct_from("expired"), JobModel.is_ghost_job.is_distinct_from(True),
        ).order_by(JobModel.first_seen_at.desc(), JobModel.id.desc())).all()
        checked = 0
        paused_hosts = set()
        deadline = time.monotonic() + 150
        for job, company in recent:
            if checked >= cap or time.monotonic() >= deadline:
                break
            if size.evaluate(company.employee_count).status != StartupEligibilityStatus.ELIGIBLE:
                continue
            if company.company_name.casefold() in blocked or normalize_website(company.website).split("/", 1)[0] in blocked:
                continue
            if not re.search(
                r"\b(?:intern(?:ship)?|graduate|junior|fresher|student|apprentice|engineer|software|developer|builder|co-op)\b",
                job.job_title, re.I,
            ):
                continue
            if job.normalized_job_url in checked_urls:
                continue
            probe = liveness_probe(job)
            try:
                host = urlsplit(probe[1] if probe else job.job_url).hostname
            except ValueError:
                unavailable.append((job, "The saved posting URL is invalid."))
                continue
            employer = normalize_website(company.website).split("/", 1)[0]
            if not probe and (not host or (host != employer and not host.endswith("." + employer))):
                unavailable.append((job, "The saved URL does not identify a supported public employer listing."))
                continue
            if host in paused_hosts:
                continue
            checked_urls.add(job.normalized_job_url)
            checked += 1
            try:
                posting = read_fresh_posting(job, client, cache)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code in {401, 403, 429, 503}:
                    paused_hosts.add(host)
                unavailable.append((job, f"Employer listing could not be verified (HTTP {exc.response.status_code})."))
                continue
            except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError):
                unavailable.append((job, "Employer listing could not be verified."))
                continue
            if not posting or not posting.published_at:
                unavailable.append((job, "Initial publication time or employer description could not be verified."))
            elif cutoff <= posting.published_at <= now:
                items.append((job, posting))
            else:
                unavailable.append((job, f"Original publication is outside the {hours}-hour window."))

    assessed = []
    for job, posting in items:
        if not posting.description or len(posting.description.strip()) < 80:
            unavailable.append((job, "The employer did not return a complete description."))
            continue
        assessed.append((job, posting, evaluate_fit(posting, profile, evidence, controls)))
    priority = {"Apply": 0, "Stretch": 1, "Skip": 2}
    assessed.sort(key=lambda item: (priority[item[2].verdict], -len(item[2].evidence),
                                   -(item[1].published_at or now).timestamp(), item[0].id))
    rows = {"Applications": [], "Outreach": [], "Skipped": []}
    report = [f"# Application review · {day}", "",
              "Manual review of user-provided job text." if manual else f"Employer postings first published within the last {hours} hours.",
              "Application answers and referral notes are drafts for your review.", ""]
    if not resume.is_file():
        report += ["Résumé source pending. The fit checks below use your candidate profile until a private Word résumé is provided.", ""]
    prepared = 0
    telegram_cards = []
    for job, posting, fit in assessed:
        report.extend(_render_review(job, posting, fit, "Original résumé evidence" if resume.is_file() else "Candidate profile evidence"))
        base_row = (job.job_url, day, job.company.company_name, posting.title)
        if fit.verdict == "Skip":
            rows["Skipped"].append((*base_row, fit.reason))
            continue
        if prepared >= target:
            report += ["Daily preparation limit reached.", ""]
            continue
        prepared += 1
        folder = destination / f"{prepared:02d}_{safe_file_label(job.company.company_name)}_{safe_file_label(posting.title)}_{job.id}"
        folder.mkdir(exist_ok=True)
        (folder / "JD.txt").write_text(
            f"{posting.title}\n{job.job_url}\nSource: {posting.source}\n"
            f"Published: {posting.published_at or 'unverified'}\n\n{posting.description}\n", encoding="utf-8",
        )
        replies, people, inbox, referral, intro = _drafts(job, posting, fit, profile, answers)
        if not manual:
            telegram_cards.append(prep_telegram_card(job, posting, fit, people, referral, intro, hours))
        report += [f"Files: [{folder.name}]({folder.name}/JD.txt)", "", "### Résumé edits", ""]
        if resume.is_file():
            try:
                terms = [item for item in profile.all_skills if re.search(r"(?<!\w)" + re.escape(item) + r"(?!\w)", posting.description, re.I)]
                changes = tailored_resume(resume, folder / f"{safe_file_label(profile.name)}_Resume", terms, controls)
                report += [*(f"- {change}" for change in changes)] or ["Existing bullet order was already suitable."]
            except (ImportError, OSError, RuntimeError, ValueError, subprocess.TimeoutExpired) as exc:
                report.append(f"Résumé files pending. {exc}")
        else:
            report.append("Add a private base Word résumé to generate the DOCX and one-page PDF.")
        report += ["", "### Drafted answers", ""]
        for question, answer in replies:
            report += [f"**{question}**", "", answer, ""]
        report += ["### Referral draft", "", f"[Find people at {job.company.company_name}]({people})", ""]
        if inbox:
            report += [f"Published hiring inbox: {inbox}", ""]
        report += [referral, ""]
        rows["Applications"].append((*base_row, fit.verdict, str(folder.relative_to(root)), "Prepared"))
        rows["Outreach"].append((*base_row, inbox or people, str(report_file.relative_to(root)), "Drafted"))
    if unavailable:
        report += ["## Verification skips", "", *(f"- {job.job_title} at {job.company.company_name} ({job.job_url}). {reason}"
                                                   for job, reason in unavailable), ""]
        rows["Skipped"].extend((job.job_url, day, job.company.company_name, job.job_title, reason)
                               for job, reason in unavailable)
    if not assessed:
        report += ["No verified fresh jobs were available for fit review.", ""]
    update_tracker(root / "Job_Tracker.xlsx", rows)
    if not manual:
        save_prep_telegram_review(
            report_file, hours, telegram_cards, len(rows["Skipped"]) - len(unavailable), len(unavailable),
        )
    temporary = report_file.with_suffix(".tmp")
    temporary.write_text("\n".join(report), encoding="utf-8")
    temporary.replace(report_file)
    return report_file


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, help="Private application folder with profile.md, standard_answers.md and Resume.docx.")
    parser.add_argument("--jd", type=Path, help="Review a pasted JD independently from the daily freshness results.")
    parser.add_argument("--job-id", type=int, help="Stored posting identity to use with --jd.")
    parser.add_argument("--telegram", action="store_true", help="Send the daily result to the configured private Telegram chat.")
    args = parser.parse_args(argv)
    if bool(args.jd) != bool(args.job_id):
        parser.error("--jd and --job-id must be used together.")
    if args.telegram and args.jd:
        parser.error("--telegram publishes the daily review only.")
    settings = Settings.load()
    root = (args.root or Path(os.getenv("OUTREACH_APPLICATION_FOLDER") or settings.data_dir / "processed/application_prep")).resolve()
    factory = create_session_factory(create_db_engine(settings.database_url))
    with factory() as session:
        manual = None
        if args.jd:
            job = session.get(JobModel, args.job_id)
            if job is None:
                parser.error("No stored job has that ID.")
            manual = (job, FreshPosting(job.job_title, args.jd.read_text(encoding="utf-8"),
                                        job.location or "", None, "User-provided JD"))
        path = prepare_applications(session, settings, root, manual=manual)
    print(f"Application review ready at {path}")
    if args.telegram:
        print(f"Telegram confirmed {publish_prep_telegram_review(path)} application review message(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
