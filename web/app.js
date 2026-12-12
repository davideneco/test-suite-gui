const COLORS = ['#ff6600','#38bdf8','#a6e3a1','#f472b6','#facc15','#a78bfa','#2dd4bf','#fb7185'];
const THEME_LABELS = {dark:'🌙 Sombre', light:'☀ Clair', auto:'🖥 Auto'};

let appInfo = null;
let catalog = null;
let liveUPlot = null;
let liveT = [];
let liveKeys = [];
let liveLabels = {};
let liveData = {};

function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}

function applyTheme(m){
  const light = m==='light'||(m==='auto'&&window.matchMedia&&window.matchMedia('(prefers-color-scheme: light)').matches);
  document.documentElement.setAttribute('data-theme', light?'light':'dark');
  document.getElementById('themeBtn').textContent = THEME_LABELS[m]||THEME_LABELS.dark;
  window.__theme = m;
  renderLiveChart();
}
function cycleTheme(){
  const order = ['dark','light','auto'];
  const next = order[(order.indexOf(window.__theme||'dark')+1)%3];
  try{localStorage.setItem('benchsuite_theme', next)}catch(e){}
  applyTheme(next);
}

function appendLog(msg){
  const box = document.getElementById('liveLog');
  if(box.textContent==='En attente de lancement…') box.textContent = '';
  box.textContent += (box.textContent ? '\n' : '') + msg;
  box.scrollTop = box.scrollHeight;
}

function setRunningUI(running, text, pct){
  document.getElementById('statusDot').className = 'dot ' + (running?'busy':'idle');
  document.getElementById('statusText').textContent = text || (running?'En cours…':'Prêt');
  document.getElementById('stopBtn').disabled = !running;
  const pw = document.getElementById('progressWrap');
  const pb = document.getElementById('progressBar');
  if(running && pct!=null && pct>0){
    pw.style.display='block';
    pb.style.width = Math.min(100, Math.round(pct*100)) + '%';
  }else if(!running){
    pw.style.display='none';
    pb.style.width = '0%';
  }
}

function resetLiveChart(){
  liveT = []; liveKeys = []; liveLabels = {}; liveData = {};
  if(liveUPlot){ liveUPlot.destroy(); liveUPlot = null; }
  document.getElementById('liveLegend').innerHTML = '';
}

function pushTelemetry(t, values, labels){
  if(!values) return;
  liveT.push(t);
  for(const [k,v] of Object.entries(values)){
    if(!liveData[k]){
      liveKeys.push(k);
      liveData[k] = Array(liveT.length - 1).fill(null);
    }
    liveData[k].push(v);
    if(labels && labels[k]) liveLabels[k] = labels[k];
  }
  for(const k of liveKeys){
    if(liveData[k].length < liveT.length) liveData[k].push(null);
  }
  // Borner l'affichage temps réel à 20 000 points glissants (uPlot reste à 60 FPS)
  if(liveT.length > 20000){
    liveT.shift();
    for(const k of liveKeys) liveData[k].shift();
  }
  renderLiveChart();
}

function renderLiveChart(){
  const host = document.getElementById('liveChartHost');
  const leg = document.getElementById('liveLegend');
  if(!liveT.length || !liveKeys.length || typeof uPlot==='undefined') return;
  leg.innerHTML = liveKeys.map((k,i)=>{
    const arr = liveData[k];
    const last = arr[arr.length-1];
    const lbl = liveLabels[k] || k;
    return '<span class="legend-chip"><span style="width:9px;height:9px;border-radius:99px;background:'+COLORS[i%COLORS.length]+'"></span>'+esc(lbl)+' : <strong>'+(last!=null?last.toFixed(1):'-')+'</strong></span>';
  }).join('');

  const uData = [liveT, ...liveKeys.map(k=>liveData[k])];
  if(liveUPlot && liveUPlot.series.length === liveKeys.length + 1){
    liveUPlot.setData(uData);
    return;
  }
  if(liveUPlot){ liveUPlot.destroy(); liveUPlot = null; }
  host.innerHTML = '';
  const light = document.documentElement.getAttribute('data-theme')==='light';
  const stroke = light ? '#334155' : '#cbd5e1';
  const grid = light ? 'rgba(15,23,42,.08)' : 'rgba(255,255,255,.07)';
  liveUPlot = new uPlot({
    width: Math.max(320, host.clientWidth || 860),
    height: 220,
    scales: {x:{time:false}},
    axes: [{stroke, grid:{stroke:grid}}, {stroke, grid:{stroke:grid}}],
    series: [{label:'t (s)'}, ...liveKeys.map((k,i)=>({label:liveLabels[k]||k, stroke:COLORS[i%COLORS.length], width:2, spanGaps:true}))]
  }, uData, host);
}

function renderHardware(sys){
  if(!sys) return;
  const cpu = sys.cpu || {};
  const ram = sys.ram || {};
  const dmi = sys.dmi || {};
  document.getElementById('hwSummary').innerHTML = [
    ['Hôte', sys.hostname||'—'],
    ['OS', sys.os||'—'],
    ['Noyau', sys.kernel||'—'],
    ['Modèle', dmi.modele||'—'],
    ['N° série', dmi.serie||'—'],
    ['CPU', (cpu.modele||'—')+' ('+(cpu.sockets||1)+' socket · '+(cpu.threads||'?')+' threads)'],
    ['RAM', ram.total_go ? (ram.total_go+' Go') : '—']
  ].map(([k,v])=>'<div class="kv"><div class="kv-k">'+k+'</div><div class="kv-v">'+esc(v)+'</div></div>').join('');

  const priv = document.getElementById('privBadge');
  if(sys.is_root){ priv.textContent='🔓 Mode root actif'; priv.style.color='var(--ok)'; }
  else if(sys.can_sudo){ priv.textContent='🔓 sudo -n disponible'; priv.style.color='var(--ok)'; }
  else { priv.textContent='🔒 Mode lecture seule (non-root)'; priv.style.color='var(--warn)'; }

  const gpus = sys.gpu || [];
  document.getElementById('homeGpus').innerHTML = gpus.length
    ? gpus.map(g=>'<div class="kv" style="margin-bottom:6px"><div class="kv-v">GPU '+g.index+' · '+esc(g.fabricant)+' '+esc(g.modele)+'</div><div class="kv-k">Bus '+esc(g.pci_bus)+(g.vram_mib?' · '+g.vram_mib+' MiB':'')+(g.pilote?' · '+esc(g.pilote):'')+'</div></div>').join('')
    : '<span class="muted">Aucun GPU dédié détecté.</span>';

  document.getElementById('gpuCheckList').innerHTML = gpus.length
    ? gpus.map(g=>'<label class="chk"><input type="checkbox" name="gpuTarget" value="'+g.index+'" checked><div><strong>GPU '+g.index+' — '+esc(g.modele)+'</strong><div class="muted">'+esc(g.fabricant)+' · '+esc(g.pci_bus)+'</div></div></label>').join('')
    : '<span class="muted">Aucun GPU détecté.</span>';

  const disks = sys.disks || [];
  document.getElementById('homeDisks').innerHTML = disks.length
    ? disks.map(d=>'<div class="kv" style="margin-bottom:6px"><div class="kv-v">['+esc(d.media)+'] '+esc(d.path)+' — '+esc(d.model||d.bus)+' ('+d.size_gb+' Go)</div><div class="kv-k" style="color:'+(d.safe_write?'var(--ok)':'var(--err)')+'">'+(d.safe_write?'✓ Disque disponible pour tests':'🔒 '+esc(d.safety_note))+'</div></div>').join('')
    : '<span class="muted">Aucun disque bloc détecté.</span>';

  const renderDiskChecks = (media, rootId)=>{
    const list = disks.filter(d=>d.media===media);
    document.getElementById(rootId).innerHTML = list.length
      ? list.map(d=>'<label class="chk '+(d.safe_write?'':'locked')+'"><input type="checkbox" name="disk_'+media+'" value="'+esc(d.path)+'" '+(d.safe_write?'checked':'disabled')+'><div><strong>'+esc(d.path)+'</strong> ('+d.size_gb+' Go · '+esc(d.bus)+')<div class="muted">'+(d.safe_write?esc(d.model||'Prêt'):'🔒 '+esc(d.safety_note))+'</div></div></label>').join('')
      : '<span class="muted">Aucun disque '+media+' détecté.</span>';
  };
  renderDiskChecks('SSD', 'ssdDiskList');
  renderDiskChecks('HDD', 'hddDiskList');

  const nics = sys.network || [];
  document.getElementById('homeNics').innerHTML = nics.length
    ? '<table><thead><tr><th>Interface</th><th>État</th><th>Débit</th><th>Pilote</th><th>Bus PCI</th><th>IPv4</th><th>Protection</th></tr></thead><tbody>'+
      nics.map(n=>'<tr><td><strong>'+esc(n.name)+'</strong></td><td>'+esc(n.operstate)+'</td><td>'+(n.speed_mbps?n.speed_mbps+' Mb/s':'—')+'</td><td>'+esc(n.driver||'—')+'</td><td>'+esc(n.pci_bus||'—')+'</td><td>'+esc(n.ipv4||'—')+'</td><td>'+(n.protected?'🔒 '+esc(n.protect_note):'✓ Testable')+'</td></tr>').join('')+'</tbody></table>'
    : '<span class="muted">Aucune interface réseau physique détectée.</span>';

  const nicOpts = nics.map(n=>'<option value="'+esc(n.name)+'">'+esc(n.name)+(n.speed_mbps?' ('+n.speed_mbps+' Mb/s)':'')+(n.protected?' [protégé]':'')+'</option>').join('');
  document.getElementById('netIfaceA').innerHTML = nicOpts || '<option value="">Aucun port</option>';
  document.getElementById('netIfaceB').innerHTML = nicOpts || '<option value="">Aucun port</option>';
  if(nics.length >= 2) document.getElementById('netIfaceB').selectedIndex = 1;

  const tools = sys.tools || [];
  document.getElementById('toolsTable').querySelector('tbody').innerHTML = tools.map(t=>
    '<tr><td><strong>'+esc(t.name)+'</strong></td><td>'+esc(t.category)+'</td><td><span class="pill '+(t.found?'ok':'skipped')+'">'+(t.found?'Installé':'Absent')+'</span></td><td class="muted">'+esc(t.role)+'</td><td><code>'+esc(t.install_cmd)+'</code></td></tr>'
  ).join('');
}

function renderCatalog(cat){
  if(!cat) return;
  document.getElementById('stressProfile').innerHTML = (cat.stress_profiles||[]).map(p=>'<option value="'+esc(p.id)+'">'+esc(p.name)+'</option>').join('');
  const fioAll = cat.fio_profiles || [];
  document.getElementById('fioSsdProfile').innerHTML = fioAll.filter(p=>p.media!=='HDD').map(p=>'<option value="'+esc(p.id)+'">'+esc(p.name)+'</option>').join('');
  document.getElementById('fioHddProfile').innerHTML = fioAll.filter(p=>p.media!=='SSD').map(p=>'<option value="'+esc(p.id)+'">'+esc(p.name)+'</option>').join('');

  document.getElementById('suitesGrid').innerHTML = (cat.suites||[]).map(s=>
    '<div class="suite-card"><div><strong>'+esc(s.name)+'</strong><p class="muted">'+esc(s.description||'')+'</p><div class="muted">'+(s.steps||[]).length+' étape(s) · cooldown '+(s.cooldown_s||0)+' s</div></div>'+
    '<button type="button" class="btn primary" onclick="launchSuite('+esc(JSON.stringify(s.id))+')">▶ Lancer cette séquence</button></div>'
  ).join('');
}

async function refreshState(){
  const st = await (await fetch('/api/state')).json();
  setRunningUI(st.running, st.running ? ('En cours : '+st.run_label) : 'Prêt');
  const tbody = document.getElementById('resultsTable').querySelector('tbody');
  tbody.innerHTML = (st.results||[]).map(r=>
    '<tr><td><strong>'+esc(r.name)+'</strong></td><td>'+esc(r.category)+'</td><td><span class="pill '+esc(r.status)+'">'+esc(r.status)+'</span></td>'+
    '<td>'+(r.score!=null?(r.score+' '+esc(r.unit||'')):'—')+'</td><td>'+(r.duration_s||0)+' s</td><td class="muted">'+esc(r.notes||'')+'</td></tr>'
  ).join('') || '<tr><td colspan="6" class="muted">Aucun résultat dans la session.</td></tr>';
  const vm = document.getElementById('verdictMini');
  if(st.verdict){
    vm.innerHTML = '<div style="margin-bottom:10px;padding:10px 12px;border-radius:8px;background:var(--card2);border-left:4px solid '+(st.verdict.status==='fail'?'var(--err)':(st.verdict.status==='warn'?'var(--warn)':'var(--ok)'))+'"><strong>Verdict : '+esc(st.verdict.label)+'</strong> — <span class="muted">'+esc(st.verdict.summary)+'</span></div>';
  } else {
    vm.innerHTML = '';
  }
}

async function postRun(req){
  resetLiveChart();
  const r = await fetch('/api/run', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(req)});
  const j = await r.json();
  if(!r.ok){ appendLog('❌ '+(j.error||'Erreur lancement')); return; }
  setRunningUI(true, 'Démarrage : '+req.bench_id, 0.02);
}

function launchStress(){
  postRun({
    bench_id:'cpu_stress',
    profile_id:document.getElementById('stressProfile').value,
    time_s:+document.getElementById('stressTime').value||0,
    custom_args:document.getElementById('stressCustom').value.trim()
  });
}
function launchFio(media){
  const prof = document.getElementById(media==='HDD'?'fioHddProfile':'fioSsdProfile').value;
  const timeS = +document.getElementById(media==='HDD'?'fioHddTime':'fioSsdTime').value||0;
  const targets = Array.from(document.querySelectorAll('input[name="disk_'+media+'"]:checked')).map(el=>el.value);
  postRun({bench_id:media==='HDD'?'storage_fio_hdd':'storage_fio_ssd', profile_id:prof, time_s:timeS, media_filter:media, targets});
}
function launchGpu(){
  const gpuIds = Array.from(document.querySelectorAll('input[name="gpuTarget"]:checked')).map(el=>+el.value);
  postRun({bench_id:document.getElementById('gpuBenchId').value, time_s:+document.getElementById('gpuTime').value||300, gpu_ids:gpuIds});
}
function launchNetLoopback(){
  postRun({
    bench_id:'net_iperf_loopback',
    iface_a:document.getElementById('netIfaceA').value,
    iface_b:document.getElementById('netIfaceB').value,
    net_mode:document.getElementById('netLoopMode').value,
    time_s:+document.getElementById('netLoopTime').value||60
  });
}
function launchNetClient(){
  postRun({
    bench_id:'net_iperf_tcp',
    host:document.getElementById('netHost').value.trim(),
    net_mode:document.getElementById('netClientMode').value,
    time_s:+document.getElementById('netClientTime').value||60
  });
}
async function launchSuite(id){
  resetLiveChart();
  const r = await fetch('/api/run-suite', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({suite_id:id})});
  const j = await r.json();
  if(!r.ok){ appendLog('❌ '+(j.error||'Erreur séquence')); return; }
  setRunningUI(true, 'Séquence : '+(j.suite||id), 0.02);
}
async function stopRun(){
  await fetch('/api/stop', {method:'POST'});
}
async function clearResults(){
  await fetch('/api/clear', {method:'POST'});
  resetLiveChart();
  refreshState();
}
async function exportReports(){
  const meta = {
    system_name:document.getElementById('metaSystem').value.trim(),
    operator:document.getElementById('metaOperator').value.trim(),
    client:document.getElementById('metaClient').value.trim(),
    order_no:document.getElementById('metaOrder').value.trim(),
    ambient_temp:document.getElementById('metaAmbient').value.trim()
  };
  const r = await fetch('/api/export', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(meta)});
  const j = await r.json();
  if(!r.ok){ appendLog('❌ Export échoué : '+(j.error||'')); return; }
  appendLog('✅ Exports créés : HTML='+j.files.html+' | JSON='+j.files.json);
  document.getElementById('exportBanner').innerHTML = '✅ Dernier export : <code>'+esc(j.files.html)+'</code> · <a href="/api/report/latest.html" target="_blank" style="color:var(--accent)">Ouvrir dans le navigateur</a>';
}
async function refreshHardware(){
  const sys = await (await fetch('/api/refresh')).json();
  renderHardware(sys);
  appendLog('🔄 Inventaire matériel actualisé.');
}

function connectSSE(){
  const es = new EventSource('/api/events');
  es.onmessage = e=>{
    try{
      const ev = JSON.parse(e.data);
      if(ev.type==='log') appendLog('['+ev.ts+'] '+ev.message);
      else if(ev.type==='fault') appendLog('🚨 ['+ev.ts+'] PANNE MATÉRIELLE : '+ev.message);
      else if(ev.type==='progress') setRunningUI(true, ev.message, ev.progress);
      else if(ev.type==='telemetry') pushTelemetry(ev.t, ev.values, ev.labels);
      else if(ev.type==='status') setRunningUI(true, ev.message);
      else if(ev.type==='result' || ev.type==='done'){
        if(ev.message) appendLog('['+ev.ts+'] '+ev.message);
        refreshState();
      }
    }catch(err){}
  };
}

async function init(){
  applyTheme((()=>{try{return localStorage.getItem('benchsuite_theme')||'dark'}catch(e){return 'dark'}})());
  document.querySelectorAll('#sidebarNav .nav-btn').forEach(btn=>{
    btn.onclick = ()=>{
      document.querySelectorAll('#sidebarNav .nav-btn').forEach(b=>b.classList.remove('active'));
      document.querySelectorAll('.page').forEach(p=>p.classList.remove('active'));
      btn.classList.add('active');
      document.getElementById('page-'+btn.dataset.page).classList.add('active');
    };
  });
  appInfo = await (await fetch('/api/info')).json();
  document.getElementById('appVersion').textContent = 'v' + appInfo.app_version + ' · uPlot';
  document.getElementById('metaSystem').value = (appInfo.metadata&&appInfo.metadata.system_name) || '';
  renderHardware(appInfo.system);
  catalog = await (await fetch('/api/catalog')).json();
  renderCatalog(catalog);
  await refreshState();
  connectSSE();
}
init();
