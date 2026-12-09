(() => {
  const ns = 'http://www.w3.org/2000/svg';
  const node = (tag, text) => Object.assign(document.createElement(tag), { textContent: text });
  function plot(tag, attributes, text = '') {
    const el = document.createElementNS(ns, tag);
    for (const [key, value] of Object.entries(attributes)) el.setAttribute(key, String(value));
    el.textContent = text;
    return el;
  }
  function chart(days, closes, marked) {
    const card = document.createElement('div');
    const valid = days.map(d => closes[d]).filter(Number.isFinite);
    if (!valid.length) return node('p', '正在等待可核验的收盘行情。');
    const svg = plot('svg', {viewBox:'0 0 440 128', width:'100%', role:'img', 'aria-label':'逐交易日收盘走势'});
    const min = Math.min(...valid), max = Math.max(...valid);
    let prev;
    const details = document.createElement('details');
    details.append(node('summary', '查看日期和收盘价'));
    for (const [i, d] of days.entries()) {
      const value = closes[d], x = 30 + i * 75;
      svg.append(plot('text', {x, y:122, fill:'currentColor','text-anchor':'middle','font-size':12}, d.slice(5)));
      const mark = marked.includes(d);
      details.append(node('p', d + '　' + (Number.isFinite(value) ? value.toFixed(2) : '行情待补') + (mark ? '　入选' : '')));
      if (!Number.isFinite(value)) { prev = null; continue; }
      const y = max === min ? 55 : 82 - 48 * (value-min)/(max-min);
      if (prev) svg.append(plot('line', {x1:prev.x,y1:prev.y,x2:x,y2:y,stroke:'#3682ab','stroke-width':2.5}));
      svg.append(plot('circle',{cx:x,cy:y,r:mark?5:3,fill:mark?'#aa6619':'#297793'}));
      svg.append(plot('text',{x,y:y-10,fill:'currentColor','text-anchor':'middle','font-size':12},value.toFixed(2)));
      if (mark) svg.append(plot('text',{x,y:104,fill:'currentColor','text-anchor':'middle','font-size':11},'曾入选'));
      prev = { x, y };
    }
    card.append(svg, details);
    return card;
  }
  function sellAdvice(card, asOf) {
    const element = node('div', '');
    const event = card.events.at(-1);
    const label = card.remaining === 0 ? '建议退出剩余持仓' : card.remaining === 0.5 ? '建议减到原仓一半' : '继续持有';
    element.append(node('strong', card.pending ? '卖出复核 · ' + card.pending : '卖出参考 · ' + label));
    const date = card.evaluatedThrough;
    if (card.entryDay) element.append(node('p', '假设买入　' + card.entryDay + ' 开盘 ' + card.entry.toFixed(2) +
      ' 美元' + (card.sourceAction === 'watch' ? '（原意见为观察，初始风险距离取推荐前14日平均真实波幅的两倍）' : '（纸面计划）')));
    if (event) element.append(node('p', '触发日　' + event.day + ' · ' + event.reason +
      (Number.isFinite(event.observation) ? ' · 行情 ' + event.observation.toFixed(2) + ' 美元' : '')));
    if (card.remaining > 0 && Number.isFinite(card.stop)) {
      element.append(node('p', '第一目标 ' + card.target.toFixed(2) + '（' + card.targetBasis + '）· 下一交易日保护线 ' +
        card.stop.toFixed(2) + ' 美元 · 短线期限 ' + card.deadline + ' 个交易日'));
      if (card.warning) element.append(node('p', '连续两日跑输板块，关注是否跌破前日低点。'));
      if (!card.benchmarkAvailable) element.append(node('small', '板块对比待补；相对强弱和到期落后条件待核验。'));
    }
    if (card.refutation) {
      const link = node('a', '查看核验公告');
      link.href = card.refutation.url;
      element.append(node('p', card.refutation.reason), link);
    }
    if (date) element.append(node('small', '复核至 ' + date + (card.benchmark ? ' · 对照 ' + card.benchmark : '') +
      (card.remaining > 0 && date < asOf ? ' · 行情待续' : '') + ' · 客户成交未知'));
    if (card.events.length > 1) {
      const log = node('details', '');
      log.append(node('summary', '查看建议变化'));
      for (const step of card.events) log.append(node('p', step.day + ' · ' + step.reason));
      element.append(log);
    }
    return element;
  }
  window.renderTigerSellDesk = (container, history) => {
    const cards = Object.values(history?.sellAdvisories || {}).flatMap(group => Object.values(group));
    cards.sort((a,b) => b.signalDate.localeCompare(a.signalDate) || a.symbol.localeCompare(b.symbol));
    container.replaceChildren();
    if (!cards.length) container.append(node('p','等待可核验的推荐与行情。'));
    for (const card of cards) {
      const row = node('details', '');
      const outcome = card.pending || (card.remaining === 0 ? '建议退出' : card.remaining === 0.5 ? '建议减到一半' : '继续持有');
      row.append(node('summary', card.symbol + ' · ' + card.signalDate + ' 入选 · ' + outcome), sellAdvice(card, history.asOf));
      container.append(row);
    }
  };
  window.tigerStockChart = (history, day, symbol, forward, runId) => {
    const group = history?.cohorts?.[day];
    const original = group?.stocks?.[symbol];
    if (!original) return node('p', '该次推荐的逐日行情待补。');
    const closes = { ...original, ...history.series?.[symbol] };
    const recent = [...new Set([...(group.backward || []), ...(group.forward || []),
      ...Object.keys(history.series?.[symbol] || {}).filter(d => d >= day)])].sort().slice(-6);
    const days = forward ? group.forward || [] : recent;
    const marked = days.filter(d => d === day || (!forward && Boolean(history.cohorts[d]?.stocks[symbol])));
    const result = document.createElement('div');
    const advice = history.sellAdvisories?.[runId]?.[symbol];
    if (advice) result.append(sellAdvice(advice, history.asOf));
    const observed = Object.keys(closes).filter(d => d >= day && Number.isFinite(closes[d])).sort();
    const latest = observed.at(-1);
    if (latest) {
      result.append(node('p', '最新可核验收盘　' + latest + '　' + closes[latest].toFixed(2) + ' 美元'));
      if (history.asOf && latest < history.asOf) result.append(node('small', history.asOf + ' 的个股收盘价待补'));
      const prices = node('details', '');
      prices.append(node('summary', '查看入选以来的逐日收盘价'));
      for (const date of observed) prices.append(node('p', date + '　' + closes[date].toFixed(2)));
      result.append(prices);
    }
    if (forward) {
      const last = days.filter(d => Number.isFinite(closes[d])).at(-1);
      if (last && last !== day && closes[day] > 0) {
        const move = (closes[last] / closes[day] - 1) * 100;
        result.append(node('strong', '从 ' + day + ' 入选到 ' + last + '　' + (move>=0?'+':'') + move.toFixed(2) + '%'));
      }
    }
    result.append(node('p', forward ? '入选日及随后五个交易日' : '最近六个交易日收盘走势'), chart(days, closes, marked));
    result.append(node('small', '腾讯证券行情，单位美元。涨跌按同一收盘价序列计算。'));
    return result;
  };
})();
