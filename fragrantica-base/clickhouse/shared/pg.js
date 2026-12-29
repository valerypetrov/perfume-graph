/* Shared shell (review: shared shell) — direction/gender vocabulary + nav behaviour.
   Served at /shared/pg.js to the three live pages; inlined into the
   self-contained graph artifact by build_base_graph.py. */
var DIR_ORDER = ['восточный','цветочный','фужерный','древесный','гурманский','кожаный','шипр','свежий','другое'];
// Direction values are stored in Russian in ClickHouse; DIR_EN maps them to
// English labels at the display layer (data stays canonical).
var DIR_EN = {восточный:'Oriental', цветочный:'Floral', фужерный:'Fougère', древесный:'Woody', гурманский:'Gourmand', кожаный:'Leather', шипр:'Chypre', свежий:'Fresh', другое:'Other'};
// Review-2 C3: the palette is defined ONCE as CSS vars in shared/pg.css (dark +
// light themes). The values below are only fallbacks for reads before the DOM
// exists; syncPalette() replaces them with the CSS var values on DOMContentLoaded
// and on every theme toggle, so canvas colors and CSS legends never diverge.
var DIR_COLOR = {восточный:'#e0b252', цветочный:'#e07a9b', фужерный:'#6fae6f', древесный:'#9a8f7e', гурманский:'#e08d6d', кожаный:'#c9704f', шипр:'#5aa3a6', свежий:'#56b7d6', другое:'#8b95a5'};
function dirColor(d){ return DIR_COLOR[d] || '#646d7d'; }
/* review-5 :66 — the standalone artifact opens from disk: live-only features
   (status, cloud, dossiers, refresh) get labelled instead of firing doomed
   file:///api/ fetches */
var PG_OFFLINE = location.protocol === 'file:';
/* One stroke-icon set for every functional control (craft floor: no emoji icons) */
var PG_ICONS = {
  flower: '<circle cx="12" cy="12" r="2.6"/><path d="M12 2.8c1.7 1.9 1.7 4.2 0 6.1-1.7-1.9-1.7-4.2 0-6.1z"/><path d="M12 2.8c1.7 1.9 1.7 4.2 0 6.1-1.7-1.9-1.7-4.2 0-6.1z" transform="rotate(72 12 12)"/><path d="M12 2.8c1.7 1.9 1.7 4.2 0 6.1-1.7-1.9-1.7-4.2 0-6.1z" transform="rotate(144 12 12)"/><path d="M12 2.8c1.7 1.9 1.7 4.2 0 6.1-1.7-1.9-1.7-4.2 0-6.1z" transform="rotate(216 12 12)"/><path d="M12 2.8c1.7 1.9 1.7 4.2 0 6.1-1.7-1.9-1.7-4.2 0-6.1z" transform="rotate(288 12 12)"/>',
  link: '<path d="M10 14a4 4 0 0 0 6 .4l3-3a4 4 0 0 0-5.7-5.7L11.8 7.2"/><path d="M14 10a4 4 0 0 0-6-.4l-3 3a4 4 0 0 0 5.7 5.7l1.5-1.5"/>',
  scale: '<path d="M12 3v18M8 21h8M12 5.5 5.5 7.5M12 5.5l6.5 2"/><path d="M5.5 7.5 2.8 13a3.4 3.4 0 0 0 5.4 0L5.5 7.5zM18.5 7.5 15.8 13a3.4 3.4 0 0 0 5.4 0l-2.7-5.5z"/>',
  route: '<circle cx="6" cy="19" r="2.4"/><circle cx="18" cy="5" r="2.4"/><path d="M8.4 19H15a3 3 0 0 0 0-6H9a3 3 0 0 1 0-6h6.6"/>',
  save: '<path d="M5 3h11l5 5v13H5z"/><path d="M8 3v5h8V3M8 21v-7h8v7"/>',
  menu: '<path d="M4 7h16M4 12h16M4 17h16"/>',
  bookmark: '<path d="M6 3h12v18l-6-4.2L6 21z"/>',
  download: '<path d="M12 3v11m0 0 4-4m-4 4-4-4M4 20h16"/>',
  search: '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.8-3.8"/>',
  plus: '<path d="M12 5v14M5 12h14"/>',
  sun: '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>',
  moon: '<path d="M20 13A8.5 8.5 0 1 1 11 4a6.5 6.5 0 0 0 9 9z"/>',
  compass: '<circle cx="12" cy="12" r="9"/><path d="m15.5 8.5-2 5-5 2 2-5z"/>',
  dice: '<rect x="3" y="3" width="18" height="18" rx="3"/><circle cx="8.5" cy="8.5" r="1.3" fill="currentColor" stroke="none"/><circle cx="15.5" cy="8.5" r="1.3" fill="currentColor" stroke="none"/><circle cx="8.5" cy="15.5" r="1.3" fill="currentColor" stroke="none"/><circle cx="15.5" cy="15.5" r="1.3" fill="currentColor" stroke="none"/>',
  chart: '<path d="M4 20V10M10 20V4M16 20v-8M2 20h20"/>',
  hourglass: '<path d="M5 2h14M5 22h14M7 2v3.5L12 12l-5 6.5V22M17 2v3.5L12 12l5 6.5V22"/>'
};
function pgIcon(name, size){
  size = size || 16;
  return '<svg class="ic" width="' + size + '" height="' + size + '" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + (PG_ICONS[name] || '') + '</svg>';
}
/* review-7 #4: --nav-h must clear the data-age banner too — it is a sibling
   ABOVE the sticky nav, and offsetHeight (the nav alone) put fixed drawers
   and the graph ☰ underneath banner+nav (✕ Close filters unreachable,
   elementFromPoint → topnav). The rect bottom at rest IS banner+nav. */
var pgNavEl = null;
function pgSyncNavH(){
  if(!pgNavEl) pgNavEl = document.querySelector('.topnav');
  if(!pgNavEl) return;
  document.documentElement.style.setProperty('--nav-h',
    Math.round(pgNavEl.getBoundingClientRect().bottom) + 'px');
}
/* review-3 feature 2: pipeline-status banner — an empty core table (the
   fix-first-1 failure mode) or an offline pipeline shows site-wide instead
   of being discovered through mysteriously empty pages */
function checkStatus(d){
  if(!d) return;
  var msg = '';
  /* review-7 #10: the pipeline writes pack/DERIVED_INCOMPLETE on any failed
     step — surface the marker instead of guessing from row counts */
  if(d.incomplete){
    msg = 'Pipeline incomplete — ' + d.incomplete + ' — re-run import.sh.';
  }else if(d.ok === false){
    msg = 'Data pipeline offline — pages may show stale or empty data.';
  }else{
    var bad = [];
    ['fragrances', 'perfume_opinions', 'scent_families'].forEach(function(t){
      if(!d.tables || !d.tables[t]) bad.push(t);
    });
    if(bad.length) msg = 'Empty data table' + (bad.length > 1 ? 's' : '') + ': ' +
      bad.join(', ') + ' — run the pipeline (import.sh).';
  }
  /* review-5 :68 — data age is part of trust: a calm note with the scrape
     date, age in days, pack date and partiality, not just pipeline liveness */
  var ageTxt = '';
  var ageD = d.last_scrape || d.snapshot;
  if(ageD && d.ok !== false && !msg){
    var t = Date.parse(ageD.length === 10 ? ageD + 'T00:00:00Z' : String(ageD).replace(' ', 'T') + 'Z');
    if(isFinite(t)){
      var days = Math.floor((Date.now() - t) / 86400000);
      /* review-8: a stale pack warns even with a recent scrape — the old
         30-day gate hid the warning */
      if(days >= 30 || (d.pack && d.pack.stale)){
        // UX Step 2: short plain text; dismissal persists per scrape date
        // (the red error banner is never persisted — see xb.onclick)
        var seenAge = false;
        try{ seenAge = localStorage.getItem('pgBannerSeen') === String(ageD).slice(0, 10); }catch(e){}
        if(!seenAge)
          ageTxt = 'Catalog last updated ' + String(ageD).slice(0, 10) + '. Newer releases may be missing.';
      }
    }
  }
  if(msg || ageTxt){
    var b = document.createElement('div');
    b.setAttribute('role', msg ? 'alert' : 'status');
    b.style.cssText = msg
      ? 'background:#5c1f1a;color:#ffd7d2;border-bottom:1px solid #8a3a32;' +
        'padding:8px 16px;font:13px/1.4 -apple-system,sans-serif;text-align:center'
      : 'background:var(--panel2);color:var(--muted);border-bottom:1px solid var(--border);' +
        'padding:6px 16px;font:12.5px/1.4 -apple-system,sans-serif;text-align:center';
    /* review-8: flex row — the ✕ keeps its own area instead of covering the
       last word on narrow screens */
    b.style.cssText += ';display:flex;align-items:center;gap:8px';
    var tx = document.createElement('span');
    tx.style.cssText = 'flex:1 1 auto;min-width:0';
    tx.textContent = (msg ? '⚠ ' : 'ℹ ') + (msg || ageTxt);
    b.appendChild(tx);
    /* review-7 #4: the banner is dismissible (it covers real estate on phones) */
    var xb = document.createElement('button');
    xb.type = 'button'; xb.textContent = '✕';
    xb.title = 'Dismiss'; xb.setAttribute('aria-label', 'Dismiss notice');
    xb.style.cssText = 'flex:0 0 auto;background:none;border:none;color:inherit;' +
      'font-size:14px;line-height:1;cursor:pointer;padding:4px 8px';
    xb.onclick = function(){
      if(!msg){ try{ localStorage.setItem('pgBannerSeen', String(ageD).slice(0, 10)); }catch(e){} }
      b.remove(); pgSyncNavH();
    };
    b.appendChild(xb);
    document.body.insertBefore(b, document.body.firstChild);
    pgSyncNavH();   // banner changed the layout — re-publish the clearance
  }
}
/* review-5 :20 — clipboard blocked over plain HTTP: show the URL in a
   selectable, focused field instead of a bare "Copy failed" */
function showUrlField(url){
  var ov = document.createElement('div');
  ov.id = 'pgShareOv';   // review-7: the graph's Escape handler checks for it
  ov.setAttribute('role', 'dialog'); ov.setAttribute('aria-modal', 'true');
  ov.setAttribute('aria-label', 'Copy this link');
  ov.style.cssText = 'position:fixed;inset:0;z-index:400;background:rgba(0,0,0,.55);' +
    'display:flex;align-items:center;justify-content:center;padding:16px';
  var box = document.createElement('div');
  box.style.cssText = 'background:var(--panel);border:1px solid var(--border);border-radius:12px;' +
    'padding:16px;max-width:520px;width:100%';
  var p = document.createElement('div');
  p.textContent = 'Clipboard unavailable — copy this link:';
  p.style.cssText = 'font:13px/1.4 -apple-system,sans-serif;color:var(--text);margin-bottom:8px';
  var inp = document.createElement('input');
  inp.value = url; inp.readOnly = true;
  inp.style.cssText = 'width:100%;box-sizing:border-box;background:var(--panel2);' +
    'border:1px solid var(--border);color:var(--text);border-radius:8px;padding:8px;' +
    'font:12px/1.4 ui-monospace,monospace';
  var row = document.createElement('div');
  row.style.cssText = 'display:flex;gap:8px;justify-content:flex-end;margin-top:10px';
  /* review-8: return focus to the element that opened the dialog — the
     hardcoded #shareBtn is not the opener on Search (#dShare) or Graph */
  var opener = document.activeElement;
  function mkBtn(label, fn){
    var b = document.createElement('button');
    b.type = 'button'; b.textContent = label;
    b.style.cssText = 'background:var(--panel2);border:1px solid var(--border);color:var(--text);' +
      'border-radius:7px;padding:6px 12px;cursor:pointer;font-size:12.5px';
    b.onclick = fn;
    row.appendChild(b);
    return b;
  }
  mkBtn('Select all', function(){ inp.focus(); inp.select(); });
  var closer = mkBtn('Close', function(){ close(); });
  function close(){
    document.removeEventListener('keydown', onKey);
    ov.remove();
    if(opener && opener.focus){ opener.focus(); return; }
    var sb = document.getElementById('shareBtn');
    if(sb) sb.focus();
  }
  function onKey(e){ if(e.key === 'Escape'){ e.stopPropagation(); close(); } }
  document.addEventListener('keydown', onKey);
  ov.addEventListener('click', function(e){ if(e.target === ov) close(); });
  box.appendChild(p); box.appendChild(inp); box.appendChild(row);
  ov.appendChild(box); document.body.appendChild(ov);
  inp.focus(); inp.select();
}
var GENDER_EN = {female:'Female', male:'Male', unisex:'Unisex'};
var GENDER_COLOR = {female:'#e07a9b', male:'#5b8dd9', unisex:'#9b7fd4'};
var _DIR_VAR = {'--dir-oriental':'восточный','--dir-floral':'цветочный','--dir-fougere':'фужерный','--dir-woody':'древесный','--dir-gourmand':'гурманский','--dir-leather':'кожаный','--dir-chypre':'шипр','--dir-fresh':'свежий','--dir-other':'другое'};
var _GEN_VAR = {'--fem':'female','--male':'male','--unisex':'unisex'};
// review-4 #8: DOM contexts must emit var(--dir-*) so the browser re-resolves
// the colour on theme change — a resolved hex baked into an inline style is
// what left the old palette behind for three reviews running.
var DIR_CSS = {};
for(var _dk in _DIR_VAR){ DIR_CSS[_DIR_VAR[_dk]] = _dk.replace('--dir-', ''); }
function dirVar(d){ return 'var(--dir-' + (DIR_CSS[d] || 'other') + ')'; }
function genVar(g){ return 'var(--' + (g === 'female' ? 'fem' : g === 'male' ? 'male' : 'unisex') + ')'; }
function syncPalette(){
  var cs;
  try{ cs = getComputedStyle(document.body || document.documentElement); }catch(e){ return; }
  var k, x;
  for(k in _DIR_VAR){ x = cs.getPropertyValue(k); if(x && x.trim()) DIR_COLOR[_DIR_VAR[k]] = x.trim(); }
  for(k in _GEN_VAR){ x = cs.getPropertyValue(k); if(x && x.trim()) GENDER_COLOR[_GEN_VAR[k]] = x.trim(); }
}
document.addEventListener('DOMContentLoaded', function(){
  syncPalette();
  // Theme toggles differ per page: playground/graph set data-theme on <html>,
  // timeline/analytics toggle body.light — watch both so the maps stay in sync.
  // review-3: the ☀/☾ button also gets an accessible name + pressed state.
  var tb = document.getElementById('themeBtn');
  function syncThemeAria(){
    if(!tb) return;
    /* T2: trust saved pgTheme (the user's last explicit choice) — a stale DOM
       signal from the other theme mechanism used to pin aria-pressed in both themes */
    var saved = null;
    try{ saved = localStorage.getItem('pgTheme'); }catch(e){}
    var light = (saved === 'light' || saved === 'dark') ? saved === 'light'
      : ((document.body && document.body.classList.contains('light')) ||
         document.documentElement.getAttribute('data-theme') === 'light');
    tb.setAttribute('aria-pressed', light ? 'true' : 'false');
  }
  if(tb) tb.addEventListener('click', syncThemeAria);   // T2: also refresh on toggle, same tick
  try{
    new MutationObserver(function(){ syncPalette(); syncThemeAria(); }).observe(document.documentElement, {attributes:true, attributeFilter:['data-theme']});
    if(document.body) new MutationObserver(function(){ syncPalette(); syncThemeAria(); }).observe(document.body, {attributes:true, attributeFilter:['class']});
  }catch(e){}
  syncThemeAria();
  // Review-2 FIX10: publish the nav's real height so pages can place fixed
  // elements (graph ☰, mobile drawer) below it instead of guessing 51/58px.
  // review-7 #4: pgSyncNavH measures the rect bottom (banner + nav), and the
  // status banner re-syncs after it is inserted.
  pgSyncNavH();
  window.addEventListener('resize', pgSyncNavH);
  var nb = document.getElementById('navBack');
  if(nb){
    // Review server-misc: history.length counts other sites too — only trust
    // it when we actually arrived from within this app.
    function cameFromApp(){
      var ref = document.referrer;
      try{ return !!ref && new URL(ref).host === location.host && history.length > 1; }catch(e){ return false; }
    }
    if(!cameFromApp()){
      /* review-7: a fresh tab has nothing to go back to — the ⌂ button
         dropped the current hash for no reason; the nav strip already
         carries a Graph link */
      nb.style.display = 'none';
    }
    nb.onclick = function(){
      if(cameFromApp()) history.back();
      else location.href = '/';
    };
  }
  // review-3 phone nav: only .tn-links scrolls now — reveal the active link
  var onLink = document.querySelector('.tn-link.on');
  if(onLink && onLink.scrollIntoView) try{ onLink.scrollIntoView({inline:'center', block:'nearest'}); }catch(e){}
  /* review-5 :20 — mark the active page for AT, and fade the link strip's
     edge while more tabs sit off-screen (the strip hides its scrollbar) */
  document.querySelectorAll('.tn-link.on').forEach(function(a){ a.setAttribute('aria-current', 'page'); });
  var tl = document.querySelector('.tn-links');
  if(tl){
    function navCue(){ tl.classList.toggle('hasMore', tl.scrollWidth - tl.clientWidth - tl.scrollLeft > 4); }
    navCue();
    tl.addEventListener('scroll', navCue, {passive: true});
    window.addEventListener('resize', navCue);
  }
  /* review-5 :20 — one Share action on every page; when the clipboard is
     unavailable (plain HTTP) the URL shows in a selectable field */
  /* review-7: the artifact's nav links resolve to file:///search — hide the
     strip; the pages it points at do not exist offline */
  if(typeof PG_OFFLINE !== 'undefined' && PG_OFFLINE){
    var _ntl = document.querySelector('.tn-links'); if(_ntl) _ntl.style.display = 'none';
  }
  if(!document.getElementById('shareBtn')){
    var sb = document.createElement('button');
    sb.className = 'tn-btn'; sb.id = 'shareBtn';
    sb.type = 'button'; sb.title = 'Copy a link to this exact view'; sb.innerHTML = pgIcon('link') + ' Share';
    var tr = document.querySelector('.tn-right');
    if(tr) tr.appendChild(sb);
  }
  var sbtn = document.getElementById('shareBtn');
  if(sbtn && !sbtn._pgShare){
    sbtn._pgShare = true;
    sbtn.onclick = function(){
      var btn = this;
      try{ if(typeof writeHashNow === 'function') writeHashNow(); }catch(e){}
      var url = location.href;
      var done = function(ok){
        btn.textContent = ok ? '✓ Copied' : 'Copy failed';
        clearTimeout(btn._t); btn._t = setTimeout(function(){ btn.innerHTML = pgIcon('link') + ' Share'; }, 1600);
        if(!ok) showUrlField(url);
      };
      var fallback = function(){
        try{
          var ta = document.createElement('textarea');
          ta.value = url; ta.style.position = 'fixed'; ta.style.opacity = '0';
          document.body.appendChild(ta); ta.select();
          var ok = document.execCommand('copy'); ta.remove(); done(ok);
        }catch(e){ done(false); }
      };
      if(navigator.clipboard && navigator.clipboard.writeText)
        navigator.clipboard.writeText(url).then(function(){ done(true); }, fallback);
      else fallback();
    };
  }
  // review-3 feature 2: /api/status check, cached 10 min per tab session
  try{
    if(PG_OFFLINE){
      var ob = document.createElement('div');
      ob.setAttribute('role', 'status');
      ob.style.cssText = 'background:var(--panel2);color:var(--muted);border-bottom:1px solid var(--border);' +
        'padding:6px 16px;font:12.5px/1.4 -apple-system,sans-serif;text-align:center';
      ob.textContent = 'ℹ Offline artifact — embedded data only; live status, cloud, dossiers and refresh need the server.';
      document.body.insertBefore(ob, document.body.firstChild);
    } else {
    var _sc = null;
    try{ _sc = JSON.parse(sessionStorage.getItem('pgStatus') || 'null'); }catch(e){}
    if(_sc && _sc.ts && Date.now() - _sc.ts < 600000) checkStatus(_sc.data);
    else fetch('/api/status').then(function(r){ return r.json(); }).then(function(d){
      try{ sessionStorage.setItem('pgStatus', JSON.stringify({ts: Date.now(), data: d})); }catch(e){}
      checkStatus(d);
    }).catch(function(){});
    }
  }catch(e){}
});
/* ---------- feature #7: "why similar" pair explainer ----------
   Shared by the search detail cards and the graph dossier/path bar:
   any element with data-pair="a,b" toggles the explainer card. */
function pgPairHtml(d){
  var A = d.a, B = d.b;
  var esc = function(s){ return String(s == null ? '' : s).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); };
  var h = '<div class="pgh"><b>Why similar</b> · ' + esc(A.brand) + ' — ' + esc(A.name) +
    ' ↔ ' + esc(B.brand) + ' — ' + esc(B.name) + '</div>';
  var vs = d.votes || [];
  if(!vs.length) h += '<div class="pgrow pgmut">No direct community votes link these two.</div>';
  vs.forEach(function(v){
    var tot = v.up + v.down;
    var ag = tot > 0 ? ' · ' + Math.round(100 * v.up / tot) + '% agree' : '';
    var from = v.from === A.id ? esc(A.name) + ' → ' + esc(B.name)
                               : esc(B.name) + ' → ' + esc(A.name);
    h += '<div class="pgrow">⤳ ' + from + ' <span class="pgmut">[' + esc(v.kind) + ']</span>' +
      ' ▲' + v.up + ' ▼' + v.down + '<span class="pgmut">' + ag + '</span></div>';
  });
  [['top','Top notes'],['heart','Heart notes'],['base','Base notes']].forEach(function(t){
    var n = d.notes && d.notes[t[0]];
    if(!n) return;
    if(n.shared.length) h += '<div class="pgrow">' + t[1] + ': <b>' + n.shared.map(esc).join(', ') + '</b></div>';
    if(n.aOnly.length || n.bOnly.length)
      h += '<div class="pgrow pgmut">only ' + esc(A.name) + ': ' + (n.aOnly.map(esc).join(', ') || '—') +
        ' · only ' + esc(B.name) + ': ' + (n.bOnly.map(esc).join(', ') || '—') + '</div>';
  });
  var ac = d.accords || {};
  if(ac.shared && ac.shared.length)
    h += '<div class="pgrow">Shared accords: <b>' + ac.shared.map(esc).join(', ') + '</b></div>';
  return h;
}
function pgPairToggle(el, a, b){
  var host = el.closest('.simrow') || el.closest('.sc') || el;
  var inBar = !!el.closest('#pathBar');
  var prev = inBar ? document.querySelector('.pgpair.pgfloat')
                   : host.parentNode.querySelector(':scope > .pgpair[data-for="' + a + ',' + b + '"]');
  if(prev && prev.getAttribute('data-for') === a + ',' + b){ prev.remove(); return; }
  if(prev) prev.remove();   // a different pair: swap the box, don't just close it
  var box = document.createElement('div');
  box.className = 'pgpair' + (inBar ? ' pgfloat' : '');
  box.setAttribute('data-for', a + ',' + b);
  box.innerHTML = '<span class="pgmut">loading…</span>';
  if(inBar) document.body.appendChild(box);
  else host.parentNode.insertBefore(box, host.nextSibling);
  fetch('/api/pair?a=' + a + '&b=' + b).then(function(r){ return r.ok ? r.json() : null; })
    .then(function(d){ box.innerHTML = d ? pgPairHtml(d) : '<span class="pgmut">pair data unavailable</span>'; })
    .catch(function(){ box.innerHTML = '<span class="pgmut">pair fetch failed</span>'; });
}
document.addEventListener('click', function(e){
  var el = e.target.closest('[data-pair]');
  if(!el) return;
  e.preventDefault();
  var parts = String(el.getAttribute('data-pair')).split(',');
  if(parts.length !== 2) return;
  pgPairToggle(el, +parts[0], +parts[1]);
});

/* ---------- feature #10: profile export/import ----------
   The per-browser stores (watchlist, saved searches, query history,
   saved graph views) collected into one JSON file and merged back.
   Merge = dedupe union (by id for watchlist, by content otherwise),
   current items first, per-key caps. */
var PG_PROFILE_KEYS = ['pgWatchlist', 'pgWearLog', 'pgSavedSearches', 'pgQueryHistory', 'pgSavedViews', 'pgCompareViews', 'pgTaste', 'pgNoteGame'];
function pgProfileRead(key){
  try{ var v = JSON.parse(localStorage.getItem(key)); return (v === undefined) ? null : v; }
  catch(e){ return null; }
}
function pgProfileCollect(){
  var data = {};
  PG_PROFILE_KEYS.forEach(function(k){
    var v = pgProfileRead(k);
    if(v != null) data[k] = v;
  });
  return {app:'perfume-graph', version:1, exported:new Date().toISOString(), data:data};
}
function pgProfileMerge(key, incoming){
  // pgTaste is an object of id lists (like/skip/own), not an array — union
  // each list instead of dropping the whole taste profile on import
  if(key === 'pgTaste'){
    if(!incoming || typeof incoming !== 'object' || Array.isArray(incoming)) return false;
    // snapshot the local store ONCE — a second read after normalizing an
    // absent store returned null and threw on .like, aborting the import
    var orig = pgProfileRead('pgTaste');
    if(!orig || typeof orig !== 'object' || Array.isArray(orig)) orig = {};
    var inLike = {}, inDis = {}, localLike = {}, localDis = {};
    (incoming.like || []).forEach(function(id){ inLike[+id] = 1; });
    (incoming.dislike || []).forEach(function(id){ inDis[+id] = 1; });
    (orig.like || []).forEach(function(id){ localLike[+id] = 1; });
    (orig.dislike || []).forEach(function(id){ localDis[+id] = 1; });
    function unionIds(a, b){
      var seen = {}, out = [];
      (a || []).concat(b || []).forEach(function(id){
        id = +id; if(!id || seen[id]) return; seen[id] = 1; out.push(id);
      });
      return out;
    }
    // Love and Skip are exclusive: local feedback wins; an incoming id in
    // both lists resolves to Love (deterministic tie rule)
    var curT = {
      like: unionIds(orig.like, incoming.like).filter(function(id){ return !localDis[id]; }),
      dislike: unionIds(orig.dislike, incoming.dislike).filter(function(id){
        return !localLike[id] && !(inLike[id] && !localDis[id]);
      }),
      owned: unionIds(orig.owned, incoming.owned)
    };
    try{ localStorage.setItem('pgTaste', JSON.stringify(curT)); }catch(e){ return false; }
    return true;
  }
  // pgNoteGame is a {streak, best} object — keep the higher best, keep the
  // current streak (an imported streak from another browser is stale)
  if(key === 'pgNoteGame'){
    if(!incoming || typeof incoming !== 'object' || Array.isArray(incoming)) return false;
    var curG = pgProfileRead('pgNoteGame');
    if(!curG || typeof curG !== 'object') curG = {streak: 0, best: 0};
    curG.best = Math.max(+curG.best || 0, +incoming.best || 0);
    try{ localStorage.setItem('pgNoteGame', JSON.stringify(curG)); }catch(e){ return false; }
    return true;
  }
  var cap = ({'pgQueryHistory': 20, 'pgSavedSearches': 30, 'pgSavedViews': 30,
              'pgCompareViews': 12})[key] || 5000;
  if(!Array.isArray(incoming)) return false;
  var cur = pgProfileRead(key);
  if(!Array.isArray(cur)){
    try{ localStorage.setItem(key, JSON.stringify(incoming.slice(0, cap))); }catch(e){ return false; }
    return true;
  }
  var seen = {}, out = [];
  cur.concat(incoming).forEach(function(it){
    var k = (it && typeof it === 'object') ? (it.id != null ? 'id:' + it.id : JSON.stringify(it)) : String(it);
    if(seen[k]) return;
    seen[k] = 1; out.push(it);
  });
  try{ localStorage.setItem(key, JSON.stringify(out.slice(0, cap))); }catch(e){ return false; }
  return true;
}
function pgProfileImport(obj){
  if(!obj || obj.app !== 'perfume-graph' || !obj.data) return 0;
  var n = 0;
  Object.keys(obj.data).forEach(function(k){
    if(PG_PROFILE_KEYS.indexOf(k) < 0) return;
    try{ if(pgProfileMerge(k, obj.data[k])) n++; }catch(e){ /* keep merging the rest */ }
  });
  return n;
}
(function(){
  function pgEsc(s){ return String(s == null ? '' : s).replace(/[&<>"']/g, function(c){
    return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]; }); }
  function pgProfileModal(){
    var ov = document.createElement('div');
    ov.className = 'pgprof-ov';
    ov.setAttribute('role', 'dialog');
    ov.setAttribute('aria-modal', 'true');
    ov.setAttribute('aria-label', 'Profile export / import');
    var opener = document.getElementById('pgProfileBtn');
    function closeOv(){ ov.remove(); if(opener) opener.focus(); }
    var c = pgProfileCollect();
    var counts = PG_PROFILE_KEYS.map(function(k){
      var v = c.data[k];
      if(Array.isArray(v) && v.length) return k.replace(/^pg/, '') + ': ' + v.length;
      if(k === 'pgTaste' && v && typeof v === 'object'){
        var n = (v.like || []).length + (v.dislike || []).length + (v.owned || []).length;
        if(n) return 'Taste: ' + n;
      }
      if(k === 'pgNoteGame' && v && typeof v === 'object' && (v.best || v.streak)) return 'NoteGame: best ' + (v.best || 0);
      return null;
    }).filter(Boolean).join(' · ') || 'nothing saved in this browser yet';
    ov.innerHTML = '<div class="pgprof-card">' +
      '<div class="pgh"><b>Profile</b> <span class="pgmut">— stored in this browser only</span></div>' +
      '<div class="pgrow">' + pgEsc(counts) + '</div>' +
      '<div class="pgrow">' +
        '<button class="pgbtn" id="pgProfDl">' + pgIcon('download') + ' Download .json</button>' +
        '<button class="pgbtn" id="pgProfImport">⬆ Import .json</button>' +
        '<input type="file" id="pgProfFile" accept=".json,application/json" style="display:none">' +
      '</div>' +
      '<div class="pgrow pgmut" id="pgProfMsg"></div>' +
      '<div class="pgrow"><button class="pgbtn" id="pgProfClose">Close</button></div></div>';
    document.body.appendChild(ov);
    ov.addEventListener('click', function(e){ if(e.target === ov) closeOv(); });
    ov.addEventListener('keydown', function(e){ if(e.key === 'Escape'){ e.stopPropagation(); closeOv(); } });
    ov.querySelector('#pgProfClose').onclick = closeOv;
    ov.querySelector('#pgProfImport').onclick = function(){ ov.querySelector('#pgProfFile').click(); };
    ov.querySelector('#pgProfDl').onclick = function(){
      var blob = new Blob([JSON.stringify(pgProfileCollect(), null, 1)], {type:'application/json'});
      var a = document.createElement('a');
      a.href = URL.createObjectURL(blob);
      a.download = 'perfume-graph-profile.json';
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(function(){ URL.revokeObjectURL(a.href); }, 4000);
    };
    ov.querySelector('#pgProfFile').onchange = function(e){
      var f = e.target.files && e.target.files[0];
      if(!f) return;
      var msg = ov.querySelector('#pgProfMsg');
      var rd = new FileReader();
      rd.onload = function(){
        try{
          var n = pgProfileImport(JSON.parse(String(rd.result)));
          msg.textContent = n ? ('merged ' + n + ' store(s) — reload the pages to see them')
                              : 'not a perfume-graph profile file';
        }catch(err){ msg.textContent = 'import failed: ' + err.message; }
      };
      rd.readAsText(f);
    };
    var first = ov.querySelector('#pgProfDl');
    if(first) first.focus();
  }
  function inject(){
    if(!document.body || document.getElementById('pgProfileBtn')) return;
    var btn = document.createElement('button');
    btn.id = 'pgProfileBtn';
    btn.type = 'button';
    btn.innerHTML = pgIcon('save', 18);
    btn.title = 'Back up or restore your saved data';
    btn.setAttribute('aria-label', 'Back up or restore your saved data');
    btn.onclick = pgProfileModal;
    document.body.appendChild(btn);
  }
  if(document.readyState === 'loading') document.addEventListener('DOMContentLoaded', inject);
  else inject();
})();

/* U8: keep the theme in sync across tabs and OS appearance changes.
   Pages still write pgTheme only on user toggle; this listener only
   reacts (storage events fire in OTHER tabs; the media listener only
   applies when nothing is saved). */
(function(){
  function apply(t){
    if(t !== 'light' && t !== 'dark') return;
    // pages with their own applyTheme (canvas redraw, palette sync) own it
    if(typeof window.applyTheme === 'function'){ window.applyTheme(t, false); return; }
    if(document.body) document.body.classList.toggle('light', t === 'light');
    document.documentElement.setAttribute('data-theme', t);
    var b = document.getElementById('themeBtn');
    if(b){
      b.textContent = t === 'light' ? '☾' : '☀';
      b.setAttribute('aria-pressed', t === 'light' ? 'true' : 'false');
    }
  }
  window.addEventListener('storage', function(e){
    if(e.key === 'pgTheme' && e.newValue) apply(e.newValue);
  });
  if(window.matchMedia){
    var mq = matchMedia('(prefers-color-scheme: light)');
    if(mq.addEventListener) mq.addEventListener('change', function(){
      var saved = null;
      try{ saved = localStorage.getItem('pgTheme'); }catch(err){}
      if(!saved) apply(mq.matches ? 'light' : 'dark');
    });
  }
})();

/* feature #12: snapshot-history sparklines — shared by the search detail
   panel (full block) and the watchlist rows (compact mini). Data comes
   from /api/history (fragrance_snapshots, append-only). */
function pgSparkSvg(vals, w, h){
  var pts0 = [];
  vals.forEach(function(v, i){ if(v != null && isFinite(v)) pts0.push([i, v]); });
  if(!pts0.length) return '';
  if(pts0.length < 2){
    return '<svg width="' + w + '" height="' + h + '" style="vertical-align:middle">' +
      '<circle cx="' + (w - 3) + '" cy="' + (h / 2) + '" r="2.5" fill="currentColor"/></svg>';
  }
  var nums = pts0.map(function(t){ return t[1]; });
  var mn = Math.min.apply(null, nums), mx = Math.max.apply(null, nums);
  var span = (mx - mn) || 1, pts = [];
  pts0.forEach(function(t){
    var x = 2 + (t[0] / Math.max(1, vals.length - 1)) * (w - 4);
    var y = h - 3 - ((t[1] - mn) / span) * (h - 6);
    pts.push(x.toFixed(1) + ',' + y.toFixed(1));
  });
  var last = pts[pts.length - 1].split(',');
  return '<svg width="' + w + '" height="' + h + '" style="vertical-align:middle">' +
    '<polyline points="' + pts.join(' ') + '" fill="none" stroke="currentColor" stroke-width="1.5"/>' +
    '<circle cx="' + last[0] + '" cy="' + last[1] + '" r="2" fill="currentColor"/></svg>';
}
function pgSparkDelta(last, prev, isFloat){
  var d = last - prev;
  var col = d > 0 ? 'var(--up,#4a9d6e)' : (d < 0 ? 'var(--down,#c0564a)' : 'var(--muted)');
  var arrow = d > 0 ? '▲' : (d < 0 ? '▼' : '—');
  var dv = isFloat ? Math.abs(d).toFixed(2) : String(Math.round(Math.abs(d)));
  return '<span style="color:' + col + ';white-space:nowrap">' + arrow + ' ' + dv + '</span>';
}
/* full block for the search detail: rating / votes / want rows */
function pgSparkBlock(hist){
  if(!hist || !hist.length) return '<span style="color:var(--muted)">no snapshot history yet</span>';
  var d0 = String(hist[0].d || '').replace(/[^0-9-]/g, '');
  if(hist.length === 1)
    return '<span style="color:var(--muted)">1 snapshot (' + d0 +
      ') — trends appear as the weekly refresh accumulates</span>';
  function row(label, pick, isFloat){
    var ser = [];
    hist.forEach(function(h){ var v = pick(h); if(v != null && isFinite(v)) ser.push(v); });
    if(ser.length < 2) return '';
    var last = ser[ser.length - 1];
    var fv = isFloat ? last.toFixed(2) : String(Math.round(last));
    return '<div style="display:flex;align-items:center;gap:8px;margin:4px 0;font-size:12.5px">' +
      '<span style="width:48px;color:var(--muted)">' + label + '</span>' +
      '<span>' + pgSparkSvg(ser, 90, 18) + '</span>' +
      '<span style="min-width:56px">' + fv + '</span>' +
      pgSparkDelta(last, ser[ser.length - 2], isFloat) + '</div>';
  }
  return row('rating', function(h){ return h.rating; }, true) +
         row('votes', function(h){ return h.votes; }, false) +
         row('want', function(h){ return h.want; }, false);
}
/* compact one-liner for watchlist table cells: rating trend only */
function pgSparkMini(hist){
  var ser = [];
  (hist || []).forEach(function(h){ if(h.rating != null && isFinite(h.rating)) ser.push(h.rating); });
  if(!ser.length) return '–';
  if(ser.length === 1)
    return '<span style="color:var(--muted)" title="single snapshot — trends appear as the weekly refresh accumulates">•</span>';
  var last = ser[ser.length - 1];
  return '<span style="white-space:nowrap">' + pgSparkSvg(ser, 56, 16) + ' ' +
    pgSparkDelta(last, ser[ser.length - 2], true) + '</span>';
}
