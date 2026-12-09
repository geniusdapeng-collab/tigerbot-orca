import { readFile, rename, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { PnlError } from './schema.mjs';

const reasons = new Set(['DAILY_SPEND_LIMIT', 'SPEND_AUTHORIZATION_BLOCKED', 'MODEL_BALANCE_INSUFFICIENT', 'MODEL_OUTPUT_TRUNCATED', 'RESEARCH_INCOMPLETE', 'WINDOW_MISSED', 'CANCELLED']);
export function validateDailyStatus(value) {
  const day = value?.reportDate;
  if (!value || Object.keys(value).sort().join(',') !== 'code,reportDate'
      || typeof day !== 'string' || !/^\d{4}-\d{2}-\d{2}$/.test(day)
      || !Number.isFinite(Date.parse(day)) || new Date(day).toISOString().slice(0, 10) !== day
      || !reasons.has(value.code)) throw new PnlError(422, 'INVALID_DAILY_STATUS', 'Invalid daily task status');
  return { reportDate: day, code: value.code };
}

// The notice has no account, recommendation, or report-writing authority.
export async function openDailyStatus(directory) {
  const path = join(directory, 'daily-research-status.json');
  let latest = null;
  try { latest = validateDailyStatus(JSON.parse(await readFile(path, 'utf8'))); }
  catch (error) { if (error.code !== 'ENOENT') throw error; }
  let pending = Promise.resolve();
  return {
    get latest() { return latest; },
    put(value) {
      const notice = validateDailyStatus(value);
      const save = pending.then(async () => {
        if (latest && latest.reportDate >= notice.reportDate) return latest;
        const tmp = path + '.' + randomUUID() + '.tmp';
        await writeFile(tmp, JSON.stringify(notice), {flag:'wx', mode:0o600});
        await rename(tmp, path);
        latest = notice;
        return notice;
      });
      pending = save.catch(() => {});
      return save;
    },
  };
}
