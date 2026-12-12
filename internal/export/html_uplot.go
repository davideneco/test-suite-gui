package export

import (
	"encoding/json"
	"fmt"
	"html"
	"os"
	"path/filepath"
	"strings"

	benchsuitego "github.com/davideneco/benchsuite-go"
	"github.com/davideneco/benchsuite-go/internal/model"
)

// RenderHTML génère le document HTML autonome complet propulsé par uPlot v1.6.32 (100 % hors-ligne).
// Il inclut : zoom fluide 100 000+ points, renommage interactif des courbes, sauvegarde HTML autonome,
// export PNG / presse-papiers, comparaison multi-rapports, distinction SSD/HDD, CPU0/CPU1 et thème Clair/Sombre/Auto.
func RenderHTML(payload *model.ReportPayload) (string, error) {
	rawJSON, err := json.Marshal(payload)
	if err != nil {
		return "", err
	}
	// Protéger </script> dans le JSON embarqué
	safeJSON := strings.ReplaceAll(string(rawJSON), "</", `<\/`)

	title := html.EscapeString(fmt.Sprintf("%s — Rapport %s", benchsuitego.AppName, payload.System.Name))
	doc := htmlReportTemplate
	doc = strings.ReplaceAll(doc, "%%TITLE%%", title)
	doc = strings.ReplaceAll(doc, "%%UPLOT_CSS%%", benchsuitego.UPlotCSS)
	doc = strings.ReplaceAll(doc, "%%UPLOT_JS%%", benchsuitego.UPlotJS)
	doc = strings.ReplaceAll(doc, "%%PAYLOAD%%", safeJSON)
	return doc, nil
}

// ExportHTML écrit le rapport HTML uPlot autonome dans outDir.
func ExportHTML(payload *model.ReportPayload, outDir string) (string, error) {
	if err := os.MkdirAll(outDir, 0755); err != nil {
		return "", err
	}
	content, err := RenderHTML(payload)
	if err != nil {
		return "", err
	}
	path := filepath.Join(outDir, fmt.Sprintf("benchsuite_report_%s.html", timestampTag()))
	if err := os.WriteFile(path, []byte(content), 0644); err != nil {
		return "", err
	}
	return path, nil
}

const htmlReportTemplate = `<!DOCTYPE html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>%%TITLE%%</title>
<style>
%%UPLOT_CSS%%
:root{
  --bg:#0d0d0d;--card:#141414;--card2:#1b1b1b;--border:#2a2a2a;--text:#f1f5f9;--muted:#94a3b8;
  --accent:#ff6600;--accent2:#f97316;--ok:#a6e3a1;--err:#f38ba8;--warn:#f9e2af;--grid:rgba(255,255,255,.07);
}
html[data-theme="light"]{
  --bg:#f8fafc;--card:#ffffff;--card2:#f1f5f9;--border:#d8dee9;--text:#0f172a;--muted:#475569;
  --accent:#ea580c;--accent2:#f97316;--ok:#15803d;--err:#be123c;--warn:#b45309;--grid:rgba(15,23,42,.08);
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font-family:Inter,system-ui,-apple-system,Segoe UI,Roboto,sans-serif;font-size:14px;line-height:1.45}
.wrap{max-width:1440px;margin:0 auto;padding:18px 20px 40px}
.header{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;flex-wrap:wrap;background:var(--card);border:1px solid var(--border);border-radius:14px;padding:16px 20px;margin-bottom:14px}
.brand{display:flex;align-items:center;gap:10px;font-size:20px;font-weight:700}
.badge{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;font-size:11px;font-weight:700;background:rgba(255,102,0,.16);color:var(--accent);border:1px solid rgba(255,102,0,.35)}
.meta{color:var(--muted);font-size:12px;margin-top:4px}
.actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.btn{background:var(--card2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:7px 12px;font-size:12px;font-weight:600;cursor:pointer;transition:.15s}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.primary:hover{filter:brightness(1.08);color:#fff}
.btn.ok{border-color:var(--ok);color:var(--ok)}
.tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px;border-bottom:1px solid var(--border);padding-bottom:8px}
.tab{background:transparent;color:var(--muted);border:1px solid transparent;border-radius:8px;padding:8px 14px;font-size:13px;font-weight:600;cursor:pointer}
.tab:hover{color:var(--text);background:var(--card)}
.tab.active{background:var(--accent);color:#fff;border-color:var(--accent)}
.view{display:none}
.view.active{display:block}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px;margin-bottom:14px}
.card{background:var(--card);border:1px solid var(--border);border-radius:12px;padding:14px 16px;margin-bottom:12px}
.kpi-lbl{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.kpi-val{font-size:24px;font-weight:700;margin-top:4px}
.verdict{border-left:5px solid var(--ok);display:flex;justify-content:space-between;align-items:flex-start;gap:12px;flex-wrap:wrap}
.verdict.warn{border-left-color:var(--warn)}
.verdict.fail{border-left-color:var(--err)}
.rule-list{margin:10px 0 0;padding:0;list-style:none;display:grid;gap:6px}
.rule-item{display:flex;gap:8px;align-items:baseline;font-size:13px;padding:6px 10px;border-radius:8px;background:var(--card2)}
.toolbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:10px}
select,input[type=text],textarea{background:var(--card2);color:var(--text);border:1px solid var(--border);border-radius:8px;padding:7px 10px;font-size:13px}
.metric-tabs{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:10px}
.mtab{background:var(--card2);color:var(--muted);border:1px solid var(--border);border-radius:8px;padding:6px 11px;font-size:12px;font-weight:600;cursor:pointer}
.mtab.active{background:var(--accent);color:#fff;border-color:var(--accent)}
.stat-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:8px;margin-bottom:10px}
.stat-card{background:var(--card2);border:1px solid var(--border);border-radius:10px;padding:10px 12px}
.stat-title{font-size:12px;font-weight:600;display:flex;align-items:center;gap:6px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.stat-dot{width:10px;height:10px;border-radius:999px;flex-shrink:0}
.stat-val{font-size:20px;font-weight:700;margin:4px 0 2px}
.stat-range{display:flex;justify-content:space-between;font-size:11px;color:var(--muted)}
.legend-row{display:flex;gap:8px;flex-wrap:wrap;margin:8px 0 10px}
.legend-item{display:inline-flex;align-items:center;gap:6px;padding:4px 9px;border-radius:999px;background:var(--card2);border:1px solid var(--border);font-size:12px;cursor:pointer;user-select:none}
.legend-item.muted{opacity:.45;text-decoration:line-through}
.legend-line{width:14px;height:3px;border-radius:2px;display:inline-block}
.legend-edit{background:none;border:none;color:inherit;opacity:.7;cursor:pointer;padding:0 0 0 3px;font-size:11px}
.legend-edit:hover{opacity:1;color:var(--accent)}
.chart-host{width:100%;min-height:380px;position:relative;overflow:hidden}
.uplot{font-family:inherit!important}
.u-legend{display:none!important}
.banner{display:none;margin-bottom:10px;padding:10px 14px;border-radius:10px;font-size:13px}
.rename-panel{display:none;margin-bottom:12px;padding:12px 14px;border-radius:10px;background:var(--card2);border:1px solid var(--border)}
.rename-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(250px,1fr));gap:8px;margin-top:8px}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{padding:8px 10px;border-bottom:1px solid var(--border);text-align:left;vertical-align:top}
th{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.04em}
.pill{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700}
.pill.ok{background:rgba(166,227,161,.18);color:var(--ok)}
.pill.error{background:rgba(243,139,168,.18);color:var(--err)}
.pill.stopped{background:rgba(249,226,175,.18);color:var(--warn)}
.pill.skipped{background:rgba(148,163,184,.18);color:var(--muted)}
.muted{color:var(--muted)}
.filter-bar{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:12px}
.fbtn{background:var(--card2);color:var(--muted);border:1px solid var(--border);border-radius:8px;padding:6px 10px;font-size:12px;cursor:pointer}
.fbtn.active{background:var(--accent);color:#fff;border-color:var(--accent)}
.tooltip-box{position:absolute;pointer-events:none;z-index:20;background:rgba(15,23,42,.95);color:#f8fafc;border:1px solid #334155;border-radius:8px;padding:8px 10px;font-size:12px;display:none;min-width:170px;box-shadow:0 8px 24px rgba(0,0,0,.35)}
</style>
</head>
<body>
<div class="wrap">
  <header class="header">
    <div>
      <div class="brand">
        <span>⚡ BenchSuite-Go</span>
        <span class="badge" id="engineBadge">uPlot · natif Go</span>
      </div>
      <div class="meta" id="headerMeta"></div>
    </div>
    <div class="actions">
      <button type="button" class="btn" id="themeBtn" onclick="cycleTheme()">🌙 Sombre</button>
      <button type="button" class="btn primary" onclick="downloadModifiedHtml()">💾 Enregistrer le HTML</button>
    </div>
  </header>

  <nav class="tabs" id="mainTabs">
    <button type="button" class="tab active" data-view="summary">Synthèse &amp; Verdict</button>
    <button type="button" class="tab" data-view="charts">Graphiques (uPlot)</button>
    <button type="button" class="tab" data-view="benches">Résultats détaillés</button>
    <button type="button" class="tab" data-view="compare">Comparaison HTML</button>
    <button type="button" class="tab" data-view="sysinfo">Informations système</button>
  </nav>

  <section id="summary" class="view active">
    <div id="verdictCard" class="card verdict"></div>
    <div class="kpi-grid" id="kpiGrid"></div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px">
        <strong>Notes opérateur</strong>
        <span class="muted" style="font-size:12px">Sauvegardées dans le fichier via « 💾 Enregistrer le HTML »</span>
      </div>
      <textarea id="reportNotes" rows="3" style="width:100%" placeholder="Observations thermiques, ventilation, remarques matériel…"></textarea>
    </div>
    <div class="card">
      <strong style="display:block;margin-bottom:8px">Vue d'ensemble des tests</strong>
      <div style="overflow-x:auto"><table id="summaryTable"><thead><tr><th>Test</th><th>Catégorie</th><th>Statut</th><th>Score</th><th>Durée</th><th>Notes</th></tr></thead><tbody></tbody></table></div>
    </div>
  </section>

  <section id="charts" class="view">
    <div class="card">
      <div class="toolbar">
        <select id="benchSelect" style="min-width:280px;flex:1"></select>
        <button type="button" class="btn" id="renameSeriesBtn" onclick="toggleRenamePanel()">✏ Renommer les courbes</button>
        <button type="button" class="btn" id="resetZoomBtn" style="display:none" onclick="resetMainZoom()">↺ Réinitialiser zoom</button>
        <button type="button" class="btn" onclick="exportChartPng(false)">📷 Copier PNG</button>
        <button type="button" class="btn" onclick="exportChartPng(true)">💾 PNG</button>
      </div>
      <div id="chartStatusBanner" class="banner"></div>
      <div id="seriesRenamePanel" class="rename-panel"></div>
      <div class="metric-tabs" id="metricTabs"></div>
      <div id="statGrid" class="stat-grid"></div>
      <div id="legendRow" class="legend-row"></div>
      <div class="muted" id="chartHint" style="font-size:11px;margin-bottom:6px">Glisser sur le graphe pour zoomer · Double-clic pour réinitialiser · Cliquer sur une légende pour masquer/afficher · ✎ pour renommer</div>
      <div class="chart-host" id="mainChartHost"><div class="tooltip-box" id="mainTooltip"></div></div>
    </div>
  </section>

  <section id="benches" class="view">
    <div class="filter-bar" id="bucketFilters">
      <button type="button" class="fbtn active" data-bucket="all">Tous</button>
      <button type="button" class="fbtn" data-bucket="cpu">CPU + RAM</button>
      <button type="button" class="fbtn" data-bucket="ssd">Stockage SSD</button>
      <button type="button" class="fbtn" data-bucket="hdd">Stockage HDD</button>
      <button type="button" class="fbtn" data-bucket="gpu">GPU</button>
      <button type="button" class="fbtn" data-bucket="network">Réseau</button>
      <input type="text" id="benchSearch" placeholder="Filtrer par nom…" style="margin-left:auto;min-width:200px">
    </div>
    <div id="benchesList"></div>
  </section>

  <section id="compare" class="view">
    <div class="card">
      <div class="toolbar">
        <label class="btn" style="cursor:pointer">➕ Ajouter un rapport HTML<input type="file" id="compareFileInput" accept=".html,.htm" multiple style="display:none"></label>
        <select id="compareBenchSelect" style="min-width:260px"></select>
        <select id="compareMetricSelect"></select>
      </div>
      <div id="compareList" class="legend-row"></div>
      <div class="chart-host" id="compareChartHost"></div>
    </div>
  </section>

  <section id="sysinfo" class="view">
    <div id="sysinfoContent"></div>
  </section>
</div>

<script id="payload" type="application/json">%%PAYLOAD%%</script>
<script>%%UPLOT_JS%%</script>
<script>
const payload = JSON.parse(document.getElementById('payload').textContent);
const COLORS = ['#ff6600','#38bdf8','#a6e3a1','#f472b6','#facc15','#a78bfa','#2dd4bf','#fb7185','#60a5fa','#c084fc','#4ade80','#fb923c'];
const THEME_LABELS = {dark:'🌙 Sombre', light:'☀ Clair', auto:'🖥 Auto'};
const STORAGE_KEY_LABELS = 'bsgo_series_labels_' + ((payload.system&&payload.system.name)||'srv') + '_' + (payload.exported_at||'');
const STORAGE_KEY_NOTES = 'bsgo_notes_' + ((payload.system&&payload.system.name)||'srv') + '_' + (payload.exported_at||'');

const METRIC_GROUPS = {
  temp:{label:'Température',unit:'°C',rx:/(^|_)temp($|_|\d|erature)|temperature|delta_hotspot/i},
  power:{label:'Puissance',unit:'W',rx:/(^|_)power($|_|\d)|watt|puissance/i},
  cpu_load:{label:'Charge CPU',unit:'%',rx:/^(series_)?cpu_pct(_s\d+)?$/i},
  cpu_freq:{label:'Fréquence CPU',unit:'MHz',rx:/^(series_)?freq(_s\d+)?$/i},
  gpu_util:{label:'Charge GPU',unit:'%',rx:/^gpu\d+_(util|mem_util|eu_active)/i},
  gpu_clock:{label:'Fréquence GPU',unit:'MHz',rx:/^gpu\d+_freq_(graphics|request|media)/i},
  mem_clock:{label:'Fréquence VRAM',unit:'MHz',rx:/^gpu\d+_freq_memory/i},
  ram:{label:'RAM',unit:'Go',rx:/^(series_)?ram_used/i},
  throughput:{label:'Débit',unit:'MiB/s',rx:/mib[_\/]s|mbps|net_mbps|lecture_mib|ecriture_mib|debit/i},
  iops:{label:'IOPS',unit:'IOPS',rx:/iops/i},
  latency:{label:'Latence',unit:'ms',rx:/lat_.*_ms|_ms$/i},
  errors:{label:'Erreurs',unit:'',rx:/error|erreur|ecc|throttle/i}
};
const METRIC_ORDER = ['temp','power','cpu_load','cpu_freq','gpu_util','gpu_clock','mem_clock','ram','throughput','iops','latency','errors'];

let activeMetric = 'temp';
let hiddenSeries = {};
let renameOpen = false;
let mainUPlot = null;
let compareUPlot = null;
let currentData = {t:[], series:[]};
let compareReports = [{name:(payload.system&&payload.system.name)||'Rapport courant', payload}];

function escapeHtml(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function fmt(v){if(v==null||!Number.isFinite(+v))return '-';const n=+v;return Math.abs(n)>=1000?String(Math.round(n)):n.toFixed(1)}
function rawSeriesKey(k){return String(k||'').replace(/^series\./,'')}

function applyTheme(m){
  const light = m==='light'||(m==='auto'&&window.matchMedia&&window.matchMedia('(prefers-color-scheme: light)').matches);
  document.documentElement.setAttribute('data-theme', light?'light':'dark');
  const b = document.getElementById('themeBtn');
  if(b) b.textContent = THEME_LABELS[m]||THEME_LABELS.dark;
  window.__theme = m;
  if(mainUPlot) buildMainChart();
  if(compareUPlot) buildCompareChart();
}
function cycleTheme(){
  const order = ['dark','light','auto'];
  const next = order[(order.indexOf(window.__theme||'dark')+1)%3];
  try{localStorage.setItem('benchsuite_theme', next)}catch(e){}
  applyTheme(next);
}

function benchKind(r){
  const s = (((r&&r.category)||'')+' '+((r&&r.name)||'')).toLowerCase();
  if(/gpu|burn|fryer|dcgm|oclburn/.test(s)) return 'gpu';
  if(/stock|fio|nvme|ssd|hdd|disk/.test(s)) return 'storage';
  if(/réseau|reseau|network|iperf|port-à-port/.test(s)) return 'network';
  if(/ram|mem/.test(s) && !/cpu/.test(s)) return 'ram';
  return 'cpu';
}
function storageMediaTag(r){
  if(!r || benchKind(r)!=='storage') return '';
  const m = r.metrics||{};
  const med = String(m.media||'').toUpperCase();
  if(med==='HDD') return '[HDD] ';
  if(med==='SSD'||med==='NVME') return '[SSD] ';
  const txt = ((r.name||'')+' '+(m.profile_id||'')).toLowerCase();
  if(/\bhdd\b|hdd_/.test(txt)) return '[HDD] ';
  if(/\b(ssd|nvme)\b|\/dev\/nvme/.test(txt+' '+(m.path||''))) return '[SSD] ';
  return '';
}
function resultBucket(r){
  const k = benchKind(r);
  if(k==='storage') return storageMediaTag(r)==='[HDD] '?'hdd':'ssd';
  if(k==='ram') return 'cpu';
  return k;
}

function niceSeriesLabel(k, r){
  const lblMap = (r && r.metrics && r.metrics.series_labels) || {};
  const rk = rawSeriesKey(k);
  if(lblMap[rk]) return lblMap[rk];
  if(lblMap[k]) return lblMap[k];
  const cpuMap = {
    temp:'CPU0 — température', series_temp:'CPU0 — température',
    power:'CPU0 — puissance', series_power:'CPU0 — puissance',
    freq:'CPU0 — fréquence', series_freq:'CPU0 — fréquence',
    cpu_pct:'CPU0 — charge', series_cpu_pct:'CPU0 — charge',
    ram_used_gb:'RAM utilisée (Go)', ram_temp:'RAM — température (DIMM le plus chaud)',
    net_mbps:'Débit réseau (Mbit/s)'
  };
  if(cpuMap[rk]) return cpuMap[rk];
  let ms = rk.match(/^(?:series_)?(temp|power|freq|cpu_pct)_s(\d+)$/i);
  if(ms){
    const km = {temp:'température',power:'puissance',freq:'fréquence',cpu_pct:'charge'}[ms[1].toLowerCase()];
    return 'CPU'+ms[2]+' — '+km;
  }
  let mg = rk.match(/^gpu(\d+)_(.+)$/i);
  if(mg){
    const sub = mg[2].toLowerCase();
    const gm = {temp:'Cœur',temp_hotspot:'Hotspot',temp_vram:'VRAM',power:'Puissance',util:'Charge (%)',freq_graphics:'Fréq. GPU',freq_memory:'Fréq. VRAM'};
    return 'GPU '+mg[1]+' — '+(gm[sub]||sub.replaceAll('_',' '));
  }
  let md = rk.match(/^ssd(\d+)_(temp|power)$/i);
  if(md){
    const paths = String((r&&r.metrics&&r.metrics.path)||'').split(',').map(x=>x.trim()).filter(Boolean);
    const dev = (paths[+md[1]]||'').replace(/^\/dev\//,'') || ('Disque '+md[1]);
    return dev + ' — ' + (md[2].toLowerCase()==='temp'?'Température':'Puissance');
  }
  return rk.replace(/^series_/,'').replaceAll('_',' ');
}

function extractSeries(r, groupKey){
  const m = (r && r.metrics) || {};
  const conf = METRIC_GROUPS[groupKey];
  if(!conf) return {t:[], series:[]};
  const nested = (m.series && typeof m.series==='object') ? m.series : {};
  let t = Array.isArray(nested.t) ? nested.t.map(Number) : (Array.isArray(m.series_t) ? m.series_t.map(Number) : []);
  const out = [];
  const seen = {};

  function add(k, arr, prefix){
    if(!Array.isArray(arr) || arr.length<2) return;
    if(['t','series_t','time','secs'].includes(k)) return;
    if(!conf.rx.test(k)) return;
    if(groupKey==='ram' && /ram_temp/i.test(k)) return;
    const nums = arr.map(v => (v==null||v===''||!Number.isFinite(+v)) ? null : +v);
    if(!nums.some(v => v!==null && ((groupKey!=='temp'&&groupKey!=='power') || v>0))) return;
    const key = prefix + k;
    if(seen[key]) return;
    seen[key] = true;
    if(t.length < nums.length) t = Array.from({length:nums.length}, (_,i)=>i);
    out.push({key, rawKey:k, label:niceSeriesLabel(k, r), data:nums.slice(0, t.length)});
  }

  for(const [k,v] of Object.entries(nested)) add(k, v, 'series.');
  for(const [k,v] of Object.entries(m)) if(k!=='series') add(k, v, '');
  return {t, series:out};
}

function availableMetrics(r){
  return METRIC_ORDER.filter(g => extractSeries(r, g).series.length > 0);
}

function saveSeriesLabelsToStorage(){
  try{
    const map = {};
    (payload.results||[]).forEach((r,i)=>{
      const sl = r && r.metrics && r.metrics.series_labels;
      if(sl && typeof sl==='object' && Object.keys(sl).length) map[i] = sl;
    });
    localStorage.setItem(STORAGE_KEY_LABELS, JSON.stringify(map));
  }catch(e){}
}
function restoreSeriesLabels(){
  try{
    const raw = localStorage.getItem(STORAGE_KEY_LABELS);
    if(!raw) return;
    const map = JSON.parse(raw);
    if(!map || typeof map!=='object') return;
    Object.entries(map).forEach(([idx, sl])=>{
      const r = (payload.results||[])[+idx];
      if(!r || !sl || typeof sl!=='object') return;
      if(!r.metrics) r.metrics = {};
      r.metrics.series_labels = Object.assign({}, r.metrics.series_labels||{}, sl);
    });
  }catch(e){}
}
function setSeriesCustomLabel(benchIdx, key, newLabel){
  const r = (payload.results||[])[+benchIdx];
  if(!r) return;
  if(!r.metrics) r.metrics = {};
  if(!r.metrics.series_labels) r.metrics.series_labels = {};
  const rk = rawSeriesKey(key);
  const val = String(newLabel||'').trim();
  if(val) r.metrics.series_labels[rk] = val;
  else delete r.metrics.series_labels[rk];
  saveSeriesLabelsToStorage();
  if(typeof document!=='undefined' && typeof buildMainChart==='function' && document.getElementById('mainChartHost')) buildMainChart();
  if(typeof document!=='undefined' && typeof buildCompareChart==='function' && document.getElementById('compareChartHost') && compareUPlot) buildCompareChart();
}

function toggleRenamePanel(forceOpen, focusKey){
  renameOpen = (typeof forceOpen==='boolean') ? forceOpen : !renameOpen;
  const panel = document.getElementById('seriesRenamePanel');
  if(!panel) return;
  if(!renameOpen){ panel.style.display='none'; panel.innerHTML=''; return; }
  renderRenamePanel(focusKey);
}
function renderRenamePanel(focusKey){
  const panel = document.getElementById('seriesRenamePanel');
  if(!panel || !renameOpen) return;
  const idx = +(document.getElementById('benchSelect')?.value || 0);
  const items = currentData.series || [];
  if(!items.length){
    panel.style.display='block';
    panel.innerHTML='<div style="display:flex;justify-content:space-between;align-items:center"><span class="muted">Aucune courbe modifiable sur cet onglet.</span><button class="btn" onclick="toggleRenamePanel(false)">Fermer</button></div>';
    return;
  }
  const rows = items.map((s,i)=>{
    const c = COLORS[i%COLORS.length];
    return '<div style="display:flex;align-items:center;gap:6px"><span class="stat-dot" style="background:'+c+'"></span>'+
      '<input type="text" data-rk="'+escapeHtml(s.rawKey)+'" value="'+escapeHtml(s.label)+'" style="flex:1;min-width:130px">'+
      '<button type="button" class="btn" title="Rétablir le nom par défaut" onclick="resetSingleLabel('+idx+','+escapeHtml(JSON.stringify(s.rawKey))+')">↺</button></div>';
  }).join('');
  panel.style.display='block';
  panel.innerHTML = '<div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">'+
    '<strong style="color:var(--accent)">✏ Renommer les courbes de cet onglet</strong>'+
    '<div style="display:flex;gap:6px"><button type="button" class="btn ok" onclick="applyRenamePanel()">✓ Appliquer</button>'+
    '<button type="button" class="btn primary" onclick="applyRenamePanel();downloadModifiedHtml()">💾 Enregistrer le HTML</button>'+
    '<button type="button" class="btn" onclick="toggleRenamePanel(false)">Fermer</button></div></div>'+
    '<div class="rename-grid">'+rows+'</div>';
  panel.querySelectorAll('input[data-rk]').forEach(inp=>{
    inp.addEventListener('keydown', e=>{
      if(e.key==='Enter'){e.preventDefault();applyRenamePanel()}
      else if(e.key==='Escape'){e.preventDefault();toggleRenamePanel(false)}
    });
  });
  if(focusKey){
    const target = panel.querySelector('input[data-rk="'+CSS.escape(rawSeriesKey(focusKey))+'"]');
    if(target){target.focus();target.select()}
  }
}
function applyRenamePanel(){
  const panel = document.getElementById('seriesRenamePanel');
  if(!panel) return;
  const idx = +(document.getElementById('benchSelect')?.value || 0);
  const r = (payload.results||[])[idx];
  if(!r) return;
  if(!r.metrics) r.metrics = {};
  if(!r.metrics.series_labels) r.metrics.series_labels = {};
  panel.querySelectorAll('input[data-rk]').forEach(inp=>{
    const rk = inp.dataset.rk, val = inp.value.trim();
    if(val) r.metrics.series_labels[rk] = val;
    else delete r.metrics.series_labels[rk];
  });
  saveSeriesLabelsToStorage();
  buildMainChart();
  if(compareUPlot) buildCompareChart();
  renderRenamePanel();
}
function resetSingleLabel(idx, rk){
  setSeriesCustomLabel(idx, rk, '');
  if(renameOpen) renderRenamePanel();
}

function calcStats(arr, tArr, xMin, xMax){
  let min=Infinity, max=-Infinity, sum=0, n=0;
  for(let i=0;i<arr.length;i++){
    const v = arr[i];
    if(v==null || !Number.isFinite(v)) continue;
    if(xMin!==undefined && tArr && (tArr[i]<xMin || tArr[i]>xMax)) continue;
    if(v<min) min=v;
    if(v>max) max=v;
    sum += v; n++;
  }
  return n ? {min, max, avg:sum/n} : null;
}

function renderStatCards(data, xMin, xMax){
  const grid = document.getElementById('statGrid');
  const unit = (METRIC_GROUPS[activeMetric]||{}).unit || '';
  const visible = data.series.filter(s => !hiddenSeries[s.key]);
  if(!visible.length){
    grid.innerHTML = '<div class="stat-card"><div class="stat-title">Aucune courbe visible</div></div>';
    return;
  }
  grid.innerHTML = visible.map((s)=>{
    const idx = data.series.indexOf(s);
    const c = COLORS[idx%COLORS.length];
    const st = calcStats(s.data, data.t, xMin, xMax);
    if(!st) return '';
    return '<div class="stat-card"><div class="stat-title" title="'+escapeHtml(s.label)+'"><span class="stat-dot" style="background:'+c+'"></span>'+escapeHtml(s.label)+'</div>'+
      '<div class="stat-val" style="color:'+c+'">'+fmt(st.avg)+' <span style="font-size:12px;font-weight:500;color:var(--muted)">'+unit+' moy.</span></div>'+
      '<div class="stat-range"><span>Min : '+fmt(st.min)+'</span><span>Max : '+fmt(st.max)+'</span></div></div>';
  }).join('');
}

function renderLegend(data){
  const row = document.getElementById('legendRow');
  row.innerHTML = data.series.map((s,i)=>{
    const c = COLORS[i%COLORS.length];
    return '<span class="legend-item '+(hiddenSeries[s.key]?'muted':'')+'" data-key="'+escapeHtml(s.key)+'">'+
      '<span class="legend-line" style="background:'+c+'"></span>'+escapeHtml(s.label)+
      '<button type="button" class="legend-edit" title="Renommer cette courbe" data-edit="'+escapeHtml(s.rawKey)+'">✎</button></span>';
  }).join('');
  row.querySelectorAll('[data-key]').forEach(el=>el.onclick=()=>{
    hiddenSeries[el.dataset.key] = !hiddenSeries[el.dataset.key];
    buildMainChart();
  });
  row.querySelectorAll('[data-edit]').forEach(btn=>btn.onclick=e=>{
    e.stopPropagation();
    toggleRenamePanel(true, btn.dataset.edit);
  });
  if(renameOpen) renderRenamePanel();
}

function buildMainChart(){
  const sel = document.getElementById('benchSelect');
  const idx = +(sel?.value || 0);
  const r = (payload.results||[])[idx] || {metrics:{}};
  const avail = availableMetrics(r);
  if(avail.length && !avail.includes(activeMetric)) activeMetric = avail[0];

  // Bandeau incident (erreur ou arrêt anticipé avec données conservées)
  const banner = document.getElementById('chartStatusBanner');
  if(banner){
    const st = r.status||'';
    const errTxt = String((r.metrics&&r.metrics.erreur)||r.notes||'').trim();
    if(st==='error'||st==='stopped'){
      const isErr = st==='error';
      banner.style.display='block';
      banner.style.background = isErr?'rgba(243,139,168,.14)':'rgba(249,226,175,.14)';
      banner.style.border = '1px solid '+(isErr?'rgba(243,139,168,.45)':'rgba(249,226,175,.45)');
      banner.style.color = isErr?'var(--err)':'var(--warn)';
      banner.innerHTML = '<strong>'+(isErr?'⚠ Test terminé en erreur':'⏹ Test arrêté avant terme')+(avail.length?' — données et courbes conservées jusqu’à l’incident':'')+'</strong>'+(errTxt?'<div style="margin-top:4px;color:var(--text)">'+escapeHtml(errTxt)+'</div>':'');
    }else{
      banner.style.display='none';
    }
  }

  // Onglets métriques
  const mt = document.getElementById('metricTabs');
  mt.innerHTML = avail.map(g=>'<button type="button" class="mtab '+(g===activeMetric?'active':'')+'" data-g="'+g+'">'+escapeHtml(METRIC_GROUPS[g].label)+'</button>').join('') || '<span class="muted">Aucune série temporelle pour ce test.</span>';
  mt.querySelectorAll('[data-g]').forEach(b=>b.onclick=()=>{activeMetric=b.dataset.g;hiddenSeries={};buildMainChart()});

  const data = extractSeries(r, activeMetric);
  currentData = data;
  const host = document.getElementById('mainChartHost');
  const tip = document.getElementById('mainTooltip');
  if(mainUPlot){ mainUPlot.destroy(); mainUPlot = null; }
  host.querySelectorAll('.uplot').forEach(n=>n.remove());
  document.getElementById('resetZoomBtn').style.display = 'none';

  renderStatCards(data);
  renderLegend(data);
  if(!data.series.length || !data.t.length || typeof uPlot==='undefined'){
    return;
  }

  const light = document.documentElement.getAttribute('data-theme')==='light';
  const strokeText = light ? '#334155' : '#cbd5e1';
  const gridCol = light ? 'rgba(15,23,42,.08)' : 'rgba(255,255,255,.07)';
  const unit = (METRIC_GROUPS[activeMetric]||{}).unit || '';

  const uData = [data.t, ...data.series.map(s => s.data)];
  const uSeries = [
    {label:'Temps (s)'},
    ...data.series.map((s,i)=>({
      label: s.label,
      stroke: COLORS[i%COLORS.length],
      width: 2,
      show: !hiddenSeries[s.key],
      spanGaps: true
    }))
  ];

  const width = Math.max(320, host.clientWidth || 900);
  const opts = {
    width,
    height: 380,
    series: uSeries,
    scales: { x: { time: false } },
    axes: [
      { stroke: strokeText, grid: { stroke: gridCol }, label: 'Temps (s)' },
      { stroke: strokeText, grid: { stroke: gridCol }, label: (METRIC_GROUPS[activeMetric].label + (unit?' ('+unit+')':'')) }
    ],
    cursor: { drag: { x: true, y: false } },
    hooks: {
      setScale: [u => {
        const mn = u.scales.x.min, mx = u.scales.x.max;
        const fullMin = data.t[0], fullMax = data.t[data.t.length-1];
        const zoomed = (mn > fullMin + 0.01 || mx < fullMax - 0.01);
        document.getElementById('resetZoomBtn').style.display = zoomed ? 'inline-block' : 'none';
        renderStatCards(data, mn, mx);
      }],
      setCursor: [u => {
        const idxPt = u.cursor.idx;
        if(idxPt==null || idxPt<0 || idxPt>=data.t.length){ tip.style.display='none'; return; }
        let rows = '<div style="font-weight:700;margin-bottom:4px;color:#ff8c33">t = '+fmt(data.t[idxPt])+' s</div>';
        data.series.forEach((s,i)=>{
          if(hiddenSeries[s.key]) return;
          const val = s.data[idxPt];
          if(val==null) return;
          rows += '<div style="display:flex;justify-content:space-between;gap:10px"><span><span style="display:inline-block;width:8px;height:8px;border-radius:99px;background:'+COLORS[i%COLORS.length]+';margin-right:5px"></span>'+escapeHtml(s.label)+'</span><strong>'+fmt(val)+' '+unit+'</strong></div>';
        });
        tip.innerHTML = rows;
        tip.style.display = 'block';
        const left = Math.min(u.width - 210, Math.max(8, (u.cursor.left||0) + 60));
        tip.style.left = left + 'px';
        tip.style.top = '12px';
      }]
    }
  };
  mainUPlot = new uPlot(opts, uData, host);
  host.ondblclick = resetMainZoom;
}

function resetMainZoom(){
  if(mainUPlot && currentData.t.length){
    mainUPlot.setScale('x', {min: currentData.t[0], max: currentData.t[currentData.t.length-1]});
    document.getElementById('resetZoomBtn').style.display = 'none';
    renderStatCards(currentData);
  }
}

function exportChartPng(download){
  const cv = document.querySelector('#mainChartHost canvas');
  if(!cv) return;
  const out = document.createElement('canvas');
  const pad = 28, legH = 44;
  out.width = cv.width + pad*2;
  out.height = cv.height + pad*2 + legH;
  const ctx = out.getContext('2d');
  const light = document.documentElement.getAttribute('data-theme')==='light';
  ctx.fillStyle = light ? '#ffffff' : '#141414';
  ctx.fillRect(0,0,out.width,out.height);
  ctx.drawImage(cv, pad, pad);
  ctx.font = '12px Inter,sans-serif';
  let x = pad;
  currentData.series.forEach((s,i)=>{
    if(hiddenSeries[s.key]) return;
    ctx.fillStyle = COLORS[i%COLORS.length];
    ctx.fillRect(x, cv.height + pad + 18, 12, 4);
    ctx.fillStyle = light ? '#0f172a' : '#f1f5f9';
    ctx.fillText(s.label, x+16, cv.height + pad + 24);
    x += ctx.measureText(s.label).width + 34;
  });
  out.toBlob(blob=>{
    if(!blob) return;
    const save = ()=>{const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download='benchsuite_go_graph.png';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1500)};
    if(download || !(navigator.clipboard && window.ClipboardItem)){ save(); return; }
    navigator.clipboard.write([new ClipboardItem({'image/png':blob})]).catch(save);
  }, 'image/png');
}

function downloadModifiedHtml(){
  const clone = document.documentElement.cloneNode(true);
  // Mémoriser les notes dans payload.metadata.notes
  const notesEl = document.getElementById('reportNotes');
  if(notesEl){
    if(!payload.metadata) payload.metadata = {};
    payload.metadata.notes = notesEl.value;
    const cNotes = clone.querySelector('#reportNotes');
    if(cNotes) cNotes.textContent = notesEl.value;
  }
  const cPanel = clone.querySelector('#seriesRenamePanel');
  if(cPanel){ cPanel.style.display='none'; cPanel.innerHTML=''; }
  clone.querySelectorAll('.uplot').forEach(n=>n.remove());
  const cPay = clone.querySelector('#payload');
  if(cPay) cPay.textContent = JSON.stringify(payload).replace(/<\//g, '<\\/');
  const htmlStr = '<!DOCTYPE html>\n' + clone.outerHTML;
  const blob = new Blob([htmlStr], {type:'text/html;charset=utf-8'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'benchsuite_go_report_modifie.html';
  a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href), 1500);
}

function renderSummary(){
  const meta = payload.metadata || {};
  const parts = [
    'Machine : <b>'+escapeHtml((payload.system&&payload.system.name)||'serveur')+'</b>',
    'Version : <b>'+escapeHtml(payload.benchsuite_version||'')+'</b>',
    'Export : '+escapeHtml(payload.exported_at||'')
  ];
  if(meta.model) parts.push('Modèle : <b>'+escapeHtml(meta.model)+'</b>');
  if(meta.serial) parts.push('S/N : <b>'+escapeHtml(meta.serial)+'</b>');
  if(meta.operator) parts.push('Opérateur : <b>'+escapeHtml(meta.operator)+'</b>');
  document.getElementById('headerMeta').innerHTML = parts.join(' · ');

  const v = payload.verdict;
  const vc = document.getElementById('verdictCard');
  if(v){
    vc.className = 'card verdict ' + (v.status==='fail'?'fail':(v.status==='warn'?'warn':''));
    const rulesHtml = (v.rules||[]).map(r=>{
      const ic = r.level==='fail'?'❌':(r.level==='warn'?'⚠':'✅');
      return '<li class="rule-item"><span>'+ic+'</span><div><strong>'+escapeHtml(r.label)+'</strong>'+(r.detail?' <span class="muted">— '+escapeHtml(r.detail)+'</span>':'')+'</div></li>';
    }).join('');
    vc.innerHTML = '<div><div class="kpi-lbl">Verdict automatique (chauffe / stabilité / erreurs)</div><div style="font-size:22px;font-weight:800;margin-top:2px">'+escapeHtml(v.label)+'</div><div class="muted">'+escapeHtml(v.summary||'')+'</div><ul class="rule-list">'+rulesHtml+'</ul></div>';
  }else{
    vc.style.display='none';
  }

  const s = payload.summary || {};
  document.getElementById('kpiGrid').innerHTML = [
    ['Tests exécutés', s.bench_count||0, 'var(--text)'],
    ['Réussis', s.ok||0, 'var(--ok)'],
    ['En erreur', s.failed||0, (s.failed||0)?'var(--err)':'var(--muted)'],
    ['Arrêtés avant terme', s.stopped||0, (s.stopped||0)?'var(--warn)':'var(--muted)']
  ].map(([l,val,col])=>'<div class="card"><div class="kpi-lbl">'+l+'</div><div class="kpi-val" style="color:'+col+'">'+val+'</div></div>').join('');

  const tbody = document.querySelector('#summaryTable tbody');
  tbody.innerHTML = (payload.results||[]).map(r=>{
    const sc = (r.score!=null)?(fmt(r.score)+' '+escapeHtml(r.unit||'')):'—';
    return '<tr><td><strong>'+escapeHtml(storageMediaTag(r)+r.name)+'</strong></td><td>'+escapeHtml(r.category||'')+'</td>'+
      '<td><span class="pill '+escapeHtml(r.status||'')+'">'+escapeHtml(r.status||'')+'</span></td>'+
      '<td>'+sc+'</td><td>'+fmt(r.duration_s)+' s</td><td class="muted">'+escapeHtml(r.notes||'')+'</td></tr>';
  }).join('');

  const notesEl = document.getElementById('reportNotes');
  if(notesEl){
    let saved = (payload.metadata && payload.metadata.notes) || '';
    try{ const loc = localStorage.getItem(STORAGE_KEY_NOTES); if(loc) saved = loc; }catch(e){}
    notesEl.value = saved;
    notesEl.oninput = ()=>{ try{localStorage.setItem(STORAGE_KEY_NOTES, notesEl.value)}catch(e){} };
  }
}

function renderBenches(){
  const box = document.getElementById('benchesList');
  box.innerHTML = (payload.results||[]).map((r,i)=>{
    const bk = resultBucket(r);
    const m = r.metrics || {};
    const rows = Object.entries(m)
      .filter(([k,v])=>k!=='series'&&k!=='series_t'&&k!=='series_labels'&&k!=='jobs_details'&&!k.startsWith('series_')&&typeof v!=='object')
      .map(([k,v])=>'<tr><td class="muted">'+escapeHtml(k)+'</td><td>'+escapeHtml(v)+'</td></tr>').join('');
    let jobsHtml = '';
    if(Array.isArray(m.jobs_details) && m.jobs_details.length){
      jobsHtml = '<div style="margin-top:10px"><strong>Détail par disque (fio)</strong><table><thead><tr><th>Disque</th><th>Lecture MiB/s</th><th>Écriture MiB/s</th><th>IOPS L/E</th><th>Latence L/E (ms)</th><th>Erreur</th></tr></thead><tbody>'+
        m.jobs_details.map(j=>'<tr><td>'+escapeHtml(j.file||j.name)+'</td><td>'+fmt(j.lecture_MiB_s)+'</td><td>'+fmt(j.ecriture_MiB_s)+'</td><td>'+fmt(j.lecture_IOPS)+' / '+fmt(j.ecriture_IOPS)+'</td><td>'+fmt(j.lat_lect_moy_ms)+' / '+fmt(j.lat_ecr_moy_ms)+'</td><td>'+escapeHtml(j.error||0)+'</td></tr>').join('')+
        '</tbody></table></div>';
    }
    return '<div class="card bench-card" data-bucket="'+bk+'" data-title="'+escapeHtml((r.name||'').toLowerCase())+'">'+
      '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:8px">'+
      '<div><strong>'+escapeHtml(storageMediaTag(r)+r.name)+'</strong> <span class="muted">· '+escapeHtml(r.category||'')+' · '+fmt(r.duration_s)+' s</span></div>'+
      '<span class="pill '+escapeHtml(r.status||'')+'">'+escapeHtml(r.status||'')+'</span></div>'+
      (r.notes?'<div class="muted" style="margin-bottom:8px">'+escapeHtml(r.notes)+'</div>':'')+
      (rows?'<table><tbody>'+rows+'</tbody></table>':'')+jobsHtml+'</div>';
  }).join('');
}

function renderSysInfo(){
  const snap = (payload.system && payload.system.snapshot_at_start) || {};
  document.getElementById('sysinfoContent').innerHTML = '<div class="card"><strong>Snapshot matériel au démarrage</strong><pre style="overflow:auto;max-height:540px;background:var(--card2);padding:12px;border-radius:8px;font-size:12px">'+escapeHtml(JSON.stringify(snap, null, 2))+'</pre></div>';
}

function buildCompareChart(){
  const host = document.getElementById('compareChartHost');
  if(!host) return;
  if(compareUPlot){ compareUPlot.destroy(); compareUPlot = null; }
  host.querySelectorAll('.uplot').forEach(n=>n.remove());
  const bIdx = +(document.getElementById('compareBenchSelect')?.value || 0);
  const gKey = document.getElementById('compareMetricSelect')?.value || 'temp';
  const listEl = document.getElementById('compareList');
  listEl.innerHTML = compareReports.map((cr,i)=>'<span class="legend-item"><span class="legend-line" style="background:'+COLORS[i%COLORS.length]+'"></span>R'+(i+1)+' — '+escapeHtml(cr.name)+'</span>').join('');
  if(typeof uPlot==='undefined') return;

  // Fusionner sur l'axe temporel du premier rapport contenant des séries
  let baseT = [];
  const allSeries = [];
  compareReports.forEach((cr, ri)=>{
    const res = (cr.payload.results||[])[bIdx] || (cr.payload.results||[])[0];
    if(!res) return;
    const d = extractSeries(res, gKey);
    if(!d.series.length) return;
    if(d.t.length > baseT.length) baseT = d.t;
    d.series.forEach(s=>{
      allSeries.push({label:'R'+(ri+1)+' · '+s.label, data:s.data, color:COLORS[(ri*3+allSeries.length)%COLORS.length]});
    });
  });
  if(!baseT.length || !allSeries.length) return;
  const uData = [baseT, ...allSeries.map(s=>baseT.map((_,i)=>i<s.data.length?s.data[i]:null))];
  const uSeries = [{label:'Temps (s)'}, ...allSeries.map(s=>({label:s.label, stroke:s.color, width:2, spanGaps:true}))];
  const light = document.documentElement.getAttribute('data-theme')==='light';
  compareUPlot = new uPlot({
    width: Math.max(320, host.clientWidth || 900),
    height: 360,
    series: uSeries,
    scales: {x:{time:false}},
    axes: [
      {stroke:light?'#334155':'#cbd5e1', grid:{stroke:light?'rgba(15,23,42,.08)':'rgba(255,255,255,.07)'}},
      {stroke:light?'#334155':'#cbd5e1', grid:{stroke:light?'rgba(15,23,42,.08)':'rgba(255,255,255,.07)'}}
    ]
  }, uData, host);
}

function initUI(){
  restoreSeriesLabels();
  const savedTheme = (()=>{try{return localStorage.getItem('benchsuite_theme')||'dark'}catch(e){return 'dark'}})();
  applyTheme(savedTheme);

  document.querySelectorAll('#mainTabs .tab').forEach(btn=>{
    btn.onclick = ()=>{
      document.querySelectorAll('#mainTabs .tab').forEach(b=>b.classList.remove('active'));
      document.querySelectorAll('.view').forEach(v=>v.classList.remove('active'));
      btn.classList.add('active');
      document.getElementById(btn.dataset.view).classList.add('active');
      if(btn.dataset.view==='charts') buildMainChart();
      if(btn.dataset.view==='compare') buildCompareChart();
    };
  });

  const sel = document.getElementById('benchSelect');
  sel.innerHTML = (payload.results||[]).map((r,i)=>'<option value="'+i+'">'+(i+1)+' — '+escapeHtml(storageMediaTag(r)+(r.name||'Benchmark'))+'</option>').join('');
  sel.onchange = ()=>{ hiddenSeries={}; buildMainChart(); };

  const cSel = document.getElementById('compareBenchSelect');
  cSel.innerHTML = sel.innerHTML;
  cSel.onchange = buildCompareChart;
  const cmSel = document.getElementById('compareMetricSelect');
  cmSel.innerHTML = METRIC_ORDER.map(g=>'<option value="'+g+'">'+escapeHtml(METRIC_GROUPS[g].label)+'</option>').join('');
  cmSel.onchange = buildCompareChart;

  document.getElementById('compareFileInput').onchange = async e=>{
    for(const f of e.target.files){
      try{
        const txt = await f.text();
        const doc = new DOMParser().parseFromString(txt, 'text/html');
        const el = doc.getElementById('payload');
        if(el){
          const p = JSON.parse(el.textContent);
          compareReports.push({name:(p.system&&p.system.name)||f.name, payload:p});
        }
      }catch(err){}
    }
    e.target.value = '';
    buildCompareChart();
  };

  let curBucket = 'all';
  const applyFilter = ()=>{
    const q = (document.getElementById('benchSearch').value||'').toLowerCase();
    document.querySelectorAll('#benchesList .bench-card').forEach(c=>{
      const okB = curBucket==='all' || c.dataset.bucket===curBucket;
      const okQ = !q || (c.dataset.title||'').includes(q);
      c.style.display = (okB && okQ) ? '' : 'none';
    });
  };
  document.querySelectorAll('#bucketFilters .fbtn').forEach(b=>b.onclick=()=>{
    curBucket = b.dataset.bucket;
    document.querySelectorAll('#bucketFilters .fbtn').forEach(x=>x.classList.remove('active'));
    b.classList.add('active');
    applyFilter();
  });
  document.getElementById('benchSearch').oninput = applyFilter;

  renderSummary();
  renderBenches();
  renderSysInfo();
  buildMainChart();
  window.addEventListener('resize', ()=>{
    if(mainUPlot){ const h=document.getElementById('mainChartHost'); if(h.clientWidth>200) mainUPlot.setSize({width:h.clientWidth,height:380}); }
  });
}
if(typeof document!=='undefined' && document.getElementById('mainTabs')) initUI();
</script>
</body>
</html>
`
