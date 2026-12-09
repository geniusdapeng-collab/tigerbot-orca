import { readFileSync } from 'node:fs';

// The standalone PnL release already ships the research directory as a JSON literal.
const directorySource = readFileSync(new URL('../public/stock-directory.js', import.meta.url), 'utf8');
const directory = JSON.parse(directorySource.slice(directorySource.indexOf('{'), directorySource.lastIndexOf('}') + 1));
const sectors = {
  信息技术: 'XLK', 软件与信息技术: 'XLK', 半导体与设备: 'SMH', 工业: 'XLI', 工业设备: 'XLI',
  航空航天与国防: 'XLI', 航空运输: 'XLI', 医疗保健: 'XLV', 金融: 'XLF', 金融与支付: 'XLF',
  房地产: 'XLRE', 公用事业: 'XLU', 能源: 'XLE', 油气: 'XLE', 材料: 'XLB', 金属与矿业: 'XLB',
  化工材料: 'XLB', 可选消费: 'XLY', 零售与可选消费: 'XLY', 必需消费: 'XLP', 日常消费品: 'XLP',
  通信服务: 'XLC', 传媒与互联网: 'XLC',
};
const ny = new Intl.DateTimeFormat('en-CA', {timeZone:'America/New_York', year:'numeric', month:'2-digit',
  day:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23'});

function localTime(stamp) {
  const p = Object.fromEntries(ny.formatToParts(new Date(stamp)).map(part => [part.type, part.value]));
  return {day: [p.year, p.month, p.day].join('-'), time: p.hour + ':' + p.minute};
}
const valid = value => Number.isFinite(value) && value > 0;
const price = value => Math.round(value * 10000) / 10000;

function dailyRange(bars, days) {
  if (days.length !== 15 || days.some(day => !bars[day])) return null;
  let total = 0;
  for (let i = 1; i < days.length; i++) {
    const bar = bars[days[i]], previous = bars[days[i-1]].close;
    total += Math.max(bar.high - bar.low, Math.abs(bar.high - previous), Math.abs(bar.low - previous));
  }
  return total / 14;
}

// Two separate swing highs in the pre-recommendation window define a resistance zone.
function priorResistance(history, entry, risk) {
  const peaks = [];
  for (let i = 1; i < history.length - 1; i++) {
    const high = history[i]?.high;
    if (high > entry && high > history[i-1]?.high && high >= history[i+1]?.high) peaks.push({i,high});
  }
  const zones = peaks.filter((p, index) => peaks.slice(0,index).some(earlier =>
    p.i - earlier.i >= 3 && Math.abs(p.high - earlier.high) <= risk / 8));
  return zones.length ? Math.min(...zones.map(p => p.high)) : null;
}

function change(card, remaining, day, reason, observation = null) {
  if (card.remaining !== null && remaining >= card.remaining) return;
  card.remaining = remaining;
  card.events.push({day, remaining, reason, observation});
}

// Work from each run's publication time. Remaining is a strategy target, never a customer fill.
export function evaluateSellCard({record, pick, bars, benchmark, sessions, until, prior, refutation}) {
  const published = localTime(record.publishedAt || record.asOf);
  const card = prior ? structuredClone(prior) : {runId:record.runId, symbol:pick.symbol,
    sourceAction:pick.action, signalDate:record.dataAsOf, publishedAt:record.publishedAt || record.asOf,
    benchmark:sectors[directory[pick.symbol]?.[1]] || null, deadline:pick.time_stop_days || 5,
    remaining:null, events:[], evaluatedThrough:null, entryDay:null};
  if (card.remaining === 0) return card;
  if (!sessions.length || until < published.day) return {...card, pending:'等待公布后的交易时段'};
  const tradingDays = sessions.filter(day => day > record.dataAsOf && day <= until &&
    (day > published.day || (day === published.day && published.time < '09:30')));
  card.pending = null;
  if (!card.entryDay) {
    const first = tradingDays[0];
    // A rolling data window cannot identify the first eligible opening for an old, unseen plan.
    if (!first || sessions[0] > published.day || !bars[first]) {
      card.pending = '等待首个可核验开盘及连续行情';
    } else {
      const entry = bars[first].open;
      let risk;
      if (pick.action === 'buy') {
        const reference = pick.market_evidence?.find(e => e.symbol === pick.symbol && e.as_of === record.dataAsOf);
        const originalClose = bars[record.dataAsOf]?.close;
        if (valid(reference?.close) && valid(originalClose) && valid(pick.stop_price)) {
          risk = entry - pick.stop_price * originalClose / reference.close;
        }
      } else {
        const atr = dailyRange(bars, sessions.filter(day => day <= record.dataAsOf).slice(-15));
        if (valid(atr)) risk = 2 * atr;
      }
      if (Number.isFinite(risk) && risk <= 0 && pick.action === 'buy') {
        Object.assign(card,{entryDay:first, entry:entry, evaluatedThrough:first});
        change(card,0,first,'开盘已低于原计划保护价',entry);
      } else if (!valid(risk) || risk >= entry) {
        card.pending = '缺少可核验的初始保护距离';
      } else {
        const resistance = priorResistance(sessions.filter(d => d <= record.dataAsOf).slice(-30).map(d => bars[d]), entry, risk);
        Object.assign(card, {entryDay:first, entry, risk:price(risk), stop:price(entry-risk),
          target:price(resistance ?? entry+2*risk), targetBasis:resistance ? '前期两次受阻' : '两倍初始风险距离', peakClose:0, goalReached:false, remaining:1, daysHeld:0, weakDays:0});
      }
    }
  }
  if (card.remaining !== 0 && card.entryDay && card.evaluatedThrough && bars[card.evaluatedThrough] &&
      Math.abs(bars[card.evaluatedThrough].close / card.lastClose - 1) > 0.0001) {
    card.pending = '行情历史已修订，原价格基准待复核';
  }
  if (card.evaluatedThrough && card.remaining > 0 && sessions[0] > card.evaluatedThrough) {
    card.pending = '缺少完整的中间交易日，等待核验';
  }
  if (card.entryDay && !card.pending && card.remaining !== 0) {
    for (const day of tradingDays) {
      if (day < card.entryDay || day <= (card.evaluatedThrough || '')) continue;
      if (refutation && day >= localTime(refutation.confirmedAt).day) break;
      const bar = bars[day];
      if (!bar) { card.pending = day + ' 个股行情待补'; break; }
      const previously = sessions[sessions.indexOf(day)-1];
      const indexBar = benchmark?.[day], previousIndex = benchmark?.[previously];
      const sectorOpen = card.sectorEntry ?? benchmark?.[card.entryDay]?.open;
      const sectorReady = Boolean(indexBar && previousIndex && valid(sectorOpen));
      if (sectorReady) card.sectorEntry = sectorOpen;
      if (card.benchmark && !sectorReady && bar.low > card.stop && bar.high < card.target) {
        card.pending = day + ' 板块行情待补';
        break;
      }
      card.daysHeld++;
      card.pending = null;
      card.benchmarkAvailable = sectorReady;
      card.weakDays = sectorReady && card.lastClose &&
        bar.close / card.lastClose < indexBar.close / previousIndex.close ? card.weakDays+1 : 0;
      card.warning = card.weakDays >= 2;
      if (bar.low <= card.stop) {
        change(card,0,day,bar.open <= card.stop ? '开盘触及保护线' : '日内触及保护线',bar.open <= card.stop ? bar.open : bar.low);
      } else if (bar.high >= card.target && !card.goalReached) {
        card.goalReached = true;
        change(card,0.5,day,'达到第一目标',bar.high);
      } else if (!card.goalReached && sectorReady && card.daysHeld >= card.deadline &&
          bar.close / card.entry < indexBar.close / sectorOpen) {
        change(card,0,day,'短线到期且跑输板块',bar.close);
      } else if (card.warning && bar.close < card.lastLow) {
        change(card,0.5,day,'连续两日跑输板块且收盘跌破前日低点',bar.close);
      }
      card.evaluatedThrough = day;
      card.lastClose = bar.close;
      card.lastLow = bar.low;
      card.peakClose = Math.max(card.peakClose,bar.close);
      if (card.remaining === 0) break;
      if (card.goalReached) card.stop = price(Math.max(card.stop,card.entry,card.peakClose-card.risk));
    }
  }
  if (refutation && card.remaining !== 0) {
    change(card,0,localTime(refutation.confirmedAt).day,'核验公告已推翻原判断');
    card.refutation = refutation;
    card.pending = null;
  }
  return card;
}

export function benchmarkFor(symbol) { return sectors[directory[symbol]?.[1]] || null; }
