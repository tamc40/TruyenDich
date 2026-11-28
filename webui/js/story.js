import {$, api, report} from './core.js';
let chapter, value, shown=80, affected=[],preview=null;
const labels={auto:'Tên lặp lại',proposal:'Đề xuất',confirmed:'Đã chốt',rejected:'Đã loại'};
export function resetStory(id) {chapter=id;value=null;shown=80;affected=[];preview=null;$('storyImportPreview').hidden=true;$('storyTerms').replaceChildren();$('storyStatus').textContent='Mở bảng để xem bộ từ của truyện.';if($('storyTermsSection').open)report(load());}
async function load() {
  const id=chapter;const result=await api('story_view',{id});if(id!==chapter)return;
  value=result;
  $('storyGlossary').replaceChildren();
  for(const item of [{id:'',name:'Chỉ kho chung'},...result.glossaries]) {const option=document.createElement('option');option.value=item.id;option.textContent=item.name;$('storyGlossary').append(option);}
  $('storyGlossary').value=result.configuration.glossary || '';$('storyDirection').value=result.configuration.reading_direction || 'vertical';
  render();
}
function render() {
  const list=$('storyTerms');list.replaceChildren();if(!value)return;
  $('storyUndo').disabled=!value.history?.length;
  const query=$('storySearch').value.trim().toLocaleLowerCase('vi');
  const terms=value.terms.filter(t=>(t.source_forms.join(' ')+t.preferred_vi).toLocaleLowerCase('vi').includes(query));
  $('storyStatus').textContent=`${terms.length} mục · chỉ dùng cho truyện này. ${affected.length ? `${affected.length} trang phụ thuộc mục vừa sửa.` : ''}`;
  for(const term of terms.slice(0,shown)) {
    const row=document.createElement('div');row.className='storyTerm';
    const name=document.createElement('strong');name.textContent=term.source_forms.join(' / ');
    const state=document.createElement('span');state.className='muted';state.textContent=`${labels[term.status] || term.status} · ${(term.evidence_refs || []).length} nguồn`;
    const target=document.createElement('input');target.value=term.preferred_vi;target.maxLength=200;target.setAttribute('aria-label','Cách viết của '+term.source_forms[0]);
    const evidence=document.createElement('details'),title=document.createElement('summary');title.textContent='Câu nguồn';evidence.append(title);
    for(const ref of (term.evidence_refs || []).slice(-3)){const p=document.createElement('p');p.textContent=ref.source;evidence.append(p);}
    const actions=document.createElement('div');actions.className='dialogActions';
    for(const [status,label] of [['confirmed','Chốt cách viết'],['rejected','Loại đề xuất'],['proposal','Bỏ chốt']]) {
      const button=document.createElement('button');button.textContent=label;
      button.onclick=()=>report((async()=>{button.disabled=true;try{const id=chapter;const result=await api('story_term_update',{id,term_id:term.term_id,target:target.value,status,revision:value.revision});if(id!==chapter)return;value={...value,...result};affected=result.affected || [];render();}finally{button.disabled=false;}})());
      actions.append(button);
    }
    row.append(name,state,target,evidence,actions);list.append(row);
  }
  if(terms.length>shown){const more=document.createElement('button');more.textContent='Xem thêm thuật ngữ';more.onclick=()=>{shown+=80;render();};list.append(more);}
  if(affected.length){const rerun=document.createElement('button');rerun.textContent=`Dịch lại ${affected.length} trang liên quan`;rerun.onclick=()=>report((async()=>{await api('chapter_rerun',{id:chapter,mode:'translate',indices:affected});affected=[];render();$('storyStatus').textContent='Đang dịch lại các trang có thuật ngữ vừa sửa; giữ trang sửa tay và ảnh gốc.';})());list.prepend(rerun);}
  if(!value.terms.length){const p=document.createElement('p');p.className='muted';p.textContent='Chưa có thuật ngữ đủ bằng chứng. Có thể gắn bộ tên riêng đã tạo vào truyện.';list.append(p);}
}
export function initStory() {
  $('storyTermsSection').ontoggle=()=>{if($('storyTermsSection').open && chapter)report(load());};
  $('storySearch').oninput=()=>{shown=80;render();};
  $('storyBind').onclick=()=>report((async()=>{const id=chapter;const result=await api('story_bind',{id,glossary:$('storyGlossary').value,direction:$('storyDirection').value});if(id!==chapter)return;value=result;render();$('storyStatus').textContent='Đã gắn bộ từ và hướng đọc vào truyện. Chương tiếp theo cùng nguồn dùng thiết lập này.';})());
  $('storyImport').onclick=()=>report((async()=>{const id=chapter;const result=await api('story_import_preview',{id});if(!result || id!==chapter)return;preview=result;
    $('storyImportStatus').textContent=`${result.count} mục mới sẽ nhập ở trạng thái đề xuất; ${result.skipped} mục giữ nguyên hoặc xung đột. Chỉ dùng khi bạn chốt cách dịch.`;
    $('storyImportRows').textContent=[...result.terms.slice(0,80).map(t=>`${t.source_forms.join(' / ')} → ${t.preferred_vi}`),...result.conflicts.slice(0,20).map(t=>`Giữ bản cũ: ${t.source} (${t.existing.join(' / ')})`)].join('\n');
    $('storyImportConfirm').disabled=!result.count;$('storyImportPreview').hidden=false;})());
  $('storyImportConfirm').onclick=()=>report((async()=>{if(!preview)return;const id=chapter;const result=await api('story_import_apply',{id,token:preview.token});if(id!==chapter)return;value=result;preview=null;$('storyImportPreview').hidden=true;render();})());
  $('storyImportCancel').onclick=()=>{preview=null;$('storyImportPreview').hidden=true;};
  $('storyExport').onclick=()=>report((async()=>{const result=await api('story_export',{id:chapter});if(result)$('storyStatus').textContent=`Đã xuất ${result.count} mục từ; không kèm ảnh hoặc câu nguồn riêng tư.`;})());
  $('storyUndo').onclick=()=>report((async()=>{const last=value?.history?.at(-1);if(!last)return;const id=chapter;const result=await api('story_rollback',{id,history_id:last.id,revision:value.revision});if(id!==chapter)return;value={...value,...result};affected=result.affected || [];render();$('storyStatus').textContent='Đã hoàn tác bộ từ. Ảnh đã lưu giữ nguyên; có thể dịch lại trang liên quan.';})());
}
