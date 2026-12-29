"""Publish job and cold-enquiry cards to the hosted review service."""

from collections import Counter
import hashlib
import hmac
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlsplit

import httpx
import yaml
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.orm import Session

from startup_agent.config.settings import Settings
from startup_agent.database.models import CompanyModel, JobModel, JobRelistModel
from startup_agent.database.repositories import CompanyRepository, JobRepository
from startup_agent.database.repositories import _is_indirect_company_url
from startup_agent.digest import format_digest
from startup_agent.draft_queue import prioritise_drafts, save_pending
from startup_agent.discovery.ats_prober import AtsProber
from startup_agent.discovery.direct_ats import DirectAtsDiscoverySource, extract_ats_target
from startup_agent.discovery.gallery_leads import gallery_leads
from startup_agent.discovery.funding_leads import funded_employers
from startup_agent.discovery.jd_contacts import extract_jd_contacts, save_jd_contacts
from startup_agent.discovery.board_tracking import BoardHealth, remember_boards
from startup_agent.funnel import source_funnel, format_funnel, format_heartbeat
from startup_agent.email_drafts import FIRST_TOUCH_VERSION, DraftFactError, generate_email_draft, local_enquiry
from startup_agent.matching.company_track import classify_company_track
from startup_agent.matching.profile import CandidateProfile
from startup_agent.matching.startup_filter import StartupEligibilityFilter, StartupEligibilityStatus, enquiry_size, is_recruitment_agency
from startup_agent.models.company import Company
from startup_agent.routing import HIRING_INBOX, OutreachRoute, build_outreach_routes
from startup_agent.utils.http_client import HttpClient
from startup_agent.utils.normalizers import normalize_name
from startup_agent.routing import junior_pitch_context
from startup_agent.outreach_upgrades import followup_policy, upgrade_cards
from startup_agent.wellfound_interest import add_interest_notes
from startup_agent.gemini_access import configured_key
from startup_agent.telegram import notify_gemini_access
from startup_agent.matching.shadow_intern import shadow_intern_signals

logger = logging.getLogger(__name__)
EMAIL = re.compile(r"[a-z0-9._+%-]+@[a-z0-9.-]+\.[a-z]{2,}")
EARLY_ROLE = re.compile(r"\b(?:intern(?:ship)?|junior|fresher|entry.level|new.grad|graduate|trainee)\b", re.I)
TECH_ROLE = re.compile(r"\b(?:software|developer|backend|frontend|full.stack|AI|ML|data|devops|mobile|platform)\b", re.I)
MAX_NEW_DRAFTS = 15
SMALL_INBOXES = {"hello", "contact", "founders", "team", "apply", "internships", "engineering"}
JUNIOR_EXPERIENCE = re.compile(r"\b(?:1\s*(?:[-–]|to)\s*2|[12]\+?)\s*(?:years?|yrs?)\b", re.I)
LOCAL_ROLE = re.compile(r"\b(?:india|bengaluru|bangalore|delhi|mumbai|pune|hyderabad|chennai|gurugram|noida|worldwide|global remote|anywhere in the world)\b", re.I)


def employer_domain(url: str) -> str:
    try:
        parsed = urlsplit(url)
        if parsed.scheme == "https" and not parsed.username and parsed.port in (None, 443):
            return (parsed.hostname or "").removeprefix("www.")
    except ValueError:
        pass
    return ""


def employer_page(url: str, domain: str, client=None) -> tuple[str, BeautifulSoup] | None:
    """Follow a few same-employer redirects, checking public addresses before requests."""
    client = client or HttpClient(timeout=7, max_retries=1, public_only=True)
    try:
        response = client.get(url, allowed_domain=domain)
        if "html" in response.headers.get("content-type", ""):
            return str(response.url), BeautifulSoup(response.text, "html.parser")
    except (httpx.HTTPError, OSError, ValueError):
        return None
    return None


def early_tech_role(label: str) -> bool:
    return bool(len(label) <= 180 and EARLY_ROLE.search(label) and TECH_ROLE.search(label))


def current_jd_contact(job, website, *, cutoff):
    if (not TECH_ROLE.search(job.job_title) or not LOCAL_ROLE.search(job.location or "") or
            not job.last_seen_at or job.last_seen_at.replace(tzinfo=timezone.utc) < cutoff or
            job.liveness_status == "expired" or not employer_domain(job.job_url)):
        return None
    evidence = f"{job.job_title} {job.description or ''} {job.experience_level or ''}"
    if (not JUNIOR_EXPERIENCE.search(evidence) or re.search(
        r"\b(?:unpaid|(?:us|uk|europe|canada) only|(?:excluding|except) India|security clearance)\b",
        f"{job.location} {job.job_title} {job.description or ''}", re.I,
    ) or re.search(r"\b(?:senior|principal|staff engineer|lead engineer)\b", job.job_title, re.I)):
        return None
    contacts = (json.loads(job.jd_contacts_json) if job.jd_contacts_json else
                extract_jd_contacts(job.description or "", website))
    domain = employer_domain(website)
    return next(({**contact, "source_url": contact.get("source_url") or job.job_url}
                 for contact in contacts if contact["email"].rpartition("@")[2] == domain), None)


def hiring_email(page: BeautifulSoup, domain: str, reviewed_email: str = "", *, allow_generic=False, employee_count=None, email_hints=()) -> str | None:
    text = page.get_text(" ", strip=True)
    addresses = {match.group().lower() for match in HIRING_INBOX.finditer(text)}
    hiring_context = re.compile(
        r"\b(?:send (?:us )?your (?:resume|cv|application)|recruiter|talent acquisition|"
        r"hiring enquiries|email.{0,30}to apply)\b", re.I)
    # Plain named addresses require a short, local recruiting context too.
    for node in page.find_all(["p", "li", "div"]):
        local = node.get_text(" ", strip=True)
        if len(local) < 350 and hiring_context.search(local):
            addresses.update(EMAIL.findall(local.lower()))
    size = StartupEligibilityFilter(50, False).evaluate(employee_count)
    generic_allowed = (allow_generic and size.status == StartupEligibilityStatus.ELIGIBLE
                       and size.estimated_min_employees is not None and size.estimated_min_employees >= 2)
    if generic_allowed:
        addresses.update(a for a in EMAIL.findall(text.lower()) if a.split("@")[0] in SMALL_INBOXES)
    if reviewed_email:
        addresses.update(match.group().lower() for match in re.finditer(
            rf"(?<![\w.+-]){re.escape(reviewed_email)}(?![\w.+-])", text, re.I,
        ))
    for link in page.select('a[href^="mailto:" i]'):
        address = link["href"][7:].split("?", 1)[0].strip().lower()
        context = link.parent.get_text(" ", strip=True)
        if (HIRING_INBOX.fullmatch(address) or address == reviewed_email or
            (generic_allowed and address.split("@")[0] in SMALL_INBOXES) or (
            len(context) < 350 and re.search(
                r"\b(?:send (?:us )?your (?:resume|cv|application)|recruiter|talent acquisition|"
                r"hiring enquiries|email.{0,30}to apply)\b", context, re.I,
            )
        )):
            addresses.add(address)
    return next((address for address in sorted(addresses, key=lambda item: (
                    item != reviewed_email, item not in email_hints, item.split("@")[0] in SMALL_INBOXES, item,
                 ))
                 if EMAIL.fullmatch(address) and address.rsplit("@", 1)[1] == domain
                 and (address.split("@")[0] not in SMALL_INBOXES or generic_allowed)), None)


def contact_pages(careers_url, domain):
    """Five bounded employer pages, including the homepage/footer."""
    root = "https://" + domain
    host = employer_domain(careers_url)
    primary = careers_url if host and (host == domain or host.endswith("." + domain)) else root + "/careers"
    return list(dict.fromkeys([primary, root, root+"/contact", root+"/about", root+"/team"]))


def company_page_evidence(page):
    description = page.select_one('meta[name="description"], meta[property="og:description"]')
    summary = (description.get("content") or "") if description else ""
    visible = (page.find("main") or page.body or page).get_text(" ", strip=True)
    return summary[:1000], visible[:6000]


def verified_contact(pages, domain, reviewed_email="", *, allow_generic=False, employee_count=None, hn_leads=(), trust_hn=False):
    """HN leads are accepted only if current employer hiring context independently verifies them."""
    for source, page in pages:
        hints = {h["email"] for h in hn_leads if h.get("domain") == domain and h.get("email", "").endswith("@" + domain)}
        address = hiring_email(page, domain, reviewed_email, allow_generic=allow_generic,
                               employee_count=employee_count, email_hints=hints)
        if address:
            return address, source
    if trust_hn and StartupEligibilityFilter(200, False).evaluate(employee_count).status == StartupEligibilityStatus.ELIGIBLE:
        from startup_agent.discovery.hn_hiring import current_hn_contact
        for hint in hn_leads:
            if current_hn_contact(hint, domain):
                return hint["email"], hint["evidence_url"]
    return None


def board_jobs(urls: list[str], name: str, website: str, size: str, client: HttpClient,
               platforms=None, board_health=None) -> list | None:
    targets = {}
    for url in urls:
        target = extract_ats_target(url, name, website, size)
        if target and (target["platform"] == "workday" or re.fullmatch(r"[\w-]+", target["board_token"], re.ASCII)):
            target["source_url"] = url
            targets[target["platform"], target["board_token"]] = target
    if len(targets) > 3:
        return None
    adapter = DirectAtsDiscoverySource(http_client=client, platforms=platforms)
    adapter.board_health = board_health
    adapter.ashby_detail_budget = 0  # Discovery runs bounded detail checks before contact research.
    jobs = []
    try:
        for target in targets.values():
            if target["platform"] not in adapter.platforms:
                return None
            snapshot = adapter.poll_board(target)
            if snapshot is None:
                return None
            jobs.extend(snapshot)
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
        return None
    return jobs


def enquiry_candidates(session: Session, settings: Settings, profile: CandidateProfile, history=None,
                       *, upgrades_ready=False, deadline=None, shadow=None) -> list[dict]:
    if any(s.name == "enquiry_research" and not s.enabled for s in settings.sources):
        return []
    size_path = settings.config_dir / "company_sizes.yaml"
    reviewed = (yaml.safe_load(size_path.read_text(encoding="utf-8")) or {}) if size_path.is_file() else {}
    contacts_path = settings.config_dir / "hiring_contacts.yaml"
    contacts = yaml.safe_load(contacts_path.read_text(encoding="utf-8")) if contacts_path.is_file() else {}
    client = HttpClient(timeout=7, max_retries=1, rate_limit_delay=0.5, public_only=True)
    options = next((s.options for s in settings.sources if s.name == "enquiry_research"), {})
    deadline = min(deadline or float("inf"), time.monotonic() + max(30, min(900, int(options.get("max_seconds", 900)))))
    client.deadline=deadline
    health_options = settings.career_ops("dead_board_health")
    board_health = BoardHealth(session, health_options) if health_options else None
    technical_research = None
    upgrade_options = settings.outreach_upgrades
    micro_options = upgrade_options.get("micro_audit_enrichment", {})
    if upgrades_ready and upgrade_options.get("enabled") and micro_options.get("enabled"):
        from startup_agent.discovery.technical_signals import TechnicalSignalResearch

        technical_research = TechnicalSignalResearch(micro_options)
        technical_research.client.deadline = deadline
    allow_generic = options.get("allow_generic_small_inboxes") is True
    platforms = {"greenhouse", "ashby", "lever", "recruitee"} | {
        s.name.removeprefix("ats_") for s in settings.sources if s.type == "ats_platform" and s.enabled}
    if not settings.career_ops_upgrades.get("enabled"):
        platforms.discard("workday")
    if not any(s.type == "ats_platform" for s in settings.sources):
        platforms |= {"workable", "breezy", "teamtailor", "bamboohr"}
    hn_path = settings.data_dir / "processed/hn_contact_leads.json"
    try:
        hn_leads = json.loads(hn_path.read_text(encoding="utf-8")) if hn_path.is_file() else []
        hn_leads = [h for h in hn_leads if isinstance(h, dict) and isinstance(h.get("email"), str)] if isinstance(hn_leads, list) else []
    except (OSError, ValueError):
        logger.warning("Optional HN contact research file unavailable; continuing without hints.")
        hn_leads = []
    leads = {}
    stored_companies = {}
    stored_sizes = {}
    funding_evidence=dict(reviewed)
    for company in session.scalars(select(CompanyModel)):
        domain=employer_domain(company.website)
        if domain and not _is_indirect_company_url(company.website):
            funding_evidence.setdefault(domain,{'company_name':company.company_name,'employee_count':company.employee_count,
                'source_url':company.source_url,'careers_url':company.careers_url or company.website+'/careers'})
    if os.getenv("OUTREACH_FUNDING_LEADS", "true").lower() == "true":
        for lead in funded_employers(funding_evidence):
            leads[employer_domain(lead["website"])] = lead
    for company in session.scalars(select(CompanyModel).order_by(CompanyModel.id)):
        domain = employer_domain(company.website)
        if domain and not _is_indirect_company_url(company.website):
            funded_on = leads.get(domain, {}).get("seed_verified_on")
            stored_companies[domain] = company
            stored_sizes[domain] = company.employee_count
            leads[domain] = {**leads.get(domain, {}),
                "company_name": company.company_name, "website": company.website,
                "employee_count": company.employee_count, "careers_url": company.careers_url or company.website + "/careers",
                "source_url": company.source_url, "location": company.location,
                "industry": company.industry,
                "seed_verified_on": max(filter(None, (funded_on, company.seed_verified_on)), default=None),
            }
    # Gallery uses a separate rotating profile cursor; no repeated first-ten sample.
    gallery_cursor_path=settings.data_dir/'processed/gallery_cursor.txt'
    try:gallery_offset=int(gallery_cursor_path.read_text())
    except (OSError,ValueError):gallery_offset=0
    gallery_count=max(0,min(100,int(options.get('gallery_profiles',60))))
    gallery_client = HttpClient(timeout=5, max_retries=0, public_only=True)
    gallery_client.deadline = min(deadline, time.monotonic() + min(60, int(options.get("gallery_max_seconds", 25))))
    try:
        gallery=gallery_leads(gallery_client, max_profiles=gallery_count,offset=gallery_offset) if gallery_count else []
    except (httpx.HTTPError,OSError,ValueError):
        logger.warning('Gallery research unavailable; continuing with stored employers.')
        gallery=[]
    for lead in gallery:
        domain = employer_domain(lead["website"])
        if domain:
            leads[domain] = {**leads.get(domain, {}), **lead, "location": "India"}
            companies_repo = CompanyRepository(session)
            model = companies_repo.upsert_company(Company(company_name=lead["company_name"],website=lead["website"],
                source_name="startups_gallery",source_url=lead["source_url"],employee_count=lead["employee_count"],
                careers_url=lead.get("careers_url"),location="India"))
            remember_boards(model, lead.get("ats_urls", []) + [lead.get("careers_url") or ""])
    gallery_cursor_path.parent.mkdir(parents=True,exist_ok=True)
    gallery_cursor_path.write_text(str(gallery_offset+gallery_count))
    for domain, entry in reviewed.items():
        if entry.get("careers_url") or domain in leads:
            leads[domain] = {"website": f"https://{domain}", **leads.get(domain, {}), **entry}
    for entry in (contacts or {}).values():
        domain = employer_domain(entry["source_url"])
        if domain in leads and entry.get("accepts_enquiries") is True:
            leads[domain].update(hiring_email=entry["email"], careers_url=entry["source_url"])

    companies = CompanyRepository(session)
    jobs = JobRepository(session, settings.career_ops("simhash_repost_detection"))
    candidates = []
    # Prioritize reviewed leads and the India directory within a bounded hosted run.
    ordered = sorted(leads.items(), key=lambda item: (
        item[0] not in reviewed, not str(item[1].get("source_url", "")).startswith("https://startups.gallery/"),
    ))
    non_agencies = [(domain, lead) for domain, lead in ordered
                    if not is_recruitment_agency(lead.get("company_name"), domain)
                    and not is_recruitment_agency(getattr(stored_companies.get(domain), "company_name", None), domain)]
    logger.info("excluded_agency: %d employers removed from contact research.", len(ordered) - len(non_agencies))
    eligible = []
    for domain, lead in non_agencies:
        if not lead.get("company_name") or not lead.get("careers_url") or lead.get("public_board_only") is True:
            continue
        size, size_source = enquiry_size(
            (lead.get("employee_count"), stored_sizes.get(domain)), lead.get("seed_verified_on"),
            company_name=lead["company_name"], website=lead["website"],
            max_employees=profile.preferences.small_startup_max_employees,
        )
        if size:
            eligible.append((domain, {**lead, "employee_count": size, "size_source": size_source}))
    handled={entry.get('url') for entry in history or [] if entry.get('status') in {'skipped','applied'}
             or entry.get('delivery') in {'sent','sending','uncertain'}}
    soft_entry_domains = {employer_domain(entry["url"]) for entry in history or []
                          if upgrades_ready and entry.get("soft_entry_eligible") is True}
    eligible=[(domain,lead) for domain,lead in eligible if domain in soft_entry_domains or not any(
        f'https://{domain}/#outreach-enquiry'+suffix in handled for suffix in ('','-form'))]
    pitch_contexts = {}
    jd_contacts = {}
    cutoff = datetime.now(timezone.utc) - timedelta(days=10)
    for job in session.scalars(select(JobModel).where(JobModel.status == "open").order_by(JobModel.last_seen_at.desc())):
        domain = employer_domain(job.company.website)
        context = junior_pitch_context(job, job.company, profile)
        if context:
            pitch_contexts[domain] = context
        contact = current_jd_contact(job, job.company.website, cutoff=cutoff)
        if contact and (domain not in jd_contacts or contact["kind"] == "named_personal"
                        and jd_contacts[domain][0]["kind"] != "named_personal"):
            jd_contacts[domain] = (contact, job.job_title)
    # Rotate the bounded research window so newly discovered portfolios do not
    # remain behind the same reviewed employers on every daily run.
    cursor_path = settings.data_dir / "processed/enquiry_research_cursor.json"
    try:
        cursor = int(json.loads(cursor_path.read_text(encoding="utf-8")).get("offset", 0))
    except (OSError, ValueError, AttributeError):
        cursor = 0
    cached_candidates, research_queue = [], []
    now = datetime.now(timezone.utc)
    for domain, lead in eligible:
        company = stored_companies.get(domain)
        checked = company.last_researched_at if company else None
        status = company.research_status if company else None
        ttl = timedelta(days=21 if status in {"found_inbox", "no_inbox"} else 3)
        jd_contact = jd_contacts.get(domain)
        if checked and now - checked.replace(tzinfo=timezone.utc) < ttl:
            if status == "found_inbox" and company.research_contact:
                cached = json.loads(company.research_contact)
                company.company_track = company.company_track or cached.get("company_track") or classify_company_track(
                    f"{lead.get('description') or ''} {cached.get('context') or ''}"
                )
                if cached.get("company_track") != company.company_track:
                    cached["company_track"] = company.company_track
                    company.research_contact = json.dumps(cached)
                if ((not jd_contact and cached.get("contact_kind") != "jd_embedded") or
                    (jd_contact and cached.get("recipient") == jd_contact[0]["email"]
                     and cached.get("source") == jd_contact[0]["source_url"])):
                    cached_candidates.append(cached)
                    continue
            elif not jd_contact:
                continue
        research_queue.append((domain, lead))
    eligible = research_queue
    offset = cursor % len(eligible) if eligible else 0
    cap = max(1, min(100, int(options.get("max_employers", 60))))
    rotated = eligible[offset:] + eligible[:offset]
    priority = [(domain, lead) for domain, lead in rotated if domain in (shadow or {})][:min(6, cap)]
    priority_domains = {domain for domain, _ in priority}
    window = priority + [(domain, lead) for domain, lead in rotated if domain not in priority_domains][:cap-len(priority)]
    cursor_path.parent.mkdir(parents=True, exist_ok=True)
    prober = AtsProber(min(deadline, time.monotonic() + 120)) if settings.career_ops("lead_recovery") else None
    processed=0
    for domain, lead in window:
        if time.monotonic()>=deadline:
            logger.info('Enquiry research time budget reached after %d employers.',processed)
            break
        processed+=1
        name, website, size = (lead[key] for key in ("company_name", "website", "employee_count"))
        careers_url = lead["careers_url"]
        stored = stored_companies.get(domain)
        urls = [careers_url, *lead.get("ats_urls", [])]
        if stored:
            urls.extend(board["source_url"] for board in json.loads(stored.ats_boards or "[]") if board.get("source_url"))
        if lead.get("ats_url"):
            urls.append(lead["ats_url"])
        pages = []
        for contact_url in contact_pages(careers_url, domain):
            fetched = employer_page(contact_url, domain, client)
            if fetched:
                pages.append(fetched)
        page_evidence = [company_page_evidence(page) for _, page in pages]
        for page_url, contact_page in pages:
            urls.extend(urljoin(page_url, node.get("href") or node.get("src"))
                        for node in contact_page.select("a[href], iframe[src]"))
        confirmed_size = None if lead.get("size_source") else size
        model = companies.upsert_company(Company(company_name=name,website=website,employee_count=confirmed_size,
            source_name=lead.get("source_name") or "hosted_careers",source_url=lead["source_url"],careers_url=careers_url,
            seed_verified_on=lead.get("seed_verified_on")))
        directory_summary = lead.get("description") or lead.get("enquiry_interest") or lead.get("industry") or ""
        employer_text = " ".join(" ".join(parts) for parts in page_evidence)
        evidence = f"{directory_summary} {employer_text}"
        if employer_text.strip() or not model.company_track:
            model.company_track = classify_company_track(evidence)
        remember_boards(model, urls, enquiry_employee_count=size)
        if prober and not json.loads(model.ats_boards or "[]"):
            probed = prober.probe(domain, alternate=bool(stored and stored.last_researched_at))
            remember_boards(model, probed, enquiry_employee_count=size)
        current_jobs = board_jobs(urls, name, website, size, client, platforms, board_health)
        if time.monotonic() >= deadline:
            break
        model.last_researched_at = datetime.now(timezone.utc)
        model.research_contact = None
        model.research_status = "no_inbox" if pages else "unreachable"
        if current_jobs is None and domain not in jd_contacts:
            model.research_status = "unreachable"
            continue
        if current_jobs:
            company = companies.upsert_company(Company(
                company_name=name, website=website, employee_count=confirmed_size,
                source_name="hosted_careers", source_url=lead["source_url"],
                careers_url=careers_url, location=lead.get("location"),
            ))
            for job in current_jobs:
                job.company_id = company.id
                observed = jobs.upsert_job(job)
                save_jd_contacts(observed, job, website)
                found = current_jd_contact(observed, website, cutoff=cutoff)
                if found and (domain not in jd_contacts or found["kind"] == "named_personal"
                              and jd_contacts[domain][0]["kind"] != "named_personal"):
                    jd_contacts[domain] = (found, job.job_title)
        pitch_context = pitch_contexts.get(domain)
        for current in current_jobs or ():
            context = junior_pitch_context(current,model,profile)
            if context: pitch_context = context
        jd_contact = jd_contacts.get(domain)
        if not current_jobs and not pitch_context and not jd_contact and any(early_tech_role(node.get_text(" ", strip=True)) for _, contact_page in pages
               for node in contact_page.select("h2, h3, h4, a[href], button")):
            model.research_status = "has_open_role"
            continue
        contact = (jd_contact[0]["email"], jd_contact[0]["source_url"]) if jd_contact else verified_contact(pages, domain, lead.get("hiring_email", "").lower(),
            allow_generic=allow_generic, employee_count=size,
            hn_leads=[h for h in hn_leads if h.get("domain") == domain], trust_hn=options.get("trust_hn_hiring_contacts") is True)
        if not contact:
            continue
        recipient, contact_source = contact
        context = lead.get("enquiry_interest") or next((summary for summary, _ in page_evidence if summary), "")
        context = context or directory_summary or next((visible for _, visible in page_evidence if visible), "")
        context = " ".join(context.split())[:350]
        if pitch_context:
            context = (context + " " + pitch_context)[:850]
        if jd_contact:
            context = (f"{context} The company advertises {jd_contact[1][:150]}. Ask about an internship with the team.")[:850]
        candidate = {
            "domain": domain, "name": name, "source": contact_source, "recipient": recipient,
            "context": context, "company_track": model.company_track,
            "size_source": lead.get("size_source"),
            "contact_kind": "jd_embedded" if jd_contact else "employer_published",
        }
        if technical_research:
            org, technical, alternate = technical_research.inspect(pages, domain)
            if org:
                model.github_org_url = org
            if alternate:
                model.top_technical_contact_json = json.dumps(alternate)
                candidate["technical_contact"] = alternate
            if technical:
                candidate["technical_signal"] = technical
        candidates.append(candidate)
        model.research_status = "found_inbox"
        model.research_contact = json.dumps(candidate)
    if board_health:
        board_health.save(session)
    cursor_path.write_text(json.dumps({"offset": offset + processed}), encoding="utf-8")
    logger.info("Enquiry research checked %d employers and found %d contacts, with %d cached contacts.",
                processed, len(candidates), len(cached_candidates))
    return candidates + cached_candidates


def spreadsheet_enquiry_candidates(session: Session, settings: Settings) -> list[dict]:
    """Use spreadsheet estimates and explicitly reviewed recruiting addresses."""
    path = settings.config_dir / "spreadsheet_enquiries.yaml"
    if not path.is_file():
        return []
    rows = yaml.safe_load(path.read_text(encoding="utf-8")) or []
    companies = {
        employer_domain(website): (size, company_track)
        for website, size, company_track in session.execute(
            select(CompanyModel.website, CompanyModel.employee_count, CompanyModel.company_track)
        )
    }
    sizes_path = settings.config_dir / "company_sizes.yaml"
    reviewed = yaml.safe_load(sizes_path.read_text(encoding="utf-8")) or {} if sizes_path.is_file() else {}
    size_filter = StartupEligibilityFilter(max_employees=199, allow_unknown=False)
    candidates = {}
    for row in rows:
        domain = row.get("domain", "")
        if is_recruitment_agency(row.get("company"), domain):
            logger.info("excluded_agency: skipped spreadsheet employer %s.", domain)
            continue
        recipient = row.get("recipient", "").strip().lower()
        source = row.get("source", "")
        if not domain or not EMAIL.fullmatch(recipient) or recipient.rsplit("@", 1)[1] != domain:
            continue
        if not employer_domain(source) or _is_indirect_company_url(f"https://{domain}"):
            continue
        stored_size, stored_track = companies.get(domain, (None, None))
        sizes = [row.get("employee_count"), stored_size, reviewed.get(domain, {}).get("employee_count")]
        if not sizes[0] or any(size_filter.evaluate(size).status != StartupEligibilityStatus.ELIGIBLE
                               for size in sizes if size):
            continue
        candidates[domain] = {
            "name": row["company"], "domain": domain, "recipient": recipient, "source": source,
            "context": row.get("context") or "",
            "company_track": stored_track or classify_company_track(row.get("context") or ""),
        }
    return list(candidates.values())


def cold_enquiry_cards(candidates: list[dict], profile: CandidateProfile,
                       companies_with_matches: set[str], history: list[dict], *,
                       max_new_drafts=MAX_NEW_DRAFTS, settings=None, deadline=None, draft_stats=None,
                       queue_path=None) -> list[dict]:
    enquiry_options = next((s.options for s in settings.sources if s.name == "enquiry_research"), {}) if settings else {}
    attach_resume = enquiry_options.get("attach_resume_on_first_touch") is True
    saved = {entry["url"]: entry for entry in history}
    blocked_recipients = {
        (entry.get("draft") or {}).get("recipient") for entry in history
        if entry.get("delivery") in {"sent", "sending", "uncertain", "replied"}
    }
    drafts_remaining = max(0, min(15, int(max_new_drafts)))
    use_gemini = bool(configured_key())
    cards = []
    queued_recipients = set()
    waiting = []
    if queue_path:
        candidates = prioritise_drafts(queue_path, candidates, history)
    for lead in candidates:
        name, domain, recipient = (lead[key] for key in ("name", "domain", "recipient"))
        if is_recruitment_agency(name, domain):
            continue
        if not recipient or normalize_name(name) in companies_with_matches or domain in companies_with_matches:
            continue
        identity_url = lead.get("identity_url") or f"https://{domain}/"
        mail_url = f"{identity_url}#outreach-enquiry"
        form_url = f"{mail_url}-form"
        if any(saved.get(url, {}).get("status") in {"skipped", "applied"} for url in (mail_url, form_url)):
            continue
        text = f"Internship enquiry @ {name}"
        entry = saved.get(mail_url, {})
        if (recipient in blocked_recipients or recipient in queued_recipients
                or entry.get("delivery") not in {None, "", "pending"}
                or (entry.get("draft") or {}).get("outreach_mode") in {"micro_audit", "shadow_intern", "technical_question"}):
            continue
        draft = entry.get("draft") or {}
        company_track = lead.get("company_track") or classify_company_track(lead["context"])
        if (draft.get("recipient") != recipient or draft.get("first_touch_version") != FIRST_TOUCH_VERSION
                or (draft.get("company_track") != company_track and not draft.get("user_edited"))):
            if queue_path:
                waiting.append((lead, drafts_remaining > 0))
            if not drafts_remaining:
                continue
            route = OutreachRoute(
                company=name, action="Internship enquiry", title="Software engineering internship enquiry",
                category="software", contact=recipient, url=lead["source"],
            )
            drafts_remaining -= 1
            generated = None
            if use_gemini and (not deadline or time.monotonic() < deadline):
                try:
                    generated = generate_email_draft(route, profile, enquiry_context=lead["context"],
                                                     company_track=company_track, settings=settings, deadline=deadline)
                except DraftFactError:
                    logger.warning("Discarded an unverified Gemini draft. Using verified local facts.")
                except (ValueError, RuntimeError) as exc:
                    logger.warning("Switching to local enquiries for this digest: %s", exc)
                    use_gemini = False
            if generated is None:
                try:
                    generated = local_enquiry(route, profile, company_track, lead["context"])
                except DraftFactError as exc:
                    logger.warning("Skipped an invalid local enquiry: %s", exc)
                    continue
            if draft_stats is not None and generated.model:
                draft_stats[generated.model] += 1
            draft = {"recipient": recipient, "subject": generated.subject, "body": generated.body}
        cards.append({"job_url": mail_url, "text": text, "draft": {
            **draft, "source_url": lead["source"], "first_touch_version": FIRST_TOUCH_VERSION,
            "attach_resume": attach_resume and not lead.get("identity_url"), "company_track": company_track,
        }})
        queued_recipients.add(recipient)
    if queue_path and waiting:
        save_pending(queue_path, waiting)
    return cards


def preview_outreach_streams(session: Session, settings: Settings, routes, *, draft_examples=False) -> str:
    options = settings.outreach_upgrades
    if not options.get("enabled") and not draft_examples:
        return ""
    profile_path = settings.config_dir / "candidate_profile.yaml"
    profile = CandidateProfile.load(profile_path if profile_path.is_file() else None)
    job_ids = {route.job_id for route in routes if route.job_id}
    companies = session.scalars(select(CompanyModel).join(JobModel).where(JobModel.id.in_(job_ids)))
    matches = {value for company in companies for value in (company.normalized_name, employer_domain(company.website))}
    leads = {lead["domain"]: lead for lead in spreadsheet_enquiry_candidates(session, settings)}
    for (cached,) in session.execute(select(CompanyModel.research_contact).where(CompanyModel.research_contact.is_not(None))):
        try:
            lead = json.loads(cached)
            leads.setdefault(lead["domain"], lead)
        except (ValueError, KeyError, TypeError):
            continue
    candidates = [lead for lead in leads.values()
                  if lead.get("recipient") and lead["domain"] not in matches and normalize_name(lead["name"]) not in matches
                  and not is_recruitment_agency(lead["name"], lead["domain"])]
    standard = [{"job_url": f"https://{lead['domain']}/#outreach-enquiry",
                 "draft": {"recipient": lead["recipient"]}} for lead in candidates[:MAX_NEW_DRAFTS]]
    upgrades = upgrade_cards(session, settings, profile, candidates, matches, [], standard, preview=True)
    lines = [f"Job applications: {len(job_ids)}", f"Standard enquiries from saved contacts: {len(standard)}",
             f"High-reply draft candidates from stored evidence: {len(upgrades)}",
             *(card["text"] for card in upgrades),
             "Preview only. Gmail thread history, recipient approvals, and live research are checked at delivery."]
    if draft_examples:
        if not configured_key():
            lines.append("Using local enquiry examples without Gemini.")
        examples = cold_enquiry_cards(candidates, profile, matches, [], max_new_drafts=3,
                                      settings=settings, deadline=time.monotonic() + 90)
        lines.append(f"Validated enquiry draft examples: {len(examples)}")
        for card in examples:
            draft = card["draft"]
            attachment = "Configured resume PDF" if draft["attach_resume"] else "None (plain-text first touch)"
            lines.extend(("", card["text"], f"Subject: {draft['subject']}", f"Attachment: {attachment}",
                          f"Words: {len(draft['body'].split())}", draft["body"]))
    return "\n".join(lines)


def hosted_request(endpoint: str, secret: str, run_id: str, cards: list[dict], *, summary=None, outreach_policy=None) -> dict:
    batch = {"timestamp": int(time.time()), "run_id": run_id, "cards": cards}
    if summary is not None:
        batch["summary"] = summary[:3500]
    if outreach_policy is not None:
        batch["outreach_policy"] = outreach_policy
    payload = json.dumps(batch, ensure_ascii=True)
    signature = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    try:
        response = httpx.post(
            endpoint, json={"payload": payload, "signature": signature}, follow_redirects=True, timeout=100.0,
        )
        response.raise_for_status()
        result = response.json()
    except (httpx.HTTPError, ValueError):
        raise RuntimeError("Hosted delivery could not be confirmed. Check Apps Script Executions.") from None
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise RuntimeError("Apps Script rejected or did not finish the request. Check Apps Script Executions.")
    return result


def publish_hosted_shortlist(session: Session, settings: Settings, *, enquiries_only: bool = False,
                             discovery_failed=False, deadline=None) -> int:
    endpoint = os.getenv("OUTREACH_WEB_APP_URL", "").strip()
    secret = os.getenv("OUTREACH_SYNC_SECRET", "").strip()
    run_id = os.getenv("OUTREACH_DELIVERY_SLOT") or os.getenv("GITHUB_RUN_ID") or f"local-{time.time_ns()}"
    if not os.getenv('OUTREACH_DELIVERY_SLOT') and os.getenv('INVOCATION_ID') and not os.getenv('GITHUB_RUN_ID'):
        from startup_agent.delivery_slots import oracle_delivery_slot
        run_id=oracle_delivery_slot()
    if not re.fullmatch(r"https://script\.google\.com/macros/s/[\w-]+/exec", endpoint) or len(secret) < 32:
        raise ValueError("Set OUTREACH_WEB_APP_URL and an OUTREACH_SYNC_SECRET of at least 32 characters.")
    if discovery_failed:
        notify_gemini_access()
        summary = "Discovery failed: all sources failed.\n" + format_heartbeat(source_funnel(session, settings))
        hosted_request(endpoint, secret, run_id, [], summary=summary)
        return 0

    profile = CandidateProfile.load(settings.config_dir / "candidate_profile.yaml")
    history_response = hosted_request(endpoint, secret, "enquiry-history", [])
    history = history_response["entries"]
    upgrades_ready = history_response.get("outreach_upgrades_ready") is True
    first_touch_ready = history_response.get("first_touch_version") == FIRST_TOUCH_VERSION
    stretch_ready = history_response.get("stretch_backfill_ready") is True
    shadow_options = settings.outreach_upgrades.get("shadow_intern_from_senior_jd", {})
    shadow = (
        shadow_intern_signals(session, profile, shadow_options, settings=settings)
        if upgrades_ready and settings.outreach_upgrades.get("enabled") and shadow_options.get("enabled")
        else {}
    )
    # Contact research precedes ranking, liveness checks and draft generation.
    candidates = enquiry_candidates(session, settings, profile, history=history, upgrades_ready=upgrades_ready,
                                    deadline=deadline - 260 if deadline else None, shadow=shadow)
    if not any(source.name == "enquiry_research" and not source.enabled for source in settings.sources):
        spreadsheet = spreadsheet_enquiry_candidates(session, settings)
        spreadsheet_domains = {lead["domain"] for lead in spreadsheet}
        candidates = spreadsheet + [lead for lead in candidates if lead["domain"] not in spreadsheet_domains]
    routes = [
        route for route in build_outreach_routes(
            session, settings, internship_review=True, check_liveness=not enquiries_only, collect_stretch=stretch_ready,
        ) if route.job_id is not None and route.url
    ]
    founder_routes = [route for route in routes if route.source_label == "Founder hiring post" and route.contact]
    if founder_routes and not any(source.name == "enquiry_research" and not source.enabled for source in settings.sources):
        founder_jobs = {job.id: job for job in session.scalars(select(JobModel).where(
            JobModel.id.in_([route.job_id for route in founder_routes]),
        ))}
        founder_leads = [
            {"name": route.company, "domain": route.contact.rsplit("@", 1)[1],
             "recipient": route.contact, "source": route.url,
             "identity_url": founder_jobs[route.job_id].normalized_job_url + "/",
             "context": founder_jobs[route.job_id].description or route.title}
            for route in founder_routes if EMAIL.fullmatch(route.contact)
        ]
        candidates = founder_leads + candidates
    job_urls = {}
    aliases = {}
    for job_id, url, key in session.execute(select(
        JobModel.id, JobModel.normalized_job_url, JobModel.canonical_job_key,
    )):
        job_urls[job_id] = (url, key)
        if key:
            aliases.setdefault(key, []).append(url)
    if settings.career_ops("simhash_repost_detection"):
        for job_id, identity in session.execute(select(JobRelistModel.job_id, JobRelistModel.identity)
                                               .order_by(JobRelistModel.observed_at.desc())):
            _, key = job_urls[job_id]
            if key:
                aliases.setdefault(key, []).append(identity)
    route_cards = [
        {"job_url": url, "text": format_digest([route]).split("\n\n", 1)[1],
         **({"stretch": True} if route.stretch else {}),
         **({"review_only": True} if route.review_note or route.action == "Confirm location" else {}),
         **({"canonical_job_key": key,
             "alias_urls": [alias for alias in dict.fromkeys(aliases[key]) if alias != url][:5]} if key else {})}
        for route in routes
        for url, key in (job_urls[route.job_id],)
    ]
    cards = [card for card in route_cards if not card.get("review_only") and not card.get("stretch")]
    review_cards = [card for card in route_cards if card.get("review_only")]
    stretch_cards = [card for card in route_cards if card.get("stretch")]
    matching_companies = set()
    for company in session.scalars(select(CompanyModel).join(JobModel).where(
        JobModel.id.in_([route.job_id for route in routes if not route.review_note and not route.stretch
                         and route.source_label != "Founder hiring post"
                         and route.action != "Confirm location"]),
    )):
        matching_companies.update((company.normalized_name, employer_domain(company.website)))
    enquiry_options=next((s.options for s in settings.sources if s.name=='enquiry_research'),{})
    draft_stats = Counter()
    upgrades = upgrade_cards(session, settings, profile, candidates, matching_companies, history, [],
                             deadline=deadline - 230 if deadline else None, shadow=shadow,
                             first_touch_ready=first_touch_ready, draft_stats=draft_stats) if upgrades_ready else []
    upgrade_recipients = {card["draft"]["recipient"] for card in upgrades}
    upgrade_companies = {employer_domain(card["job_url"]) for card in upgrades}
    candidates = [lead for lead in candidates
                  if lead.get("recipient") not in upgrade_recipients and lead["domain"] not in upgrade_companies]
    enquiries = cold_enquiry_cards(candidates, profile, matching_companies, history,
                                 max_new_drafts=enquiry_options.get('max_new_drafts',12), settings=settings,
                                 deadline=deadline - 155 if deadline else None,
                                 queue_path=settings.data_dir / "processed/pending_enquiries.db",
                                 draft_stats=draft_stats) if first_touch_ready else []
    if not first_touch_ready:
        logger.warning("First-touch email review is paused until the Apps Script update is deployed.")
    # Leave room in the 30-card Telegram delivery limit for enquiries.
    cards = (enquiries if enquiries_only else [
        *cards[:15], *enquiries[:12], *cards[15:73], *stretch_cards, *review_cards, *enquiries[12:],
    ])[:100]
    cards = [*cards[:100-len(upgrades)], *upgrades]
    if not enquiries_only:
        add_interest_notes(cards, routes, job_urls, session, profile, deadline)
    notify_gemini_access()
    if upgrades_ready:
        logger.info("Prepared %d high-reply outreach review cards.", len(upgrades))
    logger.info("Prepared %d email enquiry card(s) for hosted review.", len(enquiries))
    logger.info("Prepared %d ranked application routes and %d total hosted cards.", len(routes), len(cards))
    logger.info("Prepared %d internship review cards with wider company-size criteria.", len(review_cards))
    logger.info("Prepared %d stretch internship-pitch candidates.", len(stretch_cards))
    funnel = source_funnel(session, settings, routes=routes)
    summary = format_funnel(funnel)
    logger.info("%s", summary)
    kwargs = {"outreach_policy": followup_policy(settings.outreach_upgrades)} if upgrades_ready else {}
    lead_counts = f"Prepared {len(routes)} job routes, {len(enquiries)} standard enquiries and {len(upgrades)} technical drafts.\n"
    if draft_stats:
        model_summary = "Draft sources: " + ", ".join(f"{name} ({count})" for name, count in draft_stats.items())
        logger.info("%s", model_summary)
        lead_counts += model_summary + "\n"
    if not first_touch_ready:
        lead_counts += "First-touch email review paused pending Apps Script deployment.\n"
    result = hosted_request(endpoint, secret, run_id, cards, summary=lead_counts + format_heartbeat(funnel), **kwargs)
    if type(result.get("sent")) is not int:
        raise RuntimeError("Apps Script did not confirm the Telegram delivery count.")
    logger.info("Hosted review accepted %d cards and delivered %d after saved-action checks.", len(cards), result["sent"])
    return result["sent"]
