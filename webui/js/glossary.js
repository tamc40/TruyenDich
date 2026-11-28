// Glossaries: one common glossary for every comic plus named series glossaries.
// The chosen series glossary is applied together with the common one (series wins).
import {$, api, status, toast, report, openDialog} from './core.js';

let current = '', dirty = false, info = {active: '', common: 0, sets: []};

function parse(text) {
  const terms = {};
  for (const line of text.split('\n')) {
    const i = line.indexOf('=');
    if (i > 0 && line.slice(0, i).trim()) terms[line.slice(0, i).trim()] = line.slice(i + 1).trim();
  }
  return terms;
}
const format = terms => Object.entries(terms).map(([a, b]) => a + ' = ' + b).join('\n');
const discard = () => !dirty || confirm('Bỏ các thay đổi chưa lưu trong từ điển này?');

async function refresh(select = null) {
  info = await api('glossary_list');
  const desired = select === null ? info.active : select;
  const box = $('termSet'); box.replaceChildren();
  const add = (value, text) => { const o = document.createElement('option'); o.value = value; o.textContent = text; box.append(o); };
  add('', `Từ điển chung · mọi truyện (${info.common} dòng)`);
  for (const s of info.sets) add(s.id, `${s.name} (${s.count} dòng)${s.id === info.active ? ' · đang dùng' : ''}`);
  current = desired === '' || info.sets.some(s => s.id === desired) ? desired : '';
  box.value = current;
  await load();
}

async function load() {
  $('termText').value = format(await api('glossary_get', {id: current}));
  $('termCharBox').hidden = !current;
  $('termCharacters').value = current ? (await api('glossary_characters', {id: current})).join('\n') : '';
  $('termContext').value = current ? await api('glossary_context', {id: current}) : '';
  dirty = false;
  $('termDelete').disabled = !current;
  $('termActive').disabled = !current;
  $('termActive').checked = !!current && info.active === current;
  const active = info.sets.find(s => s.id === info.active);
  $('termHint').textContent = active ? `Khi dịch: từ điển chung + bộ “${active.name}”.` : 'Khi dịch: chỉ dùng từ điển chung (chưa chọn bộ riêng).';
}

const fileName = () => ($('termSet').selectedOptions[0]?.textContent || 'tu-dien').replace(/\s*\(.*$/, '').replace(/[<>:"/\\|?*·]+/g, ' ').trim() || 'tu-dien';

export async function openGlossary() {
  $('menu').hidden = true;
  try { await refresh(); openDialog($('terms')); } catch (e) { status(e.message, true); }
}

export function initGlossary() {
  $('glossary').onclick = openGlossary;
  $('closeTerms').onclick = () => { if (discard()) $('terms').close(); };
  $('termText').oninput = () => { dirty = true; };
  $('termCharacters').oninput = () => { dirty = true; };
  $('termContext').oninput = () => { dirty = true; };
  $('termSet').onchange = () => {
    if (!discard()) { $('termSet').value = current; return; }
    current = $('termSet').value; report(load());
  };
  $('termNew').onclick = async () => {
    if (!discard()) return;
    const name = prompt('Tên bộ từ điển mới (ví dụ tên truyện):');
    if (!name?.trim()) return;
    try {
      const r = await api('glossary_put', {id: null, name: name.trim(), terms: {}});
      await api('glossary_use', {id: r.id}); await refresh(r.id);
      toast(`Đã tạo bộ “${name.trim()}” và chọn dùng khi dịch.`, 'info', 3000);
      $('termText').focus();
    } catch (e) { status(e.message, true); }
  };
  $('termDelete').onclick = async () => {
    if (!current || !confirm('Xoá hẳn bộ từ điển này?')) return;
    try { await api('glossary_delete', {id: current}); dirty = false; await refresh(''); toast('Đã xoá bộ từ điển.'); } catch (e) { status(e.message, true); }
  };
  $('termActive').onchange = async () => {
    try {
      await api('glossary_use', {id: $('termActive').checked ? current : ''});
      const keep = $('termText').value, keepChars = $('termCharacters').value, keepContext = $('termContext').value, wasDirty = dirty;
      await refresh(current);
      if (wasDirty) { $('termText').value = keep; $('termCharacters').value = keepChars; $('termContext').value = keepContext; dirty = true; }
      toast($('termActive').checked ? 'Trang dịch mới sẽ dùng bộ này cùng từ điển chung.' : 'Đã thôi dùng bộ riêng; chỉ còn từ điển chung.', 'info', 3000);
    } catch (e) { status(e.message, true); }
  };
  $('termImport').onclick = async () => {
    try {
      const terms = await api('glossary_import');
      if (!terms) return;
      $('termText').value = format({...parse($('termText').value), ...terms}); dirty = true;
      toast(`Đã thêm ${Object.keys(terms).length} dòng từ CSV; bấm “Lưu từ điển” để giữ.`, 'info', 3500);
    } catch (e) { status(e.message, true); }
  };
  $('termExport').onclick = async () => {
    if (dirty) { toast('Hãy bấm “Lưu từ điển” trước khi xuất.', 'info', 2500); return; }
    try { const r = await api('glossary_export', {id: current, filename: fileName()}); if (r) toast(`Đã xuất ${r.count} dòng ra CSV.`, 'info', 2500); }
    catch (e) { status(e.message, true); }
  };
  $('saveTerms').onclick = async () => {
    try {
      const body = {id: current, terms: parse($('termText').value)};
      if (current) { body.characters = $('termCharacters').value.split('\n').map(s => s.trim()).filter(Boolean); body.context = $('termContext').value.trim(); }
      const r = await api('glossary_put', body);
      dirty = false; await refresh(current);
      toast(`Đã lưu ${r.count} dòng${body.characters?.length ? ` + ${body.characters.length} nhân vật` : ''}; áp dụng cho trang dịch mới.`, 'info', 2500);
    } catch (e) { status(e.message, true); }
  };
}
