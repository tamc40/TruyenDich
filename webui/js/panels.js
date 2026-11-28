// Queue panel, library, dictionaries, settings, help, theme.
import {$, S, api, status, toast, report, savePrefs, LANGUAGES, openDialog} from './core.js';
import {icon} from './icons.js';
import {initGlossary} from './glossary.js';
import {anchor, currentPageIndex, layout, showChapter} from './view.js';

const JOB_STATUS = {waiting: 'Đợi', running: 'Đang dịch', paused: 'Tạm dừng', stopping: 'Đang dừng', done: 'Xong', error: 'Lỗi', stopped: 'Đã dừng'};
let jobSignature = '', historyOffset = 0, searchTimer = 0, historyGeneration = 0, historyPending = -1;
function queueCount() {
  const count = S.jobs.filter(j => ['waiting','running','paused','stopping'].includes(j.status)).length + (S.exports || []).filter(j => ['queued','running','paused'].includes(j.state)).length;
  $('queueCount').textContent=count; $('queueCount').hidden=!count;
}

export async function openChapter(id) {
  const r = await api('open', {id});
  S.sequence = Math.max(S.sequence, r.seq || 0);
  showChapter(r.chapter, r.anchor);
}

export function jobs(items) {
  S.jobs = items;
  resumeButton();
  const sig = JSON.stringify(items); if (sig === jobSignature) return; jobSignature = sig;
  queueCount();
  $('jobList').replaceChildren();
  if (!items.length) { const p = document.createElement('p'); p.className = 'muted'; p.textContent = 'Chưa có tác vụ. Dán link hoặc mở ảnh để bắt đầu.'; $('jobList').append(p); }
  for (const j of items.slice().reverse()) {
    const row = document.createElement('div'); row.className = 'job';
    const title = document.createElement('p'); title.textContent = j.url || (j.files?.length + ' ảnh trên máy');
    const msg = document.createElement('p'); msg.className = 'muted';
    const phase={preparing:'Tìm ảnh',downloading:'Tải ảnh gốc',ready:'Chờ lượt dịch',translating:'Dịch trong nền'}[j.phase];
    msg.textContent = (j.status==='running' ? phase||JOB_STATUS[j.status] : JOB_STATUS[j.status]||j.status) + ' · ' + j.message + ' · ' + ({auto: 'Tự động', gpu: 'GPU', cpu: 'CPU'}[j.backend] || '');
    if (j.total) msg.textContent+=` · Ảnh gốc ${j.downloaded||0}/${j.total} · Dịch ${Math.round(j.progress)}%`;
    const progress = document.createElement('progress'); progress.max = 100; progress.value = j.progress;
    const controls = document.createElement('div'); controls.className = 'jobControls';
    const actions = ['running', 'paused'].includes(j.status) ? [['pause', j.status === 'paused' ? 'Tiếp tục' : 'Tạm dừng'], ['stop', 'Dừng'], ['priority', 'Ưu tiên trang đang đọc']]
      : j.status === 'waiting' ? [['stop', 'Bỏ khỏi hàng đợi']] : [['retry', 'Thử lại / tiếp tục']];
    for (let [action, text] of actions) {
      if (action === 'priority' && j.chapter !== S.chapter?.id) continue;
      if (action === 'pause' && j.status === 'paused') action = 'resume';
      const b = document.createElement('button'); b.textContent = text;
      b.onclick = () => { if (action === 'stop') { msg.textContent = 'Đang dừng…'; status('Đang dừng tác vụ…'); } report(api('control', {id: j.id, action, index: currentPageIndex()})); };
      controls.append(b);
    }
    if (j.chapter && j.chapter !== S.chapter?.id) { const b = document.createElement('button'); b.textContent = 'Đọc chương'; b.onclick = () => report(openChapter(j.chapter)); controls.append(b); }
    row.append(title, msg, progress, controls); $('jobList').append(row);
  }
}

export function resumeButton() {
  const chapter=S.chapter,button=$('resumeChapter');
  button.hidden=!chapter;
  if (!chapter) return;
  const active=[...S.jobs].reverse().find(j=>j.chapter===chapter.id && ['waiting','running','paused','stopping'].includes(j.status));
  const pending=chapter.pages.filter(p=>p.state!=='done' && !(p.use_original && p.source)).length;
  button.textContent=active?.status==='paused' ? '▶ Tiếp tục dịch' : active ? 'Đang dịch trong nền…' : pending ? `▶ Dịch tiếp (${pending} trang)` : '✓ Đã xử lý hết trang';
  button.disabled=!!active && active.status!=='paused' || !active && !pending;
  button.title=pending ? 'Giữ các trang đã lưu; tiếp tục trang chưa xử lý hoặc bị lỗi. Ô bị sót trên trang đã xử lý dùng Dịch lại trang / Sửa.' : 'Ô cần xem lại dùng Dịch lại trang hoặc Sửa.';
}

export function translationState(value) {
  if (!value) return;
  S.translation = value; $('backend').value = value.backend;
  const text = value.backend === 'cpu' ? 'Bộ dịch: CPU' : value.state === 'ready' ? 'GPU sẵn sàng · ' + value.gpu : value.state === 'loading' ? 'Đang tải mô hình GPU…' : value.state === 'error' ? 'GPU lỗi · dùng CPU dự phòng' : value.available ? 'GPU sẽ tải khi dịch' : 'Chưa có mô hình GPU · dùng CPU';
  $('backend').title = text + ' · GPU chỉ dịch chữ; OCR và dựng ảnh vẫn dùng CPU · ' + value.model + ' · ' + value.message;
  $('backendSummary').textContent = ({auto: 'Tự động', gpu: 'GPU', cpu: 'CPU'}[value.backend] || 'Tự động');
  $('backendSummary').title = $('backend').title;
  const models = $('modelStatus'); if (models) models.textContent = text + ' · ' + value.model;
}

let exportSignature = '';
export function exportJobs(items) {
  S.exports=items; queueCount();
  const signature = JSON.stringify(items); if (signature === exportSignature) return; exportSignature = signature;
  $('exportList').replaceChildren();
  for (const item of items.filter(x => !['done', 'cancelled'].includes(x.state)).slice().reverse()) {
    const row = document.createElement('div'); row.className = 'job';
    const text = document.createElement('p'); text.textContent = `Xuất ${item.title} · ${item.done}/${item.total} · ${{queued:'Đợi', running:'Đang xuất', paused:'Tạm dừng', error:'Lỗi'}[item.state] || item.state}`;
    row.append(text);
    if (item.error) { const error = document.createElement('p'); error.textContent = item.error; row.append(error); }
    else for (const [action, label] of [[item.state === 'paused' ? 'resume' : 'pause', item.state === 'paused' ? 'Tiếp tục' : 'Tạm dừng'], ['cancel', 'Hủy xuất']]) {
      const button = document.createElement('button'); button.textContent = label;
      button.onclick = () => report(api('export_control', {id:item.id, action})); row.append(button);
    }
    $('exportList').append(row);
  }
}

async function storage(refresh = false) {
  $('storageResult').textContent = 'Đang thống kê dung lượng…';
  let result = await api('storage_inventory', {refresh});
  while (result.state === 'running' && $('storageDialog').open) {
    await new Promise(resolve => setTimeout(resolve, 500)); result = await api('storage_inventory');
  }
  if (result.state !== 'ready' || !$('storageDialog').open) return;
  const box = $('storageResult'); box.replaceChildren();
  for (const row of result.inventory.rows) {
    const card = document.createElement('div'); card.className = 'storageRow';
    const title = document.createElement('strong'); title.textContent = row.label;
    const size = document.createElement('span'); size.textContent = `${(row.bytes / 1024 ** 3).toFixed(3)} GB · ${row.files.toLocaleString('vi-VN')} tệp`;
    const path = document.createElement('code'); path.textContent = row.path;
    card.append(title, size, path); box.append(card);
  }
  const note = document.createElement('p'); note.className = 'caption'; note.textContent = result.inventory.note; box.append(note);
}

// Library grouping: "Solo Leveling Chapter 12" and "Solo Leveling - Chương 13" belong to one series.
export function seriesKey(title) {
  const name = String(title || '')
    .replace(/(?:(?:^|\s+|\s*[-–—:|·,]\s*)(?:chapter|chap\.?|ch\.|chương|chuong|tập|tap|episode|ep\.|vol\.?|volume|quyển|hồi)|\s*第)\s*\d+(?:[.,]\d+)?.*$/iu, '')
    .replace(/\s*\d+(?:\.\d+)?\s*(?:화|회|話|话|章)\s*$/u, '')
    .replace(/\s*[-–—:|·#]?\s*\d+(?:\.\d+)?\s*$/u, '')
    .trim() || String(title || '').trim();
  return {key: name.toLocaleLowerCase('vi').replace(/\s+/g, ' '), name};
}
let seriesBoxes = new Map();
function cardFor(item) {
  const b = document.createElement('button'); b.className = 'card';
  const img = document.createElement('img'); img.alt = ''; img.loading = 'lazy'; if (item.cover) img.src = S.base + 'image/' + item.cover + '/-1';
  const name = document.createElement('b'); name.textContent = item.title;
  const meta = document.createElement('span'); meta.textContent = `${LANGUAGES[item.language] || item.language} · ${item.done}/${item.count} trang`;
  const saved = document.createElement('span'); saved.className = 'savedMeta';
  saved.textContent = [new Date(item.stamp * 1000).toLocaleString('vi-VN', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit'}), item.manual_pages ? `${item.manual_pages} trang sửa tay` : '', item.outdated_pages ? 'Bản dịch cũ' : ''].filter(Boolean).join(' · ');
  b.title = `${item.title}\n${item.version || ''}\n${saved.textContent}`;
  b.append(img, name, meta, saved);
  b.onclick = async () => { await report(openChapter(item.id)); $('library').close(); };
  return b;
}
function place(item) {
  const card = cardFor(item);
  if (!S.prefs.groupSeries) { $('historyList').append(card); return; }
  const {key, name} = seriesKey(item.title), g = seriesBoxes.get(key);
  if (!g) { seriesBoxes.set(key, {name, first: card, count: 1}); $('historyList').append(card); return; }
  if (!g.box) {
    // Second chapter of the same series: turn the single card into a collapsible group.
    g.box = document.createElement('details'); g.box.className = 'series'; g.box.open = !!$('search').value.trim();
    g.summary = document.createElement('summary'); g.list = document.createElement('div'); g.list.className = 'seriesList';
    g.box.append(g.summary, g.list); g.first.replaceWith(g.box); g.list.append(g.first);
  }
  g.list.append(card); g.count++;
  g.summary.replaceChildren(); const symbol = document.createElement('span'); symbol.innerHTML=icon('library'); g.summary.append(symbol, document.createTextNode(` ${g.name} · ${g.count} chương`));
}

async function history(reset = true) {
  if (reset) { historyGeneration++; historyOffset = 0; seriesBoxes = new Map(); $('historyList').replaceChildren(); }
  const generation = historyGeneration;
  if (historyPending === generation) return;
  historyPending = generation;
  let r;
  try { r = await api('history', {query: $('search').value, offset: historyOffset}); }
  finally { if (historyPending === generation) historyPending = -1; }
  if (generation !== historyGeneration) return;
  for (const item of r.items) place(item);
  historyOffset += r.items.length;
  $('moreHistory').hidden = historyOffset >= r.total;
  if (!r.total) { const p = document.createElement('p'); p.className = 'muted'; p.textContent = 'Chưa có chương nào được lưu.'; $('historyList').append(p); }
}

export function applyTheme() {
  document.documentElement.dataset.theme = S.prefs.theme;
  document.body.classList.toggle('showTimings', !!S.prefs.showTimings);
}

function closeMenu() { $('menu').hidden = true; }

const modelProgress = {};

async function renderModels() {
  const box = $('aiModels'); if (!box) return;
  let list;
  try { list = await api('models_status'); } catch { box.textContent = 'Phiên bản này chưa hỗ trợ mô hình AI.'; return; }
  box.replaceChildren();
  for (const [key, m] of Object.entries(list)) {
    const row = document.createElement('div'); row.className = 'job'; row.dataset.model = key;
    const title = document.createElement('p'); const name = document.createElement('b'); name.textContent = m.label; title.append(name);
    const info = document.createElement('p'); info.className = 'muted'; info.textContent = m.description + ' · ' + m.size_mb + ' MB · ' + m.license;
    row.append(title, info);
    const running = modelProgress[key] ?? m.downloading;
    if (m.installed) { const ok = document.createElement('p'); ok.textContent = '✓ Đã cài, đang dùng'; row.append(ok); }
    else if (running !== undefined && running !== null) { const p = document.createElement('progress'); p.max = 100; p.value = Math.round(running * 100); row.append(p); }
    else {
      const b = document.createElement('button'); b.textContent = 'Tải về (' + m.size_mb + ' MB)';
      b.onclick = () => { b.disabled = true; modelProgress[key] = 0; report(api('models_download', {model: key}).then(renderModels)); };
      row.append(b);
    }
    box.append(row);
  }
}

export function modelEvent(e) {
  if (e.type === 'model_progress') {
    modelProgress[e.model] = e.progress;
    const bar = document.querySelector(`#aiModels [data-model="${e.model}"] progress`);
    if (bar) bar.value = Math.round(e.progress * 100); else if ($('settings').open) renderModels();
  } else if (e.type === 'model_ready' || e.type === 'model_error') {
    delete modelProgress[e.model];
    if (e.type === 'model_ready') toast('Đã cài xong: ' + e.label); else status(e.message, true);
    if ($('settings').open) renderModels();
  }
}

export function initPanels() {
  $('queueToggle').onclick = () => { $('jobPanel').hidden = !$('jobPanel').hidden; };
  $('jobClose').onclick = () => { $('jobPanel').hidden = true; };
  $('tools').onclick = e => { e.stopPropagation(); $('menu').hidden = !$('menu').hidden; };
  document.addEventListener('click', e => { if (!$('menu').hidden && !$('menu').contains(e.target)) closeMenu(); });
  for (const [id, format] of [['export', 'folder'], ['cbz', 'cbz'], ['pdf', 'pdf']]) $(id).onclick = () => { closeMenu(); if (!S.chapter) return status('Hãy mở một chương trước.', true); report(api('export', {id: S.chapter.id, cbz: format === 'cbz', format, rtl: !!S.prefs.rtl}).then(request=>{if(request){status('Đang xuất cả chương; có thể tạm dừng hoặc hủy trong Hàng đợi.');$('jobPanel').hidden=false;}})); };
  $('backupBtn').onclick = async () => {
    closeMenu();
    try { const r = await api('backup'); if (r) toast(`Đã sao lưu ${r.files} tệp: ${r.path}`, 'info', 4000); } catch (e) { status(e.message, true); }
  };
  $('restoreBtn').onclick = async () => {
    closeMenu();
    if (!confirm('Khôi phục sẽ ghi đè cài đặt dịch, từ điển tên và vị trí đọc hiện tại bằng bản sao lưu. Tiếp tục?')) return;
    try { const r = await api('restore'); if (r) toast(`Đã khôi phục ${r.files} tệp; áp dụng cho trang dịch mới.`, 'info', 3500); } catch (e) { status(e.message, true); }
  };

  $('history').onclick = () => { if (openDialog($('library'))) report(history()); };
  $('libraryClose').onclick = () => $('library').close();
  $('moreHistory').onclick = () => report(history(false));
  $('search').oninput = () => { clearTimeout(searchTimer); searchTimer = setTimeout(() => report(history()), 250); };
  $('groupSeries').checked = S.prefs.groupSeries !== false;
  $('groupSeries').onchange = () => { S.prefs.groupSeries = $('groupSeries').checked; savePrefs(); report(history()); };

  initGlossary();

  $('dictionary').onclick = async () => {
    closeMenu();
    try {
      const d = await api('dictionary_status'), counts = d.headwords || d.counts;
      $('dictionaryCounts').textContent = d.available ? ['en', 'zh', 'ja', 'ko', 'es', 'fr', 'de', 'it', 'pt'].map(l => {
        const total=Number(counts[l] || 0), vi=Number(d.vietnamese_headwords?.[l] ?? total);
        return LANGUAGES[l] + ': ' + total.toLocaleString('vi-VN') + ' mục từ' + (vi<total ? ` (${vi.toLocaleString('vi-VN')} có nghĩa Việt; còn lại tham khảo Anh)` : '');
      }).join(' · ') : d.name;
      if (openDialog($('dictionaryDialog'))) $('dictionaryWord').focus();
    } catch (e) { status(e.message, true); }
  };
  $('closeDictionary').onclick = () => $('dictionaryDialog').close();
  $('dictionaryForm').onsubmit = async e => {
    e.preventDefault();
    const button = $('lookupDictionary'), box = $('dictionaryResult'); button.disabled = true; box.textContent = 'Đang tra…';
    try {
      const entries = await api('dictionary_lookup', {word: $('dictionaryWord').value.trim(), language: $('dictionaryLanguage').value});
      box.replaceChildren();
      if (!entries.length) box.textContent = 'Chưa có mục này trong bộ từ điển đã cài. Bộ dịch vẫn dùng kiến thức của mô hình.';
      const pos = {noun: 'Danh từ', verb: 'Động từ', adj: 'Tính từ', adv: 'Trạng từ', pron: 'Đại từ', det: 'Từ hạn định', phrase: 'Cụm từ', name: 'Tên riêng', unknown: 'Nghĩa tham khảo'};
      for (const entry of entries) {
        const title = document.createElement('h3'); title.textContent = entry.word + (entry.gloss_language==='en' ? ' · nghĩa tham khảo bằng tiếng Anh' : ''); box.append(title);
        for (const sense of entry.senses) { const row = document.createElement('p'); row.textContent = (pos[sense.pos] || sense.pos) + ': ' + sense.meanings.join(' / '); box.append(row); }
        if (entry.source) { const row=document.createElement('p'); row.className='muted';row.textContent='Nguồn: '+entry.source;box.append(row); }
      }
    } catch (error) { box.textContent = error.message; } finally { button.disabled = false; }
  };

  // Settings: UI preferences live in the WebView; translation preferences in the backend.
  $('settingsBtn').onclick = async () => {
    closeMenu();
    $('theme').value = S.prefs.theme; $('maxWidth').value = String(S.prefs.maxWidth);
    $('autoHide').checked = !!S.prefs.autoHide; $('gapless').checked = !!S.prefs.gapless;
    $('showTimings').checked = !!S.prefs.showTimings;
    $('readModeSetting').value = S.prefs.mode === 'page' ? 'page' : 'scroll'; $('rtl').checked = !!S.prefs.rtl; $('spread').checked = !!S.prefs.spread;
    try { const s = await api('settings_load'); $('defaultFont').value = s.font || ''; $('style').value = s.style || ''; $('fullScan').checked = !!s.full_scan; $('prefetch').checked = !!s.prefetch; $('sfxKeep').checked = !!s.sfx_keep; $('cleanupMode').value = s.cleanup_mode || 'quality'; $('performanceProfile').value=s.performance || 'smooth'; } catch { /* older backend */ }
    report(renderModels());
    openDialog($('settings'));
  };
  $('settingsClose').onclick = () => $('settings').close();
  $('theme').onchange = () => { S.prefs.theme = $('theme').value; savePrefs(); applyTheme(); };
  $('maxWidth').onchange = () => { S.prefs.maxWidth = Number($('maxWidth').value); savePrefs(); layout(); };
  $('autoHide').onchange = () => { S.prefs.autoHide = $('autoHide').checked; savePrefs(); };
  $('showTimings').onchange = () => { S.prefs.showTimings = $('showTimings').checked; savePrefs(); applyTheme(); };
  $('gapless').onchange = () => { const a = anchor(); S.prefs.gapless = $('gapless').checked; savePrefs(); layout(a); };
  for (const id of ['defaultFont', 'style', 'fullScan', 'prefetch', 'sfxKeep', 'cleanupMode','performanceProfile']) $(id).onchange = () => report(api('settings_save', {font: $('defaultFont').value, style: $('style').value, full_scan: $('fullScan').checked, prefetch: $('prefetch').checked, sfx_keep: $('sfxKeep').checked, cleanup_mode: $('cleanupMode').value, performance:$('performanceProfile').value}).then(() => toast(id === 'performanceProfile' ? 'Đã đổi ưu tiên xử lý nền.' : id === 'prefetch' ? 'Đã lưu; áp dụng khi dịch xong chương tiếp theo.' : 'Đã lưu; áp dụng cho trang dịch mới.')));

  $('helpBtn').onclick = () => { closeMenu(); openDialog($('help')); };
  $('helpClose').onclick = () => $('help').close();
  $('storageBtn').onclick = () => { closeMenu(); if (openDialog($('storageDialog'))) report(storage()); };
  $('storageRefresh').onclick = () => report(storage(true));
  $('storageClose').onclick = () => $('storageDialog').close();
  $('rebuildLibrary').onclick = async () => {
    $('rebuildLibrary').disabled=true;
    try { await api('rebuild_library'); await history(); toast('Đã xây lại chỉ mục từ chương đã lưu.'); }
    catch(e) { status(e.message,true); }
    finally { $('rebuildLibrary').disabled=false; }
  };
}
