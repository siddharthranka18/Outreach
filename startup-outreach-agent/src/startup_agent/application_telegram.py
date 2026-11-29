"""Deliver the private application-prep results through the existing Telegram bot."""

import json
import re
from urllib.parse import urlsplit

from startup_agent.telegram import _private_chat_id, _request


def _plain(value, limit):
    return " ".join(value.split())[:limit]


def prep_telegram_card(job, posting, fit, people, referral, intro, hours):
    requirements = [
        f"• {item.status} — {_plain(item.text, 120)}"
        + (f"\n  Evidence: {_plain(item.evidence, 155)}" if item.evidence else "")
        for item in fit.requirements[:4]
    ]
    return {
        "text": "\n".join([
            f"{hours}-hour review · {fit.verdict}",
            f"{_plain(posting.title, 180)} at {_plain(job.company.company_name, 130)}",
            _plain(posting.location, 160),
            f"First posted {posting.published_at:%d %b %Y} UTC",
            "", fit.reason, *requirements,
            "", "Application introduction", _plain(intro, 650),
            "", "Referral draft", _plain(referral, 1100),
        ]),
        "url": job.job_url,
        "people": people,
    }


def save_prep_telegram_review(report_file, hours, cards, skipped, unavailable):
    _save_json(report_file.with_name("telegram_review.json"), {
        "hours": hours,
        "cards": cards,
        "skipped": skipped,
        "unavailable": unavailable,
    })


def _save_json(path, value):
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    temporary.replace(path)


def publish_prep_telegram_review(report_file):
    chat_id = _private_chat_id()
    manifest = report_file.with_name("telegram_review.json")
    if not manifest.is_file():
        # Reports created before Telegram delivery are usable for a zero-match
        # catch-up. Older actionable reports need the structured card data.
        report = report_file.read_text(encoding="utf-8")
        if re.search(r"^## (?:Apply|Stretch) ·", report, re.M):
            raise ValueError("This older report has no Telegram card data.")
        hours = re.search(r"within the last (\d+) hours", report)
        review = {
            "hours": int(hours[1]) if hours else 72,
            "cards": [],
            "skipped": len(re.findall(r"^## Skip ·", report, re.M)),
            "unavailable": len(report.partition("## Verification skips")[2].split("\n- ")) - 1,
        }
    else:
        review = json.loads(manifest.read_text(encoding="utf-8"))
    cards = review["cards"]
    summary = [
        f"{review['hours']}-hour application review · {report_file.parent.name}",
        f"{len(cards)} Apply or Stretch roles prepared." if cards else "No Apply or Stretch roles qualified.",
        f"{review['skipped']} skipped after fit review · {review['unavailable']} skipped during verification.",
    ]
    messages = [{"text": "\n".join(summary)}]
    for card in cards:
        buttons = []
        for text, url in (("Apply on employer site", card["url"]), ("Find a referral", card["people"])):
            parsed = urlsplit(url)
            if parsed.scheme == "https" and parsed.hostname and not parsed.username and not re.search(r"\s", url):
                buttons.append([{"text": text, "url": url}])
        message = {"text": card["text"]}
        if buttons:
            message["reply_markup"] = {"inline_keyboard": buttons}
        messages.append(message)

    progress = report_file.with_name("telegram_delivery.json")
    confirmed = int(json.loads(progress.read_text(encoding="utf-8"))["confirmed"]) if progress.is_file() else 0
    for index, message in enumerate(messages[confirmed:], start=confirmed + 1):
        result = _request("sendMessage", {
            "chat_id": chat_id, **message, "link_preview_options": {"is_disabled": True},
        })
        if type(result.get("result", {}).get("message_id")) is not int:
            raise RuntimeError("Telegram did not confirm the application review message.")
        _save_json(progress, {"confirmed": index})
    return max(0, len(messages) - confirmed)
