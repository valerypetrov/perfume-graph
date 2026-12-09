/* Shared shell (review: shared shell) — direction/gender vocabulary + nav behaviour.
   Served at /shared/pg.js to the three live pages; inlined into the
   self-contained graph artifact by build_base_graph.py. */
var DIR_ORDER = ['восточный','цветочный','фужерный','древесный','гурманский','кожаный','шипр','свежий','другое'];
// Direction values are stored in Russian in ClickHouse; DIR_EN maps them to
// English labels at the display layer (data stays canonical).
var DIR_EN = {восточный:'Oriental', цветочный:'Floral', фужерный:'Fougère', древесный:'Woody', гурманский:'Gourmand', кожаный:'Leather', шипр:'Chypre', свежий:'Fresh', другое:'Other'};
var DIR_COLOR = {восточный:'#e0b252', цветочный:'#e07a9b', фужерный:'#6fae6f', древесный:'#9a8f7e', гурманский:'#e08d6d', кожаный:'#a04f38', шипр:'#5f8a8b', свежий:'#56b7d6', другое:'#6b7280'};
function dirColor(d){ return DIR_COLOR[d] || '#6b7280'; }
var GENDER_EN = {female:'Female', male:'Male', unisex:'Unisex'};
var GENDER_COLOR = {female:'#e07a9b', male:'#5b8dd9', unisex:'#9b7fd4'};
document.addEventListener('DOMContentLoaded', function(){
  var nb = document.getElementById('navBack');
  if(nb) nb.onclick = function(){ if(history.length > 1) history.back(); else location.href = '/'; };
});