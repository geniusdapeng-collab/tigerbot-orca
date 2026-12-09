import { constants, readFileSync } from 'node:fs';
import { link, lstat, mkdir, open, readdir, unlink } from 'node:fs/promises';
import { createHash, randomUUID } from 'node:crypto';
import { join } from 'node:path';
import { PnlError } from './schema.mjs';

export const DECISION_REPORT_MAX_BYTES = 4 * 1024 * 1024;
const RUN_ID = /^run-[a-f0-9]{32}$/;
const SHA256 = /^[a-f0-9]{64}$/;
const LEGACY_REPORT = Object.freeze({
  runId: 'run-c207d7bb0e2643f992290006ac076176',
  marketDate: '2026-12-01',
  receiptHash: 'd0d559fb1bc5779709a09ca818dc0e906c8a5f191ae40cf9e53b2fc83f8f1d5a',
  sha256: 'ccb0a5ae89d1d1b0b30295a7bc973de9ffd70e246d670e5353c20e5596c88e76',
});
const sha256 = bytes => createHash('sha256').update(bytes).digest('hex');
const cspHash = text => "'sha256-" + createHash('sha256').update(text).digest('base64') + "'";
const invalidReport = () => new PnlError(422, 'INVALID_DECISION_REPORT', 'Report must be a valid Tiger decision report');
const noReport = () => new PnlError(404, 'DECISION_REPORT_NOT_FOUND', 'No complete report is available');

export function expectedDecisionReportDigest(record) {
  if (record?.schemaVersion !== 3 || !RUN_ID.test(record.runId)) return null;
  if (SHA256.test(record.reportSha256)) return record.reportSha256;
  // The one owner-approved original predates artifact binding on new v3 records.
  if (record.runId === LEGACY_REPORT.runId && record.dataAsOf === LEGACY_REPORT.marketDate
      && record.receiptHash === LEGACY_REPORT.receiptHash) return LEGACY_REPORT.sha256;
  return null;
}

const ALLOWED_TAGS = new Set((
  'a article b blockquote br button caption circle code col colgroup dd defs details div dl dt em g h1 h2 h3 h4 h5 ' +
  'h6 hr i img input label li line lineargradient marker ol option p path polygon polyline pre radialgradient rect section select ' +
  'small span stop strong summary svg table tbody td text textpath tfoot th thead title tr tspan ul'
).split(' '));
const TAG = /<\x21--[\s\S]*?-->|<(\/?)([a-z][\w-]*)(?=[\s/>])((?:[^"'<>]|"[^"]*"|'[^']*')*)>/gi;
const ATTRIBUTE = /\s+([a-z][\w:.-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'))?/iy;
const CSS = '.wrap{max-width:none;padding:0 0 16px}.wrap>:first-child{margin-top:0}html{overflow-x:hidden}';
const labelScript = readFileSync(new URL('../public/stock-directory.js', import.meta.url), 'utf8');
const chartScript = readFileSync(new URL('../public/stock-paths.js', import.meta.url), 'utf8');
const SCRIPT = String.raw`
const wrap = document.querySelector('main');
function showRecordedOpinions() {
  const daily = document.getElementById('tab-daily');
  if (!daily || daily.querySelector('#selection-opinions')) return;
  const section = document.createElement('section');
  function append(parent, tag, text) {
    const element = document.createElement(tag);
    element.textContent = text;
    parent.append(element);
    return element;
  }
  section.id = 'selection-opinions';
  append(section, 'h2', '本期选股与买入意见');
  append(section, 'p', '以下摘自当期逐股判断。每只列出当时的入选理由、系统买入意见及复核条件。是否实际交易由你决定。');
  for (const card of daily.querySelectorAll('article[data-research-security]')) {
    const fields = new Map(Array.from(card.querySelectorAll('dt'), dt => [dt.textContent, dt.nextElementSibling?.textContent]));
    const why = fields.get('为什么关注');
    const original = fields.get('原始判断');
    const symbol = card.querySelector('h3')?.textContent;
    if (!why || !symbol || !original) continue;
    const article = document.createElement('article');
    article.className = 'card';
    append(article, 'h3', symbol);
    append(article, 'p', '为什么入选　' + why);
    const buy = card.dataset.state === 'BUY' && fields.get('纸面计划')?.startsWith('入场参考');
    append(article, 'strong', buy ? '系统意见 · 建议买入（纸面计划）' : '系统意见 · 暂不建议买入');
    const gap = card.dataset.state === 'WAIT_EVIDENCE';
    append(article, 'p', gap ? '当期必需研究证据仍有缺口。' + (fields.get('纸面计划')?.startsWith('仅观察') ? original : '') : original);
    const condition = fields.get('入场条件');
    if (condition) {
      const detail = document.createElement('details');
      append(detail, 'summary', '复核条件');
      append(detail, 'p', condition);
      article.append(detail);
    }
    section.append(article);
  }
  if (section.querySelector('article')) daily.prepend(section);
}
showRecordedOpinions();
for (const heading of document.querySelectorAll('#tab-daily h3, #tab-daily td b')) {
  const symbol = heading.textContent.trim();
  const meta = window.tigerStockDirectory[symbol];
  if (Array.isArray(meta) && !heading.parentElement.textContent.includes(meta[0])) heading.textContent = [symbol, ...meta].join(' · ');
}
for (const card of document.querySelectorAll('#selection-opinions article')) {
  const symbol = card.querySelector('h3')?.textContent.split(' · ')[0]?.trim();
  if (dailyHistory?.cohorts?.[dailySession]?.stocks[symbol]) {
    card.append(window.tigerStockChart(dailyHistory, dailySession, symbol, false, dailyHistory.runId));
  }
}
function showDaily(name) {
  for (const pane of ['today', 'stock', 'history']) {
    document.getElementById('daily-pane-' + pane).style.display = pane === name ? '' : 'none';
    document.getElementById('daily-btn-' + pane)?.classList.toggle('active', pane === name);
  }
}
function showStock(index) {
  for (const pane of document.querySelectorAll('[id^="stock-pane-"]')) {
    pane.style.display = pane.id === 'stock-pane-' + index ? '' : 'none';
  }
  for (const button of document.querySelectorAll('[id^="stock-btn-"]')) {
    button.classList.toggle('active', button.id === 'stock-btn-' + index);
  }
}
function filterResearchSecurities() {
  const search = document.getElementById('research-security-search').value.trim().toLocaleLowerCase();
  const filter = document.getElementById('research-security-filter').value;
  const cards = document.querySelectorAll('[data-research-security]');
  let shown = 0;
  for (const card of cards) {
    card.hidden = (filter !== 'all' && filter !== card.dataset.state)
      || !card.dataset.search.toLocaleLowerCase().includes(search);
    if (!card.hidden) shown++;
  }
  document.getElementById('research-security-count').textContent = '显示 ' + shown + ' / ' + cards.length + ' 只证券';
  document.getElementById('research-security-empty').hidden = shown !== 0;
  document.getElementById('research-security-reset').disabled = !search && filter === 'all';
}
function resetResearchSecurities() {
  const search = document.getElementById('research-security-search');
  search.value = '';
  document.getElementById('research-security-filter').value = 'all';
  filterResearchSecurities();
  search.focus();
}
function publishHeight() {
  const height = Math.ceil(wrap.getBoundingClientRect().height);
  if (height > 0) window.parent.postMessage({type:'tiger-decision-report-height',height}, '*');
}
new ResizeObserver(publishHeight).observe(wrap);
window.addEventListener('load', publishHeight);
publishHeight();
`;

function allowedAction(key, value) {
  if (key === 'oninput' || key === 'onchange') return value === 'filterResearchSecurities()';
  return key === 'onclick' && (/^showDaily\("(today|stock|history)"\)$/.test(value)
    || /^showStock\(\d{1,3}\)$/.test(value) || value === 'resetResearchSecurities()');
}

function reportEventHashes(markup) {
  const hashes = new Set();
  let offset = 0;
  for (const match of markup.matchAll(TAG)) {
    if (markup.slice(offset, match.index).includes('<')) throw invalidReport();
    offset = match.index + match[0].length;
    if (match[2] === undefined) continue;
    const tag = match[2].toLowerCase();
    if (!ALLOWED_TAGS.has(tag)) throw invalidReport();
    const attributes = match[3].trimEnd().replace(/\/$/, '').trimEnd();
    let cursor = 0;
    while (cursor < attributes.length) {
      ATTRIBUTE.lastIndex = cursor;
      const attribute = ATTRIBUTE.exec(attributes);
      if (!attribute) throw invalidReport();
      cursor = ATTRIBUTE.lastIndex;
      const key = attribute[1].toLowerCase();
      const value = attribute[2] ?? attribute[3];
      if (key.startsWith('on')) {
        if (!allowedAction(key, value)) throw invalidReport();
        hashes.add(cspHash(value));
      } else if (key === 'src') {
        if (tag !== 'img' || !/^data:image\/(?:jpeg|png|webp);base64,[a-z\d+/]+={0,2}$/i.test(value)) throw invalidReport();
      } else if (key === 'href') {
        if (tag !== 'a' || !/^(?:#[a-z\d_.:-]+|https?:\/\/[^<>\s]+)$/i.test(value)) throw invalidReport();
      } else if (/^(?:xlink:|on|form|src|action$|autofocus$|background$|is$|ping$|poster$|data$)/i.test(key)) {
        throw invalidReport();
      }
    }
  }
  if (markup.slice(offset).includes('<')) throw invalidReport();
  return [...hashes].sort();
}

export function renderDecisionReport(bytes, history = null, day = null, reportDate = null, runId = null) {
  const sessions = history && day ? Object.fromEntries(Object.entries(history.cohorts)
    .filter(([key]) => key <= day).sort(([a], [b]) => b.localeCompare(a)).slice(0, 6)) : {};
  const series = Object.fromEntries(Object.keys(sessions[day]?.stocks ?? {}).map(symbol => [symbol, history.series?.[symbol] ?? {}]));
  const historyJson = JSON.stringify({ cohorts: sessions, series, runId, sellAdvisories: runId ? { [runId]: history?.sellAdvisories?.[runId] || {} } : {}, asOf: history?.asOf ?? null }).replaceAll('<', '\\u003c');
  const projection = labelScript + chartScript + '\nconst dailyHistory=' + historyJson
    + ';const dailySession=' + JSON.stringify(day) + ';\n' + SCRIPT;
  let raw;
  try { raw = new TextDecoder('utf-8', { fatal: true }).decode(bytes); } catch { throw invalidReport(); }
  if (raw.includes('\u0000')) throw invalidReport();
  const styles = raw.match(/<head\b[^>]*>([\s\S]*?)<\/head>/i)?.[1]
    ?.match(/<style>([\s\S]*?)<\/style>/i)?.[1];
  const start = raw.search(/<div id=(['"])tab-daily\1>/i);
  const section = start < 0 ? null : raw.slice(start).match(
    /^([\s\S]+?)<div id=(['"])tab-sim\2(?=[\s>])/i,
  )?.[1].trimEnd();
  if (!styles || !section?.endsWith('</div>')
      || ['today', 'stock', 'history'].some(pane =>
        !new RegExp('id=(["\'])daily-pane-' + pane + '\\1').test(section))) throw invalidReport();

  const hashes = reportEventHashes(section);
  const scriptPolicy = [cspHash(projection), "'unsafe-hashes'", ...hashes].join(' ');
  const policy = "default-src 'none'; img-src data:; script-src " + scriptPolicy
    + "; style-src 'unsafe-inline'; style-src-elem " + [cspHash(styles), cspHash(CSS)].join(' ')
    + "; style-src-attr 'unsafe-inline'; sandbox allow-scripts; base-uri 'none'; form-action 'none'; frame-ancestors 'self'";
  const body = Buffer.from('<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">'
    + '<meta name="viewport" content="width=device-width,initial-scale=1"><title>Tiger 决策日报</title>'
    + '<style>' + styles + '</style><style>' + CSS + '</style></head>'
     + '<body><main class="wrap">' + (reportDate && /^\d{4}-\d{2}-\d{2}$/.test(reportDate) && /^\d{4}-\d{2}-\d{2}$/.test(day)
      ? '<p>报告日期（北京） ' + reportDate + ' · 行情收盘日（纽约） ' + day + '</p>' : '') + section + '</main><script>' + projection + '</script></body></html>');
  return { body, policy };
}

async function readReport(path) {
  let file;
  try { file = await open(path, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK); }
  catch (error) { if (error.code === 'ENOENT') return null; throw error; }
  try {
    const info = await file.stat();
    if (!info.isFile() || info.size > DECISION_REPORT_MAX_BYTES) throw invalidReport();
    const bytes = Buffer.alloc(info.size + 1);
    let offset = 0;
    while (offset < bytes.length) {
      const { bytesRead } = await file.read(bytes, offset, bytes.length - offset, offset);
      if (!bytesRead) break;
      offset += bytesRead;
    }
    if (offset !== info.size) throw invalidReport();
    return bytes.subarray(0, offset);
  } finally { await file.close(); }
}

const meta = (record, digest) => ({ runId: record.runId, marketDate: record.dataAsOf, sha256: digest });
const compare = (a, b) => a.record.dataAsOf.localeCompare(b.record.dataAsOf) || a.sequence - b.sequence;

export class DecisionReports {
  constructor(directory) { this.directory = directory; this.latest = null; }
  path(record) { return join(this.directory, record.runId + '.html'); }

  static async open(directory, entries) {
    const store = new DecisionReports(directory);
    await mkdir(directory, { recursive: true, mode: 0o700 });
    if (!(await lstat(directory)).isDirectory()) throw new Error('Decision report directory must be a real directory');
    const files = new Set(await readdir(directory));
    const eligible = entries.filter(entry => expectedDecisionReportDigest(entry.record)
      && files.has(entry.record.runId + '.html')).sort(compare).reverse();
    for (const entry of eligible) {
      try {
        const { bytes, digest } = await store.verified(entry);
        store.setLatest(entry, digest, renderDecisionReport(bytes));
        break;
      } catch (error) {
        console.error(JSON.stringify({ event: 'decision_report_rejected', code: error.code ?? 'READ_FAILED' }));
      }
    }
    return store;
  }

  async verified(entry) {
    const digest = expectedDecisionReportDigest(entry?.record);
    if (!digest) throw noReport();
    const bytes = await readReport(this.path(entry.record));
    if (bytes === null) throw noReport();
    if (sha256(bytes) !== digest) {
      throw new PnlError(503, 'DECISION_REPORT_INTEGRITY', 'Stored report does not match its verified research record');
    }
    return { bytes, digest };
  }

  async receipt(entry) {
    const { digest } = await this.verified(entry);
    return { status: 'published', ...meta(entry.record, digest) };
  }

  setLatest(entry, digest, rendered) {
    if (!this.latest || compare(entry, this.latest.entry) > 0) {
      this.latest = { entry, meta: meta(entry.record, digest), ...rendered };
    }
  }

  async publish(entry, bytes) {
    const digest = entry?.record.reportSha256;
    if (entry?.record.schemaVersion !== 3 || !SHA256.test(digest)) throw noReport();
    if (sha256(bytes) !== digest) {
      throw new PnlError(422, 'DECISION_REPORT_HASH_MISMATCH', 'HTML does not match the verified research record');
    }
    const rendered = renderDecisionReport(bytes);
    const temporary = join(this.directory, '.pending-' + randomUUID());
    const file = await open(temporary, 'wx', 0o600);
    let replayed = false;
    try {
      try { await file.writeFile(bytes); await file.sync(); } finally { await file.close(); }
      try { await link(temporary, this.path(entry.record)); }
      catch (error) {
        if (error.code !== 'EEXIST') throw error;
        await this.verified(entry);
        replayed = true;
      }
      const directory = await open(this.directory, 'r');
      try { await directory.sync(); } finally { await directory.close(); }
      this.setLatest(entry, digest, rendered);
      return { replayed, receipt: { status: 'published', ...meta(entry.record, digest) } };
    } finally { await unlink(temporary); }
  }
}
