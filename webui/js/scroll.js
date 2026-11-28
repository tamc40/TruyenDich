// Persistent controls remain reachable when the reading toolbar hides.
import {$, S, savePrefs, toast} from './core.js';
import {reader, currentPageIndex, paged} from './view.js';
let frame=0, previous=0, chapter=null, position=0;
export function stopScroll() {
  cancelAnimationFrame(frame);frame=0;S.autoScrolling=false;
  $('autoScroll').setAttribute('aria-pressed','false');
  $('autoScroll').querySelector('.scrollSymbol').textContent='▶';
  $('autoScroll').title='Tự cuộn (A)';
}
export function initScroll(setMode) {
  const speed=$('scrollSpeed');
  speed.value=String([35,70,120,200].includes(Number(S.prefs.scrollSpeed))?S.prefs.scrollSpeed:70);
  speed.onchange=()=>{S.prefs.scrollSpeed=Number(speed.value);savePrefs();};
  function animate(time) {
    if (!S.autoScrolling)return;
    if (S.chapter?.id!==chapter || document.hidden || document.querySelector('dialog[open]')) {stopScroll();return;}
    const page=S.chapter.pages[currentPageIndex()];
    if (!page?.source_key && !page?.translated_key) {stopScroll();toast('Trang này đang tải. Bấm tự cuộn khi ảnh đã hiện.');return;}
    position=Math.max(position,reader.scrollTop)+Math.min(50,time-previous)*Number(speed.value)/1000;previous=time;
    reader.scrollTo({top:position,behavior:'instant'});
    if (reader.scrollTop+reader.clientHeight>=reader.scrollHeight-2) {stopScroll();return;}
    frame=requestAnimationFrame(animate);
  }
  $('autoScroll').onclick=()=>{
    if (S.autoScrolling) {stopScroll();return;}
    if (!S.chapter)return;
    if (paged())setMode('scroll');
    chapter=S.chapter.id;position=reader.scrollTop;previous=performance.now();S.autoScrolling=true;
    $('autoScroll').setAttribute('aria-pressed','true');$('autoScroll').querySelector('.scrollSymbol').textContent='Ⅱ';
    $('autoScroll').title='Dừng tự cuộn (A / Esc)';frame=requestAnimationFrame(animate);
  };
  $('scrollDown').onclick=()=>{stopScroll();if(paged())setMode('scroll');reader.scrollBy({top:reader.clientHeight*.85,behavior:'smooth'});};
  reader.addEventListener('wheel',stopScroll,{passive:true});
  reader.addEventListener('pointerdown',stopScroll,{passive:true});
  document.addEventListener('td-chapter',()=>{stopScroll();$('scrollDock').hidden=!S.chapter;});
  document.addEventListener('visibilitychange',()=>{if(document.hidden)stopScroll();});
  document.addEventListener('keydown',e=>{
    if (document.querySelector('dialog[open]')||['INPUT','TEXTAREA','SELECT'].includes(e.target.tagName)||e.target.isContentEditable)return;
    if(e.key.toLowerCase()==='a'&&!e.ctrlKey&&!e.altKey&&!e.metaKey){e.preventDefault();$('autoScroll').click();}
    else if(['Escape','ArrowDown','ArrowUp','PageDown','PageUp','Home','End',' ','m','M'].includes(e.key))stopScroll();
  });
}
