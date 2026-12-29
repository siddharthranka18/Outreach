"""Credential failover shared by the Gemini clients in one digest process."""

import os
import time

import httpx

# A digest runs in a fresh process. Do not repeatedly present a rejected key.
_rejected = set()


def configured_key():
    return os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GEMINI_API_KEY_BACKUP", "").strip()


def access_warning():
    if not configured_key():
        return "No Gemini key configured. Check GEMINI_API_KEY on the VM."
    if _rejected:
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


def gemini_post(url, *, key, json, timeout, post=None):
    """Try an optional second key only for an access failure, never for quota."""
    end = time.monotonic() + timeout
    last = None
    for credential in dict.fromkeys((key, os.getenv("GEMINI_API_KEY_BACKUP", "").strip())):
        remaining = end - time.monotonic()
        if not credential or credential in _rejected or remaining <= 0:
            continue
        last = (post or httpx.post)(url, headers={"x-goog-api-key": credential},
                                    json=json, timeout=remaining)
        if not _denied(last):
            return last
        _rejected.add(credential)
    if last is not None:
        return last
    raise httpx.HTTPStatusError("Gemini access unavailable for this run.",
                                request=httpx.Request("POST", url), response=httpx.Response(401))
