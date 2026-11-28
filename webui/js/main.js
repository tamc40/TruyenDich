// Entry point: wiring, event loop, keyboard, focus mode, diagnostics hooks.
import {$, S, api, status, toast, report, savePrefs, openDialog} from './core.js';
import {reader, anchor, currentPageIndex, restore, layout, visible, schedule, bookmark, showChapter, patchPage, label, turn, sideDir, paged, applyMode, issueFilter, navigationButtons} from './view.js';
import {initEditor, openEditor, onSaved, editorKey, loadFonts, closeEditor} from './editor.js';
import {initContext} from './context.js';
import {initPanels, jobs, exportJobs, translationState, applyTheme, openChapter, modelEvent, resumeButton} from './panels.js';
import {initReview, chapterTaskEvent, openReview} from './review.js';
import {icon} from './icons.js';
import {initScroll} from './scroll.js';

applyTheme();
initEditor();
initContext();
document.addEventListener('click', e => { if (!$('backendOptions').contains(e.target)) $('backendOptions').open = false; });
document.addEventListener('keydown', e => { if (e.key === 'Escape') $('backendOptions').open = false; });
initPanels();
initReview();
initScroll(setMode);
async function checkConnection() {
  const button=$('connectionRun');button.disabled=true;$('connectionResult').textContent='Đang kiểm tra SSL và kết nối…';
  try {
    const result=await api('connection_check',{url:$('url').value.trim().split('\n')[0]||null});
    $('connectionResult').textContent=result.checks.map(c=>(c.status==='ok'?'✓ ':'✗ ')+c.message+(c.url?'\n'+c.url:'')).join('\n\n');
  } catch(e) {$('connectionResult').textContent=e.message;}
  finally {button.disabled=false;}
}
$('connectionBtn').onclick=()=>{$('menu').hidden=true;openDialog($('connectionDialog'));report(checkConnection());};
$('connectionRun').onclick=()=>report(checkConnection());
$('connectionClose').onclick=()=>$('connectionDialog').close();
document.addEventListener('td-chapter',resumeButton);

// ---- event loop (long-poll: immediate updates, few wake-ups) ----
async function poll() {
  try {
    const r = await api('poll', {after: S.sequence, wait: 1.2});
    S.sequence = r.seq; jobs(r.jobs); exportJobs(r.exports || []); translationState(r.translation);
    if (r.resync) showChapter(r.resync.chapter, anchor());
    for (const e of r.events) {
      if (e.type === 'chapter') showChapter(e.chapter, e.anchor);
      else if (e.type==='resumed' && S.chapter?.id===e.chapter.id) showChapter(e.chapter,anchor());
      else if (e.type === 'page') patchPage(e);
      else if (e.type === 'status') statusEvent(e);
      else if (e.type === 'saved') onSaved(e);
      else if (e.type === 'chapter_task') {
        chapterTaskEvent(e);
        if (e.done && S.refreshPending===e.chapter_id) { S.refreshPending=null; $('refreshPage').disabled=false; $('stopOcr').hidden=true; }
        if (e.done && S.ocrUpgradePending===e.chapter_id) { S.ocrUpgradePending=null; $('upgradeOcr').disabled=false; $('stopOcr').hidden=true; }
      }
      else if (e.type.startsWith('model_')) modelEvent(e);
    }
  } catch (e) { status(e.message, true); await new Promise(r => setTimeout(r, 800)); }
  setTimeout(poll, 30);
}
// Job messages: failures / stops get a one-click "Thử lại" / "Tiếp tục" right inside the toast.
function statusEvent(e) {
  if (e.chapter_id && S.chapter && e.chapter_id!==S.chapter.id && !e.error) return;
  const failed = !!e.error || /ảnh lỗi/.test(e.message), stopped = /^Đã dừng/.test(e.message);
  const action = e.job_id && (failed || stopped)
    ? {label: failed ? '↻ Thử lại' : '▶ Tiếp tục', run: () => report(api('control', {id: e.job_id, action: 'retry'}).then(() => status('Đã xếp lại vào hàng đợi; chỉ dịch các trang còn thiếu.')))}
    : null;
  if (action) toast(e.message, failed ? 'error' : 'info', 10000, action);
  status(e.message, e.error);
  if (!action && !e.error && /^Đã (dịch|xuất|dừng)/.test(e.message)) toast(e.message);
}

// ---- opening chapters ----
$('openform').onsubmit = async e => {
  e.preventDefault();
  try { await api('enqueue', {url: $('url').value, language: $('language').value, show: true}); status('Đã xếp vào hàng đợi; chương đã lưu tiếp tục trang còn lại.'); $('url').blur(); }
  catch (err) { status(err.message, true); }
};
$('url').addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); $('openform').requestSubmit(); } });
async function openLocal(command) {
  $('menu').hidden = true;
  status('Đang mở… (tệp nén / PDF lớn có thể mất vài giây để tách trang)');
  try {
    const r = await api(command, {language: $('language').value});
    if (!r) { status('Đã huỷ chọn tệp.'); return; }
    const text = r.chapters > 1 ? `Đã thêm ${r.chapters} chương (${r.pages} trang) vào hàng đợi.` : `Đang mở ${r.pages} ảnh gốc để đọc; dịch tiếp trong nền.`;
    status(text); toast(text, 'info', 3000);
  } catch (e) { status(e.message, true); }
}
$('local').onclick = () => openLocal('local');
$('localFolder').onclick = () => openLocal('local_folder');
$('backend').onchange = async () => {
  try { translationState(await api('backend', {backend: $('backend').value})); $('backendOptions').open = false; toast('Đã chọn bộ dịch cho tác vụ mới; chương đang chạy giữ lựa chọn cũ.'); }
  catch (e) { status(e.message, true); if (S.translation) $('backend').value = S.translation.backend; }
};
async function navigateChapter(kind) {
  const chapter=S.chapter;
  if (!chapter || S.navigationPending===chapter.id) return;
  const identity=chapter.id, language=$('language').value;
  S.navigationPending=identity; navigationButtons(); status('Đang tìm chương ' + (kind==='next' ? 'sau' : 'trước') + '…');
  try {
    const nav=await api('chapter_navigation',{id:identity});
    if (S.chapter?.id!==identity) return;
    Object.assign(S.chapter,nav);
    if (!nav[kind]) { status(kind==='next' ? 'Đã tới cuối danh sách chương trên trang này.' : 'Không có chương trước trong danh sách trên trang này.'); return; }
    await api('enqueue',{url:nav[kind],language,show:true});
    if (S.chapter?.id===identity) status('Đang tải chương ' + (kind==='next' ? 'sau' : 'trước') + '; chương cũ được lưu và dịch tiếp trong nền.');
  } catch (e) { if (S.chapter?.id===identity) status(e.message,true); }
  finally { if (S.navigationPending===identity) S.navigationPending=null; navigationButtons(); }
}
for (const [id, kind] of [['prev', 'previous'], ['next', 'next']]) $(id).onclick = () => report(navigateChapter(kind));
async function resumeChapter() {
  if (!S.chapter) return;
  const identity=S.chapter.id;
  $('resumeChapter').disabled=true;
  try { await api('chapter_resume',{id:identity,language:$('language').value}); status('Dịch tiếp phần còn lại; giữ bản dịch và sửa tay đã lưu.'); }
  catch(e) { status(e.message,true); }
  finally { resumeButton(); }
}
$('resumeChapter').onclick=()=>report(resumeChapter());
$('retry').onclick=()=>report(resumeChapter());

// ---- reading controls ----
$('upgradeOcr').onclick = async () => {
  if (!S.chapter || S.ocrUpgradePending) return;
  const identity=S.chapter.id;
  $('menu').hidden=true; $('upgradeOcr').disabled=true;
  S.ocrUpgradePending=identity;
  try {
    const result=await api('chapter_refresh_ocr',{id:identity,start:currentPageIndex()});
    if (result.started && S.ocrUpgradePending===identity) { $('stopOcr').hidden=false; status(`Đọc lại ${result.pages} trang OCR cũ, bắt đầu ở trang đang đọc. Có thể dừng trong menu ⋯.`); }
    else if (!result.started) { S.ocrUpgradePending=null; $('upgradeOcr').disabled=false; status('Các trang tự động đang dùng OCR mới. Với ô bị sót, bấm Dịch lại trang hoặc Sửa.'); }
  } catch (e) { S.ocrUpgradePending=null; $('upgradeOcr').disabled=false; status(e.message,true); }
};
$('stopOcr').onclick = () => { $('menu').hidden=true; report(api('chapter_cancel')); };
$('pageDiagnostics').onclick = async () => {
  $('menu').hidden=true;if (!S.chapter) return;
  const identity=S.chapter.id,index=currentPageIndex();
  try { const r=await api('page_diagnostics',{id:identity,index});status(`Đã xuất chẩn đoán trang ${index+1}: ${r.folder}`);toast(r.folder,'info',12000); }
  catch(e) {status(e.message,true);}
};
$('repairMissing').onclick = async () => {
  $('menu').hidden=true;if (!S.chapter || S.refreshPending) return;
  const identity=S.chapter.id,index=currentPageIndex();
  S.refreshPending=identity;$('refreshPage').disabled=true;
  try {const r=await api('page_repair_missing',{id:identity,index,language:$('language').value});$('stopOcr').hidden=false;status(r.queued ? `Trang ${index+1} chờ đọc lại sau trang đang dịch…` : `Đọc lại phần còn thiếu ở trang ${index+1}…`);}
  catch(e) {S.refreshPending=null;$('refreshPage').disabled=false;status(e.message,true);}
};
$('refreshPage').onclick = async () => {
  if (!S.chapter || S.refreshPending) return;
  const identity=S.chapter.id,index=currentPageIndex();
  S.refreshPending=identity;$('refreshPage').disabled=true;
  try {
    await api('page_refresh',{id:identity,index,language:$('language').value});
    $('stopOcr').hidden=false;
    if (S.chapter?.id===identity) status(`Đang đọc lại chữ và dịch trang ${index+1}…`);
  } catch (e) { S.refreshPending=null;$('refreshPage').disabled=false;status(e.message,true); }
};
const ZOOMS = ['fit', '70%', '85%', '100%', '120%', '150%'];
function setZoom(value) { S.zoom = value; $('zoom').value = value; layout(); bookmark(); }
$('zoom').onchange = () => setZoom($('zoom').value);
$('original').onchange = () => { S.original = $('original').checked; schedule(); bookmark(); };
$('sidebarToggle').onclick = () => { const a = anchor(); S.sidebar = !S.sidebar; $('sidebar').hidden = !S.sidebar; layout(a); bookmark(); };
$('issueFilter').onchange = () => issueFilter();
$('pagePrev').onclick = () => turn(-1);
$('pageNext').onclick = () => turn(1);
export function setMode(mode) {
  const a = anchor(); S.prefs.mode = mode; savePrefs(); applyMode(); layout({index: a.index, fraction: mode === 'page' ? 0 : a.fraction});
  $('readMode').innerHTML = icon(mode === 'page' ? 'book' : 'scroll');
  $('readMode').title = (mode === 'page' ? 'Đang đọc từng trang' : 'Đang cuộn dọc') + ' · bấm để đổi (M)';
  if ($('readModeSetting')) $('readModeSetting').value = mode;
}
$('readMode').onclick = () => { setMode(paged() ? 'scroll' : 'page'); toast(paged() ? 'Đọc từng trang: lăn chuột, ←/→ hoặc bấm mép trái/phải để lật.' : 'Cuộn dọc liên tục (hợp webtoon).', 'info', 2500); };
setMode(S.prefs.mode === 'page' ? 'page' : 'scroll');
$('readModeSetting').onchange = () => setMode($('readModeSetting').value);
$('rtl').checked = !!S.prefs.rtl;
$('rtl').onchange = () => { S.prefs.rtl = $('rtl').checked; savePrefs(); applyMode(); if (S.prefs.spread) layout(); };
$('spread').checked = !!S.prefs.spread;
$('spread').onchange = () => {
  const a = anchor(); S.prefs.spread = $('spread').checked; savePrefs(); layout({index: a.index, fraction: 0});
  if (S.prefs.spread && (!paged() || S.zoom !== 'fit')) toast('Hai trang cạnh nhau áp dụng khi đọc từng trang (phím M) và cỡ “Vừa ngang”.', 'info', 3500);
};

function focus(value = !S.focus) {
  const a = anchor(); S.focus = value; document.body.classList.toggle('focus', value);
  if (value) { S.sidebar = false; $('sidebar').hidden = true; }
  report(api('fullscreen'));
  $('focus').title = value ? 'Thoát tập trung (Esc)' : 'Toàn màn hình (F11)';
  layout(a); wake();
}
$('focus').onclick = () => focus();

// Floating toolbar hides while reading, returns on mouse movement.
let hideTimer = 0;
function wake() {
  $('toolbar').classList.remove('hide'); clearTimeout(hideTimer);
  if (S.prefs.autoHide && S.chapter) hideTimer = setTimeout(() => { if (!$('toolbar').matches(':hover') && !$('toolbar').contains(document.activeElement)) $('toolbar').classList.add('hide'); }, 2600);
}
document.addEventListener('mousemove', wake, {passive: true});
reader.addEventListener('scroll', () => { if (S.prefs.autoHide) $('toolbar').classList.add('hide'); }, {passive: true});

// ---- keyboard ----
document.addEventListener('keydown', e => {
  if (document.querySelector('dialog[open]')) return;
  if (editorKey(e)) return;
  if (e.ctrlKey && e.key.toLowerCase() === 'o') { e.preventDefault(); $('local').click(); return; }
  if (e.ctrlKey && e.key.toLowerCase() === 'l') { e.preventDefault(); $('history').click(); return; }
  if (['INPUT', 'TEXTAREA', 'SELECT'].includes(e.target.tagName) || e.target.isContentEditable || document.querySelector('dialog[open]')) return;
  const key = e.key;
  if (key === 'F11') { e.preventDefault(); focus(); }
  else if (key === 'Escape' && S.focus) { e.preventDefault(); focus(false); }
  else if (key === 'ArrowLeft' || key === 'ArrowRight') { e.preventDefault(); turn(sideDir(key === 'ArrowLeft' ? 'left' : 'right')); }
  else if (key === 'Home') { e.preventDefault(); reader.scrollTop = 0; }
  else if (key === 'End') { e.preventDefault(); reader.scrollTop = reader.scrollHeight; }
  else if (key === ' ' && e.shiftKey) { e.preventDefault(); if (!S.peek) { S.peek = true; schedule(); } }
  else if (key === 'PageDown' || key === ' ') { e.preventDefault(); if (paged()) turn(1); else reader.scrollBy(0, reader.clientHeight * .9); }
  else if (key === 'PageUp') { e.preventDefault(); if (paged()) turn(-1); else reader.scrollBy(0, -reader.clientHeight * .9); }
  else if (key === 'm' || key === 'M') { setMode(paged() ? 'scroll' : 'page'); }
  else if (key === 't' || key === 'T') { $('original').click(); }
  else if (key === 's' || key === 'S') { $('sidebarToggle').click(); }
  else if (key === 'e' || key === 'E') { openEditor(); }
  else if (key === 'r' || key === 'R') { report(openReview()); }
  else if (key === '+' || key === '=') { setZoom(ZOOMS[Math.min(ZOOMS.length - 1, ZOOMS.indexOf(S.zoom) + 1)]); }
  else if (key === '-') { setZoom(ZOOMS[Math.max(0, ZOOMS.indexOf(S.zoom) - 1)]); }
  else if (key === '?') { openDialog($('help')); }
});
document.addEventListener('keyup', e => { if ((e.key === ' ' || e.key === 'Shift') && S.peek) { S.peek = false; schedule(); } });

// Diagnostics operate only on this application's own reader. rAF timing is
// scheduling evidence, not a hardware input-to-paint or compositor FPS claim.
window.TD = {state: S, anchor, currentPageIndex, restore, showChapter, layout, visible, api, openEditor, patchPage, closeEditor, openChapter, openReview, setMode, turn, statusEvent,
  diagnostic: () => ({anchor: anchor(), images: document.querySelectorAll('.picture img').length, queue: S.loads.length, running: S.running, errors: S.errors, metrics: S.metrics, visible: document.visibilityState}),
  async bench(count = 90) {
    const dt = [], ready = [], previews = [], frames = [], samples = []; let previous = 0, measuring = true;
    function frame(t) { if (previous) frames.push(t - previous); previous = t; if (measuring) requestAnimationFrame(frame); }
    requestAnimationFrame(frame);
    const next = () => new Promise(r => requestAnimationFrame(r));
    for (let i = 0; i < count; i++) {
      const t = performance.now();
      reader.scrollTop = (reader.scrollHeight - reader.clientHeight) * ((i * 37 % count) / (count - 1));
      await next(); await next(); dt.push(performance.now() - t); visible();
      const generation = S.generation, L = label(), top = reader.scrollTop, bottom = top + reader.clientHeight;
      const timeout = performance.now() + 3000;
      const required = [];
      for (const [index, slot] of S.visible) {
        const p = S.chapter.pages[index], ratio = S.widths[index] / p.width;
        const localTop = Math.max(0, top - S.starts[index] - L);
        const localBottom = Math.min(p.height * ratio, bottom - S.starts[index] - L);
        if (localBottom <= localTop) continue;
        const first = Math.floor(localTop / ratio / 800);
        const last = Math.min(Math.ceil(p.height / 800) - 1, Math.ceil(localBottom / ratio / 800) - 1);
        const key = !(S.original || S.peek || p.use_original) && p.state === 'done' && p.translated_key ? p.translated_key : p.source_key;
        required.push({slot, key, first, last});
      }
      const loaded = (img, url) => img?.dataset.ready === '1' && img._url === url && (!img._readyUrl || img._readyUrl === url);
      const check = () => required.length > 0 && required.every(({slot, key, first, last}) => {
        for (let n = first; n <= last; n++) if (!loaded(slot.tiles.get(n), S.base + 'image/' + key + '/' + n)) return false;
        return true;
      });
      const previewReady = () => required.length > 0 && required.every(({slot, key}) => loaded(slot.picture.querySelector('.preview'), S.base + 'image/' + key + '/-1'));
      let previewMs = null;
      while (!check() && performance.now() < timeout && generation === S.generation) {
        if (previewMs === null && previewReady()) previewMs = performance.now() - t;
        await new Promise(r => setTimeout(r, 10));
      }
      if (previewMs === null && previewReady()) previewMs = performance.now() - t;
      if (previewMs !== null) previews.push(previewMs);
      const failures = required.flatMap(({slot, first, last}) => {
        const result = [];
        for (let n = first; n <= last; n++) {
          const img = slot.tiles.get(n);
          if (img?.dataset.error === '1') result.push({url: img._url, reason: img.dataset.errorReason});
        }
        return result;
      });
      const error = failures.length > 0;
      const state = generation !== S.generation ? 'cancelled' : check() ? 'ready' : error ? 'error' : 'timeout';
      const elapsed = performance.now() - t;
      samples.push({index: anchor().index, state, elapsed_ms: elapsed, preview_ms: previewMs, ...(failures.length ? {failures} : {})});
      if (state === 'ready') ready.push(elapsed);
    }
    measuring = false;
    const percentile = (x, p) => x.length ? x.slice().sort((a, b) => a - b)[Math.min(x.length - 1, Math.floor(x.length * p))] : null;
    const outcomes = Object.fromEntries(['ready', 'timeout', 'error', 'cancelled'].map(state => [state, samples.filter(x => x.state === state).length]));
    return {count, outcomes, samples, visible: document.visibilityState, frame_p95_ms: percentile(frames, .95), frame_max_ms: frames.length ? Math.max(...frames) : null, programmatic_two_frames_p95_ms: percentile(dt, .95), image_ready_p95_ms: percentile(ready, .95), image_ready_max_ms: ready.length ? Math.max(...ready) : null, preview_p95_ms: percentile(previews, .95), diagnostic: this.diagnostic()};
  }};

async function start() {
  try {
    const r = await api('init');
    S.base = r.base; $('version').textContent = r.version.split(' ')[0]; $('version').title = r.version; translationState(r.translation);
    loadFonts();
    if (r.last) showChapter(r.last.chapter, r.last.anchor);
    status('Sẵn sàng · dịch ngay trên máy, không cần khóa API.');
    if (!S.prefs.onboarded && !r.last) { S.prefs.onboarded = true; savePrefs(); }
    poll(); wake();
  } catch (e) { status(e.message, true); }
}
// Modules run after pywebviewready may already have fired.
if (window.pywebview?.api?.command) start(); else window.addEventListener('pywebviewready', start, {once: true});
