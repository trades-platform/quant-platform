// Test-only emulation of the HTML features jsdom lacks, following the HTML spec closely enough for unit tests:
// - <dialog>.showModal()/close(returnValue); Escape fires a cancelable `cancel` on the topmost modal dialog.
// - popover API: showPopover/hidePopover/togglePopover, `popovertarget` invokers, auto-popover exclusivity,
//   light dismiss on outside click, and Escape closing the topmost popover before any dialog.
// - `beforetoggle` is synchronous, `toggle` and dialog `close` are queued as tasks (as in browsers).
// Escape is a keydown *default action*: a handler that calls preventDefault() suppresses it.

const openPopovers: HTMLElement[] = [];
const modalDialogs: HTMLDialogElement[] = [];
const popoverInvoker = new WeakMap<HTMLElement, HTMLElement>();

function queueTask(fn: () => void): void {
  setTimeout(fn, 0);
}

function fireToggle(el: HTMLElement, oldState: string, newState: string): void {
  el.dispatchEvent(new ToggleEvent('beforetoggle', { oldState, newState }));
  queueTask(() => el.dispatchEvent(new ToggleEvent('toggle', { oldState, newState })));
}

function isOpenPopover(el: HTMLElement): boolean {
  return openPopovers.includes(el);
}

function popoverAncestorOf(el: HTMLElement): HTMLElement | null {
  const viaDom = el.parentElement?.closest<HTMLElement>('[popover]') ?? null;
  if (viaDom && isOpenPopover(viaDom)) return viaDom;
  const inv = popoverInvoker.get(el);
  const viaInvoker = inv?.closest<HTMLElement>('[popover]') ?? null;
  return viaInvoker && isOpenPopover(viaInvoker) ? viaInvoker : null;
}

function hidePopover(el: HTMLElement): void {
  const idx = openPopovers.indexOf(el);
  if (idx < 0) return;
  // Hiding a popover also hides every popover opened above it.
  for (const above of openPopovers.slice(idx + 1).reverse()) hidePopover(above);
  openPopovers.splice(openPopovers.indexOf(el), 1);
  el.style.removeProperty('display');
  fireToggle(el, 'open', 'closed');
}

function showPopover(el: HTMLElement): void {
  if (!el.isConnected) throw new DOMException('not connected', 'InvalidStateError');
  if (isOpenPopover(el)) return;
  if (el.getAttribute('popover') !== 'manual') {
    const ancestor = popoverAncestorOf(el);
    const keep = ancestor ? openPopovers.indexOf(ancestor) + 1 : 0;
    for (const other of openPopovers.slice(keep).reverse()) {
      if (other.getAttribute('popover') !== 'manual') hidePopover(other);
    }
  }
  openPopovers.push(el);
  // jsdom's UA sheet hides every [popover] (it has no :popover-open); reveal the open one via CSSOM.
  el.style.setProperty('display', 'block');
  fireToggle(el, 'closed', 'open');
}

function lightDismiss(target: Node | null): void {
  for (const pop of openPopovers.slice().reverse()) {
    if (pop.getAttribute('popover') === 'manual') continue;
    if (target && (pop.contains(target) || popoverInvoker.get(pop)?.contains(target))) break;
    hidePopover(pop);
  }
}

let installed = false;

export function installDomShim(): void {
  if (installed) return;
  installed = true;

  const D = HTMLDialogElement.prototype as HTMLDialogElement & { returnValue: string };
  if (Object.getOwnPropertyDescriptor(HTMLDialogElement.prototype, 'returnValue') === undefined) {
    const rv = new WeakMap<HTMLDialogElement, string>();
    Object.defineProperty(D, 'returnValue', {
      configurable: true,
      get(this: HTMLDialogElement) {
        return rv.get(this) ?? '';
      },
      set(this: HTMLDialogElement, v: string) {
        rv.set(this, String(v));
      },
    });
  }
  D.showModal = function showModal(this: HTMLDialogElement) {
    if (this.open) return;
    this.setAttribute('open', '');
    modalDialogs.push(this);
  };
  D.show = function show(this: HTMLDialogElement) {
    this.setAttribute('open', '');
  };
  D.close = function close(this: HTMLDialogElement, value?: string) {
    if (!this.open) return;
    this.removeAttribute('open');
    if (value !== undefined) this.returnValue = value;
    const i = modalDialogs.indexOf(this);
    if (i >= 0) modalDialogs.splice(i, 1);
    queueTask(() => this.dispatchEvent(new Event('close')));
  };

  const H = HTMLElement.prototype;
  H.showPopover = function (this: HTMLElement) {
    showPopover(this);
  };
  H.hidePopover = function (this: HTMLElement) {
    hidePopover(this);
  };
  H.togglePopover = function (this: HTMLElement) {
    if (isOpenPopover(this)) hidePopover(this);
    else showPopover(this);
    return isOpenPopover(this);
  };

  const nativeMatches = Element.prototype.matches;
  Element.prototype.matches = function matches(this: Element, selector: string): boolean {
    if (selector === ':popover-open') return this instanceof HTMLElement && isOpenPopover(this);
    if (selector === ':modal') return this instanceof HTMLDialogElement && modalDialogs.includes(this);
    return nativeMatches.call(this, selector);
  } as typeof Element.prototype.matches;

  document.addEventListener('click', (evt) => {
    const target = evt.target instanceof Node ? evt.target : null;
    const invoker =
      target instanceof Element ? target.closest<HTMLButtonElement>('button[popovertarget]:not([disabled])') : null;
    const pop = invoker ? document.getElementById(invoker.getAttribute('popovertarget') ?? '') : null;
    lightDismiss(target);
    if (invoker && pop) {
      popoverInvoker.set(pop, invoker);
      if (isOpenPopover(pop)) hidePopover(pop);
      else showPopover(pop);
    }
  });

  document.addEventListener('keydown', (evt) => {
    if (evt.key !== 'Escape' || evt.defaultPrevented) return;
    const topPopover = openPopovers.filter((p) => p.getAttribute('popover') !== 'manual').at(-1);
    if (topPopover) {
      hidePopover(topPopover);
      return;
    }
    const dialog = modalDialogs.at(-1);
    if (!dialog) return;
    const cancel = new Event('cancel', { cancelable: true });
    if (dialog.dispatchEvent(cancel)) dialog.close();
  });
}

/** Reset shared layer state between tests (testing-library cleanup removes the DOM). */
export function resetDomShim(): void {
  openPopovers.length = 0;
  modalDialogs.length = 0;
}
