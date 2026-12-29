// A single post-holiday campaign. Only a private Telegram callback can send.
const JAN27 = {prefix: 'JAN27_', first: '2027-01-04', end: '2027-01-15', limit: 10};

function installJanuaryFollowups() {
  const config = settings();
  if (config.properties.getProperty(FOUR_DAY_FOLLOWUPS) !== '1') {
    throw new Error('Enable four-day follow-ups first to prevent concurrent legacy reminders.');
  }
  fourDayFollowupHistory();
  const pdf = januaryResume(config);
  const handler = 'queueJanuaryFollowups';
  if (!ScriptApp.getProjectTriggers().some(t => t.getHandlerFunction() === handler)) {
    ScriptApp.newTrigger(handler).timeBased().everyDays(1).atHour(10).inTimezone('Asia/Kolkata').create();
  }
  console.log('January review scheduled at 10-11 AM IST. Verified PDF ' + pdf.hash);
}

// Use the private Telegram document already reviewed by the owner.
// Never fall back to a different Drive attachment.
function januaryResume(config) {
  const fileId = config.properties.getProperty('JAN27_FILE_ID');
  const hash = config.properties.getProperty('JAN27_PDF_HASH');
  if (!fileId || !hash) throw new Error('Set JAN27_FILE_ID and JAN27_PDF_HASH first.');
  const info = telegram(config, 'getFile', {file_id: fileId});
  if (!info.file_path || info.file_size > 10 * 1024 * 1024) throw new Error('Invalid January PDF.');
  let response;
  try {
    response = UrlFetchApp.fetch('https://api.telegram.org/file/bot' + config.token + '/' + info.file_path,
      {muteHttpExceptions: true});
  } catch (_) {
    throw new Error('Cannot retrieve January PDF.');
  }
  const bytes = response.getContent();
  if (response.getResponseCode() !== 200 || String.fromCharCode(...bytes.slice(0, 5)) !== '%PDF-' ||
      Utilities.base64Encode(Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, bytes)) !== hash) {
    throw new Error('January PDF failed verification.');
  }
  return {hash, blob: Utilities.newBlob(bytes, 'application/pdf', 'Siddharth_Ranka_Resume.pdf')};
}

function januaryDay(date = new Date()) {
  return Utilities.formatDate(date, 'Asia/Kolkata', 'yyyy-MM-dd');
}

function januaryCandidates(history) {
  const {columns, rows} = history;
  const owners = new Set([Session.getEffectiveUser().getEmail(), ...GmailApp.getAliases()].flatMap(followupAddresses));
  const contacts = new Map();
  const blocked = new Set();
  rows.forEach((row, index) => {
    if (!/\/#outreach-enquiry(?:-technical)?$/.test(row[1]) || row[columns.gmail_status - 1] !== 'sent') return;
    let contact;
    try { contact = fourDayContact(row, columns); } catch (_) { return; }
    if (!contact || owners.has(contact.recipient)) return;
    const status = String(row[columns.followup_status - 1] || '');
    const prior = previousFollowup(row);
    if (contact.agency || !['open', 'applied'].includes(row[2]) ||
        !['', 'pending', 'sent', 'jan_pending'].includes(status) ||
        prior.status === 'skipped' || Number(row[TRACK.count - 1] || 0) > 1 ||
        /^(?:no[-_.]?reply|do[-_.]?not[-_.]?reply|postmaster|mailer-daemon)@/.test(contact.recipient)) {
      blocked.add(contact.recipient);
      return;
    }
    // One conversation per address. Prefer the latest entry in the append-only history.
    contacts.set(contact.recipient, {row, number: index + 2, contact, owners, status, columns,
      threadId: String(row[columns.gmail_thread_id - 1] || ''), prior});
  });
  return [...contacts.values()].filter(c => !blocked.has(c.contact.recipient));
}

function januaryCheck(candidate, now = Date.now()) {
  const {contact, owners, threadId, prior, status, row, columns} = candidate;
  const match = findFourDayFollowupThread(threadId, contact, owners);
  if (!match) return {reason: 'unverified'};
  const {thread, original} = match;
  const messages = thread.getMessages();
  const recipient = contact.recipient;
  if (januaryDay(original.getDate()) >= '2027-01-01') return {reason: 'newYear'};
  if (!messages.length || messages.length > 2 || messages.some(m => {
    const from = followupAddresses(m.getFrom());
    const to = [m.getTo(), m.getCc(), m.getBcc()].flatMap(followupAddresses);
    return m.isDraft() || from.length !== 1 || !owners.has(from[0]) ||
      !to.includes(recipient) || to.some(a => a !== recipient && !owners.has(a));
  })) return {reason: 'changed'};
  if (messages.length === 1 && (status === 'sent' || prior.status === 'sent' ||
      row[columns.followup_sent_at - 1])) return {reason: 'unverified'};
  const latest = messages[messages.length - 1].getDate().getTime();
  const delay = messages.length === 2 ? 7 * 86400000 : FOLLOWUP_AGE_MS;
  if (!(now - latest >= delay)) return {reason: 'cooldown'};
  // Also catch direct responses in a different thread, including spam and trash.
  const after = Math.floor(original.getDate().getTime() / 1000) - 1;
  const query = 'in:anywhere after:' + after;
  if (GmailApp.search(query + ' from:' + recipient, 0, 1).length ||
      GmailApp.search(query + ' {from:mailer-daemon from:postmaster subject:"Delivery Status Notification" subject:undeliverable} "' +
        recipient + '"', 0, 1).length) return {reason: 'responseOrBounce'};
  const ids = messages.map(m => m.getId());
  return {original, thread, ids, fingerprint: jobKey(JSON.stringify(
    [row[1], recipient, thread.getId(), ids, contact.draft.subject]))};
}

function januaryBody(candidate, day) {
  const {contact, row, columns} = candidate;
  const track = row[columns.company_track - 1] || companyTrackFromDraft(contact.draft);
  const work = {
    ai: 'backend or applied AI work, especially search and retrieval',
    backend_notifications: 'backend work around notifications and real-time updates',
    fullstack: 'building APIs and the web features that use them',
    backend_systems: 'backend development and API design',
  };
  const name = contact.company.replace(/\s+/g, ' ').slice(0, 65);
  const greeting = day <= '2027-01-08' ? 'Happy New Year! ' : '';
  return 'Hi ' + name + ' team,\n\n' + greeting +
    'I wanted to check back about a software internship at ' + name +
    '. I\'d be especially interested in ' + (work[track] || work.backend_systems) +
    ', and I\'m open to other engineering work too.\n\n' +
    'I\'ve attached my updated resume. Is your team considering interns this semester?\n\n' +
    'Thanks,\nSiddharth Ranka\nhttps://github.com/siddharthranka18\nhttps://www.linkedin.com/in/siddharth-ranka/';
}

function januaryCard(config, state) {
  const id = jobKey(state.recipient) + ':' + state.version;
  telegram(config, 'sendMessage', {
    chat_id: config.chatId, link_preview_options: {is_disabled: true},
    text: '[January follow-up | Gmail reply | Updated resume PDF]\nTo: ' + state.recipient +
      '\nSubject: Re: ' + state.subject + '\n\n' + state.body,
    reply_markup: {inline_keyboard: [[
      {text: 'Approve & Send', callback_data: 'jan_send:' + id},
      {text: 'Edit', callback_data: 'jan_edit:' + id},
      {text: 'Skip', callback_data: 'jan_skip:' + id},
    ]]},
  });
}

function previewJanuaryFollowups() {
  return januaryScan(true);
}

function queueJanuaryFollowups() {
  const day = januaryDay();
  if (day > JAN27.end) {
    for (const trigger of ScriptApp.getProjectTriggers()) {
      if (trigger.getHandlerFunction() === 'queueJanuaryFollowups') ScriptApp.deleteTrigger(trigger);
    }
    return;
  }
  if (day < JAN27.first || [0, 6].includes(new Date(day).getUTCDay())) return;
  return januaryScan(false);
}

function januaryScan(preview) {
  const config = settings();
  const props = config.properties;
  const day = januaryDay();
  const now = preview ? Math.max(Date.now(), Date.parse(JAN27.first + 'T10:00:00+05:30')) : Date.now();
  if (!preview && (day < JAN27.first || day > JAN27.end)) return;
  const pdf = januaryResume(config);
  const history = fourDayFollowupHistory();
  const candidates = januaryCandidates(history);
  const counts = {candidates: candidates.length, eligible: 0, queued: 0, errors: 0};
  const budget = JAN27.prefix + day;
  for (const candidate of candidates) {
    if (!preview && Number(props.getProperty(budget)) >= JAN27.limit) break;
    const {contact, row, number, columns} = candidate;
    const key = JAN27.prefix + jobKey(contact.recipient);
    if (props.getProperty(key)) continue;
    try {
      const check = januaryCheck(candidate, now);
      if (check.reason) {
        counts[check.reason] = (counts[check.reason] || 0) + 1;
        continue;
      }
      counts.eligible++;
      if (preview) continue;
      // Keep Gmail searches outside the webhook lock. Recheck the row under lock.
      const lock = LockService.getScriptLock();
      lock.waitLock(10000);
      try {
        const used = Number(props.getProperty(budget) || 0);
        if (used >= JAN27.limit || props.getProperty(key)) continue;
        const current = history.sheet.getRange(number, 1, 1, history.sheet.getLastColumn()).getValues()[0];
        if ([1, 2, 3, 4, columns.followup_status - 1, columns.gmail_thread_id - 1].some(i => current[i] !== row[i])) continue;
        const status = history.sheet.getRange(number, columns.followup_status);
        const state = {recipient: contact.recipient, subject: contact.draft.subject,
          body: januaryBody(candidate, day), hash: pdf.hash, fingerprint: check.fingerprint,
          version: jobKey(Utilities.getUuid()).slice(0, 16), status: 'pending'};
        status.setValue('jan_pending');
        SpreadsheetApp.flush();
        try {
          props.setProperty(key, JSON.stringify(state));
          props.setProperty(budget, String(used + 1));
          januaryCard(config, state);
          counts.queued++;
        } catch (error) {
          props.deleteProperty(key);
          props.setProperty(budget, String(used));
          status.setValue(candidate.status);
          throw error;
        }
      } finally {
        SpreadsheetApp.flush();
        lock.releaseLock();
      }
    } catch (_) {
      counts.errors++;
    }
  }
  console.log('January review ' + JSON.stringify(counts));
  if (!preview && (counts.errors || day === JAN27.first || day === JAN27.end)) {
    telegram(config, 'sendMessage', {chat_id: config.chatId, text: 'January follow-ups: ' + counts.queued +
      ' cards queued this run. ' + counts.errors + ' checks failed. Only approved emails are sent.'});
  }
  return counts;
}

function handleJanuaryUpdate(config, update, acknowledged) {
  const cb = update.callback_query;
  const message = cb ? cb.message : update.message;
  const action = cb ? /^jan_(send|edit|skip):([a-f0-9]{24}):([a-f0-9]{16})$/.exec(cb.data || '')
    : /^January (change) ([a-f0-9]{24}):([a-f0-9]{16})\n/.exec(message?.reply_to_message?.text || '');
  if (!action) return false;
  if (message?.chat?.type !== 'private' || String(message.chat.id) !== config.chatId ||
      String((cb || message).from?.id) !== config.chatId || (!cb && !message.reply_to_message.from?.is_bot)) return true;
  if (cb && !acknowledged) {
    try { telegram(config, 'answerCallbackQuery', {callback_query_id: cb.id}); } catch (_) {}
  }
  let feedback;
  try {
    feedback = januaryAction(config, action, message);
  } catch (_) {
    feedback = 'January follow-up could not be completed. Check Gmail Sent before retrying.';
  }
  if (feedback) telegram(config, 'sendMessage', {chat_id: config.chatId, text: feedback});
  return true;
}

// Called only inside the existing webhook/poller lock.
function januaryAction(config, [, mode, id, version], message) {
  const key = JAN27.prefix + id;
  const state = JSON.parse(config.properties.getProperty(key) || 'null');
  if (!state || state.status !== 'pending' || state.version !== version || jobKey(state.recipient) !== id) {
    return 'This January card has expired or was already handled.';
  }
  const day = januaryDay();
  if (day < JAN27.first || day > '2027-01-31') return 'January approvals are closed.';
  const history = fourDayFollowupHistory();
  const candidate = januaryCandidates(history).find(c => c.contact.recipient === state.recipient && c.status === 'jan_pending');
  if (!candidate) return 'Original outreach changed. No follow-up sent.';
  const {sheet, columns} = history;
  const save = status => {
    config.properties.setProperty(key, JSON.stringify({...state, status}));
    sheet.getRange(candidate.number, columns.followup_status).setValue('jan_' + status);
    SpreadsheetApp.flush();
  };
  if (mode === 'skip') {
    save('skipped');
    return 'Skipped January follow-up to ' + state.recipient;
  }
  if (mode === 'edit') {
    telegram(config, 'sendMessage', {chat_id: config.chatId, reply_markup: {force_reply: true},
      text: 'January change ' + id + ':' + version + '\nReply with the new email body including your signature.'});
    return;
  }
  if (mode === 'change') {
    const body = (message.text || '').trim();
    if (!body || body.length > 1800 || body.startsWith('=')) return 'Reply with a plain-text body up to 1,800 characters.';
    const edited = {...state, body, version: jobKey(Utilities.getUuid()).slice(0, 16)};
    config.properties.setProperty(key, JSON.stringify(edited));
    try { januaryCard(config, edited); } catch (error) {
      config.properties.setProperty(key, JSON.stringify(state));
      throw error;
    }
    return;
  }
  if (mode !== 'send') return 'Invalid January action.';
  const pdf = januaryResume(config);
  if (pdf.hash !== state.hash) return 'The resume changed. This approval is blocked.';
  const check = januaryCheck(candidate);
  if (check.reason || check.fingerprint !== state.fingerprint) {
    save('blocked');
    return 'The conversation changed or could not be verified. No email sent.';
  }
  const reply = check.original.createDraftReplyAll(state.body, {attachments: [pdf.blob]});
  let attempted = false;
  try {
    const draft = reply.getMessage();
    const addresses = [draft.getTo(), draft.getCc(), draft.getBcc()].flatMap(followupAddresses);
    const attachments = draft.getAttachments();
    check.thread.refresh();
    const ids = check.thread.getMessages().map(m => m.getId()).filter(mid => mid !== draft.getId());
    if (draft.getThread().getId() !== check.thread.getId() || JSON.stringify(ids) !== JSON.stringify(check.ids) ||
        !addresses.includes(state.recipient) || addresses.some(a => a !== state.recipient && !candidate.owners.has(a)) ||
        attachments.length !== 1 || Utilities.base64Encode(Utilities.computeDigest(
          Utilities.DigestAlgorithm.SHA_256, attachments[0].getBytes())) !== state.hash) {
      save('blocked');
      return 'Thread, recipient or PDF changed. No email sent.';
    }
    save('sending');
    attempted = true;
    try {
      reply.send();
    } catch (_) {
      save('uncertain');
      return 'Delivery uncertain. Check Gmail Sent. Automatic retries are disabled.';
    }
    sheet.getRange(candidate.number, columns.followup_sent_at).setValue(new Date().toISOString());
    save('sent');
    return 'Gmail accepted your January follow-up with the updated resume for ' + state.recipient;
  } finally {
    if (!attempted) reply.deleteDraft();
  }
}
