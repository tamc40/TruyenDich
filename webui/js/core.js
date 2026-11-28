// Shared state, backend bridge, toasts and small helpers.
export const $ = id => document.getElementById(id);
export const clone = v => JSON.parse(JSON.stringify(v));
export const LANGUAGES = {en: 'Anh', es:'Tây Ban Nha', fr:'Pháp', de:'Đức', it:'Ý', pt:'Bồ Đào Nha', zh: 'Trung giản thể', zt: 'Trung phồn thể', ja: 'Nhật', ko: 'Hàn'};

// Webtoon images are often consecutive slices of one panel. Enable seamless
// reading for older saved preferences; Settings can still show separate pages.
const storedPrefs = JSON.parse(localStorage.getItem('td-prefs') || '{}');
if (storedPrefs.readerLayoutVersion !== 1) {
  storedPrefs.gapless = true;
  storedPrefs.readerLayoutVersion = 1;
  localStorage.setItem('td-prefs', JSON.stringify(storedPrefs));
}

export const S = {
  chapter: null, base: '', generation: 0, zoom: 'fit', original: false, peek: false, sidebar: true, focus: false,
  starts: [], heights: [], widths: [], nodes: [], visible: new Map(), loads: [], running: 0, runningThumbs: 0, viewportRevision: 0, viewportKey: '', collecting: false, sequence: 0, jobs: [],
  editor: null, undo: [], group: 0, frame: 0, bookmarkTimer: 0, lastAnchor: {index: 0, fraction: 0}, activeIndex: -1,
  errors: [], metrics: {frames: [], loads: [], maxImages: 0}, translation: null, fonts: [],
  prefs: Object.assign({theme: 'dark', maxWidth: 1100, autoHide: true, gapless: true, onboarded: false, mode: 'scroll', rtl: false, spread: false, groupSeries: true}, storedPrefs),
};

export function savePrefs() { localStorage.setItem('td-prefs', JSON.stringify(S.prefs)); }
performance.setResourceTimingBufferSize(1200);
performance.addEventListener('resourcetimingbufferfull', () => performance.clearResourceTimings());

window.addEventListener('error', e => S.errors.push(e.message));
window.addEventListener('unhandledrejection', e => { S.errors.push(String(e.reason)); status(String(e.reason?.message || e.reason), true); });

export async function api(name, payload = {}) {
  const r = await window.pywebview.api.command(name, payload);
  if (!r.ok) throw Error(r.error);
  return name === 'init' ? r : r.result;
}

let lastToast = '';
export function toast(text, kind = 'info', ms = 4200, action = null) {
  if (!text || text === lastToast) return;
  lastToast = text; setTimeout(() => { if (lastToast === text) lastToast = ''; }, 1500);
  const box = $('toasts'), node = document.createElement('div');
  node.className = 'toast ' + kind; node.textContent = text; node.onclick = () => node.remove();
  if (action) {
    const button = document.createElement('button');
    button.className = 'toastAction'; button.textContent = action.label;
    button.onclick = () => { node.remove(); action.run(); };
    node.append(button);
  }
  box.append(node);
  while (box.children.length > 4) box.firstChild.remove();
  setTimeout(() => node.remove(), ms);
}

export function status(text, error = false) {
  const node = $('status');
  node.textContent = text; node.classList.toggle('error', !!error); node.title = text;
  if (error) toast(text, 'error', 6000);
}

export function report(promise) { return promise.catch(e => status(e.message, true)); }

export function openDialog(dialog) {
  const active = document.querySelector('dialog[open]');
  if (active && active !== dialog) return false;
  if (!dialog.open) dialog.showModal();
  return true;
}
