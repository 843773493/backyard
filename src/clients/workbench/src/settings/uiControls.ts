/** 只遍历宿主挂载的业务表面。引用随界面变更失效，不用文本或旧位置重新匹配。 */
const controls = 'button,input,select,textarea,[role="button"],[role="option"],[role="checkbox"],[role="tab"]';
const restricted = '[data-user-only],iframe,webview,[contenteditable],a,[inert],[aria-hidden="true"],[hidden]';
const text = (value?: string | null) => value?.replace(/\s+/g, ' ').trim().slice(0, 128);
export const newRef = () => crypto.randomUUID().replaceAll('-', '');

function publicText(element: HTMLElement | null) {
  if (!element) return;
  // 标签也可能包住本人操作提示。只取当前可见且允许公开的文本节点。
  const walker = element.ownerDocument.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  let result = '';
  for (let node = walker.nextNode(); node && result.length < 128; node = walker.nextNode()) {
    const parent = node.parentElement!;
    if (!parent.closest(restricted) && parent.checkVisibility({ visibilityProperty: true, opacityProperty: true })) {
      result += node.textContent;
    }
  }
  return text(result);
}

function publicOptions(node: HTMLElement) {
  return [...(node as HTMLSelectElement).options].filter(option =>
    !option.closest(restricted) && !option.matches(':disabled')).slice(0, 24);
}

function nameOf(element: HTMLElement) {
  return text(element.getAttribute('aria-label') || publicText(element.closest('label')) ||
    element.getAttribute('placeholder') || publicText(element));
}

function visible(element: HTMLElement) {
  if (!element.isConnected || element.closest(restricted) || !element.checkVisibility({ visibilityProperty: true, opacityProperty: true })) return false;
  const box = element.getBoundingClientRect();
  const root = element.getRootNode() as Document | ShadowRoot;
  const first = root.elementFromPoint(box.left + box.width / 2, box.top + box.height / 2);
  return !!first && element.contains(first);
}

function disabled(element: HTMLElement) {
  return element.matches(':disabled,[readonly]') || !!element.closest('[aria-disabled="true"],[aria-busy="true"]');
}

export class UiControls {
  private readonly refs = new Map<string, HTMLElement>();
  private readonly changes = new MutationObserver(() => this.refs.clear());

  constructor(private readonly root: ShadowRoot | HTMLElement) {
    this.changes.observe(root, { subtree: true, childList: true, characterData: true, attributes: true });
  }

  dispose() { this.changes.disconnect(); this.refs.clear(); }

  snapshot() {
    this.refs.clear();
    this.changes.takeRecords();
    const modal = this.root.querySelector('dialog[open]:last-of-type');
    const scope = modal ?? this.root;
    const items = [];
    // 计入快照本身的结构开销。
    let bytes = JSON.stringify({ state: 'snapshot', items: [], truncated: false }).length, truncated = false;
    const encoder = new TextEncoder();
    for (const node of scope.querySelectorAll<HTMLElement>(controls + ',[role="status"],h2,h3,dt,dd,.gateway-connection-status,section,div')) {
      if (node.closest(restricted) || node.querySelector('[data-user-only],input[type=password]') || node.matches('input[type]:not([type="checkbox"],[type="text"],[type="number"],[type="radio"],[type="search"])')) continue;
      const scrollable = node.scrollHeight > node.clientHeight && /auto|scroll/.test(node.ownerDocument.defaultView!.getComputedStyle(node).overflowY);
      const control = node.matches(controls);
      if ((!control && !scrollable && node.matches('div,section:not([role="status"])')) || !visible(node)) continue;
      const role = scrollable ? 'scroll' : node.getAttribute('role') || node.getAttribute('type') || node.localName;
      const ref = (control || scrollable) && !disabled(node) ? newRef() : undefined;
      const item = { role, name: scrollable ? text(node.getAttribute('aria-label')) : nameOf(node),
        value: node.matches('input[type=text][data-public-value]') ? (node as HTMLInputElement).value.slice(0, 2048) : undefined,
        control_ref: ref, disabled: disabled(node), checked: node.matches('input[type=checkbox],input[type=radio]')
          ? (node as HTMLInputElement).checked : undefined, selected: node.getAttribute('aria-pressed') ?? undefined,
        choices: node.localName === 'select' ? publicOptions(node)
          .map(option => ({ label: text(option.label), value: text(option.value) })) : undefined };
      bytes += encoder.encode(JSON.stringify(item)).length + 1;
      if (bytes > 12288 || items.length >= 64) { truncated = true; break; }
      items.push(item);
      if (ref) this.refs.set(ref, node);
    }
    return { state: 'snapshot', items, truncated };
  }

  async act(request: Record<string, unknown>, begin: () => Promise<void>, valid: () => boolean) {
    const ref = String(request.control_ref), node = this.refs.get(ref);
    const stale = { state: 'expired_control' };
    const usable = () => {
      if (this.changes.takeRecords().length) this.refs.clear();
      return node && this.refs.get(ref) === node && valid() && visible(node) && !disabled(node);
    };
    if (!node || !usable()) return stale;
    const { action, key, value, delta } = request;
    const win = node.ownerDocument.defaultView!;
    let perform: () => void;
    if (action === 'scroll' && typeof delta === 'number') perform = () => node.scrollBy(0, delta);
    else if (action === 'click' && node.matches(controls)) perform = () => node.click();
    else if (action === 'fill' && typeof value === 'string' && node.matches('input:not([type]),input[type=text],input[type=number],input[type=search],textarea')) {
      const setter = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(node), 'value')!.set!;
      perform = () => {
        setter.call(node, value);
        node.dispatchEvent(new win.Event('input', { bubbles: true }));
      };
    } else if (action === 'select' && typeof value === 'string' && node.localName === 'select' &&
        publicOptions(node).some(option => option.value === value)) {
      perform = () => {
        (node as HTMLSelectElement).value = value;
        node.dispatchEvent(new win.Event('change', { bubbles: true }));
      };
    } else if (action === 'press' && typeof key === 'string' && node.matches(controls)) {
      perform = () => {
        if (node.matches('button,input[type=checkbox]') && (key === 'Enter' || key === 'Space')) node.click();
        else node.dispatchEvent(new win.KeyboardEvent('keydown', { key: key === 'Space' ? ' ' : key, bubbles: true, cancelable: true }));
      };
    } else return { state: 'unsupported' };
    await begin();
    if (!usable()) return stale;
    this.refs.clear();
    perform();
    return { state: 'dispatched' };
  }
}
