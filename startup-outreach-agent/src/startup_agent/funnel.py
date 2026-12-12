"""Explain shortlist losses using the existing ranking and routing rules."""

from collections import Counter
from datetime import datetime, timezone
import json
from sqlalchemy import select
from startup_agent.database.models import CompanyModel, JobModel
from startup_agent.matching.ranker import OpportunityRanker
from startup_agent.matching.eligibility import EligibilityStatus
from startup_agent.matching.startup_filter import EXCLUDED_AGENCY, StartupEligibilityStatus, is_recruitment_agency
from startup_agent.routing import build_outreach_routes
from startup_agent.utils.dates import posting_cutoff, posting_expired


CAREER_OPS_COUNTS = ("title_misses_kept_by_content", "ghost_jobs_filtered", "expired_by_liveness")


def funnel_source(name):
    platform = name.split(":", 1)[0]
    if platform in {"workable", "breezy", "teamtailor", "bamboohr", "personio", "freshteam", "workday"}:
        return "ats_" + platform
    if platform in {"greenhouse", "ashby", "lever", "recruitee"}:
        return "company_career_sites"
    return name


def source_funnel(session, settings, *, routes=None):
    ranker = OpportunityRanker(session=session, settings=settings)
    matches = {m.job_id: m for m in ranker.rank_opportunities(limit=1000000)}
    if routes is None:
        routes = build_outreach_routes(session, settings)
    routed = {r.job_id for r in routes if r.job_id}
    counts, reasons = {}, Counter()
    liveness = bool(settings.career_ops("api_liveness_check"))
    reposts = bool(settings.career_ops("simhash_repost_detection"))
    now = datetime.now(timezone.utc)
    age_cutoff = posting_cutoff(settings, now)
    for job, company in session.execute(select(JobModel, CompanyModel).join(CompanyModel)):
        row = counts.setdefault(funnel_source(job.source_name), dict(normalized=0, size_known=0, size_eligible=0,
                                                     role_eligible=0, routed=0))
        row["normalized"] += 1
        if is_recruitment_agency(company.company_name, company.website):
            row[EXCLUDED_AGENCY] = row.get(EXCLUDED_AGENCY, 0) + 1
            reasons[EXCLUDED_AGENCY] += 1
            row.setdefault("rejections", Counter())[EXCLUDED_AGENCY] += 1
            continue
        size = ranker.startup_filter.evaluate(company.employee_count).status
        row["size_known"] += size != StartupEligibilityStatus.UNKNOWN
        if job.source_name == "founder_post" and ranker.founder_gate:
            size = ranker.founder_gate.evaluate(job, company).status
        row["size_eligible"] += size == StartupEligibilityStatus.ELIGIBLE
        match = matches.get(job.id)
        row["role_eligible"] += bool(match and match.eligibility_status == EligibilityStatus.ELIGIBLE)
        row["routed"] += job.id in routed
        rescued = bool(match and match.rescued_by_content and job.id in routed)
        ghost = reposts and job.status == "open" and bool(job.is_ghost_job)
        expired = liveness and job.status == "open" and job.liveness_status == "expired"
        for key, applies in zip(CAREER_OPS_COUNTS, (rescued, ghost, expired)):
            row[key] = row.get(key, 0) + int(applies)
        if job.status == "open" and posting_expired(job, age_cutoff, now):
            row["expired_by_age"] = row.get("expired_by_age", 0) + 1
            reasons["expired_by_age"] += 1
            row.setdefault("rejections", Counter())["expired_by_age"] += 1
            continue
        if size != StartupEligibilityStatus.ELIGIBLE:
            reasons[size.value] += 1
            row.setdefault("rejections", Counter())[size.value] += 1
        elif job.id not in routed:
            reason = "Handled, unroutable or insufficient eligibility"
            if expired:
                reason = "Expired by ATS liveness"
            elif ghost:
                reason = "Filtered repeated relists"
            elif match and match.eligibility_status != EligibilityStatus.ELIGIBLE:
                decision = ranker.scorer.eligibility_filter.evaluate(
                    title=job.job_title, category=match.category, opportunity_type=match.opportunity_type,
                    description=job.description, location=job.location,
                    employment_type=job.employment_type, experience_level=job.experience_level)
                reason = decision.reasons[-1] if decision.reasons else decision.status.value
            reasons[reason] += 1
            row.setdefault("rejections", Counter())[reason] += 1
    path = settings.data_dir / "processed/source_counts.json"
    fetched = json.loads(path.read_text()) if path.is_file() else {}
    for source in settings.sources:
        if source.enabled and source.type != "enquiry_options":
            counts.setdefault(source.name, dict(normalized=0, size_known=0, size_eligible=0, role_eligible=0, routed=0))
    for name, count in fetched.items():
        name = funnel_source(name)
        row = counts.setdefault(name, dict(normalized=0, size_known=0, size_eligible=0, role_eligible=0, routed=0))
        row["fetched"] = count.get("fetched", 0) if isinstance(count, dict) else count
        if isinstance(count, dict):
            row["error"] = count.get("error", "")
            raw_reasons = count.get("rejections", {})
            row.setdefault("rejections", Counter()).update(raw_reasons)
            reasons.update(raw_reasons)
    result={"sources": counts, "rejections": dict(reasons.most_common(3))}
    # Keep the machine-readable last-fetch record useful to operations too.
    if path.is_file() or settings.career_ops_upgrades.get("enabled") or age_cutoff:
        path.parent.mkdir(parents=True, exist_ok=True)
        for name,row in counts.items():
            record=fetched.get(name,{})
            if not isinstance(record,dict):record={"fetched":record}
            record.update({key:row[key] for key in ('normalized','size_known','size_eligible','role_eligible','routed')})
            record[EXCLUDED_AGENCY] = row.get(EXCLUDED_AGENCY, 0)
            record["expired_by_age"] = row.get("expired_by_age", 0)
            if settings.career_ops_upgrades.get("enabled"):
                record.update({key: row.get(key, 0) for key in CAREER_OPS_COUNTS})
            fetched[name]=record
        path.write_text(json.dumps(fetched,indent=2),encoding='utf-8')
    return result


def format_funnel(funnel):
    lines = ["Source funnel (stored inventory; fetched counts refer to last discovery)"]
    for name, row in sorted(funnel["sources"].items()):
        lines.append(f"{name}: fetched={row.get('fetched', 'n/a')} -> normalized={row['normalized']} "
                     f"-> size-known={row['size_known']} -> size-eligible={row['size_eligible']} "
                     f"-> role/fresher-eligible={row['role_eligible']} -> routed={row['routed']}")
        if row.get("error"):
            lines.append(f"  source failed: {row['error']}")
        if row.get("rejections"):
            lines.append("  " + "; ".join(f"{k}: {v}" for k, v in Counter(row["rejections"]).most_common(3)))
    lines.extend(f"{reason}: {count}" for reason, count in funnel["rejections"].items() if reason != "expired_by_age")
    for key in (*CAREER_OPS_COUNTS, "expired_by_age"):
        count = sum(row.get(key, 0) for row in funnel["sources"].values())
        if count:
            lines.append(f"{key}: {count}")
    return "\n".join(lines)


def format_heartbeat(funnel):
    lines = ["Last fetch / stored eligible / routed (before saved Telegram actions):"]
    for name, row in sorted(funnel["sources"].items()):
        line = f"{name}: {row.get('fetched', '?')} / {row['role_eligible']} / {row['routed']}"
        if row.get("error"):
            line += " [failed: " + row["error"] + "]"
        lines.append(line)
    lines.extend(f"{reason}: {count}" for reason, count in funnel["rejections"].items())
    return "\n".join(lines)[:3500]
