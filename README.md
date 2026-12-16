# Startup Job Outreach Agent

A Python application that finds small-startup internships and junior roles, ranks them against a candidate profile, and lets you review applications and email drafts from Telegram.

- [startup-outreach-agent/](startup-outreach-agent/) contains the application, configuration, migrations, and tests.
- [plan/](plan/) contains the original [project plan](plan/startup-job-outreach-agent.md) and architecture notes.

## Run locally

From the repository root, open PowerShell and run:

```powershell
cd startup-outreach-agent
python -m pip install -r requirements.txt
python -m alembic upgrade head
python run.py --discover
python run.py --match
python run.py --digest-preview
```

Discovery reads the enabled sources in [sources.yaml](startup-outreach-agent/config/sources.yaml). Matching uses the [candidate profile](startup-outreach-agent/config/candidate_profile.yaml), including the 200-employee ceiling. Reviewed company sizes and hiring addresses live in the application's `config/` directory.

### Discover more employer boards

Use Entrackr funding reports, Remote Rocketship, Working Nomads, or searches such as `site:jobs.lever.co "engineering intern" "India"` to find leads. Confirm the employer, its published size, and the role's location on the live listing. Add the employer's domain, size evidence, and public ATS board URL to [company_sizes.yaml](startup-outreach-agent/config/company_sizes.yaml) so discovery can check the board automatically. For remote roles, check that the listing explicitly allows applicants in India.

## Telegram and email

Put local credentials in `startup-outreach-agent/.env`. Use `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` for your private Telegram chat. Use `GEMINI_API_KEY` for AI draft generation, and set `GMAIL_ADDRESS`, `GMAIL_APP_PASSWORD`, and `OUTREACH_RESUME_PATH` for employer emails. Point the resume setting to a local PDF using a filesystem path.

| Command | What it does |
| --- | --- |
| `python run.py --telegram-review` | Posts job cards, then processes Telegram button taps and draft edits until you press Ctrl+C. |
| `python run.py --telegram-poll` | Listens for actions on cards already posted. |
| `python run.py --telegram-daily` | Runs discovery, posts the current shortlist, and exits. Use with a separate running listener when scheduling delivery. |
| `python run.py --email-preview` | Previews one draft from the local template. |
| `python run.py --email-save` | Generates one Gemini draft or reuses the saved version, and prints its job ID. |
| `python run.py --telegram-email-card-preview JOB_ID` | Shows a preview card in Telegram. |
| `python run.py --telegram-email-approve JOB_ID` | Posts a live review card for a saved draft with a published recipient. |

On a live review card, **Edit** opens a reply prompt. Put the subject on the first line and the body below it. **Approve & Send** sends the reviewed email through Gmail with the configured resume PDF.

## Hosted Telegram digest

GitHub's scheduled runs can arrive hours late. A scheduled run serves the current IST delivery window (09:15–11:15 or 18:15–20:15), regardless of which cron entry triggered it. Runs in the same window share a delivery ID.

For a second scheduler, create a fine-grained GitHub token scoped to the Outreach repository with **Actions: Read and write**. Add it as `OUTREACH_GITHUB_TOKEN` in the existing Apps Script project's **Script properties**. Copy [DigestScheduler.gs](startup-outreach-agent/hosting/apps-script/DigestScheduler.gs) into a separate script file in that project, save, and run `installDigestScheduler` once. The time trigger checks every five minutes, dispatches the workflow once per window after GitHub accepts the request, and retries failed dispatch requests on later ticks. The trigger runs from the saved script and needs no web app redeployment. Renew the token before it expires.

The hosted workflow checks reviewed companies, existing discovery results, and a sample of the Startups Gallery India directory for hiring contacts and public ATS openings. Matching roles get application cards. Enquiry cards require a published hiring email and an email draft.

### Google Alerts and grounded job search

The digest can rotate through Google Search queries using the existing Gemini key. Discovery and draft generation have separate time limits. Draft generation retries rate limits and service outages, then tries the configured fallback models. Google Search grounding is subject to the Gemini project's quota and pricing.

To add Google Alerts, use the eight starter queries in [sources.yaml](startup-outreach-agent/config/sources.yaml). In [Google Alerts](https://www.google.com/alerts), set **Region** to India and **Deliver to** to RSS feed. On the machine running discovery, save the actual feed URLs in `startup-outreach-agent/data/processed/google_alerts_feeds.json` as a JSON list of strings. The file is ignored by Git. The runner combines it with configured feed URLs and omits private URLs from its logs. The job digest drops postings older than 10 days and reports the count as `expired_by_age`.

### Lead recovery in the hosted digest

- The public Consider boards for Nexus, Accel, and Blume run India and worldwide searches. Inc42, YourStory, and Entrackr supply funding leads. The Entrackr adapter uses its official `/rss` endpoint.
- Recent verified seed-round evidence or a recent YC batch can qualify a company with unknown size for contact research. The inferred `2-50` band applies only to enquiries and eligible employer board checks. Confirmed company size continues to control direct job cards.
- A public same-domain recruiting address in a current technical posting can support an internship enquiry when the role asks for one or two years of experience. Matching job cards take priority. The contact's source remains visible for Telegram approval.
- The runner imports bounded samples weekly and selects up to 40 eligible registry boards, oldest checks first. [Career Ops employer data](https://github.com/career-ops-hq/career-ops/tree/main/employers) · [mherzog4 board registry](https://github.com/mherzog4/job-boards)
- A foreign listing can reveal a board while retaining its original geography. [SimplifyJobs New Grad](https://github.com/SimplifyJobs/New-Grad-Positions) · [Zapply 2027 internships](https://github.com/zapplyjobs/Internships-2027)
- Apply the latest Alembic migration on the Oracle VM before running the updated digest. The new tables and columns hold funding evidence, published JD contacts, and board check dates.

### Morning application review

The Oracle VM posts a separate application review to the same private Telegram chat at 9:45 AM IST. It checks the employer's original publication date and job description, then posts qualifying roles with fit evidence, draft text, and a direct apply button. You also get a summary when no roles qualify. The [setup guide](startup-outreach-agent/docs/APPLICATION_PREP.md) covers the private review files, tracker, and optional Word résumé template.

### Receive Telegram taps by webhook

1. Update `Code.gs` in the existing Apps Script project. In **Deploy → Manage deployments**, edit the active web app and deploy a **New version**.
2. In **Project Settings → Script properties**, set `OUTREACH_WEB_APP_URL` to the existing web app URL ending in `/exec`.
3. Run `installHostedReviewWebhook` once from the editor. It registers the same bot, preserves queued updates, and removes the polling triggers after registration succeeds.
4. Tap **Skip** on a card you intend to skip. Telegram should acknowledge the tap promptly, followed by a message when the action is saved. Reply-based draft edits also use the webhook.

Run `checkHostedReviewWebhook` to see pending updates and Telegram's last delivery error. Run `restoreHostedReviewPolling` to switch back to the five-minute trigger if webhook delivery fails.

To enable the hosted enquiry flow, update `Code.gs` in the existing Apps Script project and deploy a new version of the existing web app. Add `GEMINI_API_KEY` under **Settings → Secrets and variables → Actions → Secrets** in GitHub, then run **Outreach daily discovery** from the Actions tab. The workflow generates up to five new drafts per run and reuses saved drafts and Telegram edits from the private sheet. Gmail sends only after **Approve & Send**.

Run the tests from `startup-outreach-agent/` with `python -m pytest -q`.
