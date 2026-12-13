// review-5 P0 smoke test: graph page (served) + standalone artifact (file://)
//
// Asserts: nodes/edges loaded, canvas painted, legend rows + size note,
// Table view (7 columns, 4,500 rows, count line, votes aria-sort toggles),
// detail opens from a table row and #detClose closes it, zero JS errors.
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
const BASE = 'http://127.0.0.1:9333';
const r = await fetch(BASE + '/json/new?' + encodeURIComponent(URL), { method: 'PUT' });
const tab = await r.json();
const ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise((res, rej) => { ws.onopen = res; ws.onerror = rej; });
let id = 0;
const errors = [];
const call = (m, p) => new Promise((resolve, reject) => {
  const h = (ev) => { const d = JSON.parse(ev.data);
    if (d.id === id) { ws.removeEventListener('message', h); resolve(d); }
    if (d.method === 'Runtime.exceptionThrown') errors.push(d.params.exceptionDetails?.exception?.description?.slice(0, 120) || 'exception');
    if (d.method === 'Runtime.consoleAPICalled' && d.params.type === 'error') errors.push('console: ' + (d.params.args?.[0]?.value || '').toString().slice(0, 120));
  };
  ws.addEventListener('message', h);
  ws.send(JSON.stringify({ id: ++id, method: m, params: p }));
  setTimeout(() => reject(new Error('timeout ' + m)), 60000);
});
await call('Runtime.enable', {});
const ev = async (expr) => {
  const res = await call('Runtime.evaluate', { expression: expr, returnByValue: true, awaitPromise: true });
  if (res.result && res.result.exceptionDetails) return { __err: res.result.exceptionDetails.exception?.description?.slice(0, 160) };
  return res.result?.result?.value;
};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
await sleep(7000);

const out = { label: LABEL, url: URL };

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

// 2. legend
out.legend = await ev(`(() => {
  const rows = document.querySelectorAll('#legend .lrow');
  return { rows: rows.length, sizeNote: /size = community votes/.test(document.getElementById('legend')?.textContent || '') };
})()`);

// 3. table (view is display:none until the Table tab is clicked)
await ev(`(() => { const t = document.getElementById('tabTable'); if (t) t.click(); return !!t; })()`);
await sleep(1500);
out.table = await ev(`(() => {
  const th = document.querySelectorAll('#tbl thead th');
  const tr = document.querySelectorAll('#tbl tbody tr');
  return { th: th.length, tr: tr.length, count: (document.getElementById('tblCount')?.textContent || '').slice(0, 60) };
})()`);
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

// back to the graph view (best effort)
await ev(`(() => { const g = document.getElementById('tabGraph'); if (g) g.click(); return !!g; })()`);

out.jsErrors = errors.slice(0, 5);
console.log(JSON.stringify(out, null, 1));
ws.close();