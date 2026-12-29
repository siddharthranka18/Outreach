const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const vm = require('node:vm');

const now = Date.parse('2026-12-03T06:30:00Z');
let istDate = '2026-12-03';
class TestDate extends Date {
  constructor(...args) { super(...(args.length ? args : [now])); }
  static now() { return now; }
}
const header = ['local_job_id', 'job_url', 'job_status', 'gmail_status', 'draft_json',
  'last_delivery_run', 'canonical_job_key', 'outreach_mode', 'gmail_thread_id', 'sent_at_iso',
  'followup_count', 'followup_state_json', 'soft_entry_eligible', 'custom_notes'];
const rows = [];
const sheet = {
  getLastColumn: () => header.length,
  getMaxColumns: () => 26,
  getRange(number, column, width = 1, length = 1) {
    const row = number === 1 ? header : rows[number - 2];
    return {
      getValues: () => [row.slice(column - 1, column - 1 + length)],
      setValue: value => { row[column - 1] = value; },
      setValues: ([values]) => values.forEach((value, i) => { row[column - 1 + i] = value; }),
    };
  },
};
const values = new Map();
const properties = {
  getProperty: key => values.get(key),
  setProperty: (key, value) => values.set(key, value),
};
const legacyTrigger = {getHandlerFunction: () => 'checkAndQueueFollowUps'};
const triggers = [legacyTrigger];
const builder = {
  timeBased: () => builder,
  everyDays: days => { assert.equal(days, 1); return builder; },
  atHour: hour => { assert.equal(hour, 11); return builder; },
  inTimezone: zone => { assert.equal(zone, 'Asia/Kolkata'); return builder; },
  create: () => triggers.push({getHandlerFunction: () => 'queueRetroactiveFollowups'}),
};
const threads = new Map();
const sent = [], cards = [], telegramCalls = [];
const context = {
  console, Date: TestDate,
  SpreadsheetApp: {flush() {}},
  Utilities: {formatDate: () => istDate},
  Session: {getEffectiveUser: () => ({getEmail: () => 'owner@example.com'})},
  LockService: {getScriptLock: () => ({waitLock() {}, tryLock: () => true, releaseLock() {}})},
  ScriptApp: {
    getProjectTriggers: () => [...triggers],
    newTrigger: name => { assert.equal(name, 'queueRetroactiveFollowups'); return builder; },
    deleteTrigger: trigger => { triggers.splice(triggers.indexOf(trigger), 1); },
  },
  GmailApp: {
    getAliases: () => ['alias@example.com'],
    getThreadById: id => threads.get(id),
    search: (query, offset, cap) => {
      assert.equal(offset, 0);
      assert.equal(cap, 3);
      return [...threads.values()].filter(thread => query === `in:sent to:${thread.recipient}`);
    },
  },
};
vm.createContext(context);
vm.runInContext(fs.readFileSync('hosting/apps-script/Code.gs', 'utf8'), context);
const config = {chatId: '1', properties};
context.settings = () => config;
context.hostedHistory = () => ({sheet, rows});
context.jobKey = input => crypto.createHash('sha256').update(input).digest('hex').slice(0, 24);
context.telegram = (_, method, payload) => {
  telegramCalls.push({method, ...payload});
  if (method === 'sendMessage' && payload.text.startsWith('[Follow-Up')) cards.push(payload);
};

function lead(slug, {hours = 96, messages = 1, subject = 'Backend internship enquiry',
  stored = false, company = slug, body = `Hi ${company} team,\n\nCould I help with a software internship?`,
  from = 'alias@example.com', actualSubject = subject, status = 'sent'} = {}) {
  const recipient = `hello@${slug}.example`;
  const row = ['', `https://${slug}.example/#outreach-enquiry`, 'open', status,
    JSON.stringify({recipient, subject, body}), '', '', '', stored ? slug : '', '', '', '', '', 'keep'];
  rows.push(row);
  const thread = {recipient, messages, refresh() {}, getId: () => slug, getMessageCount: () => thread.messages,
    getMessages: () => Array.from({length: thread.messages}, (_, index) =>
      index ? {getId: () => `other-${index}`} : original)};
  const original = {
    isDraft: () => false, getId: () => `message-${slug}`, getFrom: () => from,
    getTo: () => recipient, getCc: () => '', getBcc: () => '', getDate: () => new Date(now - hours * 3600000),
    getSubject: () => actualSubject, getPlainBody: () => body,
    createDraftReplyAll(...args) {
      assert.equal(args.length, 1);
      return {getMessage: () => ({getThread: () => thread, getTo: () => recipient, getCc: () => '',
        getBcc: () => '', getId: () => 'reply-draft'}), send: () => sent.push([slug, args[0]]), deleteDraft() {}};
    },
  };
  threads.set(slug, thread);
  return {row, thread};
}

const young = lead('young', {hours: 95.99});
const saral = lead('saralrecruitments', {company: 'Saral'});
const agencyByName = lead('apex', {company: 'Apex Staffing Solutions'});
const ai = lead('ai-company', {subject: 'LLM internship enquiry'});
const backend = lead('backend-company', {stored: true, hours: 150, company: 'CircuitHub',
  body: 'Hi CircuitHub team,\n\nCircuitHub builds PCB manufacturing and supply chain software. Email us for details. ' +
    'I built SehatSaathi with FastAPI and hybrid RAG. My interests include AI, ML and NLP.'});
const replied = lead('replied', {messages: 2});
const mismatch = lead('unrelated', {actualSubject: 'Networking request'});
const inbound = lead('inbound', {from: 'stranger@example.com'});
const legacy = lead('legacy', {stored: true});
legacy.row[10] = 1;
legacy.row[11] = JSON.stringify({lastSent: '2026-12-01T05:00:00.000Z'});
const pending = lead('pending-original', {status: 'pending'});
for (let i = 0; i < 9; i++) lead(`other${i}`);

context.installFourDayFollowups();
context.installFourDayFollowups();
assert.deepEqual(triggers.map(trigger => trigger.getHandlerFunction()), ['queueRetroactiveFollowups']);
assert.equal(header[8], 'gmail_thread_id');
assert.equal(header[13], 'custom_notes');
assert.deepEqual(header.slice(14), ['followup_status', 'followup_sent_at', 'followup_draft_text', 'company_track']);
assert.equal(context.queueRetroactiveFollowups(), 8);
assert.equal(context.queueRetroactiveFollowups(), 0);
assert.equal(saral.row[14], 'excluded_agency');
assert.equal(agencyByName.row[14], 'excluded_agency');
assert.equal(replied.row[14], 'replied');
assert.equal(legacy.row[14], 'sent');
assert.equal(legacy.row[15], '2026-12-01T05:00:00.000Z');
for (const untouched of [young, mismatch, inbound, pending]) assert.equal(untouched.row[14], undefined);
assert.equal(ai.row[8], 'ai-company');
assert.equal(ai.row[17], 'ai');
assert.equal(backend.row[17], 'backend_systems');
assert.match(ai.row[16], /SehatSaathi with FastAPI, hybrid search, and reranking/);
assert.match(backend.row[16], /Notification Engine and Smart Airport Ride Pooling Backend/);
assert.doesNotMatch(backend.row[16], /SehatSaathi|RAG/);
assert.equal(context.classifyCompanyTrack('Modus builds AI sales agents for studios'), 'ai');
assert.equal(context.classifyCompanyTrack('Chatbot support. Email jobs@company.ai'), 'backend_systems');
assert.equal(context.classifyCompanyTrack('AI AI AI'), 'backend_systems');
assert.equal(context.classifyCompanyTrack('React dashboard and webhooks'), 'fullstack');
assert.equal(context.classifyCompanyTrack('Messaging webhooks and alerts'), 'backend_notifications');
assert.equal(context.companyTrackFromDraft({subject: 'RAG', company_track: 'fullstack'}), 'fullstack');
assert.match(context.fourDayFollowupBody({company: 'Studio', draft: {}}, 'fullstack'), /KarigarFlow/);
assert.match(context.fourDayFollowupBody({company: 'Studio', draft: {}}, 'backend_notifications'), /Node.js Notification Engine/);
assert.equal(sent.length, 0);
for (const card of cards) {
  const body = card.text.split('\n\n').slice(1).join('\n\n');
  assert.ok(body.split(/\s+/).length >= 35 && body.split(/\s+/).length <= 60);
  assert.match(body, /\n\nSiddharth$/);
  assert.match(body, /\?/);
  assert.doesNotMatch(body, /—|\bbump(?:ing)?\b|worth a quick look/i);
  assert.ok(card.reply_markup.inline_keyboard[0].every(button => Buffer.byteLength(button.callback_data) <= 64));
}

const chat = {id: 1, type: 'private'}, from = {id: 1};
const cb = (card, i) => ({data: card.reply_markup.inline_keyboard[0][i].callback_data,
  message: {chat, message_id: 1}, from});
context.handleTelegramUpdate(config, {callback_query: cb(cards[0], 1)}, true);
const editPrompt = telegramCalls.find(call => call.text?.startsWith('Edit four-day follow-up ')).text;
const revised = 'Would a focused RAG evaluation task over the next two days help?';
context.handleTelegramUpdate(config, {message: {
  chat, from, text: revised, reply_to_message: {from: {is_bot: true}, text: editPrompt},
}}, true);
assert.equal(ai.row[16], revised);
assert.match(context.handleFourDayFollowupAction(config, cb(cards[0], 0)), /no longer current/);
const revisedCard = cards.at(-1);
assert.equal(context.handleFourDayFollowupAction(config, {...cb(revisedCard, 0), from: {id: 2}}), null);
assert.match(context.handleFourDayFollowupAction(config, cb(revisedCard, 0)), /original thread/);
assert.equal(ai.row[14], 'sent');
assert.equal(ai.row[15], new Date(now).toISOString());
assert.deepEqual(sent, [['ai-company', revised]]);
assert.match(context.handleFourDayFollowupAction(config, cb(revisedCard, 0)), /no longer current/);

backend.thread.messages = 2;
assert.match(context.handleFourDayFollowupAction(config, cb(cards[1], 0)), /already has another message/);
assert.equal(backend.row[14], 'replied');
assert.match(context.handleFourDayFollowupAction(config, cb(cards[2], 2)), /skipped/);
assert.ok(telegramCalls.some(call => call.method === 'editMessageReplyMarkup'));
assert.equal(sent.length, 1);

istDate = '2026-12-04';
assert.equal(context.queueRetroactiveFollowups(), 3);
assert.equal(sent.length, 1);

const received = {recipient: 'hello@new-studio.example', subject: 'Software internship enquiry',
  body: 'I built KarigarFlow with React. Can I share a code sample?',
  source_url: 'https://new-studio.example/careers', attach_resume: false, first_touch_version: 1,
  company_track: 'fullstack'};
const url = 'https://new-studio.example/#outreach-enquiry';
sheet.appendRow = row => rows.push(row);
sheet.getLastRow = () => rows.length + 1;
assert.equal(context.validHostedDraft({...received, company_track: 'unsupported'}), false);
assert.equal(context.publishHostedCards({run_id: 'track-test', cards: [{job_url: url, draft: received}]}), 1);
const recorded = rows.at(-1);
assert.equal(recorded[17], 'fullstack');
assert.equal(JSON.parse(recorded[4]).company_track, 'fullstack');

recorded[4] = JSON.stringify({...received, body: 'My edited enquiry', user_edited: true});
assert.equal(context.publishHostedCards({run_id: 'track-change', cards: [
  {job_url: url, draft: {...received, company_track: 'backend_notifications'}},
]}), 1);
assert.equal(recorded[17], 'backend_notifications');
assert.equal(JSON.parse(recorded[4]).body, 'My edited enquiry');

// Exercise the seasonal campaign against the same webhook and sheet as the regular flow.
{
  vm.runInContext(fs.readFileSync('hosting/apps-script/JanuaryFollowups.gs', 'utf8'), context);
  rows.length = sent.length = telegramCalls.length = 0;
  threads.clear();
  properties.deleteProperty = key => values.delete(key);
  const digest = bytes => crypto.createHash('sha256').update(bytes).digest();
  const pdf = Buffer.from('%PDF-test');
  const hash = digest(pdf).toString('base64');
  properties.setProperty('JAN27_FILE_ID', 'example');
  properties.setProperty('JAN27_PDF_HASH', hash);
  const api = context.telegram;
  context.telegram = (config, method, request) => method === 'getFile'
    ? {file_path: 'document.pdf', file_size: pdf.length} : api(config, method, request);
  let data = pdf;
  context.UrlFetchApp = {fetch: () => ({getResponseCode: () => 200, getContent: () => data})};
  Object.assign(context.Utilities, {
    getUuid: crypto.randomUUID, newBlob: bytes => ({getBytes: () => bytes}),
    DigestAlgorithm: {SHA_256: 'SHA_256'}, computeDigest: (_, bytes) => digest(bytes),
    base64Encode: bytes => bytes.toString('base64'),
    formatDate: date => date.toISOString().slice(0, 10),
  });
  let time = '2027-01-03';
  context.Date = class extends Date {
    constructor(...args) { super(...(args.length ? args : [time])); }
    static now() { return Date.parse(time); }
  };
  context.GmailApp.search = query =>
    query.includes('from:hello@answered.') || query.includes('"hello@bounce.') ? [{}] : [];
  function cold(slug, status = 'sent') {
    const {row, thread} = lead(slug, {hours: 144, stored: true});
    row[14] = status;
    const original = thread.getMessages()[0];
    const messages = [original, {...original, getId: () => 'reminder'}];
    thread.getMessages = () => messages;
    original.createDraftReplyAll = (body, options) => ({
      getMessage: () => ({...original, getId: () => 'draft', getThread: () => thread,
        getAttachments: () => options.attachments}),
      send: () => sent.push([slug, body]), deleteDraft() {},
    });
    return {row, messages};
  }
  const fresh = cold('fresh', '');
  fresh.messages.pop();
  const late = cold('late');
  cold('skipme');
  cold('answered');
  cold('bounce');
  cold('excluded', 'skipped');
  cold('only-job').row[1] = 'https://example.com/jobs';
  cold('recent').messages[1].getDate = () => new Date('2027-01-02');
  for (let n = 0; n < 9; n++) cold('company' + n);
  const januaryCards = () => telegramCalls.filter(call => call.text?.startsWith('[January'));
  context.queueJanuaryFollowups();
  assert.equal(januaryCards().length, 0);
  time = '2027-01-04';
  assert.equal(context.previewJanuaryFollowups().eligible, 12);
  assert.equal(januaryCards().length, 0);
  context.queueJanuaryFollowups();
  context.queueJanuaryFollowups();
  assert.equal(januaryCards().length, 10);
  assert.equal(sent.length, 0);
  const [first, second, third] = januaryCards();
  const tap = (card, button, sender = from) => context.handleTelegramUpdate(config,
    {callback_query: {...cb(card, button), from: sender}}, true);
  tap(first, 0, {id: 99});
  tap(first, 1);
  const prompt = telegramCalls.find(call => call.text?.startsWith('January change '));
  context.handleTelegramUpdate(config, {message: {chat, from, text: revised,
    reply_to_message: {from: {is_bot: true}, text: prompt.text}}}, true);
  tap(first, 0);
  const edited = januaryCards().at(-1);
  data = Buffer.from('%PDF-replaced');
  tap(edited, 0);
  data = pdf;
  late.messages.push({getId: () => 'inbound'});
  tap(second, 0);
  tap(third, 2);
  tap(third, 0);
  assert.equal(sent.length, 0);
  tap(edited, 0);
  tap(edited, 0);
  assert.deepEqual(sent, [['fresh', revised]]);
  time = '2027-01-05';
  assert.equal(context.queueJanuaryFollowups().queued, 2);
  assert.equal(sent.length, 1);
}
