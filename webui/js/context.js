import {$, S, api, report, status, openDialog} from './core.js';
import {currentPageIndex} from './view.js';
import {resetStory,initStory} from './story.js';
let chapter, page, group = 0, value, changedRoles = new Map(), currentRole = null;
let affected = [];
function markDirty() {
  $('contextRerun').disabled = true; $('contextRerunAll').disabled = true; affected = [];
  $('contextStatus').textContent = 'Có thay đổi chưa lưu. Bấm Lưu ngữ cảnh trước khi dịch lại.';
}
const choices = ['', 'tôi', 'bạn', 'mình', 'cậu', 'anh', 'chị', 'em', 'con', 'bố', 'mẹ', 'cháu', 'ông', 'bà', 'thầy', 'cô', 'sếp'];
function option(select, id, text) { const el = document.createElement('option'); el.value = id; el.textContent = text; select.append(el); }
function textLine(box, label, text) { const p = document.createElement('p'); p.className = 'contextLine'; const strong = document.createElement('strong'); strong.textContent = label; p.append(strong, document.createTextNode(text)); box.append(p); }
function captureRole() {
  if (!currentRole) return;
  changedRoles.set(currentRole, {group_id: currentRole, page_index: page, speaker: $('contextSpeaker').value, listener: $('contextListener').value,
    speaker_id:$('contextSpeakerName').value,listener_id:$('contextListenerName').value,relation_scope:$('contextRelationScope').value,
    scene_id:value?.groups?.[group]?.scene_id || ''});
}
async function loadGroup() {
  const id = chapter, index = page, selected = group;
  const result = await api('context_view', {id, index, group_index: selected});
  if (id !== chapter || index !== page || selected !== group || !$('contextDialog').open) return;
  if (!value) {
    value = result.settings;
    value.groups=result.groups;
    $('contextMode').value = value.mode; $('contextNote').value = value.note; $('contextOrder').value = value.chapter_order;
    $('contextProfile').replaceChildren(); option($('contextProfile'), '', 'Chỉ chương này');
    for (const profile of result.profiles) option($('contextProfile'), profile.id, profile.name);
    $('contextProfile').value = value.profile_id;
    $('contextGroup').replaceChildren(); for (const item of result.groups) option($('contextGroup'), item.id, `${item.id + 1}. ${item.source.slice(0, 60)}`);
  }
  $('contextGroup').value = group; currentRole = result.groups[group]?.group_id;
  const role = changedRoles.get(currentRole) || value.roles.find(r => r.group_id === currentRole) || {};
  $('contextSpeaker').value = role.speaker || ''; $('contextListener').value = role.listener || '';
  $('contextSpeakerName').value=role.speaker_id || '';$('contextListenerName').value=role.listener_id || '';$('contextRelationScope').value=role.relation_scope || 'region';
  $('contextStatus').textContent = result.stale ? 'Thông tin đã thay đổi từ lần dịch trước. Có thể dịch lại để áp dụng.' : result.mode === 'auto' ? 'Đã chọn ngữ cảnh nguồn cho GPU. CPU vẫn dịch cơ bản; xưng hô có thể cần sửa.' : 'Chế độ gọn đang dùng. Có thể bật hội thoại cho chương này để thử.';
  $('contextReferences').replaceChildren();
  for (const source of result.before) textLine($('contextReferences'), 'Trước: ', source);
  for (const source of result.after) textLine($('contextReferences'), 'Sau: ', source);
  for (const source of result.memory) textLine($('contextReferences'), 'Nguồn đã lưu: ', source.text);
  if (!result.before.length && !result.after.length && !result.memory.length) textLine($('contextReferences'), '', 'Chưa có lời thoại nguồn phù hợp.');
  $('contextApplied').replaceChildren();
  if (result.applied) {
    textLine($('contextApplied'), '', result.applied.fallback ? 'Lượt có ngữ cảnh không hợp lệ; ô này dùng lần thử gọn.' : 'Bối cảnh thực gửi cho mô hình:');
    textLine($('contextApplied'), '', result.applied.text);
  } else textLine($('contextApplied'), '', 'Ô này chưa lưu thông tin ngữ cảnh từ bản mới.');
}
export async function openContext() {
  if (!S.chapter) { status('Mở chương đã lưu để xem ngữ cảnh.', true); return; }
  chapter = S.chapter.id; page = S.editor ? S.editor.index : currentPageIndex(); group = S.editor ? S.group : 0;
  resetStory(chapter);
  value = null; changedRoles.clear(); currentRole = null;
  $('contextReferences').replaceChildren(); $('contextStatus').textContent = 'Đang đọc nguồn đã lưu…'; $('contextRerun').disabled = true; $('contextRerunAll').disabled = true; affected=[];
  $('menu').hidden = true; openDialog($('contextDialog')); await loadGroup();
}
export function initContext() {
  initStory();
  $('editContext').onclick = () => report(openContext());
  $('contextMenu').onclick = () => report(openContext());
  const refresh = () => report(api('settings_load').then(result => { $('contextGlobal').value = result.context_mode || 'off'; }));
  if (window.pywebview?.api?.command) refresh(); else window.addEventListener('pywebviewready', refresh, {once: true});
  $('contextGlobal').onchange = () => report(api('context_global', {mode: $('contextGlobal').value}).then(() => status('Đã chọn ngữ cảnh cho chương mới. CPU vẫn dùng bộ dịch cơ bản.')));
  $('contextClose').onclick = () => $('contextDialog').close();
  $('contextGroup').onchange = () => { captureRole(); group = Number($('contextGroup').value); report(loadGroup()); };
  for (const id of ['contextSpeaker', 'contextListener']) $(id).onchange = () => { captureRole(); markDirty(); };
  for(const id of ['contextSpeakerName','contextListenerName','contextRelationScope']) $(id).onchange=()=>{captureRole();markDirty();};
  for (const id of ['contextMode', 'contextProfile']) $(id).onchange = markDirty;
  for (const id of ['contextNote', 'contextOrder']) $(id).oninput = markDirty;
  $('contextScene').onclick = () => { if (value) { value.scene_start = page; markDirty(); $('contextStatus').textContent = `Cảnh mới bắt đầu từ trang ${page + 1}. Bấm Lưu để áp dụng.`; } };
  $('contextResetScene').onclick = () => { if (value) { value.scene_start = 0; markDirty(); $('contextStatus').textContent = 'Đã bỏ ranh giới cảnh riêng. Bấm Lưu để áp dụng; ghi chú xác nhận và ảnh được giữ.'; } };
  $('contextEditProfile').onclick = () => report((async () => {
    const profile_id=$('contextProfile').value; if (!profile_id) return status('Chọn một hồ sơ truyện trước.',true);
    const profile=await api('context_profile_get',{id:chapter,profile_id});
    const note=prompt(`Ghi chú dùng chung cho hồ sơ “${profile.name}”:`,profile.note || '');if(note===null)return;
    await api('context_profile_update',{id:chapter,profile_id,note,revision:profile.revision});
    markDirty();
    $('contextStatus').textContent='Đã sửa ghi chú dùng chung. Các chương liên kết sẽ dùng ghi chú mới khi dịch lại.';
  })());
  $('contextNewProfile').onclick = () => report((async () => {
    const name = prompt('Tên hồ sơ truyện:'); if (!name?.trim()) return;
    const note = prompt('Bối cảnh đã xác nhận dùng chung (có thể để trống):', '') ?? '';
    const result = await api('context_profile_create', {id: chapter, name: name.trim(), note});
    option($('contextProfile'), result.id, name.trim()); $('contextProfile').value = result.id;
    markDirty();
  })());
  $('contextSave').onclick = () => report((async () => {
    if (!value) return;
    captureRole(); $('contextSave').disabled = true;
    try {
      const roles = new Map(value.roles.map(r => [r.group_id, r])); for (const [id, role] of changedRoles) roles.set(id, role);
      const result = await api('context_save', {id: chapter, value: {...value, expected_revision: value.revision, mode: $('contextMode').value, note: $('contextNote').value,
        profile_id: $('contextProfile').value, chapter_order: Number($('contextOrder').value), roles: [...roles.values()]}});
      value = {...result.settings,groups:value.groups}; changedRoles.clear(); affected=result.affected; $('contextRerun').disabled = !affected.includes(page); $('contextRerunAll').disabled = !affected.length;
      $('contextStatus').textContent = `Đã lưu. ${result.affected.length} trang tự động có thể dịch lại; trang sửa tay/ảnh gốc được giữ.`;
    } finally { $('contextSave').disabled = false; }
  })());
  $('contextRerun').onclick = () => report((async () => {
    await api('chapter_rerun', {id: chapter, mode: 'translate', indices: [page]});
    $('contextDialog').close(); status('Đang dịch lại trang đã chọn với ngữ cảnh mới.');
  })());
  $('contextRerunAll').onclick = () => report((async () => {
    await api('chapter_rerun', {id: chapter, mode: 'translate', indices: affected});
    $('contextDialog').close(); status(`Đang dịch lại ${affected.length} trang tự động với ngữ cảnh mới.`);
  })());
  for (const id of ['contextSpeaker', 'contextListener']) for (const value of choices) option($(id), value, value || 'Chưa xác định');
}
