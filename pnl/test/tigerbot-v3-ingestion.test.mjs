import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { request } from 'node:http';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { canonical, digest, validateResearch } from '../lib/schema.mjs';
import { publishRecord } from '../publish.mjs';
import { createPnlServer } from '../server.mjs';
import { DECISION_REPORT_MAX_BYTES, renderDecisionReport } from '../lib/decision-report.mjs';
import { modelResearchFixture } from './model-fixture.mjs';

const FULL_TOKEN = 'full-test-only-pnl-token-do-not-use-in-production';
const RESEARCH_TOKEN = 'research-test-only-pnl-token-do-not-use-in-production';
const RESEARCH = '/api/v1/research';
const ACCOUNT = '/api/v1/records';

function v3Fixture(overrides = {}) {
  const old = modelResearchFixture({
    idempotencyKey: 'tigerbot-v3-test-only',
    runId: 'run-' + '1'.repeat(32),
    asOf: '2026-01-05T21:00:00Z',
  });
  return {
    ...old,
    schemaVersion: 3,
    model: {
      ...old.model,
      search_mode: 'intelligence_source_registry',
      acquisition_contract: 'tiger.intelligence-acquisition.v2',
      bundle_id: 'bundle_' + 'b'.repeat(32),
      search_count: 4,
      fetch_count: 6,
      source_requests: 17,
    },
    ...overrides,
  };
}

function withStageCounts(record, stageCounts) {
  const callCount = Object.values(stageCounts).reduce((total, count) => total + count, 0);
  const responseIds = Array.from({ length: callCount }, (_, index) =>
    `00000000-0000-4000-a000-${index.toString(16).padStart(12, '0')}`);
  return {
    ...record,
    model: { ...record.model, stage_counts: stageCounts, call_count: callCount, response_ids: responseIds },
  };
}

async function directory(t) {
  const path = await mkdtemp(join(tmpdir(), 'tiger-pnl-v3-'));
  let service;
  t.after(async () => {
    try { await service?.app.close(); }
    finally { await rm(path, { recursive: true, force: true }); }
  });
  return {
    path,
    async start(researchToken) {
      service = await serve(path, researchToken);
      return service;
    },
  };
}

async function serve(dataDir, researchToken) {
  const app = await createPnlServer({ dataDir, token: FULL_TOKEN, researchToken });
  await new Promise(resolve => app.server.listen(0, '127.0.0.1', resolve));
  const baseUrl = `http://127.0.0.1:${app.server.address().port}`;
  const get = (path, token) => fetch(baseUrl + path, { headers: token ? { Authorization: `Bearer ${token}` } : {} });
  const post = (path, token, body) => fetch(baseUrl + path, {
    method: 'POST',
    headers: { Authorization: `Bearer ${token}`, 'Content-Type': 'application/json', 'Idempotency-Key': body.idempotencyKey },
    body: JSON.stringify(body),
  });
  return { app, baseUrl, get, post };
}

test('v3 validates the exact completed intake shape and keeps v2 proof semantics', () => {
  const original = v3Fixture();
  assert.doesNotThrow(() => validateResearch(original));
  assert.doesNotThrow(() => validateResearch(v3Fixture({
    model: { ...original.model, release: 'DeepSeek-V5.1-Flash-2027' },
  })));
  assert.doesNotThrow(() => validateResearch(v3Fixture({
    model: { ...original.model, search_count: 0, fetch_count: 0, source_requests: 0 },
  })));
  const models = [
    { search_mode: 'provider_native_search' },
    { acquisition_contract: 'anything-else' },
    { bundle_id: 'bundle_forged' },
    { search_count: '4' },
    { fetch_count: -1 },
    { source_requests: Number.MAX_SAFE_INTEGER + 1 },
    { release: 'DeepSeek-V5.1-Pro-2027' },
    { required_stages: [] },
    { model: 'different-model' },
    { hidden_field: 'not part of the public contract' },
  ];
  for (const changes of models) assert.throws(() => validateResearch(v3Fixture({
    model: { ...original.model, ...changes },
  })), { status: 422 });
  for (const changes of [
    { schemaVersion: 2 },
    { status: 'completed_degraded' },
    { runId: 'wrong-run-identifier' },
    { dataAsOf: '2026-01-02T21:00:00Z' },
    { dataAsOf: '2026-01-03' },
    { modelMode: 'disabled' },
    { executionMode: 'live' },
    { account: {} },
  ]) assert.throws(() => validateResearch(v3Fixture(changes)), { status: 422 });
  assert.doesNotThrow(() => validateResearch(modelResearchFixture()));
});

test('V3 accepts the observed 542 responses without changing V2 proof limits', () => {
  const original = v3Fixture();
  const liveShape = withStageCounts(original, { ...original.model.stage_counts, 'clean.llm_semantic': 538 });
  assert.equal(liveShape.model.call_count, 542);
  assert.doesNotThrow(() => validateResearch(liveShape));
  assert.throws(() => validateResearch({
    ...liveShape, model: { ...liveShape.model, response_ids: Array(542).fill(liveShape.model.response_ids[0]) },
  }), /unique provider identity/);
  assert.throws(() => validateResearch({
    ...liveShape, model: { ...liveShape.model, call_count: 541 },
  }), /counts must reconcile/);

  const legacy = modelResearchFixture();
  const legacyBoundary = Object.fromEntries(legacy.model.required_stages.map(stage => [stage, 100]));
  assert.doesNotThrow(() => validateResearch(withStageCounts(legacy, legacyBoundary)));
  assert.throws(() => validateResearch(withStageCounts(legacy, {
    ...legacy.model.stage_counts, 'clean.llm_semantic': 101,
  })), /stage_counts.*outside its numeric range/);
});

test('V3 accepts 10,000 responses through HTTP and rejects larger proof counts', async t => {
  const original = v3Fixture();
  const boundary = withStageCounts(original, { ...original.model.stage_counts, 'clean.llm_semantic': 9_996 });
  assert.equal(boundary.model.call_count, 10_000);
  const { get, post } = await (await directory(t)).start(RESEARCH_TOKEN);
  assert.equal((await post(RESEARCH, RESEARCH_TOKEN, boundary)).status, 201);
  const { receipt } = await (await get(`${RESEARCH}/receipts/${boundary.idempotencyKey}`, RESEARCH_TOKEN)).json();
  assert.equal(receipt.payloadHash, digest(boundary));
  const dashboard = await (await get('/api/public/dashboard')).json();
  assert.equal(dashboard.research.latest.model.response_count, 10_000);
  assert.equal(Object.hasOwn(dashboard.research.latest.model, 'response_ids'), false);

  assert.throws(() => validateResearch(withStageCounts(original, {
    ...original.model.stage_counts, 'clean.llm_semantic': 9_997,
  })), /call_count.*outside its numeric range/);
  assert.throws(() => validateResearch({
    ...boundary,
    model: { ...boundary.model, response_ids: [...boundary.model.response_ids, 'extra-test-response'] },
  }), /response_ids must be an array of at most 10000 items/);
});

test('dedicated token can publish and read back v3 research only, while legacy and account routes retain owner scope', async t => {
  const storage = await directory(t);
  const { app, baseUrl, get, post } = await storage.start(RESEARCH_TOKEN);
  const account = {
    schemaVersion: 1, idempotencyKey: 'tiger-pnl-account-test-only',
    asOf: '2026-01-02T21:00:00Z', account: { label: 'TEST FIXTURE', currency: 'USD', nav: 100, cash: 100 },
    positions: [], trades: [], decisions: [], netExternalFlow: 0,
    provenance: { kind: 'operator_attested', evidenceSha256: digest('only a fixture'), sourceRef: 'record-test-only', attestedBy: 'test-fixture' },
  };
  const old = modelResearchFixture();
  const research = v3Fixture();
  assert.equal((await post(ACCOUNT, RESEARCH_TOKEN, account)).status, 401);
  assert.equal((await post(ACCOUNT, FULL_TOKEN, account)).status, 201);
  assert.equal((await get(`/api/v1/receipts/${account.idempotencyKey}`, RESEARCH_TOKEN)).status, 401);
  assert.equal((await get(`/api/v1/receipts/${account.idempotencyKey}`, FULL_TOKEN)).status, 200);
  assert.equal((await post(RESEARCH, RESEARCH_TOKEN, old)).status, 403);
  assert.equal((await post(RESEARCH, FULL_TOKEN, old)).status, 201);
  assert.equal((await get(`${RESEARCH}/receipts/${old.idempotencyKey}`, RESEARCH_TOKEN)).status, 404);
  assert.equal((await get(`${RESEARCH}/receipts/${old.idempotencyKey}`, FULL_TOKEN)).status, 200);
  assert.equal((await post(RESEARCH, FULL_TOKEN, research)).status, 403);
  const accepted = await publishRecord({
    baseUrl, token: RESEARCH_TOKEN, record: research, research: true, allowLocalHttp: true,
  });
  assert.equal(accepted.sequence, 2);
  assert.equal(accepted.payloadHash, digest(research));
  assert.equal((await get(`${RESEARCH}/receipts/${research.idempotencyKey}`)).status, 401);
  assert.equal((await get(`${RESEARCH}/receipts/${research.idempotencyKey}`, FULL_TOKEN)).status, 200);
  const replay = await post(RESEARCH, RESEARCH_TOKEN, research);
  assert.equal(replay.status, 200);
  assert.equal((await replay.json()).receipt.replayed, true);
  assert.equal((await post(RESEARCH, RESEARCH_TOKEN, { ...research, summary: 'Different fixture payload.' })).status, 409);
  assert.equal((await post(RESEARCH, RESEARCH_TOKEN, {
    ...research, idempotencyKey: 'tiger-v3-duplicate-run', asOf: '2026-01-06T21:00:00Z',
  })).status, 409);
  const dashboard = await (await get('/api/public/dashboard')).json();
  assert.equal(dashboard.research.latest.schemaVersion, 3);
  assert.equal(dashboard.research.latest.runId, research.runId);
  assert.equal(dashboard.latest.account.cash, account.account.cash);
  assert.equal(app.ledger.entries.length, 1);
  assert.equal(app.researchLedger.entries.length, 2);
});

test('omitting the dedicated token closes v3 writes and configuring an equivalent token fails startup', async t => {
  const storage = await directory(t);
  for (const researchToken of [FULL_TOKEN, 'short', '']) {
    await assert.rejects(createPnlServer({
      dataDir: storage.path, token: FULL_TOKEN, researchToken,
    }), /distinct whitespace-free secret/);
  }
  const { post } = await storage.start();
  assert.equal((await post(RESEARCH, FULL_TOKEN, v3Fixture())).status, 403);
  assert.equal((await post(RESEARCH, RESEARCH_TOKEN, v3Fixture())).status, 401);
  assert.equal((await post(RESEARCH, FULL_TOKEN, modelResearchFixture())).status, 201);
});

test('v1 and v2 chains remain byte-identical after a v3 append and a restart', async t => {
  const storage = await directory(t);
  const records = join(storage.path, 'research', 'records');
  await mkdir(records, { recursive: true });
  const old = {
    schemaVersion: 1, idempotencyKey: 'tiger-pnl-history-test-only', asOf: '2026-01-02T21:00:00Z',
    runId: 'test-only-old-run', receiptHash: digest('TEST ONLY historical receipt'), dataAsOf: '2026-01-02',
    executionMode: 'paper', status: 'completed_degraded', modelMode: 'disabled',
    universeSize: 0, summary: 'Historical fixture only.', decisions: [],
  };
  const body = {
    sequence: 1, acceptedAt: '2026-01-02T22:00:00Z', previousHash: '0'.repeat(64),
    payloadHash: digest(old), record: old,
  };
  const v1 = canonical({ ...body, hash: digest(body) });
  await writeFile(join(records, '000000000001.json'), v1);
  const first = await serve(storage.path, RESEARCH_TOKEN);
  let v2;
  try {
    assert.equal((await first.post(RESEARCH, FULL_TOKEN, old)).status, 200);
    assert.equal((await first.post(RESEARCH, FULL_TOKEN, modelResearchFixture())).status, 201);
    v2 = await readFile(join(records, '000000000002.json'), 'utf8');
    assert.equal((await first.post(RESEARCH, RESEARCH_TOKEN, v3Fixture())).status, 201);
  } finally {
    await first.app.close();
  }
  const reopened = await storage.start(RESEARCH_TOKEN);
  assert.deepEqual(reopened.app.researchLedger.entries.map(({ record }) => record.schemaVersion), [1, 2, 3]);
  assert.equal(await readFile(join(records, '000000000001.json'), 'utf8'), v1);
  assert.equal(await readFile(join(records, '000000000002.json'), 'utf8'), v2);
});

const DECISION = '/api/public/decision-report';
const ARTIFACT = '/api/v1/research/decision-report/';
const reportDigest = bytes => createHash('sha256').update(bytes).digest('hex');
function decisionHtml(label, extra = '') {
  return Buffer.from("<html><head><style>body{margin:0}</style></head><body><div id='tab-daily'>"
    + "<button onclick='showDaily(\"stock\")'>个股深度报告</button>"
    + "<div id='daily-pane-today'><h2>今日选股漏斗 " + label + '</h2>' + extra + '</div>'
    + "<div id='daily-pane-stock'>个股精选清单</div><div id='daily-pane-history'>策略验证</div></div>"
    + "<div id='tab-sim'>PRIVATE_SIM_TAB</div><div id='tab-philosophy'>OTHER_TAB</div>"
    + "<script>window.ORIGINAL_SCRIPT_MUST_NOT_EXECUTE = true;</script></body></html>");
}

test('decision report uses the verified artifact, preserves existing endpoints, and is replay-safe across restart', async t => {
  const temp = await directory(t);
  let { app, baseUrl, get, post } = await temp.start(RESEARCH_TOKEN);
  assert.deepEqual(await (await get(DECISION + '/meta')).json(), { report: null });
  assert.equal((await get(DECISION)).status, 404);

  const artifact = decisionHtml('first');
  const first = v3Fixture({ reportSha256: reportDigest(artifact) });
  const path = ARTIFACT + first.idempotencyKey;
  const put = (url, token, bytes, contentType = 'text/html; charset=utf-8') =>
    fetch(baseUrl + url, { method: 'PUT', headers: { Authorization: 'Bearer ' + token, 'Content-Type': contentType }, body: bytes });
  assert.equal((await put(path, '', artifact)).status, 401);
  assert.equal((await put(path, FULL_TOKEN, artifact)).status, 403);
  assert.equal((await put(path, RESEARCH_TOKEN, artifact)).status, 404);
  assert.equal((await post(RESEARCH, RESEARCH_TOKEN, first)).status, 201);
  assert.equal((await get(path, RESEARCH_TOKEN)).status, 404);
  assert.equal((await put(path, RESEARCH_TOKEN, decisionHtml('altered'))).status, 422);
  assert.equal((await put(path, RESEARCH_TOKEN, artifact, 'text/plain')).status, 415);
  const oversizedStatus = await new Promise((resolve, reject) => {
    const outgoing = request(baseUrl + path, { method: 'PUT', headers: {
      Authorization: 'Bearer ' + RESEARCH_TOKEN, 'Content-Type': 'text/html',
      'Content-Length': DECISION_REPORT_MAX_BYTES + 1,
    } }, response => { response.resume(); resolve(response.statusCode); });
    outgoing.on('error', reject);
    outgoing.flushHeaders();
  });
  assert.equal(oversizedStatus, 413);
  const results = await Promise.all([put(path, RESEARCH_TOKEN, artifact), put(path, RESEARCH_TOKEN, artifact)]);
  assert.deepEqual(results.map(response => response.status).sort(), [200, 201]);
  const report = { runId: first.runId, marketDate: first.dataAsOf, sha256: first.reportSha256 };
  assert.deepEqual(await (await get(path, RESEARCH_TOKEN)).json(), { status: 'published', ...report });
  assert.equal((await get(path)).status, 401);
  const html = await get(DECISION);
  assert.equal(html.status, 200);
  assert.equal(html.headers.has('x-frame-options'), false);
  assert.match(html.headers.get('content-security-policy'), /sandbox allow-scripts.*frame-ancestors 'self'/);
  assert.match(html.headers.get('content-security-policy'), /script-src 'sha256-/);
  assert.match(html.headers.get('content-security-policy'), /style-src-elem 'sha256-/);
  const page = await html.text();
  assert.match(page, /今日选股漏斗 first/);
  assert.doesNotMatch(page, /PRIVATE_SIM_TAB|OTHER_TAB|ORIGINAL_SCRIPT_MUST_NOT_EXECUTE/);
  assert.equal((await get('/')).headers.get('x-frame-options'), 'DENY');
  const dashboard = await (await get('/api/public/dashboard')).json();
  assert.equal(dashboard.research.latest.runId, first.runId);
  assert.equal(Object.hasOwn(dashboard.research.latest, 'reportSha256'), false);

  const secondHtml = decisionHtml('later');
  const second = v3Fixture({ asOf: '2026-01-06T21:00:00Z', dataAsOf: '2026-01-06',
    runId: 'run-' + '2'.repeat(32), idempotencyKey: 'tigerbot-v3-test-later', decisions: [], executionDecisions: [],
    reportSha256: reportDigest(secondHtml) });
  assert.equal((await post(RESEARCH, RESEARCH_TOKEN, second)).status, 201);
  assert.deepEqual(await (await get(DECISION + '/meta')).json(), { report });
  assert.equal((await put(ARTIFACT + second.idempotencyKey, RESEARCH_TOKEN, secondHtml)).status, 201);
  assert.equal((await put(path, RESEARCH_TOKEN, artifact)).status, 200);
  assert.match(await (await get(DECISION)).text(), /今日选股漏斗 later/);

  await app.close();
  ({ app, baseUrl, get, post } = await temp.start(RESEARCH_TOKEN));
  assert.deepEqual(await (await get(DECISION + '/meta')).json(), {
    report: { runId: second.runId, marketDate: second.dataAsOf, sha256: second.reportSha256 },
  });
  assert.match(await (await get(DECISION)).text(), /今日选股漏斗 later/);
});

test('decision projection rejects active content inside the embedded body and validates new hash field', () => {
  for (const markup of [
    '<script></script>', '<iframe src="#internal"></iframe>', '<img src="https://example.test/image.jpg">',
    '<svg onload="unapproved()">', '<a href="javascript:unapproved()">evidence</a>', '<img srcset="x">',
    '<div onClick="unapproved()">x</div>',
  ]) {
    assert.throws(() => renderDecisionReport(decisionHtml('valid start', markup)), { code: 'INVALID_DECISION_REPORT' });
  }
  assert.doesNotThrow(() => renderDecisionReport(decisionHtml('supported source and picker',
    '<a href="http://example.test/public-record">原始来源</a>'
    + '<svg><defs><radialGradient id="badge"><stop offset="0%"/></radialGradient></defs></svg>')));
  assert.throws(() => renderDecisionReport(Buffer.from('ordinary text')), { code: 'INVALID_DECISION_REPORT' });
  assert.throws(() => validateResearch(v3Fixture({ reportSha256: '0'.repeat(64) })), { status: 422 });
  assert.throws(() => validateResearch({ ...modelResearchFixture(), reportSha256: 'a'.repeat(64) }), { status: 422 });
});

test('failed daily study is visible independently of the research ledger and survives restart', async t => {
  const dir = await directory(t);
  const site = await dir.start(RESEARCH_TOKEN);
  const put = (value, token) => fetch(site.baseUrl + '/api/v1/research/daily-status', {
    method:'PUT', headers:{Authorization:'Bearer ' + token,'Content-Type':'application/json'}, body:JSON.stringify(value)});
  const notice = {reportDate:'2026-12-05',code:'MODEL_OUTPUT_TRUNCATED'};
  assert.equal((await put(notice,'wrong')).status,401);
  assert.equal((await put(notice,FULL_TOKEN)).status,403);
  assert.equal((await put({...notice,reportDate:'2026-02-30'},RESEARCH_TOKEN)).status,422);
  assert.equal((await put({...notice,message:'private'},RESEARCH_TOKEN)).status,422);
  assert.deepEqual(await (await put(notice,RESEARCH_TOKEN)).json(),notice);
  assert.deepEqual(await (await put({...notice,reportDate:'2026-12-04'},RESEARCH_TOKEN)).json(),notice);
  await site.app.close();
  const reopened = await dir.start(RESEARCH_TOKEN);
  const data = await (await reopened.get('/api/public/dashboard')).json();
  assert.deepEqual(data.dailyResearchStatus,notice);
  assert.equal(data.research.latest,null);
});
