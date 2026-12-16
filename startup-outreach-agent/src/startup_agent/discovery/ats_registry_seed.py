"""Import bounded batches of public ATS registry records once per week."""

from datetime import datetime, timedelta, timezone
import json
import logging
import re
import time

import httpx

from startup_agent.database.models import SourceRefreshModel
from startup_agent.discovery.career_ops_importer import import_registry_rows
from startup_agent.utils.http_client import HttpClient

logger = logging.getLogger(__name__)
PLATFORMS = {"ashby", "greenhouse", "lever"}
CAREER_OPS = "https://api.github.com/repos/career-ops-hq/career-ops/contents/employers/boards"
CAREER_OPS_RAW = "https://raw.githubusercontent.com/career-ops-hq/career-ops/main/employers/boards"
JOB_BOARDS = "https://raw.githubusercontent.com/mherzog4/job-boards/main/boards.seed.json"


def career_ops_rows(client, today):
    for platform in sorted(PLATFORMS):
        entries = client.get(f"{CAREER_OPS}/{platform}", allowed_domain="api.github.com").json()
        shards = sorted(item["name"] for item in entries if item.get("type") == "file"
                        and re.fullmatch(r"[a-f0-9]+\.ndjson", item.get("name", "")))
        if not shards:
            raise ValueError(f"No public registry shards for {platform}.")
        offset = (2 * (today.toordinal() // 7)) % len(shards)
        for shard in (shards[offset:] + shards[:offset])[:2]:
            response = client.get(f"{CAREER_OPS_RAW}/{platform}/{shard}", allowed_domain="raw.githubusercontent.com")
            if len(response.content) > 4_000_000:
                raise ValueError("Registry shard exceeds the import limit.")
            for line in response.text.splitlines():
                if line.strip():
                    entry = json.loads(line)
                    if isinstance(entry, dict):
                        yield {**entry, "provider": platform, "board_token": entry.get("board")}


def job_board_rows(client, _today):
    entries = client.get(JOB_BOARDS, allowed_domain="raw.githubusercontent.com").json()
    for platform in sorted(PLATFORMS):
        for token in entries.get(platform, [])[:500]:
            if isinstance(token, str):
                yield {"name": token, "provider": platform, "board_token": token}


def seed_weekly_registry(session, size_evidence, *, today=None, client=None):
    today = today or datetime.now(timezone.utc).date()
    client = client or HttpClient(timeout=4, max_retries=0, public_only=True, rate_limit_delay=0.15)
    client.deadline = time.monotonic() + 35
    for source, reader in (("mherzog_job_boards", job_board_rows), ("career_ops_employers", career_ops_rows)):
        refresh = session.get(SourceRefreshModel, source)
        if refresh and today - refresh.refreshed_on < timedelta(days=7):
            continue
        try:
            rows = list(reader(client, today))
        except (httpx.HTTPError, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            logger.warning("Public ATS registry %s unavailable (%s).", source, type(exc).__name__)
            continue
        with session.begin_nested():
            counts = import_registry_rows(session, rows, size_evidence, PLATFORMS)
            session.merge(SourceRefreshModel(source=source, refreshed_on=today))
        logger.info("Weekly ATS registry %s found %d eligible and %d unknown-size boards.",
                    source, counts["eligible"], counts["unknown"])
