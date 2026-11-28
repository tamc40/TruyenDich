// Dialogue editor: select bubbles on the page, drag/resize boxes, restyle, re-translate,
// add / delete / merge / split bubbles and re-read source text.
import {$, S, api, clone, status, toast, report} from './core.js';
import {currentPageIndex, layout} from './view.js';

let draftTimer = 0;
let editorRequest = 0;
const STYLE_IDS = ['translation', 'fontSize', 'x1', 'y1', 'x2', 'y2', 'fontName', 'align', 'stroke', 'color', 'keepOriginal', 'regionBackground'];
const CJK = /[\u3040-\u30ff\u3400-\u9fff]/;

function box(g) { return g.area || g.render_box || g.bubble || g.rect; }
function current() { return S.editor?.groups[S.group]; }

export function capture() {
  const g = current(); if (!g) return;
  g.source = $('sourceText').value;
  g.translation = $('translation').value;
  g.font_size = Number($('fontSize').value) || 0;
  const area = ['x1', 'y1', 'x2', 'y2'].map(id => Math.round(Number($(id).value)));
  if (area[2] > area[0] && area[3] > area[1]) g.area = area;
  const font = $('fontName').value; if (font) g.font = font; else delete g.font;
  const align = $('align').value; if (align) g.align = align; else delete g.align;
  const stroke = $('stroke').value; if (stroke !== '') g.stroke = Number(stroke); else delete g.stroke;
  if ($('color').dataset.touched === '1') g.color = $('color').value;
  g.keep_original = $('keepOriginal').checked; if (!g.keep_original) delete g.keep_original;
  const background=$('regionBackground').value;if(background)g.background=background;else delete g.background;
  const language=$('regionLanguage').value;if(language) g.language_override=language;else delete g.language_override;
}

function refreshChoices() {
  const groups = S.editor.groups;
  $('groupChoice').replaceChildren(...groups.map((g, i) => { const op = document.createElement('option'); op.value = i; op.textContent = (i + 1) + '. ' + (g.ocr_unresolved || g.translation_rejected || g.unchanged_original || !g.translation ? '⚠ ' : '') + (g.source || '(chưa có chữ)').slice(0, 38); return op; }));
  $('editTitle').textContent = 'Trang ' + (S.editor.index + 1) + ' · ' + groups.length + ' ô thoại';
  for (const id of ['deleteBubble', 'retranslate', 'suggest', 'rereadSource']) $(id).disabled = !groups.length;
  $('mergeBubble').disabled = S.group >= groups.length - 1;
  $('splitBubble').disabled = !(current()?.lines?.length > 1);
}

function displayGroup() {
  refreshChoices();
  const g = current();
  if (!g) {
    $('sourceText').value = ''; $('sourceText').disabled = true; $('translation').disabled = true;
    $('translation').value = ''; $('editWarning').textContent = 'Chưa có ô thoại. Bấm Khoanh vùng bị sót rồi kéo khung quanh chữ trên ảnh. Bạn vẫn có thể sửa nếu máy không đọc được chữ.'; paintBubbles(); return;
  }
  $('sourceText').disabled = false; $('translation').disabled = false;
  $('groupChoice').value = S.group;
  $('sourceText').value = g.source || '';
  $('sourceText').title = g.source_raw ? 'OCR ban đầu: ' + g.source_raw : '';
  $('translation').value = g.translation;
  $('fontSize').value = g.font_size || Math.min(200, Math.max(7, Math.round(g.line_height * .88)));
  box(g).forEach((v, i) => $(['x1', 'y1', 'x2', 'y2'][i]).value = Math.round(v));
  $('fontName').value = g.font || '';
  $('align').value = g.align || '';
  $('stroke').value = g.stroke ?? '';
  $('color').value = g.color || '#111111'; $('color').dataset.touched = g.color ? '1' : '';
  $('keepOriginal').checked = !!g.keep_original;
  $('regionBackground').value = g.background || '';
  $('regionLanguage').value=g.language_override || '';
  $('suggestions').hidden = true; $('suggestions').replaceChildren();
  $('editWarning').textContent = [
    g.overflow ? 'Câu không vừa ô: ảnh hiển thị dấu …; hãy rút gọn, giảm cỡ chữ hoặc nới khung.' : '',
    g.low_confidence ? 'Chữ gốc nhận diện chưa chắc chắn; kiểm tra lại.' : '',
    g.ocr_unresolved ? 'Có dòng chưa đọc chắc chắn. Sửa Chữ gốc rồi Dịch lại ô, hoặc nhập bản dịch trực tiếp.' : '',
    g.translation_rejected ? 'Bản dịch tự động chưa đạt kiểm tra. Bạn có thể sửa chữ gốc, thử dịch lại hoặc nhập bản dịch.' : '',
    g.keep_original ? 'Ô đang giữ nguyên chữ gốc. Bỏ chọn Giữ nguyên chữ gốc để chèn bản dịch.' : '',
    g.complex_background ? 'Nền phức tạp; xem lại vùng xoá chữ.' : '',
    g.translation_backend === 'cpu' && S.translation?.backend !== 'cpu' ? 'Ô này dùng CPU dự phòng; bấm “Dịch lại ô” để thử GPU.' : '',
  ].filter(Boolean).join('\n');
  paintBubbles();
}

function select(index) {
  if (!S.editor || !S.editor.groups.length) return;
  capture();
  S.group = (index + S.editor.groups.length) % S.editor.groups.length;
  displayGroup();
}

function remember() { S.undo.push(clone(S.editor.groups)); if (S.undo.length > 60) S.undo.shift(); S.redo = []; }
function scheduleDraft() {
  clearTimeout(draftTimer);
  draftTimer = setTimeout(() => { if (S.editor) report(api('draft', {token: S.editor.token, groups: S.editor.groups})); }, 500);
}
function changed() { S.group = Math.max(0, Math.min(S.group, S.editor.groups.length - 1)); displayGroup(); scheduleDraft(); }

export function paintBubbles() {
  document.querySelectorAll('.bubble').forEach(n => n.remove());
  document.querySelectorAll('.picture.drawing').forEach(n => n.classList.remove('drawing'));
  if (!S.editor || S.editor.chapter_id !== S.chapter?.id) return;
  const i = S.editor.index, node = S.nodes[i]; if (!node) return;
  const ratio = S.widths[i] / S.chapter.pages[i].width, picture = node.querySelector('.picture');
  if (S.drawing) picture.classList.add('drawing');
  S.editor.groups.forEach((g, j) => {
    const b = box(g), el = document.createElement('div');
    el.className = 'bubble' + (j === S.group ? ' selected' : '') + (g.keep_original ? ' keep' : '');
    el.title = 'Ô ' + (j + 1) + ': ' + (g.source || '').slice(0, 60);
    Object.assign(el.style, {left: b[0] * ratio + 'px', top: b[1] * ratio + 'px', width: (b[2] - b[0]) * ratio + 'px', height: (b[3] - b[1]) * ratio + 'px'});
    const num = document.createElement('span'); num.className = 'num'; num.textContent = j + 1;
    const grip = document.createElement('span'); grip.className = 'grip';
    el.append(num, grip);
    el.addEventListener('dblclick', e => e.stopPropagation());
    el.addEventListener('pointerdown', e => { if (!S.drawing) startDrag(e, j, e.target === grip, ratio); });
    picture.append(el);
  });
}

function startDrag(e, j, resize, ratio) {
  e.preventDefault(); e.stopPropagation();
  if (j !== S.group) { select(j); }
  const g = current(), start = [...box(g)], x0 = e.clientX, y0 = e.clientY, page = S.chapter.pages[S.editor.index];
  let moved = false;
  const move = ev => {
    const dx = (ev.clientX - x0) / ratio, dy = (ev.clientY - y0) / ratio;
    if (!moved && Math.abs(dx) + Math.abs(dy) < 3) return;
    if (!moved) { remember(); moved = true; }
    let [a, b, c, d] = start;
    if (resize) { c = Math.max(a + 12, c + dx); d = Math.max(b + 12, d + dy); }
    else { a += dx; c += dx; b += dy; d += dy; }
    const w = page.width || 720, h = page.height || 1800;
    if (a < 0) { c -= a; a = 0; } if (b < 0) { d -= b; b = 0; }
    if (c > w) { a -= c - w; c = w; } if (d > h) { b -= d - h; d = h; }
    g.area = [a, b, c, d].map(Math.round);
    g.area.forEach((v, i) => $(['x1', 'y1', 'x2', 'y2'][i]).value = v);
    const el = document.querySelectorAll('.bubble')[j];
    if (el) Object.assign(el.style, {left: g.area[0] * ratio + 'px', top: g.area[1] * ratio + 'px', width: (g.area[2] - g.area[0]) * ratio + 'px', height: (g.area[3] - g.area[1]) * ratio + 'px'});
  };
  const up = () => {
    window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up);
    if (moved) { capture(); scheduleDraft(); $('areaBox').open = true; }
  };
  window.addEventListener('pointermove', move); window.addEventListener('pointerup', up);
}

// A missing region must remain editable even when OCR/model is unavailable.
function toggleDrawing(on = !S.drawing) {
  S.drawing = on && !!S.editor;
  $('addBubble').classList.toggle('active', S.drawing);
  if (S.drawing) status('Kéo chuột quanh vùng chữ trên ảnh để thêm ô (Esc để huỷ).');
  paintBubbles();
}

function startDraw(e) {
  const editor=S.editor;
  const i = S.editor.index, picture = S.nodes[i]?.querySelector('.picture');
  if (!picture || !picture.contains(e.target)) return;
  e.preventDefault(); e.stopPropagation();
  const ratio = S.widths[i] / S.chapter.pages[i].width, rect = picture.getBoundingClientRect();
  const x0 = (e.clientX - rect.left) / ratio, y0 = (e.clientY - rect.top) / ratio;
  const ghost = document.createElement('div'); ghost.className = 'bubble selected ghost'; picture.append(ghost);
  let area = [x0, y0, x0, y0];
  const move = ev => {
    const x = (ev.clientX - rect.left) / ratio, y = (ev.clientY - rect.top) / ratio;
    area = [Math.min(x0, x), Math.min(y0, y), Math.max(x0, x), Math.max(y0, y)];
    Object.assign(ghost.style, {left: area[0] * ratio + 'px', top: area[1] * ratio + 'px', width: (area[2] - area[0]) * ratio + 'px', height: (area[3] - area[1]) * ratio + 'px'});
  };
  const up = () => {
    window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); ghost.remove();
    if(S.editor!==editor)return;
    const page = S.chapter.pages[i];
    area = [Math.max(0, area[0]), Math.max(0, area[1]), Math.min(page.width, area[2]), Math.min(page.height, area[3])].map(Math.round);
    toggleDrawing(false);
    if (area[2] - area[0] < 12 || area[3] - area[1] < 12) { status('Khung quá nhỏ; hãy kéo rộng hơn.', true); return; }
    report(addBubble(area));
  };
  window.addEventListener('pointermove', move); window.addEventListener('pointerup', up);
}

async function readArea(area) {
  status('Đang đọc chữ trong khung…');
  const editor=S.editor,g=current();
  const r = await api('ocr_region', {token: editor.token, box: area,language_override:g?.language_override});
  if (!r.source) status('Không đọc được chữ trong khung; bạn có thể tự gõ bản dịch.');
  return r;
}

async function addBubble(area) {
  capture();
  remember();
  const g = {source: '', translation: '', rect: area, area, lines: [], line_height: 24, bubble: null, bubble_id: null, manual: true, background:'#ffffff'};
  S.editor.groups.push(g); S.group = S.editor.groups.length - 1; changed();
  status('Đã thêm vùng. Nhập bản dịch rồi Lưu, hoặc chọn ngôn ngữ và bấm Đọc lại chữ. Nền trắng chỉ che vùng bạn khoanh; có thể đổi trong Kiểu chữ.');
  $('translation').focus({preventScroll: true});
}

async function rereadSource() {
  const g = current(); if (!g) return;
  capture();
  const editor=S.editor,source=g.source,translation=g.translation,area=box(g).map(Math.round);
  const r = await readArea(area);
  if (S.editor!==editor || !editor.groups.includes(g) || g.source!==source || g.translation!==translation || JSON.stringify(box(g).map(Math.round))!==JSON.stringify(area)) return;
  if (!r.source) return;
  remember();
  Object.assign(g, {source: r.source, language: r.language || g.language, lines: r.lines.length ? r.lines : g.lines, line_height: r.line_height});
  g.translation='';
  for(const key of ['ocr_unresolved','translation_rejected','unchanged_original','unresolved_lines'])delete g[key];
  delete g.low_confidence;
  changed(); status('Đã đọc lại chữ gốc; bấm “Dịch lại ô” nếu cần.');
}

function deleteBubble() {
  if (!current()) return;
  capture(); remember();
  S.editor.groups.splice(S.group, 1); changed();
  toast('Đã bỏ ô; chữ gốc ở vị trí đó giữ nguyên. Ctrl+Z để hoàn tác.', 'info', 2500);
}

function union(a, b) { return [Math.min(a[0], b[0]), Math.min(a[1], b[1]), Math.max(a[2], b[2]), Math.max(a[3], b[3])]; }
function joinText(a, b) { return !a ? b : !b ? a : CJK.test(a.slice(-1)) && CJK.test(b[0]) ? a + b : a + ' ' + b; }

function mergeBubble() {
  const g = current(), n = S.editor?.groups[S.group + 1]; if (!g || !n) return;
  capture(); remember();
  g.previous_region_ids=[...new Set([...(g.previous_region_ids || []),g.region_id,...(n.previous_region_ids || []),n.region_id].filter(Boolean))];
  delete g.region_id;delete g.identity_page;
  g.source = joinText(g.source, n.source); g.translation = joinText(g.translation, n.translation);
  g.lines = [...(g.lines || []), ...(n.lines || [])];
  g.rect = union(g.rect, n.rect); g.line_height = Math.max(g.line_height, n.line_height);
  if (g.area || n.area) g.area = union(box(g), box(n));
  if (g.bubble && n.bubble) g.bubble = union(g.bubble, n.bubble); else g.bubble = null;
  S.editor.groups.splice(S.group + 1, 1); changed();
}

function linesRect(lines) {
  const xs = lines.flatMap(l => l.points.map(p => p[0])), ys = lines.flatMap(l => l.points.map(p => p[1]));
  return [Math.min(...xs), Math.min(...ys), Math.max(...xs), Math.max(...ys)].map(Math.round);
}

async function splitBubble() {
  const g = current(); if (!g || !(g.lines?.length > 1)) return;
  capture(); remember();
  const half = Math.ceil(g.lines.length / 2), parts = [g.lines.slice(0, half), g.lines.slice(half)];
  const made = parts.map(lines => {
    const source = lines.reduce((text, line) => joinText(text, line.text || ''), '');
    const copy = {...clone(g), lines, rect: linesRect(lines), source, translation: ''};
    copy.previous_region_ids=[g.region_id].filter(Boolean);delete copy.region_id;
    delete copy.area; delete copy.render_box; delete copy.overflow;
    return copy;
  });
  S.editor.groups.splice(S.group, 1, ...made); changed();
  for (const offset of [0, 1]) { S.group = S.editor.groups.indexOf(made[offset]); displayGroup(); if (made[offset].source) await retranslate(); }
}

export async function openEditor(index = currentPageIndex(), point = null) {
  clearTimeout(draftTimer);
  if (!S.chapter) return;
  const request=++editorRequest,chapter=S.chapter.id;
  try {
    if (S.editor) { capture(); await api('draft', {token: S.editor.token, groups: S.editor.groups}); }
    const r = await api('dialogue', {id: chapter, index});
    if(request!==editorRequest || S.chapter?.id!==chapter)return;
    S.editor = r; if (r.draft) S.editor.groups = r.draft.groups;
    S.group = Math.max(0,r.groups.findIndex(g=>g.ocr_unresolved || g.translation_rejected || g.unchanged_original || !g.translation)); S.drawing = false;
    if (point) {
      const hit = S.editor.groups.findIndex(g => { const b = box(g); return point.x >= b[0] && point.x <= b[2] && point.y >= b[1] && point.y <= b[3]; });
      if (hit >= 0) S.group = hit;
    }
    if (typeof point?.group === 'number') S.group = Math.min(point.group, S.editor.groups.length - 1);
    S.undo = [clone(S.editor.groups)]; S.redo = [];
    $('saveEdit').disabled = false; $('editor').hidden = false;
    $('editTitle').title = r.chapter_title;
    displayGroup(); layout(S.lastAnchor);
    if (!r.groups.length) status('Trang này chưa có ô thoại; bấm Khoanh vùng bị sót để thêm vùng và sửa trực tiếp.');
    $('translation').focus({preventScroll: true});
  } catch (e) { status(e.message, true); }
}

export function closeEditor() {
  editorRequest++;
  clearTimeout(draftTimer);
  if (S.editor) { capture(); report(api('draft', {token: S.editor.token, groups: S.editor.groups})); }
  S.editor = null; S.drawing = false; $('editor').hidden = true; paintBubbles(); layout(S.lastAnchor);
}

export async function saveEditor() {
  if (!S.editor) return;
  clearTimeout(draftTimer); capture();
  $('saveEdit').disabled = true; status('Đang lưu và dựng lại ảnh…');
  try {
    await api('draft', {token: S.editor.token, groups: S.editor.groups});
    await api('save', {token: S.editor.token, groups: S.editor.groups});
  } catch (e) { $('saveEdit').disabled = false; status(e.message, true); }
}

export function onSaved(e) {
  status(e.message, e.error);
  $('saveEdit').disabled = false;
  if (S.editor?.token === e.token && !e.error) { toast('Đã lưu bản sửa vào ảnh.', 'info', 2500); S.editor = null; $('editor').hidden = true; paintBubbles(); layout(S.lastAnchor); }
}

async function retranslate() {
  if (!S.editor || !current()) return;
  capture();
  const g = current(), button = $('retranslate');
  if (!g.source?.trim()) { status('Ô này chưa có chữ gốc; bấm “👁 Đọc lại chữ” trước.', true); return; }
  const editor=S.editor,source=g.source,translation=g.translation,language=g.language_override;
  button.disabled = true; status('Đang dịch lại ô này…');
  try {
    const r = await api('retranslate', {token: S.editor.token, source: g.source, group_index: S.editor.groups.indexOf(g),language_override:g.language_override});
    if(S.editor!==editor || !editor.groups.includes(g) || g.source!==source || g.translation!==translation || g.language_override!==language)return;
    remember(); g.translation = r.translation; g.translation_backend = r.backend;
    g.manual=true;for(const key of ['translation_rejected','unchanged_original','ocr_unresolved','unresolved_lines','low_confidence'])delete g[key];
    if (current() === g) displayGroup(); scheduleDraft();
    status('Đã dịch lại ô ' + (S.editor.groups.indexOf(g) + 1) + (r.backend === 'gpu' ? ' bằng GPU.' : ' bằng CPU.'));
  } catch (e) { status(e.message, true); } finally { button.disabled = false; }
}

async function suggest() {
  if (!S.editor || !current()) return;
  capture(); const button = $('suggest'), box = $('suggestions'); button.disabled = true;
  const editor=S.editor,g=current(),source=g.source;
  box.hidden = false; box.textContent = 'Đang nghĩ vài cách dịch khác…';
  try {
    const items = await api('suggest', {token: S.editor.token, source: current().source, group_index: S.group,language_override:current().language_override});
    if(S.editor!==editor || current()!==g || g.source!==source)return;
    box.replaceChildren();
    if (!items.length) box.textContent = 'Chưa có gợi ý khác (cần chế độ GPU).';
    for (const text of items) {
      const b = document.createElement('button'); b.textContent = text;
      b.onclick = () => {
        if(S.editor!==editor || current()!==g || g.source!==source)return;
        remember();g.translation=text;g.manual=true;
        for(const key of ['translation_rejected','unchanged_original','ocr_unresolved','unresolved_lines','low_confidence'])delete g[key];
        displayGroup();scheduleDraft();
      };
      box.append(b);
    }
  } catch (e) { box.textContent = e.message; } finally { button.disabled = false; }
}

function undo() { if (!S.editor || !S.undo.length) return; S.redo.push(clone(S.editor.groups)); S.editor.groups = S.undo.pop(); changed(); }
function redo() { if (!S.editor || !S.redo.length) return; S.undo.push(clone(S.editor.groups)); S.editor.groups = S.redo.pop(); changed(); }

export function editorKey(e) {
  if (!S.editor || $('editor').hidden) return false;
  const typing = ['TEXTAREA', 'INPUT', 'SELECT'].includes(e.target.tagName);
  if (e.key === 'Enter' && e.ctrlKey) { e.preventDefault(); saveEditor(); return true; }
  if (e.key === 'Tab' && !e.altKey) { e.preventDefault(); select(S.group + (e.shiftKey ? -1 : 1)); $('translation').focus({preventScroll: true}); return true; }
  if (e.key === 'Escape') { e.preventDefault(); if (S.drawing) toggleDrawing(false); else closeEditor(); return true; }
  if (typing) return false;
  if ((e.key.toLowerCase() === 'y' && e.ctrlKey) || (e.key.toLowerCase() === 'z' && e.ctrlKey && e.shiftKey)) { e.preventDefault(); redo(); return true; }
  if (e.key.toLowerCase() === 'z' && e.ctrlKey) { e.preventDefault(); undo(); return true; }
  if (e.key === 'Delete') { e.preventDefault(); deleteBubble(); return true; }
  if (e.key.toLowerCase() === 'n' && !e.ctrlKey) { e.preventDefault(); toggleDrawing(); return true; }
  return false;
}

export async function loadFonts() {
  try { S.fonts = await api('fonts'); } catch { S.fonts = []; }
  for (const id of ['fontName', 'defaultFont']) {
    const select = $(id); if (!select) continue;
    select.replaceChildren(...[{file: '', name: id === 'fontName' ? 'Theo cài đặt' : 'Be Vietnam Pro SemiBold (mặc định)'}, ...S.fonts].map(f => { const op = document.createElement('option'); op.value = f.file; op.textContent = f.name; return op; }));
  }
}

export function initEditor() {
  S.redo = [];
  document.addEventListener('td-edit', e => openEditor(e.detail.index, e.detail.point));
  document.addEventListener('td-layout', paintBubbles);
  document.addEventListener('pointerdown', e => { if (S.drawing && S.editor) startDraw(e); }, true);
  $('edit').onclick = () => openEditor();
  $('groupChoice').onchange = () => select(Number($('groupChoice').value));
  $('groupPrev').onclick = () => select(S.group - 1);
  $('groupNext').onclick = () => select(S.group + 1);
  $('regionLanguage').onchange=()=>{if(!current())return;remember();capture();scheduleDraft();status('Đã chọn ngôn ngữ của riêng ô này. Bấm Đọc lại chữ hoặc Dịch lại ô để áp dụng.');};
  $('sourceText').addEventListener('input',()=>{
    const g=current();if(!g)return;remember();if(!g.source_raw)g.source_raw=g.source;
    g.source=$('sourceText').value;g.source_manual=true;g.translation='';$('translation').value='';
    for(const key of ['ocr_unresolved','unresolved_lines','low_confidence','unchanged_original'])delete g[key];scheduleDraft();
  });
  for (const id of STYLE_IDS) {
    const event = ['fontName', 'align', 'stroke', 'keepOriginal','regionBackground'].includes(id) ? 'change' : 'input';
    $(id).addEventListener(event, () => {
      if (!S.editor || !current()) return;
      if (id === 'color') $('color').dataset.touched = '1';
      remember(); capture(); scheduleDraft();
      if(id==='translation' && current().translation.trim()) {
        current().manual=true;for(const key of ['ocr_unresolved','translation_rejected','unchanged_original','unresolved_lines','low_confidence'])delete current()[key];
      }
      if (['x1', 'y1', 'x2', 'y2', 'keepOriginal'].includes(id)) paintBubbles();
    });
  }
  $('undo').onclick = undo;
  $('redo').onclick = redo;
  $('resetEdit').onclick = async () => {
    if (!S.editor) return;
    const editor=S.editor;
    const r = await api('dialogue', {id: S.editor.chapter_id, index: S.editor.index});
    if(S.editor!==editor)return;
    S.editor = {...r, draft: null}; S.group = Math.min(S.group, Math.max(0, r.groups.length - 1)); displayGroup();
  };
  $('editClose').onclick = closeEditor;
  $('saveEdit').onclick = saveEditor;
  $('retranslate').onclick = retranslate;
  $('suggest').onclick = suggest;
  $('rereadSource').onclick = () => report(rereadSource());
  $('addBubble').onclick = () => toggleDrawing();
  $('deleteBubble').onclick = deleteBubble;
  $('mergeBubble').onclick = mergeBubble;
  $('splitBubble').onclick = () => report(splitBubble());
}
