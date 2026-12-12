"""Opportunity ranking engine for evaluating stored database jobs."""

import logging
import json
from typing import List, Optional
from sqlalchemy import select
from sqlalchemy.orm import Session

from startup_agent.config.settings import Settings
from startup_agent.database.engine import create_db_engine
from startup_agent.database.models import CompanyModel, JobModel
from startup_agent.database.session import create_session_factory, session_scope
from startup_agent.matching.profile import CandidateProfile
from startup_agent.matching.scorer import MatchResult, OpportunityScorer
from startup_agent.matching.trust_score import evaluate_trust
from startup_agent.matching.startup_filter import (
    FounderPostGate,
    StartupEligibilityFilter,
    StartupEligibilityStatus,
)

logger = logging.getLogger("startup_agent.matching.ranker")


class OpportunityRanker:
    """Evaluates and ranks stored database opportunities against candidate profile."""

    def __init__(
        self,
        profile: Optional[CandidateProfile] = None,
        session: Optional[Session] = None,
        settings: Optional[Settings] = None,
        startup_filter: Optional[StartupEligibilityFilter] = None,
    ) -> None:
        self.settings = settings or Settings.load()
        self.profile = profile or CandidateProfile.load()
        self.session = session
        self.scorer = OpportunityScorer(self.profile)
        self.startup_filter = startup_filter or StartupEligibilityFilter(
            max_employees=self.profile.preferences.small_startup_max_employees,
            allow_unknown=self.profile.preferences.allow_unknown_company_size,
        )
        self.founder_gate = None

    def rank_opportunities(
        self,
        min_score: float = 0.0,
        limit: int = 50,
    ) -> List[MatchResult]:
        """Fetch, evaluate, and rank opportunities from database."""
        if self.session is not None:
            return self._evaluate_jobs(self.session, min_score, limit)

        engine = create_db_engine(self.settings.database_url)
        session_factory = create_session_factory(engine)
        with session_scope(session_factory) as session:
            return self._evaluate_jobs(session, min_score, limit)

    def _evaluate_jobs(
        self,
        session: Session,
        min_score: float,
        limit: int,
    ) -> List[MatchResult]:
        """Internal helper executing queries and scoring."""
        stmt = (
            select(JobModel, CompanyModel)
            .join(CompanyModel, JobModel.company_id == CompanyModel.id)
            .order_by(JobModel.created_at.desc())
        )
        rows = session.execute(stmt).all()

        results: list[tuple[float, MatchResult]] = []
        company_eligibility_cache = {}
        rescue_options = self.settings.career_ops("title_miss_rescue")
        trust_options = self.settings.career_ops("trust_score")
        trust_threshold = int(trust_options.get("demote_below_score", 60))
        verified_small = StartupEligibilityFilter(200, allow_unknown=False)
        for job_model, company_model in rows:
            founder = job_model.source_name == "founder_post"
            if founder and not self.settings.zero_key_discovery.get("enabled"):
                continue
            if founder and self.founder_gate is None:
                self.founder_gate = FounderPostGate(session, self.settings, self.profile)
            startup_eligibility = (self.founder_gate.evaluate(job_model, company_model) if founder else
                                   company_eligibility_cache.get(company_model.id))
            if startup_eligibility is None:
                startup_eligibility = self.startup_filter.evaluate(
                    company_model.employee_count, company_name=company_model.company_name,
                    website=company_model.website,
                )
                company_eligibility_cache[company_model.id] = startup_eligibility
                if startup_eligibility.status != StartupEligibilityStatus.ELIGIBLE:
                    logger.info(
                        "Skipping company '%s': %s",
                        company_model.company_name,
                        startup_eligibility.reason,
                    )
            if startup_eligibility.status != StartupEligibilityStatus.ELIGIBLE:
                continue

            match_res = self.scorer.score(
                job_id=job_model.id,
                job_title=job_model.job_title,
                company_name=company_model.company_name,
                job_url=job_model.job_url,
                description=job_model.description,
                location=job_model.location,
                employment_type=job_model.employment_type,
                experience_level=job_model.experience_level,
                employee_count=company_model.employee_count,
                hiring_status=company_model.hiring_status,
                company_website=company_model.website,
                careers_url=company_model.careers_url,
                rescue_min_indicators=(
                    int(rescue_options.get("min_tech_indicators", 2))
                    if rescue_options and verified_small.evaluate(company_model.employee_count).status
                    == StartupEligibilityStatus.ELIGIBLE else None
                ),
            )
            if rescue_options:
                job_model.rescued_by_content = match_res.rescued_by_content
            ranking_score = match_res.match_score
            if trust_options:
                score, flags = evaluate_trust(job_model, company_model)
                job_model.trust_score, job_model.trust_flags_json = score, json.dumps(flags)
                if score < trust_threshold:
                    ranking_score -= max(10, trust_threshold - score)
                    match_res.trust_warning = f"[Low Trust: {score}]"

            if match_res.match_score >= min_score:
                results.append((ranking_score, match_res))

        # Sort descending by match_score
        results.sort(key=lambda item: item[0], reverse=True)
        return [match for _, match in results[:limit]]

