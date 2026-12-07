export interface AppearanceReadingState {
  anchor?: { id: string; offset: number };
  scrollTop: number;
  expanded: string[];
}

export function captureAppearanceReadingState(root: HTMLElement): AppearanceReadingState {
  const top = root.getBoundingClientRect().top;
  const anchors = [...root.querySelectorAll<HTMLElement>('[data-appearance-anchor]')];
  const item = anchors.find(anchor => anchor.getBoundingClientRect().bottom > top);
  return {
    anchor: item ? { id: item.dataset.appearanceAnchor!, offset: item.getBoundingClientRect().top - top } : undefined,
    scrollTop: root.scrollTop,
    expanded: anchors.filter(anchor => anchor.matches('details[open]')).map(anchor => anchor.dataset.appearanceAnchor!),
  };
}

export function restoreAppearanceReadingState(root: HTMLElement, state: AppearanceReadingState): void {
  const item = [...root.querySelectorAll<HTMLElement>('[data-appearance-anchor]')]
    .find(anchor => anchor.dataset.appearanceAnchor === state.anchor?.id);
  root.scrollTop = item && state.anchor
    ? root.scrollTop + item.getBoundingClientRect().top - root.getBoundingClientRect().top - state.anchor.offset
    : state.scrollTop;
}
