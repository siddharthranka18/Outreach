"""Application entry point and CLI for Startup Job Outreach Agent."""

import argparse
from pathlib import Path
import sys
import time
from typing import List, Optional
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
import yaml
from startup_agent.config.settings import Settings
from startup_agent.database.engine import create_db_engine
from startup_agent.database.models import EmailDraftModel
from startup_agent.database.session import create_session_factory
from startup_agent.digest import format_digest
from startup_agent.hosted_state import export_hosted_state
from startup_agent.hosted_delivery import preview_outreach_streams, publish_hosted_shortlist
from startup_agent.discovery.funding_leads import print_funding_leads
from startup_agent.email_drafts import EmailDraft, format_email_draft, generate_email_draft, generate_llm_email_draft
from startup_agent.discovery.pipeline import DiscoverySummary, run_discovery_pipeline
from startup_agent.matching.eligibility import EligibilityStatus
from startup_agent.matching.profile import CandidateProfile
from startup_agent.matching.ranker import OpportunityRanker
from startup_agent.matching.scorer import MatchResult
from startup_agent.routing import build_outreach_routes
from startup_agent.funnel import source_funnel, format_funnel
from startup_agent.telegram import (
    poll_job_actions, private_chat_ids, send_employer_email_card,
    send_gmail_test_card, send_job_cards, send_test_digest,
)
from startup_agent.utils.logging_config import setup_logging


def verify_database_connectivity(database_url: str) -> bool:
    """Verify that the database can be reached and queried."""
    engine = create_db_engine(database_url)
    with engine.connect() as conn:
        result = conn.execute(text("SELECT 1")).scalar()
        return result == 1


def initialize_app() -> Settings:
    """Bootstrap configuration, logging, and database connectivity."""
    settings = Settings.load()
    logger = setup_logging(log_level=settings.log_level, logs_dir=settings.logs_dir)

    logger.info("Initializing Startup Job Outreach Agent...")
    logger.info("Running in environment: '%s'", settings.app_env)
    logger.info("Active log level: '%s'", settings.log_level)
    logger.info("Database URL: '%s'", settings.database_url)

    try:
        if verify_database_connectivity(settings.database_url):
            logger.info("Database connectivity verified successfully.")
    except Exception as exc:
        logger.error("Database connection check failed: %s", exc)
        raise

    enabled_sources = [s.display_name for s in settings.sources if s.enabled]
    logger.info(
        "Configured sources (%d total, %d enabled): %s",
        len(settings.sources),
        len(enabled_sources),
        ", ".join(enabled_sources) if enabled_sources else "None",
    )
    return settings


def print_discovery_report(summary: DiscoverySummary) -> None:
    """Pretty-print the discovery execution statistics."""
    print("\n" + "=" * 65)
    print("                STARTUP DISCOVERY RUN REPORT                    ")
    print("=" * 65)
    print(f" Execution Duration      : {summary.duration_seconds:.2f} seconds")
    print(f" Sources Attempted       : {summary.sources_attempted}")
    print(f" Sources Successful      : {summary.sources_successful}")
    if summary.sources_failed:
        print(f" Sources Failed          : {len(summary.sources_failed)}")
        for src_name, error_msg in summary.sources_failed:
            print(f"   * [{src_name}]: {error_msg}")
    else:
        print(" Sources Failed          : 0")
    print("-" * 65)
    print(f" Companies Discovered    : {summary.companies_discovered}")
    print(f"   - New Insertions      : {summary.companies_inserted}")
    print(f"   - Existing Updated    : {summary.companies_updated}")
    print("-" * 65)
    print(f" Advertised Jobs Found   : {summary.jobs_discovered}")
    print(f"   - New Insertions      : {summary.jobs_inserted}")
    print(f"   - Existing Updated    : {summary.jobs_updated}")
    print(f" ATS Boards Expanded     : {summary.ats_boards_expanded}")
    print(f" ATS Jobs Enriched       : {summary.ats_jobs_enriched}")
    if summary.ats_boards_paused:
        print(f" ATS Boards Paused       : {summary.ats_boards_paused}")
    print("=" * 65 + "\n")


def print_matching_report(results: List[MatchResult], profile: CandidateProfile) -> None:
    """Display explainable matching results and rankings."""
    print("\n" + "=" * 80)
    print(f"       OPPORTUNITY MATCHING & RANKING REPORT: {profile.name.upper()}       ")
    print("=" * 80)
    print(f" Candidate Profile : {profile.name} (B.Tech CSE, {profile.current_education.institution})")
    print(f" Expected Grad     : {profile.current_education.expected_graduation} | Status: Current Student")
    print(f" Target Roles      : {', '.join(profile.preferences.target_roles)}")
    print(f" Verified Skills   : {len(profile.all_skills)} technical signals loaded")
    print("=" * 80)

    eligible_count = sum(1 for r in results if r.eligibility_status == EligibilityStatus.ELIGIBLE)
    potential_count = sum(1 for r in results if r.eligibility_status == EligibilityStatus.POTENTIALLY_ELIGIBLE)
    insufficient_count = sum(1 for r in results if r.eligibility_status == EligibilityStatus.INSUFFICIENT_INFO)
    ineligible_count = sum(1 for r in results if r.eligibility_status == EligibilityStatus.INELIGIBLE)

    display_results = [
        r for r in results if r.eligibility_status != EligibilityStatus.INELIGIBLE
    ]

    if not display_results:
        print("\nNo eligible opportunities found matching criteria in the database.")
        print(f"({ineligible_count} postings evaluated and filtered out as ineligible/unrelated).\n")
        return

    print(f"\nTop {min(20, len(display_results))} Evaluated Opportunities:\n")
    for idx, r in enumerate(display_results[:20], start=1):
        status_tag = f"[{r.eligibility_status.value}]"
        opp_type_tag = f"[{r.opportunity_type.value}]"
        print(f"#{idx:<2} [{r.match_score:5.1f}/100] {r.job_title} @ {r.company_name}")
        print(f"    Type & Status : {opp_type_tag} | {status_tag}")
        print(f"    Category      : {r.category} | Location: {r.location or 'Unlisted / Remote'}")

        sb = r.score_breakdown
        breakdown_str = (
            f"Role: {sb.get('role_alignment', 0.0):.1f}/25 | "
            f"Skills: {sb.get('skills_score', 0.0):.1f}/40 | "
            f"Projects: {sb.get('project_evidence', 0.0):.1f}/25 | "
            f"Exp: {sb.get('experience_fit', 0.0):.1f}/10"
        )
        print(f"    Score Detail  : {breakdown_str} (Completeness: {r.description_completeness})")

        if r.matching_skills:
            print(f"    Skills Match  : {', '.join(r.matching_skills)}")
        if r.missing_skills:
            print(f"    Missing Skills: {', '.join(r.missing_skills)}")
        if r.relevant_projects:
            print(f"    Proof Points  : {', '.join(r.relevant_projects)}")
        if r.work_auth_warning:
            print(f"    Work Auth     : {r.work_auth_warning}")
        if r.warnings:
            other_warns = [w for w in r.warnings if w != r.work_auth_warning]
            if other_warns:
                print(f"    Notes/Warnings: {'; '.join(other_warns)}")
        print(f"    Apply URL     : {r.job_url}")
        if r.company_website:
            print(f"    Website       : {r.company_website}")
        print("-" * 80)

    print(
        f"\nAudit Summary: {len(results)} total evaluated | "
        f"{eligible_count} Eligible | {potential_count} Potentially Eligible | "
        f"{insufficient_count} Insufficient Info | {ineligible_count} Ineligible\n"
    )


def main(argv: Optional[List[str]] = None) -> int:
    """Parse arguments and execute application routine."""
    parser = argparse.ArgumentParser(
        description="Startup Job Outreach Agent - Discovery & Outreach CLI"
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="Execute multi-source discovery pipeline to extract and persist companies and jobs.",
    )
    parser.add_argument(
        "--match",
        action="store_true",
        help="Classify, filter, score, and rank stored jobs against candidate profile.",
    )
    parser.add_argument(
        "--outreach",
        action="store_true",
        help="Preview deduplicated apply links, published hiring inboxes, and watchlist companies.",
    )
    parser.add_argument(
        "--digest-preview",
        action="store_true",
        help="Print the Telegram-format shortlist locally.",
    )
    parser.add_argument("--preview-enquiry-drafts", action="store_true",
                        help="Include up to three Gemini draft examples in --digest-preview.")
    parser.add_argument("--telegram-chat-id", action="store_true", help="List recent private chat IDs.")
    parser.add_argument("--telegram-test", action="store_true", help="Send a one-time Telegram digest.")
    parser.add_argument("--telegram-review", action="store_true", help="Send job cards and listen for Telegram actions.")
    parser.add_argument("--telegram-daily", action="store_true", help="Run discovery, post the current shortlist, and exit.")
    parser.add_argument("--email-preview", action="store_true", help="Preview one local outreach email draft.")
    parser.add_argument("--email-llm-preview", action="store_true", help="Preview one outreach email draft written by Gemini.")
    parser.add_argument("--email-save", action="store_true", help="Generate and save one Gemini draft for review.")
    parser.add_argument("--telegram-email-review", type=int, metavar="JOB_ID", help="Show a saved draft in your Telegram chat.")
    parser.add_argument("--telegram-gmail-test", type=int, metavar="JOB_ID", help="Review and approve a Gmail self-test.")
    parser.add_argument("--telegram-email-approve", type=int, metavar="JOB_ID", help="Send a saved employer draft to Telegram for approval.")
    parser.add_argument("--telegram-email-card-preview", type=int, metavar="JOB_ID", help="Show a read-only approval card in Telegram.")
    parser.add_argument("--telegram-poll", action="store_true", help="Listen for Telegram job actions.")
    parser.add_argument("--funding-leads", action="store_true", help="Preview recent Indian startup funding leads.")
    parser.add_argument("--hosted-export", type=Path, metavar="FILE", help="Export private job and draft history for hosted migration.")
    parser.add_argument("--hosted-daily", action="store_true", help="Discover jobs and publish the shortlist through Apps Script.")
    parser.add_argument("--hosted-enquiries-only", action="store_true", help="With --hosted-daily, publish only email enquiry cards.")

    cli_args = argv if argv is not None else []
    args = parser.parse_args(cli_args)
    if args.preview_enquiry_drafts and not args.digest_preview:
        parser.error("--preview-enquiry-drafts requires --digest-preview.")
    if args.hosted_enquiries_only and not args.hosted_daily:
        parser.error("--hosted-enquiries-only requires --hosted-daily")

    try:
        if args.funding_leads:
            evidence_path = Settings.load().config_dir / "company_sizes.yaml"
            evidence = yaml.safe_load(evidence_path.read_text(encoding="utf-8")) if evidence_path.is_file() else {}
            reviewed = {
                " ".join(row["funding_tracker_name"].casefold().split()): row
                for row in (evidence or {}).values() if row.get("funding_tracker_name") and row.get("careers_url")
            }
            portfolio = [
                row for row in (evidence or {}).values() if row.get("discovery_url") and row.get("careers_url")
            ]
            print_funding_leads(reviewed, portfolio_companies=portfolio)
            return 0
        settings = initialize_app()

        if args.hosted_export is not None:
            session_factory = create_session_factory(create_db_engine(settings.database_url))
            with session_factory() as session:
                count = export_hosted_state(session, args.hosted_export)
            print(f"Exported {count} job history records to {args.hosted_export}. Keep this file private.")
            return 0

        if args.telegram_email_approve is not None or args.telegram_email_card_preview is not None:
            preview = args.telegram_email_card_preview is not None
            job_id = args.telegram_email_card_preview if preview else args.telegram_email_approve
            session_factory = create_session_factory(create_db_engine(settings.database_url))
            with session_factory() as session:
                saved = session.get(EmailDraftModel, job_id)
                if saved is None:
                    raise ValueError("No saved email draft for that job ID.")
                send_employer_email_card(saved, preview=preview)
            print("Email card preview delivered to Telegram." if preview else "Employer email approval card delivered to Telegram.")
            return 0

        if args.telegram_gmail_test is not None:
            session_factory = create_session_factory(create_db_engine(settings.database_url))
            with session_factory() as session:
                saved = session.get(EmailDraftModel, args.telegram_gmail_test)
                if saved is None:
                    raise ValueError("No saved email draft for that job ID.")
                send_gmail_test_card(saved)
            print("Gmail self-test approval card delivered to Telegram.")
            return 0

        if args.telegram_email_review is not None:
            session_factory = create_session_factory(create_db_engine(settings.database_url))
            with session_factory() as session:
                saved = session.get(EmailDraftModel, args.telegram_email_review)
                if saved is None:
                    raise ValueError("No saved email draft for that job ID.")
                draft = EmailDraft(saved.recipient, saved.subject, saved.body, saved.listing_url)
            send_test_digest(f"Saved email draft for job #{args.telegram_email_review}\n\n{draft.preview()}")
            print("Saved draft delivered to your Telegram chat for review.")
            return 0

        if args.telegram_poll or args.telegram_review:
            session_factory = create_session_factory(create_db_engine(settings.database_url))

            def post_shortlist() -> None:
                with session_factory.begin() as session:
                    routes = build_outreach_routes(session, settings, check_liveness=True)
                count = send_job_cards(routes)
                print(f"Telegram confirmed {count} review card(s).", flush=True)

            try:
                print("Listening for Telegram job actions. Press Ctrl+C to stop.", flush=True)
                poll_job_actions(session_factory, after_pending=post_shortlist if args.telegram_review else None)
            except KeyboardInterrupt:
                print("\nStopped Telegram polling.")
            return 0

        if args.telegram_chat_id:
            chat_ids = private_chat_ids()
            if not chat_ids:
                print("No recent private chats. Send /start to your bot and try again.")
                return 1
            for chat_id in chat_ids:
                print(f"Private chat ID: {chat_id}")
            return 0

        if args.discover or args.telegram_daily or args.hosted_daily:
            print("\n>>> Launching multi-source discovery pipeline...")
            deadline = time.monotonic() + 1130 if args.hosted_daily and settings.career_ops_upgrades.get("enabled") else None
            # Reserve time for persisting discovery results and researching employer contacts.
            summary = run_discovery_pipeline(settings=settings, deadline=deadline - 470 if deadline else None)
            print_discovery_report(summary)
            session_factory = create_session_factory(create_db_engine(settings.database_url))
            # Hosted delivery calculates the funnel from its final shortlist.
            # Avoid ranking the stored inventory again before contact research.
            if not args.hosted_daily:
                with session_factory() as session:
                    print(format_funnel(source_funnel(session, settings)))

            if summary.all_failed:
                print("ERROR: All attempted discovery sources failed.", file=sys.stderr)
                if args.hosted_daily:
                    with session_factory() as session:
                        publish_hosted_shortlist(session, settings, discovery_failed=True)
                return 1
            if args.telegram_daily or args.hosted_daily:
                session_factory = create_session_factory(create_db_engine(settings.database_url))
                with session_factory.begin() as session:
                    if args.hosted_daily:
                        count = publish_hosted_shortlist(session, settings, enquiries_only=args.hosted_enquiries_only,
                                                        deadline=deadline)
                    else:
                        count = send_job_cards(build_outreach_routes(session, settings, check_liveness=True))
                print(f"Telegram confirmed {count} review card(s).")
            return 0

        if args.match:
            print("\n>>> Loading candidate profile and ranking stored opportunities...")
            profile = CandidateProfile.load()
            ranker = OpportunityRanker(profile=profile, settings=settings)
            ranked_results = ranker.rank_opportunities(min_score=0.0, limit=100)
            print_matching_report(ranked_results, profile)
            return 0

        if args.outreach or args.digest_preview or args.telegram_test or args.email_preview or args.email_llm_preview or args.email_save:
            session_factory = create_session_factory(create_db_engine(settings.database_url))
            with session_factory() as session:
                routes = build_outreach_routes(session, settings, internship_review=args.digest_preview)
                funnel = source_funnel(session, settings, routes=routes) if args.digest_preview else None
                outreach_preview = preview_outreach_streams(
                    session, settings, routes, draft_examples=args.preview_enquiry_drafts,
                ) if args.digest_preview else ""
            if args.email_preview or args.email_llm_preview or args.email_save:
                openings = [route for route in routes if route.job_id is not None and route.action != "Confirm location"]
                if not openings:
                    print("No eligible openings to draft for.")
                    return 0
                profile = CandidateProfile.load(settings.config_dir / "candidate_profile.yaml")
                draft_writer = generate_llm_email_draft if args.email_llm_preview else format_email_draft
                mode = "Gemini" if args.email_llm_preview else "Local"
                route = next((route for route in openings if route.contact), openings[0])
                if args.email_save:
                    with session_factory() as session:
                        saved = session.get(EmailDraftModel, route.job_id)
                    if saved is None:
                        draft = generate_email_draft(route, profile, settings=settings)
                        try:
                            with session_factory.begin() as session:
                                saved = EmailDraftModel(
                                    job_id=route.job_id, recipient=draft.recipient, subject=draft.subject,
                                    body=draft.body, listing_url=draft.listing_url,
                                )
                                session.add(saved)
                        except IntegrityError:
                            with session_factory() as session:
                                saved = session.get(EmailDraftModel, route.job_id)
                            if saved is None:
                                raise
                    draft = EmailDraft(saved.recipient, saved.subject, saved.body, saved.listing_url)
                    print(f"Saved draft for job #{saved.job_id}\n\n{draft.preview()}")
                    if route.contact_source and saved.recipient == route.contact:
                        print(f"\nRecipient source: {route.contact_source}")
                    return 0
                print(f"{mode} email draft preview for {route.title} @ {route.company}\n", flush=True)
                print(draft_writer(route, profile, settings=settings) if args.email_llm_preview else draft_writer(route, profile))
                if route.contact_source:
                    print(f"\nRecipient source: {route.contact_source}")
                return 0
            if args.telegram_test:
                count = send_test_digest(format_digest(routes))
                print(f"Telegram confirmed {count} test message(s).")
                return 0
            if args.digest_preview:
                print(format_funnel(funnel))
                print(format_digest(routes))
                if outreach_preview:
                    print(f"\n{outreach_preview}")
                return 0
            for route in routes:
                label = f"{route.title} @ {route.company}" if route.title else route.company
                print(f"[{route.action}] {label}")
                if route.url:
                    print(f"  Link: {route.url}")
                if route.contact:
                    print(f"  Published contact (delivery unverified): {route.contact}")
                    print(f"  Contact source: {route.contact_source}")
            print(f"\n{sum(bool(route.title) for route in routes)} opportunity routes, "
                  f"{sum(not route.title for route in routes)} watchlist companies.")
            return 0

        # Default mode: diagnostic status report
        print("\n" + "=" * 60)
        print("   STARTUP JOB OUTREACH AGENT - FOUNDATION & DB READY")
        print("=" * 60)
        print(f" Environment   : {settings.app_env}")
        print(f" Log Level     : {settings.log_level}")
        print(f" Database URL  : {settings.database_url}")
        print(f" Base Directory: {settings.base_dir}")
        print(f" Configured Sources ({len(settings.sources)}):")
        for source in settings.sources:
            status = "ENABLED " if source.enabled else "DISABLED"
            print(f"   [{status}] {source.display_name:<25} ({source.type})")
        print("=" * 60)
        print("Commands:")
        print("  python run.py --discover : Execute live discovery pipeline")
        print("  python run.py --match    : Score and rank stored opportunities")
        print("  python run.py --outreach : Preview outreach routes")
        print("  python run.py --digest-preview : Preview the Telegram shortlist\n")
        return 0

    except Exception as exc:
        print(f"Initialization or execution failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
