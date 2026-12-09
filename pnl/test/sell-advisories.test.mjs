import test from 'node:test';
import assert from 'node:assert/strict';
import {evaluateSellCard} from '../lib/sell-advisories.mjs';
import {refreshHistory} from '../lib/recommendation-history.mjs';

const dates = ['2026-12-01','2026-12-02','2026-12-03','2026-12-04','2026-12-07'];
const bar = (open,close,high,low) => ({open,close,high,low});
const bars = Object.fromEntries(dates.map(d=>[d,bar(100,100,101,99)]));
const pick = {symbol:'COST',action:'buy',stop_price:96,time_stop_days:3,
  market_evidence:[{symbol:'COST',as_of:dates[0],close:100}]};
const record = {schemaVersion:3,status:'completed',runId:'test',dataAsOf:dates[0],asOf:'2026-12-01T22:00:00Z',executionDecisions:[pick]};
const evaluate = overrides=>evaluateSellCard({record,pick,bars,benchmark:bars,sessions:dates,until:dates.at(-1),...overrides});

test('target, next-session trail and gap produce two advisories, never fills',()=>{
  const data = {...bars,[dates[1]]:bar(100,107,108,99),[dates[2]]:bar(108,111,114,103),
    [dates[3]]:bar(105,107,108,104)};
  const first=evaluate({bars:data,until:dates[1]});
  assert.deepEqual([first.remaining, first.events.length,first.stop],[0.5,1,103]);
  // Equal low to yesterday’s protection is an exit; use a strictly higher low for continuation.
  data[dates[2]].low=104;
  const final=evaluate({bars:data,prior:first});
  assert.equal(final.stop,107);
  assert.deepEqual(final.events.map(e=>[e.day,e.remaining,e.observation]),[[dates[1],.5,108],[dates[3],0,105]]);
  assert.deepEqual(evaluate({bars:data,prior:final}),final);
});

test('daily collision uses pre-existing downside protection first',()=>{
  const result=evaluate({bars:{...bars,[dates[1]]:bar(100,107,109,95)}});
  assert.deepEqual(result.events.map(e=>e.remaining),[0]);
});

test('uses publication time; absent prices cannot create a hold or an exit',()=>{
  const result=evaluate({record:{...record,publishedAt:'2026-12-03T17:00:00Z'}});
  assert.equal(result.entryDay,dates[3]);
  const missing=evaluate({bars:{...bars,[dates[2]]:undefined}});
  assert.equal(missing.evaluatedThrough,dates[1]);assert.match(missing.pending,/行情待补/);
});

test('two weaker closes and a break trim; expiry separately exits',()=>{
  const market=Object.fromEntries(dates.map((d,i)=>[d,bar(100,100+i,110,99)]));
  const data={...bars,[dates[1]]:bar(100,103,104,99),[dates[2]]:bar(103,103,104,102),[dates[3]]:bar(103,101,104,100)};
  const result=evaluate({bars:data,benchmark:market,pick:{...pick,time_stop_days:7}});
  assert.equal(result.events[0].remaining,.5);
  assert.match(evaluate({bars:data,benchmark:market}).events[0].reason,/到期/);
});

test('watch reference uses preceding volatility, even when absent from future cohorts',async()=>{
  const past=Array.from({length:17},(_,i)=>'2026-11-'+String(i+1).padStart(2,'0'));
  const all={...Object.fromEntries(past.map(d=>[d,bar(100,100,101,99)])),...bars};
  const watch={...record,executionDecisions:[{symbol:'COST',action:'watch'}]};
  const history={cohorts:{}};
  await refreshHistory(history,[watch],async()=>all,new Date('2026-12-07T23:00:00Z'));
  const card=history.sellAdvisories.test.COST;
  assert.deepEqual([card.sourceAction, card.risk, card.target,card.benchmark],['watch',4,108,'XLP']);
  const late=evaluate({record:watch,pick:watch.executionDecisions[0],bars:{}});
  assert.equal(late.remaining,null);
});

test('backfill resumes after missing benchmark; revised quote basis suspends evaluation',()=>{
  const first = evaluate({benchmark:{},until:dates[1]});
  assert.equal(first.daysHeld,0);
  assert.match(first.pending,/板块行情待补/);
  const resumed = evaluate({prior:first,until:dates[1]});
  assert.equal(resumed.daysHeld,1);
  const revised = evaluate({prior:resumed,bars:{...bars,[dates[1]]:bar(50,50,51,49)}});
  assert.match(revised.pending,/历史已修订/);
  assert.equal(revised.events.length,0);
});

test('reviewed issuer notice can terminate a recommendation without a new stock bar',()=>{
  const note = {confirmedAt:'2026-12-03T16:05:00Z',url:'https://issuer.example/news',reason:'issuer withdrew the guidance'};
  const result = evaluate({bars:{},refutation:note});
  assert.equal(result.remaining,0); assert.equal(result.refutation,note);
  assert.equal(result.events[0].day,dates[2]);
});
