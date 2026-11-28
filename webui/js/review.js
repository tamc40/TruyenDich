// Chapter review: every dialogue of the chapter in one list (source ↔ translation),
// with filters, inline editing, batch save and re-run of translation / rendering.
import {$, S, api, status, toast, report, openDialog} from './core.js';
import {restore} from './view.js';

let rows = [], edits = new Map(), running = false;
let offset=0;const PAGE_SIZE=80;
let chapter=null,saving=false,revisions=new Map();

function flagged(g) { return g.layout_conflict || g.overflow || g.low_confidence || g.ocr_unresolved || g.unchanged_original || g.translation_rejected; }

function visibleRows() {
  const filter = $('reviewFilter').value, query = $('reviewSearch').value.trim().toLocaleLowerCase('vi');
  return rows.filter(r => {
    const g = r.group, key = r.page + ':' + r.index;
    if (filter === 'issue' && !flagged(g)) return false;
    if (filter === 'overflow' && !g.overflow) return false;
    if (filter === 'low' && !g.low_confidence) return false;
    if (filter === 'cpu' && !g.cpu) return false;
    if (filter === 'changed' && !edits.has(key)) return false;
    if (query && !(g.source + '\n' + (edits.get(key) ?? g.translation)).toLocaleLowerCase('vi').includes(query)) return false;
    return true;
  });
}

function updateSave() {
  $('reviewSave').disabled = running || !edits.size;
  $('reviewSave').textContent = edits.size ? `Lưu thay đổi (${edits.size} ô)` : 'Lưu thay đổi';
}

function render() {
  const list = $('reviewList'), shown = visibleRows();
  list.replaceChildren();
  $('reviewCount').textContent = `${shown.length} / ${rows.length} ô`;
  offset=Math.min(offset,Math.max(0,Math.floor((shown.length-1)/PAGE_SIZE)*PAGE_SIZE));
  $('reviewRange').textContent=shown.length ? `${offset+1}–${Math.min(shown.length,offset+PAGE_SIZE)}` : '0';
  $('reviewPrev').disabled=offset===0;$('reviewNext').disabled=offset+PAGE_SIZE>=shown.length;
  if (!rows.length) { const p = document.createElement('p'); p.className = 'muted'; p.textContent = 'Chương chưa có trang nào dịch xong.'; list.append(p); return; }
  // Pagination bounds the DOM while keeping edits for every page in the Map.
  for (const r of shown.slice(offset,offset+PAGE_SIZE)) {
    const key = r.page + ':' + r.index, g = r.group;
    const row = document.createElement('div'); row.className = 'reviewRow' + (edits.has(key) ? ' changed' : '');
    const where = document.createElement('button'); where.className = 'where'; where.title = 'Mở ô này trên ảnh';
    where.textContent = `Tr.${r.page + 1} · ô ${r.index + 1}`;
    where.onclick = () => jump(r);
    const flags = document.createElement('span'); flags.className = 'flags';
    flags.textContent = [g.layout_conflict ? 'vùng chữ chồng nhau' : '', g.overflow ? 'tràn chữ' : '', g.pending_reason || (g.low_confidence ? 'đọc chưa chắc' : ''), g.cpu ? 'CPU' : '', g.keep_original || g.unchanged_original ? 'giữ gốc' : ''].filter(Boolean).join(' · ');
    const head = document.createElement('div'); head.className = 'head'; head.append(where, flags);
    const source = document.createElement('div'); source.className = 'source'; source.textContent = g.source;
    const text = document.createElement('textarea'); text.rows = 2; text.value = edits.get(key) ?? g.translation; text.spellcheck = false;
    text.oninput = () => {
      if (text.value === g.translation) edits.delete(key); else edits.set(key, text.value);
      row.classList.toggle('changed', edits.has(key)); updateSave();
    };
    row.append(head, source, text); list.append(row);
  }
}

function jump(r) {
  if (edits.size && !confirm('Có bản sửa chưa lưu trong danh sách. Vẫn mở ô này? (bản sửa trong danh sách vẫn được giữ)')) return;
  $('review').close();
  restore({index: r.page, fraction: 0});
  document.dispatchEvent(new CustomEvent('td-edit', {detail: {index: r.page, point: {group: r.index}}}));
}

export async function openReview() {
  if (!S.chapter) return status('Hãy mở một chương trước.', true);
  const id=S.chapter.id;const data = await api('chapter_dialogues', {id});
  if(id!==S.chapter?.id)return;
  if(chapter!==id){edits=new Map();revisions=new Map();chapter=id;}
  for(const p of data.pages)if(![...edits.keys()].some(k=>k.startsWith(p.index+':')))revisions.set(p.index,p.revision);
  rows = data.pages.flatMap(p => p.groups.map((group, index) => ({page: p.index, index, group})));
  offset=0;
  $('reviewTitle').textContent = 'Soát lỗi · ' + data.title;
  const issues = rows.filter(r => flagged(r.group)).length;
  $('reviewFilter').value = issues ? 'issue' : 'all';
  render(); updateSave(); openDialog($('review'));
  if (issues) toast(`${issues} ô cần xem lại (chồng vùng, tràn chữ, OCR hoặc bản dịch chưa đạt).`, 'info', 3500);
}

function setRunning(value) {
  running = value;
  for (const id of ['reviewFresh', 'reviewRetranslate', 'reviewRender']) $(id).disabled = value;
  $('reviewCancel').hidden = !value; updateSave();
}

async function save() {
  const byPage = new Map();
  for (const [key, text] of edits) { const [page, index] = key.split(':').map(Number); if (!byPage.has(page)) byPage.set(page, {}); byPage.get(page)[index] = text; }
  await api('chapter_save', {id: chapter, edits: [...byPage].map(([index, translations]) => ({index, translations,revision:revisions.get(index)}))});
  saving=true;
  setRunning(true); status('Đang lưu các bản sửa vào ảnh…');
}

async function rerun(mode) {
  const text = mode === 'translate'
    ? 'Dịch lại các trang tự động với từ điển tên và phong cách hiện tại?\nGiữ trang sửa tay và trang chọn ảnh gốc. Thao tác này dùng chữ OCR đã lưu; để đọc lại chữ, chọn Đọc lại OCR và dịch.'
    : 'Xoá chữ và xếp chữ lại toàn bộ chương (giữ nguyên bản dịch)?';
  if (!confirm(text)) return;
  await api('chapter_rerun', {id: S.chapter.id, mode});
  setRunning(true); status(mode === 'translate' ? 'Đang dịch lại cả chương…' : 'Đang dựng lại ảnh cả chương…');
}

export function chapterTaskEvent(e) {
  if (e.chapter_id !== S.chapter?.id && !e.done) return;
  status(e.message, e.error);
  if (e.done) {
    if(saving && e.chapter_id===chapter){if(!e.error)edits.clear();saving=false;}
    setRunning(false);
    if (!e.error) toast(e.message, 'info', 3500);
    if ($('review').open) report(openReview());
  }
}

export function initReview() {
  $('reviewBtn').onclick = () => { $('menu').hidden = true; report(openReview()); };
  $('reviewClose').onclick = () => { if (!edits.size || confirm('Bỏ các bản sửa chưa lưu?')) {edits.clear();$('review').close();} };
  $('reviewFilter').onchange = ()=>{offset=0;render();};
  $('reviewPrev').onclick=()=>{offset=Math.max(0,offset-PAGE_SIZE);render();$('reviewList').scrollTop=0;};
  $('reviewNext').onclick=()=>{offset+=PAGE_SIZE;render();$('reviewList').scrollTop=0;};
  let timer = 0; $('reviewSearch').oninput = () => { clearTimeout(timer); timer = setTimeout(()=>{offset=0;render();}, 200); };
  $('reviewSave').onclick = () => report(save());
  $('reviewRetranslate').onclick = () => report(rerun('translate'));
  $('reviewFresh').onclick = () => report((async () => {
    const button = $('reviewFresh'); button.disabled = true;
    try {
      await api('chapter_retranslate_copy', {id: S.chapter.id});
      $('review').close();
      status('Đang đọc lại chữ và dịch thành chương mới; chương đã lưu được giữ nguyên.');
    } finally { button.disabled = false; }
  })());
  $('reviewRender').onclick = () => report(rerun('render'));
  $('reviewCancel').onclick = () => report(api('chapter_cancel'));
}
