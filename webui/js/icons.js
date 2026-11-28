export function icon(name) {
  if (!/^[a-z]+$/.test(name)) throw Error('Invalid icon');
  return `<svg class="uiIcon" aria-hidden="true"><use href="icons.svg#${name}"></use></svg>`;
}
