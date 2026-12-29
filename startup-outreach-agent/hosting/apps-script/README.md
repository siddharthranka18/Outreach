# January 2027 follow-up reviews

The optional [January campaign](JanuaryFollowups.gs) runs in the same Apps Script project as [Code.gs](Code.gs). Keep both files when updating the deployment. No VM changes are needed.

1. Use the existing four-day setup and private Telegram webhook. Set `JAN27_FILE_ID` to the Telegram document ID returned by the same bot for the updated PDF and `JAN27_PDF_HASH` to its base64 SHA-256 digest. Keep both in Script Properties. This campaign never substitutes the regular Drive PDF.
2. Run `previewJanuaryFollowups` for counts only. Before January 4 it projects the cooldown at 10 AM IST on January 4 using the current mailbox.
3. Deploy a new version of the existing web app and run `installJanuaryFollowups` once. Confirm that `queueJanuaryFollowups` and `queueRetroactiveFollowups` are both listed under Triggers.

The January trigger checks pre-2027 sent cold enquiries on weekdays from January 4 through 15, between 10 and 11 AM IST. It queues at most ten new cards per day, once per recipient. The second week covers remaining reviews and retries. It removes its trigger after the window. Pending approvals expire after January 31 IST.

Each eligible thread must match the original Gmail message and have only the original or one additional outgoing message. The cooldown is four days after the original or seven after a reminder. Replies, suspected bounces, staffing agencies, skipped contacts and unverifiable conversations are excluded. A reply from a different address outside the thread can be missed. Skip the card if you already heard back.

Only **Approve & Send** authorizes a reply. Editing replaces the approval token. The handler rechecks Gmail and the attachment before sending, and never automatically retries an uncertain send. Check Gmail Sent before taking any manual action on a delivery error.

# Hosted Gmail self-test

This pilot uses a Google Apps Script time trigger to process a Telegram approval and email a PDF from Drive to the Google account running the script. The trigger checks Telegram every five minutes.

1. Use your existing outreach bot. If the local listener is running, let it finish handling any recent taps, then stop it with **Ctrl+C**. If you have pending actions, run `python run.py --telegram-poll` first and wait for their confirmations. During the hosted test, use only the new **Gmail self-test** card. Apps Script consumes updates for the bot during this time and only acts on that test card.
2. Upload your personal resume PDF to Google Drive under your sending Gmail account. Keep its sharing set to **Restricted**. Copy the file ID between `/d/` and the next slash in its Drive link.
3. In [Google Apps Script](https://script.google.com/), create a new project under that Gmail account. Replace the editor contents with [Code.gs](Code.gs) and save.
4. Open **Project Settings → Script Properties** and add:

   | Property | Value |
   | --- | --- |
   | `TELEGRAM_BOT_TOKEN` | Your existing outreach bot token from the local `.env` |
   | `TELEGRAM_CHAT_ID` | Your existing private Telegram chat ID from the local `.env` |
   | `RESUME_FILE_ID` | The ID of your private PDF in Drive |

5. In the editor, select and run `sendHostedTestCard`. When Google prompts for authorization, choose the Gmail account that owns the resume and review the requested permissions.
6. Select and run `installHostedTestTrigger` once. Then open Telegram and tap **Approve & Send Test**. Allow roughly five minutes for the trigger to run. Check Gmail for the test email and open the attachment to verify it.
7. After the test, open **Triggers** in Apps Script and delete the `pollHostedTest` trigger. Once its current execution has finished, you can restart the local listener.

The test sends one email to the Google account running the script. The card identifies the recipient and attachment. Repeat taps reuse the saved result. If delivery is uncertain, check Gmail Sent before clearing the `HOSTED_TEST` property to try again.

If a step fails, open **Executions** in Apps Script to see whether the trigger ran and what error was reported.
