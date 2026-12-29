"""Credential failover shared by the Gemini clients in one digest process."""

import os
import random
import time

import httpx

# A digest runs in a fresh process. Do not repeatedly present a rejected key.
_rejected = set()
_access_errors = set()


def configured_key():
    return os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GEMINI_API_KEY_BACKUP", "").strip()


def access_warning():
    if not configured_key():
        return "No Gemini key configured. Check GEMINI_API_KEY on the VM."
    if _access_errors:
        return "Google rejected Gemini access. Check the API keys and permissions on the VM."
    return ""


def _denied(response):
    if response.status_code in (401, 403):
        return True
    if response.status_code != 400:
        return False
    try:
        error = response.json().get("error", {})
        return ("api key not valid" in str(error.get("message", "")).lower()
                or any(item.get("reason") == "API_KEY_INVALID" for item in error.get("details", [])))
    except (ValueError, AttributeError, TypeError):
        return False


def gemini_post(url, *, key, json, timeout, post=None, retry_transient=False):
    """Try an optional second key only for an access failure, never for quota."""
    end = time.monotonic() + timeout
    last = None
    for credential in dict.fromkeys((key, os.getenv("GEMINI_API_KEY_BACKUP", "").strip())):
        remaining = end - time.monotonic()
        if not credential or credential in _rejected or remaining <= 0:
            continue
        # Drafts own their model-level retries. Search and Wellfound get one
        # short retry within the existing request budget, excluding rate limits.
        for attempt in range(2 if retry_transient else 1):
            try:
                last = (post or httpx.post)(url, headers={"x-goog-api-key": credential},
                                            json=json, timeout=remaining)
            except httpx.TransportError:
                if not retry_transient or attempt or end - time.monotonic() < 2:
                    raise
            else:
                if (not retry_transient or attempt or last.status_code not in {408, 500, 502, 503, 504}
                        or end - time.monotonic() < 2):
                    break
            time.sleep(random.uniform(0.4, 0.9))
            remaining = max(0.1, end - time.monotonic())
        if not _denied(last):
            return last
        _access_errors.add(last.status_code)
        # Model-specific permission errors should not disable other models.
        if last.status_code != 403:
            _rejected.add(credential)
    if last is not None:
        return last
    raise httpx.HTTPStatusError("Gemini access unavailable for this run.",
                                request=httpx.Request("POST", url), response=httpx.Response(401))
