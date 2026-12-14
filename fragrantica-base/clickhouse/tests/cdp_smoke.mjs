// review-5 P0 smoke test: graph page (served) + standalone artifact (file://)
//
// Asserts: nodes/edges loaded, canvas painted, legend rows + size note,
// Table view (7 columns, 4,500 rows, count line, votes aria-sort toggles),
// detail opens from a table row and #detClose closes it, saved views
// save/delete, Cloud tab + retry recovery, zero JS errors.
//
// review-7 hardening:
//   - exceptions are collected from a PERSISTENT ws listener attached before
//     navigation (the old per-call listener missed the initial page load)
//   - the tab opens about:blank, Runtime.enable runs, THEN the URL loads
//   - the process exits non-zero when any hard assertion fails
//
// Prerequisites: headless Chrome with CDP on :9333
//   "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
//     --headless=new --disable-gpu --remote-debugging-port=9333 \
//     --user-data-dir=/tmp/chrome-pg-verify --no-first-run \
//     --no-default-browser-check about:blank
// graph server on :8090, base-graph.html built (python3 build_base_graph.py).
//
// usage: node tests/cdp_smoke.mjs <url> <label>
//   node tests/cdp_smoke.mjs "http://127.0.0.1:8090/?v=smk1" served
//   node tests/cdp_smoke.mjs "file://$PWD/base-graph.html" artifact
const [,, URL, LABEL] = process.argv;
if (!URL) { console.error('usage: node tests/cdp_smoke.mjs <url> <label>'); process.exit(2); }
const BASE = 'http://127.0.0.1:9333';
const r = await fetch(BASE + '/json/new?' + encodeURIComponent('about:blank'), { method: 'PUT' });
const tab = await r.json();
const ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
let id = 0;
const errors = [];
// review-7: one persistent collector — attached before navigation, so page
// errors during the initial load are not dropped
ws.addEventListener('message', (ev) => {
  const d = JSON.parse(ev.data);
  if (d.method === 'Runtime.exceptionThrown')
    errors.push(d.params.exceptionDetails?.exception?.description?.slice(0, 120) || 'exception');
  if (d.method === 'Runtime.consoleAPICalled' && d.params.type === 'error')
    errors.push('console: ' + (d.params.args?.[0]?.value || '').toString().slice(0, 120));
});
const call = (m, p) => new Promise((resolve, reject) => {
  const h = (ev) => { const d = JSON.parse(ev.data);
    if (d.id === id) { ws.removeEventListener('message', h); resolve(d); }
  };
  ws.addEventListener('message', h);
  ws.send(JSON.stringify({ id: ++id, method: m, params: p }));
  setTimeout(() => reject(new Error('timeout ' + m)), 60000);
});
await call('Runtime.enable', {});
await call('Page.enable', {});
// review-7: a hidden headless tab stalls CSS transitions (document is
// visibilityState:'hidden', rAF throttled) — without this the detail
// panel's visibility close-transition never completes
try { await call('Emulation.setFocusEmulationEnabled', { enabled: true }); } catch (e) {}
try { await call('Page.setWebLifecycleState', { state: 'active' }); } catch (e) {}
await call('Page.navigate', { url: URL });
const ev = async (expr) => {
  const res = await call('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
  if (res.result && res.result.exceptionDetails) return { __err: res.result.exceptionDetails.exception?.description?.slice(0, 160) };
  return res.result?.result?.value;
};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
await sleep(7000);

const out = { label: LABEL, url: URL };
const fails = [];
const hard = (name, cond, extra) => { if (!cond) fails.push(name + (extra ? ': ' + extra : '')); return !!cond; };

// 1. nodes + canvas render
out.nodes = await ev(`(() => ({ n: typeof nodes !== 'undefined' ? nodes.length : -1,
  edges: typeof edges !== 'undefined' ? edges.length : -1,
  cw: document.getElementById('graph')?.width || 0 }))()`);
out.canvasPainted = await ev(`(() => {
  const cv = document.getElementById('graph'); if (!cv) return false;
  const ctx = cv.getContext('2d');
  const d = ctx.getImageData(0, 0, cv.width, cv.height).data;
  let lit = 0;
  for (let i = 3; i < d.length; i += 40) if (d[i] > 0) lit++;
  return lit > 50;
})()`);
hard('nodes loaded', (out.nodes?.n || 0) > 0, JSON.stringify(out.nodes));
hard('canvas painted', out.canvasPainted === true);

// 2. legend
out.legend = await ev(`(() => {
  const rows = document.querySelectorAll('#legend .lrow');
  return { rows: rows.length, sizeNote: /size = community votes/.test(document.getElementById('legend')?.textContent || '') };
})()`);
hard('legend rows', (out.legend?.rows || 0) >= 1);
hard('legend size note', out.legend?.sizeNote === true);

// 3. table (view is display:none until the Table tab is clicked)
await ev(`(() => { const t = document.getElementById('tabTable'); if (t) t.click(); return !!t; })()`);
await sleep(1500);
out.table = await ev(`(() => {
  const th = document.querySelectorAll('#tbl thead th');
  const tr = document.querySelectorAll('#tbl tbody tr');
  return { th: th.length, tr: tr.length, count: (document.getElementById('tblCount')?.textContent || '').slice(0, 60) };
})()`);
hard('table 7 columns', out.table?.th === 7, JSON.stringify(out.table));
hard('table rows', (out.table?.tr || 0) > 0);
out.tableSort = await ev(`(async () => {
  const find = () => [...document.querySelectorAll('#tbl thead th')].find(t => /votes/i.test(t.textContent));
  const th = find();
  if (!th) return { err: 'no votes column' };
  th.click(); await new Promise(r => setTimeout(r, 700));
  const s1 = find()?.getAttribute('aria-sort');   // re-query: re-render replaces the th
  find().click(); await new Promise(r => setTimeout(r, 700));
  const s2 = find()?.getAttribute('aria-sort');
  return { first: s1, second: s2 };
})()`);
hard('votes sort toggles', out.tableSort?.first && out.tableSort?.second && out.tableSort.first !== out.tableSort.second,
     JSON.stringify(out.tableSort));

// 4. detail via table row click
out.detail = await ev(`(async () => {
  const tr = document.querySelector('#tbl tbody tr');
  if (!tr) return { err: 'no row' };
  const nameCell = tr.textContent.slice(0, 40);
  tr.click(); await new Promise(r => setTimeout(r, 1200));
  const det = document.getElementById('details');
  const open = det && det.classList.contains('open') && det.textContent.trim().length > 20;
  const detText = (det?.textContent || '').replace(/\\s+/g, ' ').slice(0, 80);
  // close it again (#details hides via .open + visibility, not display)
  const close = det?.querySelector('#detClose');
  if (close) { close.click(); await new Promise(r => setTimeout(r, 700)); }
  const closedAfter = !det.classList.contains('open') && getComputedStyle(det).visibility === 'hidden';
  return { open, detText, rowText: nameCell, closedAfter };
})()`);
hard('detail opens', out.detail?.open === true, JSON.stringify(out.detail));
hard('detail closes', out.detail?.closedAfter === true);

// 5. saved views: open, save, verify the row, delete it again (review-7)
out.views = await ev(`(async () => {
  const btn = document.getElementById('savedViewsBtn');
  const pop = document.getElementById('viewsPop');
  if (!btn || !pop) return { err: 'no views UI' };
  btn.click(); await new Promise(r => setTimeout(r, 300));
  const opened = !pop.hidden;
  const label = 'smoke-' + Date.now();
  document.getElementById('viewsLabel').value = label;
  document.getElementById('viewsSave').click();
  await new Promise(r => setTimeout(r, 400));
  const row = [...pop.querySelectorAll('.sp-name')].find(n => n.textContent.includes(label));
  const saved = !!row;
  if (row) { row.closest('.sp-item').querySelector('.sp-del').click(); await new Promise(r => setTimeout(r, 300)); }
  const gone = !([...pop.querySelectorAll('.sp-name')].some(n => n.textContent.includes(label)));
  btn.click();  // close the popup again
  return { opened, saved, gone };
})()`);
hard('views popup opens', out.views?.opened === true, JSON.stringify(out.views));
hard('view saves', out.views?.saved === true);
hard('view deletes', out.views?.gone === true);

// 6. cloud tab + retry recovery (review-7). file:// artifact has no cloud —
//    the tab stays hidden there and this check is skipped, not failed.
out.cloud = await ev(`(async () => {
  const ct = document.getElementById('tabCloud');
  if (!ct) return { err: 'no cloud tab' };
  if (getComputedStyle(ct).display === 'none') return { skip: 'cloud tab hidden' };
  const orig = window.fetch;
  window.fetch = function(u, o) {
    if (/cloud/.test(String(u && u.url || u))) return Promise.reject(new TypeError('Failed to fetch'));
    return orig.call(window, u, o);
  };
  ct.click();
  await new Promise(r => setTimeout(r, 2000));
  window.fetch = orig;
  const retry = document.getElementById('cloudRetry');
  const hasRetry = !!retry;
  if (retry) retry.click();
  // recovery: the retry button HIDES itself on success (it is not removed),
  // and cloudStatus reaches 'ready' — give the 140k fetch its time
  let recovered = false;
  for (let i = 0; i < 24; i++) {
    await new Promise(r => setTimeout(r, 500));
    const rb = document.getElementById('cloudRetry');
    if (typeof cloudStatus !== 'undefined' && cloudStatus === 'ready'
        && (!rb || rb.style.display === 'none')) { recovered = true; break; }
  }
  const back = document.getElementById('tabGraph'); if (back) back.click();
  return { hasRetry, recovered };
})()`);
if (out.cloud?.skip) out.cloud = { skipped: out.cloud.skip };
else {
  hard('cloud retry appears', out.cloud?.hasRetry === true, JSON.stringify(out.cloud));
  hard('cloud retry recovers', out.cloud?.recovered === true);
}

// back to the graph view (best effort)
await ev(`(() => { const g = document.getElementById('tabGraph'); if (g) g.click(); return !!g; })()`);

out.jsErrors = errors.slice(0, 5);
hard('no JS errors', errors.length === 0, errors.slice(0, 2).join(' | '));
console.log(JSON.stringify(out, null, 1));
if (fails.length) { console.log('FAIL: ' + fails.join('; ')); process.exitCode = 1; }
else console.log('PASS');
// review-7: never leak the tab
try { await fetch(BASE + '/json/close/' + tab.id, { method: 'PUT' }); } catch (e) {}
ws.close();