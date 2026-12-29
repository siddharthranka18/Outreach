"""Discovery pipeline orchestration for multi-source extraction and persistence."""

from dataclasses import dataclass, field
import logging
import os
import time
import json
from collections import Counter
from datetime import datetime,timezone
import yaml
from typing import Dict, List, Optional, Tuple, Type
from sqlalchemy.orm import Session
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from startup_agent.database.models import CompanyModel

from startup_agent.config.settings import Settings
from startup_agent.database.engine import create_db_engine
from startup_agent.database.repositories import CompanyRepository, JobRepository
from startup_agent.database.repositories import _is_indirect_company_url
from startup_agent.database.session import create_session_factory, session_scope
from startup_agent.discovery.base import BaseDiscoverySource, DiscoveryResult
from startup_agent.discovery.portfolio import PortfolioDiscoverySource
from startup_agent.discovery.hn_hiring import HnHiringDiscoverySource
from startup_agent.discovery.remote_feeds import FEEDS, RemoteFeedDiscoverySource
from startup_agent.discovery.andhra_startup_map import AndhraStartupMapDiscoverySource
from startup_agent.discovery.ats_registry_seed import seed_weekly_registry
from startup_agent.discovery.direct_ats import DirectAtsDiscoverySource, extract_ats_target
from startup_agent.discovery.hasjob import HasjobDiscoverySource
from startup_agent.discovery.himalayas import HimalayasDiscoverySource
from startup_agent.discovery.remotive import RemotiveDiscoverySource
from startup_agent.discovery.jd_contacts import save_jd_contacts
from startup_agent.discovery.venomics import VenomicsDiscoverySource
from startup_agent.discovery.reviewed_careers import ReviewedCareersDiscoverySource
from startup_agent.discovery.freehire import FreehireDiscoverySource, verify_freehire_jobs
from startup_agent.discovery.curated_boards import CuratedStartupDiscoverySource, curated_targets
from startup_agent.discovery.top_startups import TopStartupsDiscoverySource
from startup_agent.discovery.wellfound import WellfoundDiscoverySource
from startup_agent.discovery.y_combinator import YCombinatorDiscoverySource
from startup_agent.models.company import Company
from startup_agent.models.job import Job
from startup_agent.matching.profile import CandidatePreferences, CandidateProfile
from startup_agent.utils.normalizers import normalize_name, normalize_website
from startup_agent.matching.startup_filter import (
    StartupEligibilityFilter,
    StartupEligibilityStatus,
)
from startup_agent.utils.http_client import HttpClient
from startup_agent.funnel import funnel_source
from startup_agent.discovery.board_tracking import BoardHealth, remember_boards, stored_targets, sweep_stale
from startup_agent.discovery.community_feeds import CommunityFeedSource, GithubBoardLeadSource
from startup_agent.discovery.india_boards import IndiaBoardSource
from startup_agent.discovery.structured_jobs import StructuredBoardSource
from startup_agent.discovery.funding_feeds import FundingFeedSource
from startup_agent.discovery.gemini_web_search import GeminiWebSearchSource
from startup_agent.discovery.google_alerts import GoogleAlertsSource
from startup_agent.discovery.hiringcafe_mcp import HiringCafeMcpSource
from startup_agent.discovery.job_opportunities import JobOpportunitiesSource
from startup_agent.discovery.jobspresso_rss import JobspressoRssSource

logger = logging.getLogger("startup_agent.discovery.pipeline")

# Registry of supported discovery adapter implementations
SOURCE_ADAPTER_REGISTRY: Dict[str, Type[BaseDiscoverySource]] = {
    "andhra_startup_map": AndhraStartupMapDiscoverySource,
    "hasjob": HasjobDiscoverySource,
    "himalayas": HimalayasDiscoverySource,
    "remotive": RemotiveDiscoverySource,
    "venomics_careers": VenomicsDiscoverySource,
    "reviewed_careers": ReviewedCareersDiscoverySource,
    "y_combinator": YCombinatorDiscoverySource,
    "top_startups": TopStartupsDiscoverySource,
    "wellfound_india": WellfoundDiscoverySource,
    "company_career_sites": DirectAtsDiscoverySource,
    "direct_ats": DirectAtsDiscoverySource,
}


@dataclass
class DiscoverySummary:
    """Summary metrics of a completed discovery pipeline execution."""

    sources_attempted: int = 0
    sources_successful: int = 0
    sources_failed: List[Tuple[str, str]] = field(default_factory=list)
    companies_discovered: int = 0
    companies_inserted: int = 0
    companies_updated: int = 0
    jobs_discovered: int = 0
    jobs_inserted: int = 0
    jobs_updated: int = 0
    ats_boards_expanded: int = 0
    ats_jobs_enriched: int = 0
    ats_boards_paused: int = 0
    duration_seconds: float = 0.0

    @property
    def has_failures(self) -> bool:
        """Check if any attempted source produced an error."""
        return len(self.sources_failed) > 0

    @property
    def all_failed(self) -> bool:
        """Check if every attempted source failed."""
        return self.sources_attempted > 0 and self.sources_successful == 0


class DiscoveryPipeline:
    """Orchestrates source adapter discovery, normalization, and relational upsert."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        session: Optional[Session] = None,
        custom_adapters: Optional[List[BaseDiscoverySource]] = None,
        ats_http_client: Optional[HttpClient] = None,
        auto_expand_ats: bool = True,
        max_startup_employees: Optional[int] = None,
    ) -> None:
        self.settings = settings or Settings.load()
        self.session = session
        self.custom_adapters = custom_adapters
        self.ats_http_client = ats_http_client
        self.successful_polls = []
        self.board_health = None
        self.ats_deadline = time.monotonic()+600
        flags = {s.name.removeprefix("ats_"): s.enabled for s in self.settings.sources if s.type == "ats_platform"}
        self.ats_platforms = {"greenhouse", "ashby", "lever", "recruitee"} | {name for name, enabled in flags.items() if enabled}
        if not self.settings.career_ops_upgrades.get("enabled"):
            self.ats_platforms.discard("workday")
        if not flags:  # Preserve programmatic configurations predating platform flags.
            self.ats_platforms |= {"workable", "breezy", "teamtailor", "bamboohr"}
        self.auto_expand_ats = auto_expand_ats
        evidence_path = self.settings.config_dir / "company_sizes.yaml"
        self.size_evidence = (
            yaml.safe_load(evidence_path.read_text(encoding="utf-8")) or {}
            if evidence_path.exists() else {}
        )
        if max_startup_employees is None:
            profile_path = self.settings.config_dir / "candidate_profile.yaml"
            max_startup_employees = (
                CandidateProfile.load(profile_path).preferences.small_startup_max_employees
                if profile_path.is_file() else CandidatePreferences.small_startup_max_employees
            )
        self.startup_filter = StartupEligibilityFilter(
            max_employees=max_startup_employees,
            allow_unknown=False,
        )
        self.curated_domains = {domain for domain, item in self.size_evidence.items()
                                if item.get("public_board_only") is True}
        self.curated_board_keys = {(target["platform"], target["board_token"])
                                   for target in curated_targets(self.size_evidence)}

    def _resolve_adapters(self) -> List[BaseDiscoverySource]:
        """Resolve enabled source adapter instances based on configuration."""
        if self.custom_adapters is not None:
            return self.custom_adapters

        adapters: List[BaseDiscoverySource] = []
        employers = self._known_employers()
        for src in self.settings.sources:
            if src.type in {"ats_platform", "enquiry_options"}:
                continue
            if not src.enabled:
                continue
            adapter_cls = SOURCE_ADAPTER_REGISTRY.get(src.name)
            if src.type == "vc_portfolio":
                adapters.append(PortfolioDiscoverySource(src.name, src.url, src.options))
            elif src.name=='job_opportunities':
                adapters.append(JobOpportunitiesSource(employers))
            elif src.type == "community_feed":
                adapters.append(CommunityFeedSource(src.name,src.url,employers))
            elif src.type == "github_board_leads":
                adapters.append(GithubBoardLeadSource(src.name, src.url, employers))
            elif src.type == "india_board":
                adapters.append(IndiaBoardSource(src.name,src.url,employers,src.options))
            elif src.type == "structured_board":
                adapters.append(StructuredBoardSource(src.name,src.url,employers,src.options))
            elif src.type == "funding_feed":
                adapters.append(FundingFeedSource(src.name,src.url,employers,src.options))
            elif src.name == "yc_seed":
                adapters.append(YCombinatorDiscoverySource(name=src.name, max_companies=100,
                    max_employees=min(200, self.startup_filter.max_employees),
                    include_jobs=False,include_non_hiring=True,max_pages=8,batches=src.options.get('batches'),
                    target_region_groups=[['India'],['Fully Remote']],
                    seed_state_path=self.settings.data_dir/'processed/yc_seed_checked_at.txt'))
            elif src.name in FEEDS:
                adapters.append(RemoteFeedDiscoverySource(employers, src.name))
            elif src.name == "hiringcafe_mcp":
                adapters.append(HiringCafeMcpSource(employers, name=src.name, url=src.url, options=src.options))
            elif src.name == "jobspresso_rss":
                adapters.append(JobspressoRssSource(employers, name=src.name, url=src.url, options=src.options))
            elif src.name == "freehire":
                adapters.append(FreehireDiscoverySource(employers,
                    self.settings.data_dir / "processed/freehire_facets.json", src.options,
                    known_boards=self._stored_ats_targets()))
            elif src.name == "curated_startup_boards":
                adapters.append(CuratedStartupDiscoverySource(self.size_evidence,
                    self.settings.data_dir / "processed/curated_board_cooldowns.json"))
            elif src.name == "hn_hiring":
                adapters.append(HnHiringDiscoverySource(employers, leads_path=self.settings.data_dir / "processed/hn_contact_leads.json"))
            elif adapter_cls in (HimalayasDiscoverySource, RemotiveDiscoverySource):
                reviewed = [(domain, e) for domain, e in self.size_evidence.items()
                            if self.startup_filter.evaluate(e.get("employee_count")).status == StartupEligibilityStatus.ELIGIBLE]
                by_name = {name: (domain, e) for name, (domain, e) in employers.items()
                           if self.startup_filter.evaluate(e.get("employee_count")).status == StartupEligibilityStatus.ELIGIBLE}
                if adapter_cls is HimalayasDiscoverySource:
                    by_slug = {evidence["himalayas_slug"]: (domain, evidence)
                               for domain, evidence in reviewed if evidence.get("himalayas_slug")}
                    adapters.append(HimalayasDiscoverySource(by_slug, name=src.name, employers_by_name=by_name))
                else:
                    adapters.append(RemotiveDiscoverySource(by_name, name=src.name))
            elif adapter_cls is DirectAtsDiscoverySource:
                targets = [target for target in self._stored_ats_targets()
                           if (target["platform"], target["board_token"]) not in self.curated_board_keys
                           and normalize_website(target["website"]).split("/", 1)[0] not in self.curated_domains]
                for domain, evidence in self.size_evidence.items():
                    if domain in self.curated_domains:
                        continue
                    board_url = evidence.get("ats_url")
                    company_name = evidence.get("company_name")
                    size = evidence.get("employee_count")
                    if not board_url or not company_name:
                        continue
                    if self.startup_filter.evaluate(size).status != StartupEligibilityStatus.ELIGIBLE:
                        continue
                    target = extract_ats_target(board_url, company_name, f"https://{domain}", size)
                    if target:
                        target["source_url"] = board_url
                        targets.append(target)
                targets = list({(t["platform"],t["board_token"]):t for t in targets}.values())
                cursor_path=self.settings.data_dir/'processed/ats_poll_cursor.txt'
                try:cursor=int(cursor_path.read_text())
                except (OSError,ValueError):cursor=0
                if targets:
                    offset=cursor % len(targets)
                    targets=(targets[offset:]+targets[:offset])[:80]
                client=self.ats_http_client or HttpClient(public_only=True,timeout=10,max_retries=1)
                client.deadline=self.ats_deadline
                adapters.append(DirectAtsDiscoverySource(
                    name=src.name, targets=targets, http_client=client,
                    platforms=self.ats_platforms,
                ))
                adapters[-1].cursor_path=cursor_path
                adapters[-1].cursor_offset=cursor
            elif adapter_cls:
                adapters.append(adapter_cls(name=src.name, enabled=True))
            else:
                logger.warning("No registered discovery adapter for source: '%s'", src.name)
        max_age = int(self.settings.zero_key_options("post_expiry").get("max_post_age_days", 10))
        alerts = self.settings.zero_key_options("google_alerts")
        if alerts:
            feeds = list(alerts.get("feeds") or [])
            local_feeds = self.settings.data_dir / "processed/google_alerts_feeds.json"
            if local_feeds.is_file():
                try:
                    local_payload = json.loads(local_feeds.read_text(encoding="utf-8"))
                    if isinstance(local_payload, list):
                        feeds.extend(local_payload)
                    else:
                        logger.warning("Local Google Alerts feed list must be a JSON array; ignoring.")
                except (OSError, ValueError, TypeError):
                    logger.warning("Could not read the local Google Alerts feed list.")
            else:
                logger.info("Local Google Alerts feed list not found at %s; skipping local feeds.", local_feeds)
            feeds = [feed for feed in feeds if isinstance(feed, str)]
            if feeds:
                adapters.append(GoogleAlertsSource(feeds, employers, max_age, alerts.get("max_items_per_feed", 25)))
            else:
                logger.info("No Google Alerts RSS feed URLs configured; skipping google_alerts source.")
        search = self.settings.zero_key_options("gemini_web_search")
        from startup_agent.gemini_access import configured_key
        if search and (key := configured_key()):
            adapters.append(GeminiWebSearchSource(search, employers, max_age,
                            self.settings.data_dir / "processed/web_search_cursor.json", key))
        # Seed identities first, then cheap feeds. Per-company YC job pages must
        # not consume the whole run before the newer feeds get a turn.
        def priority(adapter):
            if isinstance(adapter,PortfolioDiscoverySource):return 0
            if isinstance(adapter,YCombinatorDiscoverySource):
                return 2 if adapter.include_jobs else 0
            return 3 if isinstance(adapter,DirectAtsDiscoverySource) and not isinstance(adapter,CuratedStartupDiscoverySource) else 1
        return sorted(adapters,key=priority)

    def _stored_ats_targets(self):
        def collect(session):
            targets = {(item["platform"], item["board_token"]): item
                       for item in stored_targets(session, self.ats_platforms)}
            if self.settings.career_ops_upgrades.get("enabled"):
                from startup_agent.discovery.career_ops_importer import registry_targets

                for target in registry_targets(session, self.size_evidence, self.ats_platforms):
                    targets.setdefault((target["platform"], target["board_token"]), target)
            return list(targets.values())

        if self.session is not None:
            return collect(self.session)
        factory = create_session_factory(create_db_engine(self.settings.database_url))
        with factory() as session:
            return collect(session)

    def _known_employers(self):
        """Reuse persisted portfolio evidence on later runs without auto-editing reviewed YAML."""
        employers = {}
        def collect(session):
            for company in session.scalars(select(CompanyModel)):
                if _is_indirect_company_url(company.website):continue
                domain = normalize_website(company.website).split("/", 1)[0]
                if company.employee_count and company.source_url:
                    employers[company.normalized_name] = (domain, {
                        "employee_count": company.employee_count, "source_url": company.source_url,
                        "careers_url": company.careers_url,
                    })
        try:
            if self.session is not None:
                collect(self.session)
            else:
                factory = create_session_factory(create_db_engine(self.settings.database_url))
                with factory() as session:
                    collect(session)
        except SQLAlchemyError:
            logger.warning("Stored employer evidence unavailable; using reviewed configuration.")
        employers.update({normalize_name(e["company_name"]): (domain, e)
                          for domain, e in self.size_evidence.items()
                          if e.get("company_name") and e.get("employee_count")})
        return employers

    def run(self, *, deadline: float | None = None) -> DiscoverySummary:
        """Execute the discovery pipeline across all resolved sources."""
        start_time = time.time()
        summary = DiscoverySummary()
        self.successful_polls.clear()
        health_options = self.settings.career_ops("dead_board_health")
        if health_options:
            if self.session is not None:
                self.board_health = BoardHealth(self.session, health_options)
            else:
                factory = create_session_factory(create_db_engine(self.settings.database_url))
                with factory() as lookup_session:
                    self.board_health = BoardHealth(lookup_session, health_options)
        self._backfill_reviewed_sizes()
        if self.custom_adapters is None and self.settings.career_ops("weekly_ats_registry"):
            if self.session is not None:
                seed_weekly_registry(self.session, self.size_evidence)
            else:
                engine = create_db_engine(self.settings.database_url)
                with session_scope(create_session_factory(engine)) as registry_session:
                    seed_weekly_registry(registry_session, self.size_evidence)
        adapters = self._resolve_adapters()

        if not adapters:
            logger.warning("No enabled discovery adapters configured.")
            return summary

        collected_companies: List[Company] = []
        collected_jobs: List[Job] = []
        source_counts = {}

        # 1. Source Discovery Phase with Source-Level Isolation
        discovery_deadline = min(deadline or float("inf"), time.monotonic() + 900)
        for adapter in adapters:
            summary.sources_attempted += 1
            logger.info("Starting discovery for source: '%s'...", adapter.name)
            source_counts[adapter.name] = {"fetched": 0, "rejections": {}, "error": ""}
            if time.monotonic()>=discovery_deadline:
                source_counts[adapter.name]['error']='Discovery time budget reached'
                summary.sources_failed.append((adapter.name,'Discovery time budget reached'))
                continue
            if isinstance(getattr(adapter,'http_client',None),HttpClient):
                source_seconds=120 if isinstance(adapter,PortfolioDiscoverySource) else 240 if isinstance(adapter,YCombinatorDiscoverySource) else 600
                if adapter.name in {"vc_nexus", "vc_accel", "vc_blume", "funding_entrackr", "simplify_new_grad", "zapply_internships", "jobspresso_rss"}:
                    source_seconds = 35
                elif adapter.name == "hiringcafe_mcp":
                    source_seconds = 90
                adapter.http_client.deadline=min(discovery_deadline,time.monotonic()+source_seconds)
            if isinstance(adapter, GoogleAlertsSource):
                adapter.http_client.deadline = min(discovery_deadline, time.monotonic() + 32)
            if isinstance(adapter, GeminiWebSearchSource):
                adapter.deadline = discovery_deadline
            if isinstance(adapter, DirectAtsDiscoverySource):
                adapter.board_health = self.board_health
            try:
                raw_result = adapter.discover()
                self.successful_polls.extend(getattr(adapter, "successful_polls", []))
                if isinstance(raw_result, DiscoveryResult):
                    discovered_cos = raw_result.companies
                    discovered_jbs = raw_result.jobs
                elif isinstance(raw_result, list):
                    discovered_cos = raw_result
                    discovered_jbs = []
                else:
                    discovered_cos = []
                    discovered_jbs = []

                collected_companies.extend(discovered_cos)
                collected_jobs.extend(discovered_jbs)
                # Reuse evidence learned earlier in this same run, without a YAML edit.
                for company in discovered_cos:
                    if self.startup_filter.evaluate(company.employee_count).status == StartupEligibilityStatus.ELIGIBLE:
                        evidence = {"employee_count":company.employee_count, "source_url":company.source_url,
                                    "careers_url":company.careers_url}
                        for next_adapter in adapters:
                            mapping = getattr(next_adapter, "employers_by_name", None)
                            if mapping is None:
                                mapping = getattr(next_adapter,'employers',None)
                            if isinstance(mapping, dict):
                                mapping[company.normalized_name] = (company.normalized_website.split('/')[0], evidence)
                fetched = getattr(adapter, "fetched_count", len(discovered_jbs))
                parsed = getattr(adapter, "parsed_count", fetched)
                deduped = getattr(adapter, "deduped_count", 0)
                kept = getattr(adapter, "kept_count", len(discovered_jbs))
                source_counts[adapter.name] = {
                    "fetched": fetched,
                    "parsed": parsed,
                    "deduped": deduped,
                    "kept": kept,
                    "rejections": dict(getattr(adapter, "rejections", {})),
                    "error": getattr(adapter, "partial_error", ""),
                }
                summary.sources_successful += 1
                logger.info(
                    "Source '%s' completed: fetched=%d parsed=%d deduped=%d kept=%d (%d companies, %d jobs).",
                    adapter.name,
                    fetched,
                    parsed,
                    deduped,
                    kept,
                    len(discovered_cos),
                    len(discovered_jbs),
                )
            except Exception as exc:
                logger.warning("Source '%s' failed (%s); continuing with other sources.", adapter.name, type(exc).__name__)
                summary.sources_failed.append((adapter.name, str(exc)))
                source_counts[adapter.name]["error"] = type(exc).__name__
                if isinstance(adapter, (GoogleAlertsSource, GeminiWebSearchSource)):
                    source_counts[adapter.name].update(
                        error=adapter.partial_error or type(exc).__name__, rejections=dict(adapter.rejections),
                        fetched=adapter.fetched_count,
                    )

        summary.companies_discovered = len(collected_companies)
        summary.jobs_discovered = len(collected_jobs)

        # 2. Expand public ATS boards exposed by confirmed small-startup job URLs.
        self._hydrate_known_company_sizes(collected_companies)
        if self.auto_expand_ats and time.monotonic() < discovery_deadline:
            ats_result, board_count = self._expand_discovered_ats_boards(
                collected_companies, collected_jobs, discovery_deadline
            )
            if board_count:
                collected_companies.extend(ats_result.companies)
                collected_jobs.extend(ats_result.jobs)
                summary.ats_boards_expanded = board_count
                summary.ats_jobs_enriched = len(ats_result.jobs)
                summary.companies_discovered = len(collected_companies)
                summary.jobs_discovered = len(collected_jobs)

        # 3. Persistence Phase within Transactional Scope
        if self.session is not None:
            self._persist_entities(self.session, collected_companies, collected_jobs, summary)
        else:
            engine = create_db_engine(self.settings.database_url)
            session_factory = create_session_factory(engine)
            with session_scope(session_factory) as session:
                self._persist_entities(session, collected_companies, collected_jobs, summary)

        summary.duration_seconds = round(time.time() - start_time, 2)
        for adapter in adapters:
            if getattr(adapter,'seed_completed',False):
                adapter.seed_state_path.parent.mkdir(parents=True,exist_ok=True)
                adapter.seed_state_path.write_text(datetime.now(timezone.utc).isoformat())
            if getattr(adapter,'cursor_path',None) and getattr(adapter,'attempted_boards',0):
                adapter.cursor_path.parent.mkdir(parents=True,exist_ok=True)
                adapter.cursor_path.write_text(str(adapter.cursor_offset+adapter.attempted_boards))
        self.settings.data_dir.joinpath("processed").mkdir(parents=True, exist_ok=True)
        adapter_names = set(source_counts)
        for name, count in Counter(job.source_name for job in collected_jobs).items():
            label = funnel_source(name)
            if label not in source_counts:
                source_counts[label] = {"fetched": 0, "rejections": {}, "error": ""}
            if (label.startswith("ats_") or label == "founder_post") and label not in adapter_names:
                source_counts[label]["fetched"] += count
        for source in self.settings.sources:
            if source.type == "ats_platform" and source.enabled:
                source_counts.setdefault(source.name, {"fetched": 0, "rejections": {}, "error": ""})
        self.settings.data_dir.joinpath("processed/source_counts.json").write_text(
            json.dumps(source_counts), encoding="utf-8",
        )
        logger.info(
            "Discovery pipeline completed in %.2fs: %d companies (+%d, ~%d), %d jobs (+%d, ~%d).",
            summary.duration_seconds,
            summary.companies_discovered,
            summary.companies_inserted,
            summary.companies_updated,
            summary.jobs_discovered,
            summary.jobs_inserted,
            summary.jobs_updated,
        )
        return summary

    def _backfill_reviewed_sizes(self):
        """Reviewed domain evidence also applies to old records not rediscovered today."""
        def apply(session):
            updated=0
            for company in session.scalars(select(CompanyModel)):
                if _is_indirect_company_url(company.website):continue
                domain=company.normalized_website.split('/',1)[0]
                evidence=self.size_evidence.get(domain,{})
                if evidence.get('employee_count') and company.employee_count!=evidence['employee_count']:
                    if (self.startup_filter.evaluate(company.employee_count).status == StartupEligibilityStatus.INELIGIBLE
                            and self.startup_filter.evaluate(evidence['employee_count']).status != StartupEligibilityStatus.INELIGIBLE):
                        continue
                    company.employee_count=evidence['employee_count']
                    updated+=1
            session.flush()
            logger.info('Applied reviewed size evidence to %d stored companies.',updated)
        if self.session is not None:
            apply(self.session)
        else:
            factory=create_session_factory(create_db_engine(self.settings.database_url))
            with session_scope(factory) as session:apply(session)

    def _hydrate_known_company_sizes(self, companies: List[Company]) -> None:
        """Reuse a size verified by an earlier source before ATS expansion."""
        unknown_companies = [
            company for company in companies
            if not company.employee_count or company.normalized_website.split("/", 1)[0] in self.size_evidence
        ]
        if not unknown_companies:
            return

        def hydrate(session: Session) -> None:
            repository = CompanyRepository(session)
            sizes_by_domain = {}
            for website, count in session.execute(
                select(CompanyModel.normalized_website, CompanyModel.employee_count)
                .where(CompanyModel.employee_count.is_not(None)).order_by(CompanyModel.last_verified_at.desc(), CompanyModel.id)
            ):
                if website and count and not _is_indirect_company_url(website):
                    sizes_by_domain.setdefault(website.split("/", 1)[0], count)
            for company in unknown_companies:
                domain = company.normalized_website.split("/", 1)[0]
                evidence = self.size_evidence.get(domain)
                observed_size = sizes_by_domain.get(domain)
                if self.startup_filter.evaluate(observed_size).status == StartupEligibilityStatus.INELIGIBLE:
                    company.employee_count = observed_size
                    continue
                if evidence and evidence.get("employee_count"):
                    company.employee_count = evidence["employee_count"]
                    continue
                if observed_size:
                    company.employee_count = observed_size
                    continue
                existing = None
                if not existing and domain in {
                    "jobs.lever.co", "jobs.ashbyhq.com", "boards.greenhouse.io",
                    "job-boards.greenhouse.io",
                }:
                    existing = repository.get_company_by_normalized_name(company.company_name)
                if existing and existing.employee_count:
                    company.employee_count = existing.employee_count
                    logger.debug(
                        "Reused verified company size '%s' for '%s'.",
                        existing.employee_count,
                        company.company_name,
                    )

        if self.session is not None:
            hydrate(self.session)
            return

        engine = create_db_engine(self.settings.database_url)
        session_factory = create_session_factory(engine)
        with session_factory() as lookup_session:
            hydrate(lookup_session)

    def _expand_discovered_ats_boards(
        self,
        companies: List[Company],
        jobs: List[Job],
        deadline: float | None = None,
    ) -> Tuple[DiscoveryResult, int]:
        """Expand ATS job links into complete public boards for confirmed small startups."""
        company_by_website = {
            company.normalized_website: company for company in companies
        }
        company_by_name = {
            company.normalized_name: company for company in companies
        }
        targets: List[Dict[str, str]] = []
        seen_boards = set()

        for job in jobs:
            company = None
            if job.company_website:
                company = company_by_website.get(normalize_website(job.company_website))
            if company is None and job.company_name:
                company = company_by_name.get(normalize_name(job.company_name))
            if company is None:
                continue
            if company.normalized_website.split("/", 1)[0] in self.curated_domains:
                continue

            size_result = self.startup_filter.evaluate(company.employee_count)
            if size_result.status != StartupEligibilityStatus.ELIGIBLE:
                continue

            target = extract_ats_target(
                job_url=job.job_url,
                company_name=company.company_name,
                website=company.website,
                employee_count=company.employee_count,
            )
            if target is None:
                continue
            if target["platform"] not in self.ats_platforms:
                continue

            board_key = (target["platform"], target["board_token"])
            if board_key in seen_boards or board_key in self.curated_board_keys:
                continue
            seen_boards.add(board_key)
            targets.append(target)

        if not targets:
            return DiscoveryResult(), 0

        logger.info("Auto-expanding %d public ATS boards from small-startup listings.", len(targets))
        client=self.ats_http_client or HttpClient(public_only=True,timeout=10,max_retries=1)
        client.deadline=min(deadline or float("inf"), time.monotonic()+300)
        adapter = DirectAtsDiscoverySource(
            name="auto_discovered_ats",
            targets=targets[:40],
            http_client=client,
            platforms=self.ats_platforms,
        )
        adapter.board_health = self.board_health
        result = adapter.discover()
        self.successful_polls.extend(adapter.successful_polls)
        return result, len(adapter.targets)

    def _persist_entities(
        self,
        session: Session,
        companies: List[Company],
        jobs: List[Job],
        summary: DiscoverySummary,
    ) -> None:
        """Persist companies and linked jobs into the database with duplicate checks."""
        company_repo = CompanyRepository(session)
        job_repo = JobRepository(session, self.settings.career_ops("simhash_repost_detection"))

        # Lookup caches: normalized_website -> company_id, normalized_name -> company_id
        company_id_by_website: Dict[str, int] = {}
        company_id_by_name: Dict[str, int] = {}

        # 1. Upsert Companies
        for company in companies:
            try:
                with session.begin_nested():
                    model, is_new = company_repo.upsert_company_with_status(company)
                    remember_boards(model, list(getattr(company,'ats_urls',[]))+[company.careers_url or ''])
                if is_new:
                    summary.companies_inserted += 1
                else:
                    summary.companies_updated += 1

                company_id_by_website[model.normalized_website] = model.id
                company_id_by_website[company.normalized_website] = model.id
                company_id_by_name[model.normalized_name] = model.id
            except Exception as exc:
                logger.error("Failed to upsert company '%s': %s", company.company_name, exc)

        # 2. Resolve Company IDs and Upsert Jobs
        for job in jobs:
            try:
                with session.begin_nested():
                    # Link company_id if not already established
                    if job.company_id is None:
                        target_id = None
                        if job.company_website:
                            norm_site = normalize_website(job.company_website)
                            target_id = company_id_by_website.get(norm_site)
                            if not target_id:
                                existing_co = company_repo.get_company_by_website(norm_site)
                                if existing_co:
                                    target_id = existing_co.id

                        if not target_id and not job.company_website and job.company_name:
                            norm_name = normalize_name(job.company_name)
                            target_id = company_id_by_name.get(norm_name)
                            if not target_id:
                                existing_co = company_repo.get_company_by_normalized_name(norm_name)
                                if existing_co:
                                    target_id = existing_co.id

                        if target_id is None:
                            logger.warning(
                                "Could not resolve company for job '%s' (%s). Skipping job.",
                                job.job_title,
                                job.company_name or job.company_website,
                            )
                            continue
                        job.company_id = target_id

                    model, is_new = job_repo.upsert_job_with_status(job)
                    company = session.get(CompanyModel, job.company_id)
                    if company:
                        save_jd_contacts(model, job, company.website)
                        remember_boards(company, [job.job_url])
                if is_new:
                    summary.jobs_inserted += 1
                else:
                    summary.jobs_updated += 1
            except Exception as exc:
                logger.error("Failed to upsert job '%s': %s", job.job_title, exc)

        for company in session.scalars(select(CompanyModel)):
            remember_boards(company, [company.careers_url or ""])
        if any(source.name == "freehire" and source.enabled for source in self.settings.sources):
            verify_freehire_jobs(session)
        liveness = self.settings.career_ops("api_liveness_check")
        expired = sweep_stale(session, self.successful_polls,
                              lever_absence_authoritative=not liveness or liveness.get("lever_404_authoritative", False))
        logger.info("Freshness sweep closed %d unhandled jobs.", expired)
        if self.board_health:
            self.board_health.save(session)
            summary.ats_boards_paused = len(self.board_health.paused)


def run_discovery_pipeline(
    settings: Optional[Settings] = None,
    session: Optional[Session] = None,
    *,
    deadline: float | None = None,
) -> DiscoverySummary:
    """Convenience helper to execute the discovery pipeline."""
    pipeline = DiscoveryPipeline(settings=settings, session=session)
    return pipeline.run(deadline=deadline)

