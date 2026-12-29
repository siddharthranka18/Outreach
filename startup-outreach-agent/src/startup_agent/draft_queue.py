"""Schedule unfinished drafts without storing a second copy of contacts or email text."""

from contextlib import closing
from hashlib import sha256
import logging
import sqlite3

logger = logging.getLogger(__name__)


def _identity(url, recipient):
    return sha256(f"{url}\n{recipient.lower()}".encode()).hexdigest()


def _lead_id(lead):
    base = lead.get("identity_url") or f"https://{lead['domain']}/"
    return _identity(base + "#outreach-enquiry", lead.get("recipient") or "")


def prioritise_drafts(path, leads, history):
    """Only reorder today's verified contacts. Never revive an expired or blocked lead."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS pending (
                identity TEXT PRIMARY KEY, queued INTEGER DEFAULT (unixepoch()),
                attempted INTEGER DEFAULT 0)""")
            db.execute("DELETE FROM pending WHERE queued < unixepoch('-21 days')")
            db.executemany("DELETE FROM pending WHERE identity = ?", [
                (_identity(entry["url"], entry["draft"]["recipient"]),)
                for entry in history if (entry.get("draft") or {}).get("recipient")
            ])
            order = {row[0]: i for i, row in enumerate(db.execute(
                "SELECT identity FROM pending ORDER BY attempted, queued, rowid"
            ))}
        logger.info("Retrying %d pending enquiries from current contacts.",
                    sum(_lead_id(lead) in order for lead in leads))
        return sorted(leads, key=lambda lead: order.get(_lead_id(lead), len(order)))
    except (OSError, sqlite3.Error):
        logger.warning("Draft queue unavailable; using current contacts.")
        return leads


def save_pending(path, waiting):
    """Persist before publishing. Only hosted history confirms a specific draft arrived."""
    try:
        with closing(sqlite3.connect(path, timeout=2)) as db, db:
            db.executemany("INSERT OR IGNORE INTO pending(identity) VALUES (?)",
                           [(_lead_id(lead),) for lead, _ in waiting])
            db.executemany("UPDATE pending SET attempted = unixepoch() WHERE identity = ?",
                           [(_lead_id(lead),) for lead, attempted in waiting if attempted])
    except (OSError, sqlite3.Error):
        logger.warning("Could not persist draft retries. Continuing with current cards.")
