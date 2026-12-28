'use strict';

const $ = id => document.getElementById(id);
const labels = {US: '美股', HK: '港股'};
const zones = {US: '美东', HK: '香港'};
const selected = {};
let state, tag, market, toastTimer, days = 3, polling = false, desktop = false;
const esc = value => String(value).replace(/[&<>"']/g, ch =>
  ({'&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;'}[ch]));
const ticker = name => name.endsWith('.HK') ? name.padStart(7, '0') : name;
const time = value => value ? value.slice(5, 16).replace('T', ' ') : '—';
const num = (v, digits = 2) => Number.isFinite(v) ? v.toFixed(digits) : '—';
const signed = v => (v > 0 ? '+' : '') + num(v);
const tone = v => v > 0 ? 'up' : v < 0 ? 'down' : '';
const empty = text => '<div class="empty">' + esc(text) + '</div>';
const current = () => state.markets[market];
const stock = () => current().rows?.[selected[market]];
const price = v => num(v, market === 'HK' ? 3 : 2);

function board() {
  const b = current(), sort = $('sort').value;
  const list = b.lists?.[sort] || [];
  const historical = list.filter(x => b.rows[x.symbol].latest === false);
  const ranked = b.error ? 0 : list.filter(x => x.rank).length;
  $('tabs').innerHTML = Object.entries(state.markets).map(([id, m]) =>
    `<button data-market="${id}" aria-pressed="${id === market}">${labels[id]} <b>${m.symbols.length}</b></button>`
  ).join('');
  $('schedule').textContent = zones[market] + '时间 · ' + (b.loading || !b.next_check ?
    '正在更新评分…' : '应闭合至 ' + time(b.expected_end) + '　下次检查 ' + time(b.next_check));
  $('counts').textContent = ranked + ' / ' + b.symbols.length + ' 入榜';
  $('notice').textContent = b.error || (historical.length ?
    `${historical.length} 只行情滞后，仅展示历史快照，不参与排名或提醒。` : '');
  $('notice').hidden = !$('notice').textContent;
  if (!b.symbols.includes(selected[market])) {
    selected[market] = list.find(x => b.rows[x.symbol].levels)?.symbol || list[0]?.symbol;
  }
  $('rows').innerHTML = list.map(({symbol, rank, change, reason}) => {
    const r = b.rows[symbol], p = r.levels || {};
    const note = b.error ? '更新失败' : reason || '';
    const move = !note && change ? `<small class="${tone(change)}">${change > 0 ? '↑' : '↓'}${Math.abs(change)}</small>` : '';
    return `<button class="columns" data-symbol="${esc(symbol)}" aria-pressed="${symbol === selected[market]}"
      title="${esc(note || r.trend)} · ${esc(time(r.as_of))}">
      <span>${note ? '—' : rank}${move}</span>
      <span><strong>${esc(ticker(symbol))}</strong><small>${price(p.reference)}</small></span>
      <span>${num(r.score_long,1)}</span><span>${num(r.score_short,1)}</span>
      <b class="${tone(r.spread)}">${signed(r.spread)}</b>
      <span class="${tone(r.spread_change)}">${signed(r.spread_change)}</span><span>${num(p.rr)}</span>
    </button>`;
  }).join('') || empty(b.error ? '暂无可用快照' : '正在加载自选股并计算多空评分…');
  $('boardfoot').textContent = b.benchmark ?
    '基准 ' + ticker(b.benchmark) + '　·　按' + $('sort').selectedOptions[0].text + '降序　·　无名次标的仅供观察' : '';
}

function metrics(items) {
  return '<div class="metrics">' + items.map(([label, text, color]) =>
    `<span><small>${label}</small><b class="${color || ''}">${esc(text)}</b></span>`).join('') + '</div>';
}

function details() {
  const b = current(), r = stock();
  const reason = b.lists?.[$('sort').value].find(x => x.symbol === selected[market])?.reason;
  $('technical').replaceChildren();
  $('legend').replaceChildren();
  if (!r?.levels) {
    $('summary').innerHTML = empty(r ? ticker(r.symbol) + ' · ' + reason : b.error || '正在等待首批评分…');
    return chart();
  }
  const p = r.levels, c = r.coverage[r.symbol], short = r.entry_side === 'short';
  const source = [c.cached ? '缓存 ' + c.cached_sources.join('/') : '', ...(c.online_sources || []),
                  c.reused ? '预热复用 ' + c.reused_sources.join('/') : ''].filter(Boolean);
  const status = b.error ? '更新失败' : !r.latest ? '历史快照' : reason;
  const trend = r.trend === '多头优势' ? 'up' : r.trend === '空头优势' ? 'down' : '';
  $('summary').innerHTML = `<div class="line"><strong>${esc(ticker(r.symbol))}</strong>
      <span class="pill ${trend}">${esc(r.trend)}</span>
      ${status ? '<span class="pill stale">' + esc(status) + '</span>' : ''}
      <span class="price">${price(p.reference)} <small>${esc(r.currency)}</small></span></div>
    <div class="meta">${esc(r.as_of.slice(0,16).replace('T', ' '))} ${zones[market]} · 15 分钟收盘 · ${esc(source.join(' + '))}</div>`
    + metrics([['多空分差', signed(r.spread), tone(r.spread)], ['较上根', signed(r.spread_change), tone(r.spread_change)],
               ['多头评分', num(r.score_long), 'up'], ['空头评分', num(r.score_short), 'down']]);
  $('legend').innerHTML = `<span>多头 − 空头</span><span>做多线 ${signed(r.entry_above)}</span><span>退出线 ${signed(r.exit_below)}</span>`;
  const side = short ? '做空' : '做多';
  const decision = b.error ? '暂不判断' : r.technical_candidate ? '单股检查通过' : r.reasons.join('、') || '未通过单股检查';
  $('technical').innerHTML = metrics([
    ['净 RR', num(p.rr)], ['RSI', num(r.rsi,1)], ['相对成交量', num(r.rvol)],
    ['4H 趋势', r.htf_bullish == null ? '—' : r.htf_bullish ? '看多' : '看空'],
    [short ? 'RR 价下限' : 'RR 价上限', price(short ? p.rr_floor : p.rr_ceiling)],
    ['参考止损', price(p.stop)], ['首个目标', price(p.first)], ['结构目标', price(p.target)]
  ]) + `<p>${side}检查 · 最低净 RR ${num(r.min_rr)}　${esc(decision)}${r.comparison_revised ? ' · 上根已修订，暂停变化提示' : ''}</p>`;
  chart();
}

// 使用交易所本地日期截取交易日。午休、隔夜、缺线与无效评分都断开折线。
function chart() {
  const box = $('chart'), r = stock();
  const history = r?.recent || [];
  const dates = [...new Set(history.map(p => p.as_of.slice(0,10)))].slice(-days);
  const points = history.filter(p => dates.includes(p.as_of.slice(0,10)));
  const values = points.map(p => p.spread).filter(Number.isFinite);
  box.onpointermove = box.onpointerleave = null;
  if (!values.length) {
    box.innerHTML = empty('暂无可绘制的已闭合分差');
    return;
  }
  const w = box.clientWidth, h = box.clientHeight, left = 34, right = w - 20, bottom = h - 29;
  const max = Math.max(0,r.entry_above,...values), min = Math.min(0,r.exit_below,...values);
  const step = Math.max(5, Math.ceil((max-min)/25)*5);
  const hi = Math.ceil(max/step)*step, lo = Math.floor(min/step)*step;
  const dx = (right-left)/Math.max(1, points.length-1);
  const x = i => points.length === 1 ? w/2 : left+i*dx;
  const y = v => 15+(bottom-15)*(hi-v)/Math.max(1,hi-lo);
  let svg = `<defs><linearGradient id="wash" x2="0" y2="1">
    <stop stop-color="#5274ff" stop-opacity=".21"/><stop offset="1" stop-color="#5274ff" stop-opacity=".015"/>
    </linearGradient></defs>`;
  for (let v=lo; v<=hi; v+=step) {
    svg += `<path d="M${left} ${y(v)}H${right}" stroke="${v ? '#e9eef5' : '#a7b4c8'}"/>
      <text x="${left-8}" y="${y(v)+4}" text-anchor="end">${v}</text>`;
  }
  for (const [v,color] of [[r.entry_above,'#009777'],[r.exit_below,'#e65069']]) {
    svg += `<path d="M${left} ${y(v)}H${right}" stroke="${color}" stroke-dasharray="5 5"/>`;
  }
  let segment = [], lastLabel = -100, last;
  function draw() {
    if (!segment.length) return;
    const line = segment.map(i => x(i)+','+y(points[i].spread)).join(' ');
    const start = x(segment[0]), end = x(segment.at(-1));
    svg += `<path d="M${line} L${end} ${y(0)} H${start}Z" fill="url(#wash)"/>
      <polyline fill="none" stroke="#4056d8" stroke-width="2.3" stroke-linejoin="round" points="${line}"/>`;
    if (segment.length === 1) svg += `<circle cx="${start}" cy="${y(points[segment[0]].spread)}" r="2.6" fill="#4056d8"/>`;
    segment = [];
  }
  points.forEach((p,i) => {
    const prev = points[i-1], newDay = !prev || p.as_of.slice(0,10) !== prev.as_of.slice(0,10);
    if (newDay || Date.parse(p.as_of)-Date.parse(prev.as_of) !== 900000 || p.spread == null) draw();
    if (p.spread != null) { segment.push(i); last = i; }
    if (newDay && i) svg += `<path d="M${x(i)-dx/2} 15V${bottom}" stroke="#dbe3ee" stroke-dasharray="2 4"/>`;
    if ((dates.length === 1 || newDay) && x(i)-lastLabel >= Math.max(51,w/7)) {
      const label = dates.length === 1 ? p.as_of.slice(11,16) : p.as_of.slice(5,10);
      svg += `<text x="${x(i)}" y="${h-7}" text-anchor="middle">${esc(label)}</text>`;
      lastLabel = x(i);
    }
  });
  draw();
  box.innerHTML = `<svg width="100%" height="100%" role="img" aria-label="最近 ${dates.length} 个交易日分差，范围 ${num(Math.min(...values))} 至 ${num(Math.max(...values))}">
    ${svg}<circle cx="${x(last)}" cy="${y(points[last].spread)}" r="4.6" fill="#4056d8" stroke="white" stroke-width="2"/>
    <g id="cursor" visibility="hidden"><path d="M0 12V${bottom}" stroke="#8391ab" stroke-dasharray="3 3"/>
    <circle r="4" fill="#4056d8" stroke="white"/></g></svg><output hidden></output>`;
  const cursor = $('cursor'), tip = box.querySelector('output');
  box.onpointermove = event => {
    const index = Math.round((event.clientX-box.getBoundingClientRect().left-left)/dx);
    const i = Math.max(0,Math.min(points.length-1,index)), p = points[i];
    cursor.setAttribute('transform','translate('+x(i)+' 0)');
    cursor.setAttribute('visibility','visible');
    cursor.lastElementChild.setAttribute('cy',p.spread == null ? -1000 : y(p.spread));
    tip.hidden = false;
    tip.textContent = time(p.as_of) + '　' + signed(p.spread);
    tip.style.left = Math.min(w-tip.offsetWidth,Math.max(0,x(i)-tip.offsetWidth/2))+'px';
  };
  box.onpointerleave = () => { tip.hidden = true; cursor.setAttribute('visibility','hidden'); };
}

function feed() {
  $('total').textContent = state.alerts.length + ' 条';
  $('alerts').innerHTML = state.alerts.map(a => {
    const active = state.markets[a.market]?.symbols.includes(a.symbol);
    return `<button data-symbol="${esc(a.symbol)}" data-market="${a.market}" ${active ? '' : 'disabled'}>
      <strong>${esc(ticker(a.symbol))}</strong><span>${esc(a.messages.join('、'))}</span>
      <small>${esc(time(a.as_of))} ${zones[a.market]}</small></button>`;
  }).join('') || empty('暂无新提醒。分差反转、阈值穿越和 4 小时趋势变化将显示在这里。');
}

function render() {
  if (!state.markets[market]) market = Object.keys(state.markets)[0];
  $('source').textContent = state.source === 'cache' ? '本地缓存' : '在线行情';
  $('source').className = state.source === 'cache' ? '' : 'online';
  $('refresh').disabled = Object.values(state.markets).some(b => b.loading);
  board();
  details();
  feed();
}

function announce(fresh) {
  const first = fresh[0];
  $('toast').textContent = ticker(first.symbol) + ' · ' + first.messages.join('、') +
    '　查看 ' + fresh.length + ' 条新提醒 ›';
  $('toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { $('toast').hidden = true; }, 12000);
  if (!desktop || Notification.permission !== 'granted') return;
  const body = fresh.map(a => ticker(a.symbol)+' '+time(a.as_of)+' '+a.messages.join('、')).join('\n');
  try { new Notification('ASM Pro · '+fresh.length+' 条新提醒', {body}); }
  catch { $('notify').textContent = '仅支持页面提醒'; desktop = false; }
}

async function poll() {
  if (polling) return;
  polling = true;
  try {
    const res = await fetch('/api/state', {headers:tag ? {'If-None-Match':tag} : {}});
    if (res.status !== 304) {
      if (!res.ok) throw Error();
      const data = await res.json();
      const old = new Set(state?.alerts.map(a => a.symbol+a.as_of));
      const fresh = state ? data.alerts.filter(a => !old.has(a.symbol+a.as_of)) : [];
      state = data;
      render();
      tag = res.headers.get('ETag');
      if (fresh.length) announce(fresh);
    }
    $('offline').hidden = true;
  } catch {
    $('offline').hidden = false;
  } finally {
    polling = false;
  }
}

async function send(action, body) {
  const res = await fetch('/api/'+action, {method:'POST', body:JSON.stringify(body),
    headers:{'Content-Type':'application/json','X-ASM-Panel':'1'}});
  if (!res.ok) throw Error();
  await poll();
}

$('tabs').onclick = event => {
  const button = event.target.closest('button');
  if (button) { market = button.dataset.market; render(); }
};
$('rows').onclick = $('alerts').onclick = event => {
  const button = event.target.closest('button');
  if (!button) return;
  market = button.dataset.market || market;
  selected[market] = button.dataset.symbol;
  render();
  if (window.innerWidth <= 980) document.querySelector('.details').scrollIntoView({block:'nearest'});
};
$('sort').onchange = () => { if (state) render(); };
$('ranges').onclick = event => {
  if (!event.target.dataset.days) return;
  days = Number(event.target.dataset.days);
  for (const b of $('ranges').children) b.setAttribute('aria-pressed', String(b === event.target));
  if (state) chart();
};
$('refresh').onclick = async () => {
  $('refresh').disabled = true;
  try { await send('refresh'); }
  catch { $('offline').hidden = false; $('refresh').disabled = false; }
};
$('edit').onclick = () => {
  if (!state) return;
  $('symbols').value = Object.values(state.markets).flatMap(b => b.symbols.map(ticker)).join('\n');
  $('invalid').textContent = '';
  $('editor').showModal();
};
$('cancel').onclick = () => $('editor').close();
$('form').onsubmit = async event => {
  event.preventDefault();
  try {
    await send('watchlist', $('symbols').value.split(/[\s,，、]+/).filter(Boolean));
    $('editor').close();
  } catch {
    $('invalid').textContent = '更新失败，请检查本地连接及代码格式，如 0981.HK、AAPL.US。';
  }
};
$('toast').onclick = () => {
  $('toast').hidden = true;
  $('alerts').scrollTop = 0;
  $('alerts').scrollIntoView({block:'nearest'});
};
$('notify').onclick = async () => {
  if (desktop) { desktop = false; $('notify').textContent = '开启桌面提醒'; return; }
  if ('Notification' in window) desktop = await Notification.requestPermission() === 'granted';
  $('notify').textContent = desktop ? '关闭桌面提醒' : '仅页面提醒 · 未授权';
};
new ResizeObserver(() => { if (state) chart(); }).observe($('chart'));
poll();
setInterval(poll, 3000);
