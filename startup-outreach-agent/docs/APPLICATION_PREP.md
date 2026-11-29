# Daily application preparation

The prep job reads the Outreach discovery database and produces a private review at 9:45 AM IST on the Oracle VM. The scheduled job posts a summary to the private Telegram chat and sends Apply and Stretch cards with direct employer links. It verifies the full description and first publication through an employer source. Missing dates and failed reads appear under verification skips.

The fit check uses exact lines from the base Word résumé or verified candidate profile evidence. Apply jobs come before Stretch jobs. Missing requirements are recorded under Skip. The review includes public hiring inboxes when present, a LinkedIn people search, and a referral draft.

## Private input folder

Place a single-column Word résumé named Resume.docx in /home/ubuntu/outreach-applications, outside the public checkout. Prep reorders relevant bullets inside their original groups. If the result runs over one page, it can try user-approved shorter wording. LibreOffice exports the PDF. The workflow publishes the DOCX and PDF only after the PDF page count is exactly one.

An optional profile.md in the same folder accepts the following YAML fields.

    resume_docx: Resume.docx
    freshness_hours: 72
    daily_target: 5
    max_candidates: 80
    target_titles: []
    locations: []
    excluded_employers: []
    verified_experience_months: 0
    stretch_months: 6
    protected_bullets: []
    approved_shorter_bullets: {}

Set experience_evidence to the exact résumé line verifying work duration. To filter on pay, set salary_floor and approved_compensation_phrases with the reviewed wording, currency, and pay period.

An optional standard_answers.md maps form question labels to answers. Unknown values are left for you to fill.

    Work authorization: ""
    Salary expectation: ""
    Start date: ""

## Run and read the report

Install requirements-application-prep.txt in the app's Python environment and install LibreOffice Writer. From the agent folder, run the command below.

    PYTHONPATH=src .venv/bin/python -m startup_agent.application_prep --root /home/ubuntu/outreach-applications

For a pasted description tied to a stored posting, add --jd /path/to/JD.txt --job-id 123. Manual reviews appear under Manual.

Read Daily/YYYY-MM-DD/review.md for the verdicts, supporting evidence, résumé changes, and drafts. Job folders contain the full employer description and any verified résumé files. Job_Tracker.xlsx records Applications, Outreach, and Skipped while preserving status edits.

The unit files in hosting/systemd use the current Oracle checkout and Linux user. After installing them in /etc/systemd/system, run sudo systemctl daemon-reload and enable outreach-application-prep.timer. Check scheduled runs with journalctl -u outreach-application-prep.service.

Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID in the private systemd environment file at /home/ubuntu/.config/outreach/prep-telegram.env and restrict it to the service owner. The morning job sends ordinary messages and employer links while the existing Apps Script webhook continues to handle the regular digest's review buttons. Local runs only post to Telegram with --telegram.
