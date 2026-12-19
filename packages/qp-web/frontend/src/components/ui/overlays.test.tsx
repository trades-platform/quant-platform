import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';

import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { useState, type ReactNode } from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { Dialog, type DialogReturn } from './Dialog';
import { Menu, type MenuItemDef } from './Menu';
import { Popover } from './Popover';
import { Tabs, TabsContent, TabsList, TabsTrigger } from './Tabs';

// Vitest runs from the frontend package root.
const baseCss = readFileSync(resolve(process.cwd(), 'src/styles/base.css'), 'utf8');
const componentsCss = readFileSync(resolve(process.cwd(), 'src/styles/components.css'), 'utf8');

const tick = () => act(() => new Promise<void>((r) => setTimeout(r, 0)));

function DialogHarness({
  inFlight = false,
  onClose,
  children,
}: {
  inFlight?: boolean;
  onClose?: (rv: DialogReturn) => void;
  children?: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        打开
      </button>
      <Dialog
        open={open}
        title="长内容"
        description="影响摘要"
        inFlight={inFlight}
        onClose={(rv) => {
          onClose?.(rv);
          if (!inFlight) setOpen(false);
        }}
        footer={<button type="button">完成</button>}
        testId="dlg"
      >
        <input aria-label="原因" />
        {children}
      </Dialog>
    </>
  );
}

const dialogEl = () => screen.getByTestId('dlg') as HTMLDialogElement;

async function openDialog(): Promise<HTMLButtonElement> {
  const trigger = screen.getByRole('button', { name: '打开' }) as HTMLButtonElement;
  trigger.focus();
  fireEvent.click(trigger);
  await tick();
  expect(dialogEl().open).toBe(true);
  return trigger;
}

async function openPopoverByTrigger(name: string): Promise<{ trigger: HTMLElement; panel: HTMLElement }> {
  const trigger = screen.getByRole('button', { name });
  fireEvent.click(trigger);
  const panelId = trigger.getAttribute('popovertarget') ?? '';
  const panel = document.getElementById(panelId) as HTMLElement;
  await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('true'));
  await waitFor(() => expect(panel.hasAttribute('data-positioned')).toBe(true));
  return { trigger, panel };
}

const MENU_ITEMS = (onSelect: (k: string) => void): MenuItemDef[] => [
  { key: 'pause', label: '暂停账户 acc1…', onSelect: () => onSelect('pause') },
  { key: 'freeze', label: '冻结账户 acc1…', onSelect: () => onSelect('freeze') },
  { key: 'resume', label: '解除 MANUAL 暂停…', disabled: true, disabledReason: '无可预览的 MANUAL 暂停' },
  { key: 'stop', label: '停止策略 s1…', onSelect: () => onSelect('stop') },
];

describe('ui/Dialog (native <dialog>)', () => {
  it('opens modally, focuses the first form control and keeps the footer outside the scrolling body', async () => {
    render(<DialogHarness />);
    await openDialog();
    const dlg = dialogEl();
    expect(dlg.matches(':modal')).toBe(true);
    expect(document.activeElement).toBe(screen.getByLabelText('原因'));
    const body = dlg.querySelector('.qp-dialog-body');
    const foot = dlg.querySelector('.qp-dialog-foot');
    expect(body?.contains(screen.getByLabelText('原因'))).toBe(true);
    expect(foot?.textContent).toContain('完成');
    expect(body?.contains(foot ?? null)).toBe(false);
    expect(dlg.getAttribute('aria-describedby')).toBe(dlg.querySelector('.qp-dialog-desc')?.id);
  });

  it('locks background scroll and scrolls only the body via static CSS', () => {
    const css = (s: string) => s.replace(/\s+/g, ' ');
    expect(css(baseCss)).toMatch(/:root:has\(dialog\[open\]:modal\) \{ overflow: hidden; \}/);
    expect(css(baseCss)).toMatch(/html \{[^}]*scrollbar-gutter: stable;/);
    const body = /\} \.qp-dialog-body \{([^}]*)\}/.exec(css(componentsCss))?.[1] ?? '';
    expect(body).toContain('overflow-y: auto');
    expect(body).toContain('overscroll-behavior: contain');
    expect(body).toContain('min-height: 0');
  });

  it('Esc raises cancel → onClose("cancel"), then focus returns to the trigger', async () => {
    const onClose = vi.fn();
    render(<DialogHarness onClose={onClose} />);
    const trigger = await openDialog();
    fireEvent.keyDown(screen.getByLabelText('原因'), { key: 'Escape' });
    expect(onClose).toHaveBeenCalledWith('cancel');
    await waitFor(() => expect(dialogEl().open).toBe(false));
    await waitFor(() => expect(document.activeElement).toBe(trigger));
  });

  it('refuses Esc and the close button while a write is in flight', async () => {
    const onClose = vi.fn();
    render(<DialogHarness inFlight onClose={onClose} />);
    await openDialog();
    fireEvent.keyDown(screen.getByLabelText('原因'), { key: 'Escape' });
    expect(onClose).not.toHaveBeenCalled();
    expect(dialogEl().open).toBe(true);
    expect((screen.getByRole('button', { name: '关闭对话框' }) as HTMLButtonElement).disabled).toBe(true);
    expect(screen.getByText('正在等待执行响应…')).toBeTruthy();
  });

  it('reopens itself when the browser force-closes it while a write is in flight (repeated Esc)', async () => {
    const onClose = vi.fn();
    render(<DialogHarness inFlight onClose={onClose} />);
    const trigger = await openDialog();
    const input = screen.getByLabelText('原因');
    for (let i = 0; i < 4; i += 1) {
      fireEvent.keyDown(input, { key: 'Escape' });
      // Chromium closes a modal natively after a few refused cancels: emulate that UA close.
      dialogEl().close();
      await tick();
      expect(dialogEl().open).toBe(true);
      expect(dialogEl().matches(':modal')).toBe(true);
    }
    expect(onClose).not.toHaveBeenCalled();
    expect(document.activeElement).not.toBe(trigger);
    expect(screen.getByText('正在等待执行响应…')).toBeTruthy();
  });

  it('does not close on a backdrop click', async () => {
    const onClose = vi.fn();
    render(<DialogHarness onClose={onClose} />);
    await openDialog();
    fireEvent.click(dialogEl());
    expect(onClose).not.toHaveBeenCalled();
    expect(dialogEl().open).toBe(true);
  });

  it('Esc inside a nested Popover closes only the popover; the next Esc closes the dialog', async () => {
    const onClose = vi.fn();
    render(
      <DialogHarness onClose={onClose}>
        <Popover trigger="对话框内浮层" label="嵌套">
          <button type="button">浮层内按钮</button>
        </Popover>
      </DialogHarness>,
    );
    await openDialog();
    const { trigger, panel } = await openPopoverByTrigger('对话框内浮层');
    screen.getByRole('button', { name: '浮层内按钮' }).focus();

    fireEvent.keyDown(screen.getByRole('button', { name: '浮层内按钮' }), { key: 'Escape' });
    await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('false'));
    expect(panel.matches(':popover-open')).toBe(false);
    expect(dialogEl().open).toBe(true);
    expect(onClose).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(trigger);

    fireEvent.keyDown(trigger, { key: 'Escape' });
    expect(onClose).toHaveBeenCalledWith('cancel');
  });

  it('Esc inside a nested Menu closes only the menu and leaves the dialog open', async () => {
    const onClose = vi.fn();
    render(
      <DialogHarness onClose={onClose}>
        <Menu trigger="对话框内菜单" items={MENU_ITEMS(() => undefined)} />
      </DialogHarness>,
    );
    await openDialog();
    const { trigger } = await openPopoverByTrigger('对话框内菜单');
    await waitFor(() => expect(document.activeElement?.textContent).toContain('暂停账户'));

    fireEvent.keyDown(document.activeElement as Element, { key: 'Escape' });
    await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('false'));
    expect(dialogEl().open).toBe(true);
    expect(onClose).not.toHaveBeenCalled();
    expect(document.activeElement).toBe(trigger);
  });
});

describe('ui/Popover (native popover + floating-ui)', () => {
  it('mirrors the toggle event and returns focus to the trigger when closed from inside', async () => {
    render(
      <Popover trigger="筛选" label="筛选浮层">
        <button type="button">应用</button>
      </Popover>,
    );
    const { trigger, panel } = await openPopoverByTrigger('筛选');
    expect(panel.getAttribute('popover')).toBe('auto');
    expect(trigger.getAttribute('aria-controls')).toBe(panel.id);
    screen.getByRole('button', { name: '应用' }).focus();
    fireEvent.keyDown(screen.getByRole('button', { name: '应用' }), { key: 'Escape' });
    await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('false'));
    expect(document.activeElement).toBe(trigger);
    expect(screen.queryByRole('button', { name: '应用' })).toBeNull();
  });

  it('light-dismisses on an outside click without stealing focus from where the operator clicked', async () => {
    render(
      <>
        <button type="button">别处</button>
        <Popover trigger="筛选" label="筛选浮层">
          <span>内容</span>
        </Popover>
      </>,
    );
    const { trigger } = await openPopoverByTrigger('筛选');
    const other = screen.getByRole('button', { name: '别处' });
    other.focus();
    fireEvent.click(other);
    await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('false'));
    expect(document.activeElement).toBe(other);
  });

  it('auto popovers are mutually exclusive', async () => {
    render(
      <>
        <Popover trigger="甲" label="甲">
          <span>甲内容</span>
        </Popover>
        <Popover trigger="乙" label="乙">
          <span>乙内容</span>
        </Popover>
      </>,
    );
    const a = await openPopoverByTrigger('甲');
    await openPopoverByTrigger('乙');
    await waitFor(() => expect(a.trigger.getAttribute('aria-expanded')).toBe('false'));
  });

  describe('edge flip', () => {
    const html = document.documentElement;
    afterEach(() => {
      Reflect.deleteProperty(html, 'clientWidth');
      Reflect.deleteProperty(html, 'clientHeight');
    });

    async function placementFor(triggerTop: number): Promise<string | null> {
      Object.defineProperty(html, 'clientWidth', { configurable: true, value: 1024 });
      Object.defineProperty(html, 'clientHeight', { configurable: true, value: 768 });
      render(
        <Popover trigger="边缘" label="边缘浮层">
          <span>内容</span>
        </Popover>,
      );
      const trigger = screen.getByRole('button', { name: '边缘' });
      const panel = document.getElementById(trigger.getAttribute('popovertarget') ?? '') as HTMLElement;
      trigger.getBoundingClientRect = () => new DOMRect(40, triggerTop, 100, 32);
      for (const [prop, value] of [
        ['offsetWidth', 220],
        ['offsetHeight', 240],
      ] as const) {
        Object.defineProperty(panel, prop, { configurable: true, value });
      }
      panel.style.width = '220px';
      panel.style.height = '240px';
      fireEvent.click(trigger);
      await waitFor(() => expect(panel.hasAttribute('data-positioned')).toBe(true));
      return panel.getAttribute('data-placement');
    }

    it('stays below when there is room', async () => {
      expect(await placementFor(100)).toBe('bottom-start');
    });

    it('flips above the trigger near the bottom edge', async () => {
      expect(await placementFor(700)).toBe('top-start');
    });
  });
});

describe('ui/Menu (WAI-ARIA menu button)', () => {
  async function openMenu(onSelect = vi.fn()) {
    render(
      <>
        <Menu trigger="行操作" items={MENU_ITEMS(onSelect)} />
        <button type="button">下一个</button>
      </>,
    );
    const { trigger, panel } = await openPopoverByTrigger('行操作');
    const items = screen.getAllByRole('menuitem');
    await waitFor(() => expect(document.activeElement).toBe(items[0]));
    return { trigger, panel, items, onSelect };
  }

  it('wires the menu button semantics and focuses the first item on open', async () => {
    const { trigger, panel, items } = await openMenu();
    expect(trigger.getAttribute('aria-haspopup')).toBe('menu');
    expect(panel.getAttribute('role')).toBe('menu');
    expect(panel.getAttribute('aria-labelledby')).toBe(trigger.id);
    expect(items.map((i) => i.tabIndex)).toEqual([0, -1, -1, -1]);
  });

  it('moves with ↑ ↓ Home End (wrapping) using a roving tabindex', async () => {
    const { panel, items } = await openMenu();
    fireEvent.keyDown(panel, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(items[1]);
    expect(items[1]?.tabIndex).toBe(0);
    expect(items[0]?.tabIndex).toBe(-1);
    fireEvent.keyDown(panel, { key: 'End' });
    expect(document.activeElement).toBe(items[3]);
    fireEvent.keyDown(panel, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(items[0]);
    fireEvent.keyDown(panel, { key: 'ArrowUp' });
    expect(document.activeElement).toBe(items[3]);
    fireEvent.keyDown(panel, { key: 'Home' });
    expect(document.activeElement).toBe(items[0]);
  });

  it('jumps by first character', async () => {
    const { panel, items } = await openMenu();
    fireEvent.keyDown(panel, { key: '停' });
    expect(document.activeElement).toBe(items[3]);
    fireEvent.keyDown(panel, { key: '冻' });
    expect(document.activeElement).toBe(items[1]);
  });

  it('keeps disabled items focusable with aria-disabled and a visible reason; they never select', async () => {
    const { panel, items, onSelect, trigger } = await openMenu();
    const disabled = items[2] as HTMLElement;
    expect(disabled.getAttribute('aria-disabled')).toBe('true');
    expect(document.getElementById(disabled.getAttribute('aria-describedby') ?? '')?.textContent).toBe(
      '无可预览的 MANUAL 暂停',
    );
    fireEvent.keyDown(panel, { key: 'ArrowDown' });
    fireEvent.keyDown(panel, { key: 'ArrowDown' });
    expect(document.activeElement).toBe(disabled);
    fireEvent.click(disabled);
    expect(onSelect).not.toHaveBeenCalled();
    expect(trigger.getAttribute('aria-expanded')).toBe('true');
  });

  it('selecting an item closes the menu, returns focus to the trigger and only then runs the action', async () => {
    const { items, onSelect, trigger } = await openMenu();
    fireEvent.click(items[1] as HTMLElement);
    expect(onSelect).toHaveBeenCalledWith('freeze');
    await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('false'));
    expect(document.activeElement).toBe(trigger);
  });

  it('Tab closes the menu and moves focus onward from the trigger; Shift+Tab moves backward (here: nothing precedes, so the trigger)', async () => {
    const { panel, trigger } = await openMenu();
    fireEvent.keyDown(panel, { key: 'Tab' });
    expect(document.activeElement).toBe(screen.getByRole('button', { name: '下一个' }));
    await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('false'));

    fireEvent.click(trigger);
    await waitFor(() => expect(document.activeElement?.getAttribute('role')).toBe('menuitem'));
    fireEvent.keyDown(panel, { key: 'Tab', shiftKey: true });
    expect(document.activeElement).toBe(trigger);
    await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('false'));
  });

  it('Esc closes the menu and returns focus to the trigger', async () => {
    const { trigger } = await openMenu();
    fireEvent.keyDown(document.activeElement as Element, { key: 'Escape' });
    await waitFor(() => expect(trigger.getAttribute('aria-expanded')).toBe('false'));
    expect(document.activeElement).toBe(trigger);
  });
});

describe('ui/Tabs pointer focus', () => {
  it('marks a trigger focused by a click so it shows no ring, and clears the mark on any key or blur', () => {
    render(
      <Tabs defaultValue="a">
        <TabsList aria-label="t">
          <TabsTrigger value="a">A</TabsTrigger>
          <TabsTrigger value="b">B</TabsTrigger>
        </TabsList>
        <TabsContent value="a">pa</TabsContent>
        <TabsContent value="b">pb</TabsContent>
      </Tabs>,
    );
    const b = screen.getByRole('tab', { name: 'B' });
    fireEvent.pointerDown(b, { button: 0 });
    fireEvent.mouseDown(b, { button: 0 });
    expect(b.getAttribute('aria-selected')).toBe('true');
    expect(document.activeElement).toBe(b);
    expect(b.hasAttribute('data-pointer-focus')).toBe(true);
    fireEvent.keyDown(b, { key: 'ArrowLeft' });
    expect(b.hasAttribute('data-pointer-focus')).toBe(false);

    fireEvent.pointerDown(b, { button: 0 });
    fireEvent.blur(b);
    expect(b.hasAttribute('data-pointer-focus')).toBe(false);

    const css = readFileSync(resolve(process.cwd(), 'src/styles/components.css'), 'utf8').replace(/\s+/g, ' ');
    expect(css).toContain('.qp-tabs-trigger[data-pointer-focus]:focus-visible { outline: none; }');
  });
});
