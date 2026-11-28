// Virtualised continuous reader: only strips near the viewport are attached.
import {$, S, api, LANGUAGES, report, status} from './core.js';

export const reader = $('reader'), pages = $('pages');
const TILE = 800;
const thumbnails = new IntersectionObserver(entries => {
  for (const entry of entries) {
    const img = entry.target;
    if (entry.isIntersecting && img.dataset.url) loadImage(img, img.dataset.url, 3);
    else if (img._job && img.dataset.ready !== '1') {
      img._abort?.abort(); img._url = ''; img._job = null;
    }
  }
  pump();
}, {root: $('pageList'), rootMargin: '140px'});

export function label() { return S.prefs.gapless ? 0 : 28; }
function gap() { return S.prefs.gapless ? 0 : 12; }

export function lower(value) {
  let lo = 0, hi = S.starts.length;
  while (lo < hi) { const m = (lo + hi) >> 1; if (S.starts[m] <= value) lo = m + 1; else hi = m; }
  return Math.max(0, lo - 1);
}
export function anchor() {
  if (!S.chapter || !S.nodes.length) return {index: 0, fraction: 0};
  const index = lower(reader.scrollTop), L = label();
  return {index, fraction: Math.max(0, Math.min(1, (reader.scrollTop - S.starts[index] - L) / Math.max(1, S.heights[index] - L)))};
}
// Keep the top-edge anchor for restoring the exact scroll position. Actions
// and the page indicator refer to the image occupying most of the viewport.
export function currentPageIndex() {
  if (!S.chapter || !S.nodes.length) return 0;
  const top = reader.scrollTop, bottom = top + reader.clientHeight, L = label();
  const first = lower(top);
  if (paged() && S.rows) return S.rows[S.rowOf[first]][0];
  let selected = first, maximum = 0;
  for (let i = first; i < S.nodes.length && S.starts[i] < bottom; i++) {
    const overlap = Math.max(0, Math.min(bottom, S.starts[i] + S.heights[i]) - Math.max(top, S.starts[i] + L));
    if (overlap > maximum) { maximum = overlap; selected = i; }
  }
  return selected;
}
export function restore(a) {
  if (!S.chapter || !S.nodes.length) return;
  const i = Math.max(0, Math.min(S.nodes.length - 1, Number(a.index) || 0)), L = label();
  reader.scrollTop = S.starts[i] + L + (Number(a.fraction) || 0) * (S.heights[i] - L);
  S.lastAnchor = anchor(); schedule();
}

export function pageState(p) {
  const completion=p.completion || p.translation_engine?.completion;
  if (p.state === 'done') return p.warning || (completion && !completion.complete) ? 'warn' : 'done';
  if (p.state === 'error') return 'error';
  if (p.state === 'source') return 'running';
  return 'pending';
}
export function pageText(p) {
  const c=p.completion || p.translation_engine?.completion;
  let t = p.state === 'done' ? (c ? (c.detected ? `Đã dịch ${c.translated}/${c.detected} ô` + (c.kept ? ` · ${c.kept} ô giữ gốc` : '') + (c.pending ? ` · ${c.pending} ô cần đọc lại` : '') : c.no_text_confirmed ? 'Không có chữ được phát hiện' : 'Chưa xác nhận vùng chữ')
    : p.translation_engine?.ocr_blocked_groups ? `Đã xử lý · ${p.dialogues || 0} ô · ${p.translation_engine.ocr_blocked_groups} ô chưa dịch`
    : p.translation_engine?.unread_text_regions ? `Còn ${p.translation_engine.unread_text_regions} vùng chữ chưa đọc` : p.dialogues === 0 ? 'Không thấy lời thoại' : `Đã xử lý · ${p.dialogues || 0} ô`)
    : p.state === 'error' ? 'Lỗi · bấm Thử lại' : p.source ? 'Ảnh gốc · chờ dịch' : 'Đang chờ tải';
  const engine = p.translation_engine;
  if (p.state === 'done' && engine?.backend) t += ' · ' + (engine.backend === 'gpu' ? (engine.cpu_fallback_groups ? 'GPU+CPU' : 'GPU') : engine.fallback_reason ? 'CPU dự phòng' : 'CPU');
  if (p.ocr_outdated) t += ' · OCR cũ';
  else if (p.translation_outdated) t += ' · Bản dịch cũ';
  return p.use_original ? 'Giữ ảnh gốc · ' + t : t;
}
function pageLabel(p, i) { return `Trang ${i + 1} · ${pageText(p)}`; }
function pageTiming(p) {
  const e = p.translation_engine || {}, format = value => Number.isFinite(value) ? Number(value).toFixed(1) + 's' : '';
  const pairs = [['Nhận diện', e.detect_seconds], ['OCR', e.ocr_seconds], ['Dịch', e.translation_seconds], ['Dựng ảnh', e.render_seconds]];
  return pairs.filter(([, value]) => Number.isFinite(value)).map(([name, value]) => name + ' ' + format(value));
}
function variant(p) { return !(S.original || S.peek || p.use_original) && p.state === 'done' && p.translated_key ? p.translated_key : p.source_key; }

function thumbFor(i) {
  const p = S.chapter.pages[i], b = document.createElement('div');
  b.className = 'thumb'; b.setAttribute('role', 'listitem');
  const jump = document.createElement('button'); jump.className = 'thumbJump';
  const img = document.createElement('img'); img.className = 'mini'; img.alt = ''; img.loading = 'lazy'; img.decoding = 'async'; img.fetchPriority = 'low';
  const meta = document.createElement('div'); meta.className = 'meta';
  const title = document.createElement('b'), info = document.createElement('span'), timing = document.createElement('span');
  timing.className = 'timing';
  const keep = document.createElement('button'); keep.className = 'thumbKeep'; keep.type = 'button';
  meta.append(title, info, timing); jump.append(img, meta); b.append(jump, keep);
  jump.onclick = () => { restore({index: i, fraction: 0}); reader.focus(); };
  keep.onclick = async () => {
    const chapterId = S.chapter?.id, page = S.chapter?.pages[i];
    if (!chapterId || !page || keep.disabled) return;
    keep.disabled = true;
    try {
      const updated = await api('page_original', {id: chapterId, index: i, use_original: !page.use_original});
      patchPage({chapter_id: chapterId, index: i, page: updated});
    } catch (error) { status(error.message, true); }
    finally { if (keep.isConnected) keep.disabled = !S.chapter?.pages[i]?.source_key && !S.chapter?.pages[i]?.use_original; }
  };
  paintThumb(b, p, i);
  return b;
}
function paintThumb(b, p, i) {
  const [jump, keep] = b.children, [img, meta] = jump.children, state = pageState(p);
  b.dataset.state = state;
  meta.children[0].innerHTML = '';
  const dot = document.createElement('span'); dot.className = 'dot ' + state;
  meta.children[0].append(dot, document.createTextNode('Trang ' + (i + 1)));
  meta.children[1].textContent = pageText(p);
  const timings = pageTiming(p);
  meta.children[2].textContent = timings.length ? '⏱ ' + timings.join(' · ') : '';
  meta.children[2].hidden = !timings.length;
  jump.title = [p.error || p.warning, timings.join(' · '), p.translation_engine?.model, p.translation_engine?.fallback_reason, p.ocr_outdated || p.translation_outdated ? 'Bấm “Dịch lại trang” trên thanh đọc để đọc lại ảnh gốc và dịch bằng bản mới. Trang có sửa tay cần tạo bản mới trong Soát lỗi.' : ''].filter(Boolean).join('\n');
  keep.textContent = p.use_original ? 'Gốc ✓' : 'Gốc';
  keep.classList.toggle('kept', !!p.use_original);
  keep.setAttribute('aria-pressed', String(!!p.use_original));
  keep.setAttribute('aria-label', `${p.use_original ? 'Dùng bản dịch' : 'Giữ ảnh gốc'} cho trang ${i + 1} khi đọc và xuất`);
  keep.title = p.use_original ? 'Đang dùng ảnh gốc; bấm để dùng lại bản dịch' : 'Giữ ảnh gốc khi đọc và xuất chương';
  keep.disabled = !p.source_key && !p.use_original;
  const key = p.use_original ? p.source_key : p.state === 'done' && p.translated_key ? p.translated_key : p.source_key;
  const url = key ? S.base + 'image/' + key + '/-1' : '';
  if (img.dataset.url !== url) {
    img._abort?.abort(); img._url = ''; delete img.dataset.ready;
    img.dataset.url = url; thumbnails.unobserve(img);
    if (url) thumbnails.observe(img); else img.removeAttribute('src');
  }
}
function listPage(i) { const b = $('pageList').children[i]; if (b) paintThumb(b, S.chapter.pages[i], i); }
function progressLine() {
  if (!S.chapter) return;
  const done = S.chapter.pages.filter(p => p.state === 'done').length;
  const complete=S.chapter.pages.filter(p => p.state === 'done' && (p.completion || p.translation_engine?.completion)?.complete).length;
  $('chapterProgress').firstElementChild.style.width = (100 * done / Math.max(1, S.chapter.pages.length)) + '%';
  $('chapterProgress').title = `${done}/${S.chapter.pages.length} trang đã xử lý · ${complete} trang đã xác nhận hoàn tất các vùng phát hiện`;
  issueFilter();
}
// "Chỉ trang cần xem": count error / warning pages; the filter switches itself off when none are left.
export function issueFilter() {
  const issues = S.chapter ? S.chapter.pages.filter(p => ['error', 'warn'].includes(pageState(p))).length : 0;
  if (!issues) $('issueFilter').checked = false;
  $('issueCount').textContent = issues;
  $('issueFilterBox').hidden = !issues;
  $('pageList').classList.toggle('onlyIssues', $('issueFilter').checked);
}

export function paged() { return S.prefs.mode === 'page'; }

export function layout(a = anchor()) {
  if (!S.chapter) return;
  let y = 0, maxWidth = 0; const available = Math.max(100, reader.clientWidth - 28), L = label(), G = gap(), single = paged();
  pages.classList.toggle('gapless', !!S.prefs.gapless);
  reader.classList.toggle('paged', single);
  if (single && S.prefs.spread && S.zoom === 'fit') { layoutSpread(a, available, L, G); return; }
  S.rows = null;
  S.chapter.pages.forEach((p, i) => {
    const pw = p.width || 720, ph = p.height || 1800;
    // Page mode fits the whole page on screen; very tall webtoon strips keep fit-width.
    let w = S.zoom !== 'fit' ? pw * parseFloat(S.zoom) / 100
      : single && ph / pw <= 3 ? Math.min(pw, available, (reader.clientHeight - L - 6) * pw / ph)
      : Math.min(pw, Number(S.prefs.maxWidth) || 1100, available);
    w = Math.max(1, Math.round(w));
    const h = Math.round((p.height || 1800) * w / (p.width || 720));
    S.starts[i] = y; S.heights[i] = h + L; S.widths[i] = w;
    const node = S.nodes[i];
    node.style.top = y + 'px'; node.style.width = w + 'px'; node.style.height = (h + L) + 'px';
    node.style.left = node.style.right = node.style.margin = '';
    node.querySelector('.picture').style.height = h + 'px';
    y += h + L + G; maxWidth = Math.max(maxWidth, w);
  });
  pages.style.height = y + 'px'; pages.style.minWidth = (maxWidth + 28) + 'px';
  restore(a); document.dispatchEvent(new CustomEvent('td-layout'));
}

// Two pages side by side like an open book. The cover, landscape spreads and tall
// webtoon strips stay alone; both pages of a row share one top so the anchor logic holds.
function layoutSpread(a, available, L, G) {
  const P = S.chapter.pages, fitH = reader.clientHeight - L - 6, SPACE = 8;
  const portrait = p => { const r = (p.height || 1800) / (p.width || 720); return r > 1.05 && r <= 3; };
  S.rows = []; S.rowOf = [];
  for (let i = 0; i < P.length;) {
    if (i > 0 && i + 1 < P.length && portrait(P[i]) && portrait(P[i + 1])) { S.rows.push([i, i + 1]); i += 2; }
    else { S.rows.push([i]); i++; }
  }
  let y = 0, maxWidth = 0;
  S.rows.forEach((row, r) => {
    const sizes = row.map(i => {
      const pw = P[i].width || 720, ph = P[i].height || 1800;
      let w = row.length === 2 ? Math.min(pw, (available - SPACE) / 2, fitH * pw / ph)
        : ph / pw <= 3 ? Math.min(pw, available, fitH * pw / ph) : Math.min(pw, Number(S.prefs.maxWidth) || 1100, available);
      w = Math.max(1, Math.round(w));
      return [w, Math.round(ph * w / pw)];
    });
    const total = sizes.reduce((s, [w]) => s + w, 0) + (row.length - 1) * SPACE;
    // Screen order: left to right normally, right to left for Japanese manga.
    const order = S.prefs.rtl ? [...row.keys()].reverse() : [...row.keys()], offsets = [];
    let x = -total / 2;
    for (const k of order) { offsets[k] = x; x += sizes[k][0] + SPACE; }
    let rowHeight = 0;
    row.forEach((i, k) => {
      const [w, h] = sizes[k], node = S.nodes[i];
      S.starts[i] = y; S.heights[i] = h + L; S.widths[i] = w; S.rowOf[i] = r;
      node.style.top = y + 'px'; node.style.width = w + 'px'; node.style.height = (h + L) + 'px';
      if (row.length === 2) { node.style.left = `calc(50% + ${Math.round(offsets[k])}px)`; node.style.right = 'auto'; node.style.margin = '0'; }
      else node.style.left = node.style.right = node.style.margin = '';
      node.querySelector('.picture').style.height = h + 'px';
      rowHeight = Math.max(rowHeight, h + L);
    });
    y += rowHeight + G; maxWidth = Math.max(maxWidth, total);
  });
  pages.style.height = y + 'px'; pages.style.minWidth = (maxWidth + 28) + 'px';
  restore(a); document.dispatchEvent(new CustomEvent('td-layout'));
}

function disposeImage(img) { if (img._abort) img._abort.abort(); if (img._blob) URL.revokeObjectURL(img._blob); img.remove(); }
function release(slot) { for (const img of slot.picture.querySelectorAll('img')) disposeImage(img); slot.tiles.clear(); }
function loadImage(img, url, priority = 0, distance = 0) {
  if (img._url === url) {
    if (img._job) { img._job.priority = priority; img._job.distance = distance; img._job.revision = S.viewportRevision; }
    return;
  }
  img._url = url; if (img._abort) img._abort.abort();
  delete img.dataset.ready; delete img.dataset.error; img._readyUrl = '';
  const controller = new AbortController(); img._abort = controller;
  const job = {img, url, controller, priority, distance, revision: S.viewportRevision, started: performance.now(), generation: S.generation};
  img._job = job; S.loads.push(job); if (!S.collecting) pump();
}
function pump() {
  if (S.collecting) return;
  S.loads = S.loads.filter(job => !job.controller.signal.aborted && job.img.isConnected && job.generation === S.generation);
  S.loads.sort((a, b) => a.priority - b.priority || a.distance - b.distance || b.started - a.started);
  while (S.running < 4 && S.loads.length) {
    const index = S.loads.findIndex(job => job.priority < 3 || S.runningThumbs < 1);
    if (index < 0) break;
    const [job] = S.loads.splice(index, 1);
    if (job.controller.signal.aborted || !job.img.isConnected || job.generation !== S.generation) continue;
    S.running++; const thumbnail = job.priority >= 3; if (thumbnail) S.runningThumbs++;
    const dispatched = performance.now();
    (async () => {
      let blobUrl, responseStatus = 0;
      try {
        const response = await fetch(job.url, {signal: job.controller.signal, headers: {'X-Reader-Priority': String(job.priority), 'X-Reader-Revision': String(job.revision)}});
        responseStatus = response.status;
        if (response.status === 409 && !job.controller.signal.aborted && job.img.isConnected) {
          job.revision = S.viewportRevision; S.loads.push(job); return;
        }
        if (!response.ok) throw Error('Không đọc được ảnh (' + response.status + ')');
        blobUrl = URL.createObjectURL(await response.blob());
        const fetched = performance.now();
        const probe = new Image(); probe.src = blobUrl; await probe.decode();
        const decoded = performance.now();
        if (job.controller.signal.aborted || !job.img.isConnected || job.generation !== S.generation || job.img._url !== job.url) { URL.revokeObjectURL(blobUrl); return; }
        if (job.img._blob) URL.revokeObjectURL(job.img._blob);
        job.img._blob = blobUrl; job.img.src = blobUrl; job.img._readyUrl = job.url; job.img.dataset.ready = '1'; job.img._job = null;
        S.metrics.loads.push(performance.now() - job.started); if (S.metrics.loads.length > 2000) S.metrics.loads.shift();
        const resource = performance.getEntriesByName(job.url).at(-1);
        (S.metrics.images ||= []).push({url:job.url, priority:job.priority, queueMs:dispatched-job.started, fetchMs:fetched-dispatched, decodeMs:decoded-fetched, cache:resource?.transferSize===0 && resource?.decodedBodySize>0 ? 'http' : response.headers.get('X-Display-Cache'), serverTiming:response.headers.get('Server-Timing')});
        if (S.metrics.images.length>1000) S.metrics.images.shift();
      } catch (e) {
        if (blobUrl && job.img._blob !== blobUrl) URL.revokeObjectURL(blobUrl);
        const current = !job.controller.signal.aborted && job.img.isConnected && job.generation === S.generation && job.img._job === job;
        // A cancelled decode may reject with EncodingError instead of
        // AbortError. Only the current request can mark this image failed.
        const transient = responseStatus >= 500 || e.name === 'TypeError' || e.name === 'EncodingError';
        if (current && transient && (job.retries || 0) < 2) {
          job.retries = (job.retries || 0) + 1;
          await new Promise(resolve => setTimeout(resolve, job.retries * 50));
          job.revision = S.viewportRevision;
          if (!job.controller.signal.aborted) S.loads.push(job);
        } else if (current && e.name !== 'AbortError') {
          job.img.dataset.error = '1';
          job.img.dataset.errorReason = String(e.message || e);
          job.img._job = null;
          const slot = job.img.closest('.picture');
          if (slot) slot.querySelector('.placeholder').textContent = 'Ảnh lỗi/mất; bấm Thử lại để tải lại.';
        }
      } finally { S.running--; if (thumbnail) S.runningThumbs--; pump(); }
    })();
  }
}
export function schedule() { if (!S.frame) S.frame = requestAnimationFrame(() => { S.frame = 0; visible(); }); }

export function visible() {
  if (!S.chapter || !S.nodes.length) return;
  const top = reader.scrollTop, height = reader.clientHeight, keep = new Set(), L = label();
  const viewportKey = `${S.generation}:${top}:${height}`;
  if (viewportKey !== S.viewportKey) { S.viewportKey = viewportKey; S.viewportRevision++; }
  S.collecting = true;
  try {
  const moving = performance.now() - (S.scrollAt || 0) < 180;
  const fast = moving && (S.scrollSpeed || 0) > 2;
  const ahead = fast ? height * .15 : height * (S.scrollDirection >= 0 ? 1 : .35);
  const behind = fast ? height * .15 : height * (S.scrollDirection < 0 ? 1 : .35);
  let start = lower(Math.max(0, top - behind)); const end = lower(top + height + ahead);
  while (start > 0 && S.starts[start - 1] === S.starts[start]) start--;   // both pages of a spread row
  for (let i = start; i <= end; i++) {
    keep.add(i);
    const p = S.chapter.pages[i], node = S.nodes[i], picture = node.querySelector('.picture');
    let slot = S.visible.get(i);
    if (!slot) { slot = {picture, tiles: new Map(), key: null}; S.visible.set(i, slot); }
    const key = variant(p), ratio = S.widths[i] / (p.width || 720), localTop = top - S.starts[i] - L;
    const placeholder = picture.querySelector('.placeholder');
    placeholder.textContent = key ? 'Đang chuẩn bị ảnh…' : 'Trang đang chờ tải…';
    // Keep the loading hint in the viewed band of a tall page.
    placeholder.style.top = Math.max(12, Math.min((p.height || 1800) * ratio - 30, localTop + height / 2)) + 'px';
    if (!key) { release(slot); slot.key = null; continue; }
    let preview = picture.querySelector('.preview');
    if (!preview) { preview = document.createElement('img'); preview.className = 'preview'; preview.alt = ''; picture.append(preview); }
    const onScreen = S.starts[i] < top + height && S.starts[i] + S.heights[i] > top;
    loadImage(preview, S.base + 'image/' + key + '/-1', onScreen ? 1 : 2, Math.abs(localTop));
    const first = Math.max(0, Math.floor((localTop - behind) / ratio / TILE)), last = Math.min(Math.ceil((p.height || 1800) / TILE) - 1, Math.floor((localTop + height + ahead) / ratio / TILE));
    const wanted = new Set();
    for (let tile = first; tile <= last; tile++) {
      wanted.add(tile);
      let img = slot.tiles.get(tile);
      if (!img) { img = document.createElement('img'); img.alt = ''; img.className = 'strip'; picture.append(img); slot.tiles.set(tile, img); }
      img.style.top = Math.round(tile * TILE * ratio) + 'px';
      img.style.height = (Math.round(Math.min(p.height, (tile + 1) * TILE) * ratio) - Math.round(tile * TILE * ratio)) + 'px';
      const tileTop = tile * TILE * ratio, tileBottom = Math.min(p.height, (tile + 1) * TILE) * ratio;
      const viewed = tileBottom > localTop && tileTop < localTop + height;
      loadImage(img, S.base + 'image/' + key + '/' + tile, viewed ? 0 : 2, Math.abs(tileTop - localTop));
    }
    for (const [tile, img] of slot.tiles) if (!wanted.has(tile)) { disposeImage(img); slot.tiles.delete(tile); }
    slot.key = key;
  }
  for (const [i, slot] of S.visible) if (!keep.has(i)) { release(slot); S.visible.delete(i); }
  } finally { S.collecting = false; pump(); }
  const a = anchor(); S.lastAnchor = a;
  const index = currentPageIndex(), row = S.rows?.[S.rowOf[index]];
  $('position').textContent = `${row?.length === 2 ? `${row[0] + 1}–${row[1] + 1}` : index + 1} / ${S.nodes.length}`;
  if (S.activeIndex !== index) {
    $('pageList').querySelector('.active')?.classList.remove('active');
    const selected = $('pageList').children[index];
    if (selected) { selected.classList.add('active'); selected.scrollIntoView({block: 'nearest', behavior: 'instant'}); }
    S.activeIndex = index;
    document.dispatchEvent(new CustomEvent('td-page', {detail: index}));
  }
  S.metrics.maxImages = Math.max(S.metrics.maxImages, document.querySelectorAll('.picture img').length);
}

export function bookmark() {
  if (!S.chapter) return;
  clearTimeout(S.bookmarkTimer);
  S.bookmarkTimer = setTimeout(() => report(api('bookmark', {id: S.chapter.id, ...anchor(), zoom: S.zoom, original: S.original, sidebar: S.sidebar})), 400);
}

export function showChapter(chapter, a = {index: 0, fraction: 0}) {
  const building = performance.now();
  clearTimeout(S.bookmarkTimer); S.generation++;
  thumbnails.disconnect();
  for (const img of $('pageList').querySelectorAll('img')) { img._abort?.abort(); if (img._blob) URL.revokeObjectURL(img._blob); }
  for (const slot of S.visible.values()) release(slot);
  S.visible.clear(); S.loads = []; S.activeIndex = -1;
  S.chapter = chapter; S.starts = []; S.heights = []; S.widths = []; S.nodes = [];
  document.dispatchEvent(new Event('td-chapter'));
  pages.replaceChildren(); $('pageList').replaceChildren(); $('welcome').hidden = true;
  $('title').textContent = chapter.title; $('title').title = chapter.title;
  sourceLanguageLabel();
  $('url').value = chapter.url || '';
  S.zoom = a.zoom || S.zoom; S.original = a.original ?? S.original;
  $('zoom').value = S.zoom; $('original').checked = S.original;
  if (typeof a.sidebar === 'boolean') { S.sidebar = a.sidebar; $('sidebar').hidden = !S.sidebar; }
  const list = document.createDocumentFragment();
  chapter.pages.forEach((p, i) => {
    const node = document.createElement('article'); node.className = 'page'; node.dataset.index = i;
    const head = document.createElement('div'); head.className = 'pageLabel'; head.textContent = pageLabel(p, i);
    const picture = document.createElement('div'); picture.className = 'picture';
    const ph = document.createElement('div'); ph.className = 'placeholder'; ph.textContent = 'Đang chờ';
    picture.append(ph); node.append(head, picture); pages.append(node); S.nodes.push(node);
    list.append(thumbFor(i));
    picture.ondblclick = e => {
      const rect = picture.getBoundingClientRect(), scale = S.widths[i] / (S.chapter.pages[i].width || 720);
      document.dispatchEvent(new CustomEvent('td-edit', {detail: {index: i, point: {x: (e.clientX - rect.left) / scale, y: (e.clientY - rect.top) / scale}}}));
    };
  });
  $('pageList').append(list);
  navigationButtons();
  progressLine(); layout(a); reader.focus();
  S.metrics.chapterBuildMs = performance.now() - building;
  S.scrollAt = 0; S.scrollSpeed = 0;
  document.dispatchEvent(new CustomEvent('td-chapter'));
}

export function navigationButtons() {
  const chapter=S.chapter, pending=!!chapter && S.navigationPending===chapter.id;
  $('prev').disabled = !chapter || pending || (!chapter.previous && !chapter.navigation_refresh);
  $('next').disabled = !chapter || pending || (!chapter.next && !chapter.navigation_refresh);
}

function sourceLanguageLabel() {
  const chapter=S.chapter;if (!chapter) return;
  const detected=[...new Set(chapter.pages.flatMap(p=>p.translation_engine?.source_languages||[p.translation_engine?.source_language]).filter(code=>LANGUAGES[code]))];
  const text=detected.length>1?'Nhiều ngôn ngữ':LANGUAGES[detected[0]||chapter.language]||'chưa xác định';
  $('sourceLanguage').textContent=(detected.length?'Chữ trong ảnh: ':'Nguồn (gợi ý): ')+text+' · '+chapter.pages.length+' trang';
  $('sourceLanguage').title=detected.length?'Đã nhận: '+detected.map(code=>LANGUAGES[code]).join(', ')+'. Gợi ý trên trang: '+(LANGUAGES[chapter.language]||'chưa xác định'):(chapter.language_hint||'Chưa nhận đủ chữ trong ảnh.');
}

export function patchPage(event) {
  if (!S.chapter || S.chapter.id !== event.chapter_id) return;
  const a = anchor(), old = S.chapter.pages[event.index];
  S.chapter.pages[event.index] = {...event.page};
  sourceLanguageLabel();
  listPage(event.index); progressLine();
  S.nodes[event.index].querySelector('.pageLabel').textContent = pageLabel(S.chapter.pages[event.index], event.index);
  if (old.width !== event.page.width || old.height !== event.page.height) layout(a); else schedule();
}

export function refreshImages() { for (const slot of S.visible.values()) release(slot); S.visible.clear(); schedule(); }

let activityAt = 0, idleScroll = 0;
reader.addEventListener('scroll', () => {
  const now = performance.now(), top = reader.scrollTop;
  const delta = top - (S.scrollTop ?? top);
  S.scrollDirection = Math.sign(delta) || S.scrollDirection || 1;
  S.scrollSpeed = Math.abs(delta) / Math.max(1, now - (S.scrollAt || now));
  S.scrollAt = now; S.scrollTop = top;
  if (now - activityAt > 180) { activityAt = now; api('reader_activity').catch(() => {}); }
  clearTimeout(idleScroll); idleScroll = setTimeout(schedule, 220);
  schedule(); bookmark();
}, {passive: true});
let resizeFrame = 0, lastSize = '';
new ResizeObserver(() => {
  if (resizeFrame) return;
  resizeFrame = requestAnimationFrame(() => {
    resizeFrame = 0;
    const size = `${reader.clientWidth}:${reader.clientHeight}`;
    if (S.chapter && size !== lastSize) { lastSize = size; layout(S.lastAnchor); }
  });
}).observe(reader);

// ---- page turning (page mode / right-to-left) ----
// dir: +1 next page, -1 previous page (reading order, not screen side).
export function turn(dir) {
  if (!S.chapter) return;
  const i = currentPageIndex(), top = reader.scrollTop, height = reader.clientHeight, L = label();
  if (paged() && S.heights[i] - L > height + 4) {
    // Taller than the screen (zoomed in): scroll inside the page first.
    const end = S.starts[i] + S.heights[i] - height;
    if (dir > 0 && top < end - 4) { reader.scrollTop = Math.min(end, top + height * .9); return; }
    if (dir < 0 && top > S.starts[i] + L + 4) { reader.scrollTop = Math.max(S.starts[i] + L, top - height * .9); return; }
  }
  if (S.rows) {
    const row = Math.max(0, Math.min(S.rows.length - 1, S.rowOf[i] + dir));
    restore({index: S.rows[row][0], fraction: 0}); return;
  }
  restore({index: i + dir, fraction: 0});
}
// Screen side → reading direction: in right-to-left manga the left side is "next".
export function sideDir(side) { return (side === 'left' ? -1 : 1) * (S.prefs.rtl ? -1 : 1); }

let wheelLock = 0;
function onWheel(e) {
  if (!paged() || e.ctrlKey || S.editor) return;
  const i = anchor().index;
  if (S.heights[i] - label() > reader.clientHeight + 4) return;   // zoomed in: normal scrolling
  e.preventDefault();
  const now = performance.now();
  if (now < wheelLock || Math.abs(e.deltaY) < 4) return;
  wheelLock = now + 280; turn(e.deltaY > 0 ? 1 : -1);
}
let clickTimer = 0;
function onClick(e) {
  if (!paged() || S.editor || e.button !== 0 || e.target.closest('.bubble, button, a, input')) return;
  const rect = reader.getBoundingClientRect(), x = (e.clientX - rect.left) / rect.width;
  if (x > .3 && x < .7) return;
  clearTimeout(clickTimer);
  // Wait briefly so a double click (open editor) does not also turn two pages.
  clickTimer = setTimeout(() => turn(sideDir(x <= .3 ? 'left' : 'right')), 240);
}
export function applyMode() {
  reader.removeEventListener('wheel', onWheel);
  // Non-passive wheel handling only while page mode is on keeps webtoon scrolling smooth.
  if (paged()) reader.addEventListener('wheel', onWheel, {passive: false});
  reader.classList.toggle('paged', paged()); reader.classList.toggle('rtl', !!S.prefs.rtl);
}
reader.addEventListener('click', onClick);
reader.addEventListener('dblclick', () => clearTimeout(clickTimer));
applyMode();
