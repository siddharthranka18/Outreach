# Scheduled discovery and Telegram job review

The existing Apps Script project owns the private Sheet and Telegram bot. GitHub Actions runs discovery, ranks a fresh shortlist, and sends signed job cards to the Apps Script web app. The web app checks the Sheet for skipped or applied jobs before posting.

## Apps Script

1. Stop the local Telegram listener after recent taps are confirmed.
2. Replace the Apps Script editor contents with [Code.gs](Code.gs) and save. Keep the existing Script Properties and imported Sheet.
3. Generate a sync secret in Windows PowerShell with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Add it as `OUTREACH_SYNC_SECRET` under **Project Settings → Script Properties**. Keep the value private.
4. Run `installHostedReviewTrigger` from the editor. Confirm **Triggers** shows `pollHostedReview`. It checks for taps about every five minutes.
5. Select **Deploy → New deployment → Web app**. Choose **Execute as Me** and **Who has access → Anyone** so the GitHub runner can reach it. The endpoint checks a signed request using the sync secret before it reads the Sheet or sends cards. Leave the Sheet and Drive files restricted.
6. Copy the deployed web app URL ending in `/exec`. For later code updates, update the existing deployment to a new version so that URL stays the same.

## GitHub

1. Put the workflow on the repository's default branch. It lives at `.github/workflows/outreach-daily.yml`.
2. In the repository, go to **Settings → Secrets and variables → Actions → Secrets**. Create `OUTREACH_WEB_APP_URL` with the `/exec` URL and `OUTREACH_SYNC_SECRET` with the same secret used in Apps Script.
3. Under **Variables**, create `OUTREACH_HOSTED_ENABLED` with value `true`.
4. Go to **Actions → Outreach daily discovery → Run workflow**. Check the workflow log and Telegram. Use a hosted card to test a Skip or Mark Applied action you want to keep, then wait for the bot confirmation and check the Sheet.

The schedule runs daily at **9:15 AM and 6:15 PM IST**. GitHub can delay scheduled runs. The discovery and delivery step starts only within 30 minutes of its scheduled time. Manual runs can start at any time. A run posts up to 30 cards, with job cards before cold enquiries. Unhandled jobs can reappear on the next run while they match.

Cold enquiries use reviewed entries in `config/hiring_contacts.yaml` with `accepts_enquiries: true`. The daily run checks that the employer still publishes the email, the employer fits the size limit, and there is no matching opening in that run. The bot stores the draft in the private Sheet and shows **Edit**, **Approve & Send**, and **Skip**. Reply to the edit prompt with the subject first and the body below it. **Approve & Send** sends the reviewed draft with the private Drive resume. An existing send or uncertain delivery to the same inbox prevents another cold enquiry.

After replacing the script, update the existing web app deployment to a new version. Keep the existing `pollHostedReview` trigger. Old local job and email buttons require the local listener, so use only new hosted cards while the hosted trigger is active.
## Optional high-reply outreach

The VM sends the third card stream only when the deployed web app advertises support. To enable it, paste the current `Code.gs` into the existing Apps Script project, save, then run `installOutreachUpgrades` as the Gmail account that owns the web app. Review and grant Gmail access, then update the **existing deployment** to a new version so the `/exec` URL and Telegram webhook continue to work.

Set `outreach_upgrades.enabled` to `false` in the VM config to stop drafting upgrades. Run `disableOutreachUpgrades` in Apps Script to pause upgrade approvals.

## Four-day follow-up reviews

1. Save the latest [Code.gs](Code.gs) in the existing project. Update the existing web app to a new version through **Deploy → Manage deployments**.
2. Run `installFourDayFollowups` once from the editor and review any Gmail permission prompt. This adds the missing history headers and creates a daily trigger in the **11 AM–noon IST** window. It replaces the previous follow-up trigger.
3. Run `queueRetroactiveFollowups` once to review older sent messages immediately. Up to eight cards can be queued per India calendar day. The four-day age is measured from the original Gmail message.

Use **Edit**, **Skip**, or **Approve Follow-Up** in Telegram. Approval rechecks that the conversation still contains only the original sent message, verifies the recipient, and sends a plain-text reply in that thread. If the card reports uncertain delivery, check Gmail Sent before taking further action.

## Career Ops

The hosted digest reserves up to 12 new standard enquiry drafts, rotates through up to 60 employers, and gives verified senior-role signals at 2–50-person startups a separate, attachment-free review path. Employer pages must publish a same-domain inbox. Apps Script still requires approval before sending any employer email.

Update the existing web app deployment to enable delivery-aware Stretch backfill. Eligible roles take priority. After applying saved Skip and Applied checks, the web app fills a shortfall up to ten with clearly labeled internship pitches for verified 0–1 year junior roles at companies up to 100 employees.

The ATS importer accepts multiple --source options. Supported sources include the SimplifyJobs listing JSON, the Sarthzk company registry, and Career Ops portal definitions. Only boards matched to independently verified small employers enter routine discovery. Early funding alone qualifies a role for internship review with the headcount marked unconfirmed.

Run the Alembic migration before starting a digest with this version. The VM reads the feature flags in `config/sources.yaml`. It checks shortlisted public ATS postings during live delivery. The stored-data preview shows saved liveness and matching decisions without making those checks again. The VM records rescue, relist and expiry counts in `data/processed/source_counts.json`.

Import a reviewed employer registry from the agent directory with `PYTHONPATH=src .venv/bin/python -m startup_agent.discovery.career_ops_importer --source <file-directory-or-https-url>`. Only boards with verified headcount of up to 200 employees enter discovery. The importer stores boards with unresolved sizes for later enrichment. Boards paused after repeated failures can be reviewed by checking `ats_boards` in SQLite. Quiet boards are polled weekly.

Add your own redacted writing samples to `config/writing_samples.md` to enable voice calibration. Gemini draft fact checks run independently of sample availability.
