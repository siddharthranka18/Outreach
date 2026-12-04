"""Infer a company track from published employer evidence."""

import re


DEFAULT_COMPANY_TRACK = "backend_systems"
TRACK_PROJECTS = {
    "ai": ("SehatSaathi",),
    "fullstack": ("KarigarFlow",),
    "backend_notifications": ("Notification Engine",),
    "backend_systems": ("Smart Airport Ride Pooling Backend", "Notification Engine"),
}

# Keep these patterns aligned with classifyCompanyTrack in hosting/apps-script/Code.gs.
STRONG_AI = re.compile(
    r"\b(?:llms?|rag|genai|generative ai|ai (?:sales )?agents?|voice ai|vector database|embeddings|"
    r"prompt engineering|langchain|retrieval)\b", re.I | re.ASCII,
)
WEAK_AI = re.compile(
    r"\b(?:ai|ml|machine learning|nlp|copilot|chatbot|inference|foundation model)\b", re.I | re.ASCII,
)
FULLSTACK = re.compile(
    r"\b(?:saas|marketplace|dashboard|react|next\.?js|frontend|full-?stack|e-commerce|web app|crm|workflow tool)\b",
    re.I | re.ASCII,
)
NOTIFICATIONS = re.compile(
    r"\b(?:messaging|alerts|notifications|webhooks|customer ops|support automation|real-?time|events|queues)\b",
    re.I | re.ASCII,
)
CONTACT_LINK = re.compile(r"(?:https?://|www\.)\S+|\b[a-z0-9._+%-]+@[a-z0-9.-]+\.[a-z]{2,}\b", re.I)


def classify_company_track(text: str) -> str:
    evidence = " ".join(CONTACT_LINK.sub(" ", text.lower()).split())
    if STRONG_AI.search(evidence) or len(set(WEAK_AI.findall(evidence))) >= 2:
        return "ai"
    if len({keyword.replace(".", "").replace("-", "") for keyword in FULLSTACK.findall(evidence)}) >= 2:
        return "fullstack"
    if NOTIFICATIONS.search(evidence):
        return "backend_notifications"
    return DEFAULT_COMPANY_TRACK
