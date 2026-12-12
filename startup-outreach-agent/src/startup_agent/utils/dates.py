"""Normalize posting dates and apply a shared digest freshness check."""

from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re


def parse_flexible_date(raw: str, now: datetime) -> datetime | None:
    value = " ".join((raw or "").split())
    zone = now.tzinfo or timezone.utc
    now = now.replace(tzinfo=zone)
    relative = re.fullmatch(r"(\d{1,5}) (minutes?|hours?|days?|weeks?) ago", value, re.I)
    if relative:
        unit = relative[2].lower().rstrip("s") + "s"
        return now - timedelta(**{unit: int(relative[1])})
    if value.lower() in {"today", "yesterday"}:
        return now - timedelta(days=value.lower() == "yesterday")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        for fmt in ("%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y", "%d/%m/%Y"):
            try:
                parsed = datetime.strptime(value, fmt)
                break
            except ValueError:
                continue
        else:
            try:
                parsed = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                return None
    return parsed.replace(tzinfo=parsed.tzinfo or zone)


def posting_expired(job, cutoff: datetime | None, now: datetime) -> bool:
    if cutoff is None:
        return False
    posted = job.posted_at or job.first_seen_at
    if isinstance(posted, str):
        posted = parse_flexible_date(posted, now)
        posted = posted or job.first_seen_at
    return bool(posted and posted.replace(tzinfo=posted.tzinfo or timezone.utc) < cutoff)


def posting_cutoff(settings, now: datetime) -> datetime | None:
    options = settings.zero_key_options("post_expiry")
    return now - timedelta(days=max(1, int(options.get("max_post_age_days", 10)))) if options else None
