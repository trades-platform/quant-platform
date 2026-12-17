import { fireEvent, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

import { createHarness, json, makeHello, makeMeta, renderLive, type Harness } from '@/components/domain/writes.testkit';
import type { VerStr } from '@/lib/num';

import { ConnectionRibbon } from './ConnectionRibbon';

afterEach(() => {
  vi.unstubAllGlobals();
});

const notRunning = (observed: string | null) =>
  makeMeta({
    exec: {
      state: 'not_running',
      observed_boot_seq: observed as VerStr | null,
      start: { allowed: true, reason: null },
      connected: null,
    },
  });

async function openStart(h: Harness) {
  await renderLive(h, <ConnectionRibbon />, makeHello({ boot_seq: null }));
  fireEvent.click(await screen.findByTestId('ribbon-start'));
  const submit = screen.getByTestId('confirm-submit') as HTMLButtonElement;
  await waitFor(() => expect(submit.disabled).toBe(false));
  return submit;
}

const starts = (h: Harness) => h.posts.filter((p) => p.url === '/api/platform/start');

describe('app/ConnectionRibbon StartPlatform', () => {
  it('409 E_STALE_BOOT refreshes meta and demands a new confirmation with a fresh launch_key', async () => {
    const h = createHarness({ meta: notRunning('7') });
    h.onPost = () => {
      if (starts(h).length === 1) {
        h.meta = notRunning('8');
        return json({ origin: 'web', forwarded: false, code: 'E_STALE_BOOT', observed_boot_seq: '8' }, 409);
      }
      return json({ origin: 'web', launch_key_tail: 'abcdef', pid: '4242' }, 202);
    };
    const submit = await openStart(h);
    const key0 = screen.getByTestId('confirm-request-key').textContent;
    fireEvent.click(submit);

    expect((await screen.findByTestId('start-reconfirm')).textContent).toContain('请核对后重新确认');
    expect(starts(h)).toHaveLength(1);
    expect(starts(h)[0]?.body).toEqual({ launch_key: key0, observed_boot_seq: '7' });
    const key1 = screen.getByTestId('confirm-request-key').textContent;
    expect(key1).not.toBe(key0);
    await new Promise((r) => setTimeout(r, 30));
    expect(starts(h)).toHaveLength(1);

    fireEvent.click(screen.getByTestId('confirm-submit'));
    const res = await screen.findByTestId('confirm-result');
    expect(res.getAttribute('data-outcome')).toBe('EXECUTED');
    expect(res.textContent).toContain('pid 4242');
    expect(starts(h)[1]?.body).toEqual({ launch_key: key1, observed_boot_seq: '8' });
  });

  it('E_START_BLOCKED{reason} is worded; 501 E_LAUNCH_UNCONFIGURED hides the entry', async () => {
    const h = createHarness({ meta: notRunning(null) });
    h.onPost = () =>
      starts(h).length === 1
        ? json({ origin: 'web', forwarded: false, code: 'E_START_BLOCKED', reason: 'LAUNCH_IN_FLIGHT' }, 409)
        : json({ origin: 'web', forwarded: false, code: 'E_LAUNCH_UNCONFIGURED' }, 501);
    fireEvent.click(await openStart(h));
    expect((await screen.findByTestId('confirm-result')).textContent).toContain('已有一次启动尝试在进行中');
    expect(starts(h)[0]?.body['observed_boot_seq']).toBeNull();
    fireEvent.click(screen.getByTestId('confirm-done'));

    fireEvent.click(await screen.findByTestId('ribbon-start'));
    const submit = screen.getByTestId('confirm-submit') as HTMLButtonElement;
    await waitFor(() => expect(submit.disabled).toBe(false));
    fireEvent.click(submit);
    expect((await screen.findByTestId('confirm-result')).textContent).toContain('qp up');
    fireEvent.click(screen.getByTestId('confirm-done'));
    expect(screen.queryByTestId('ribbon-start')).toBeNull();
    expect(screen.getByText(/未配置网页启动/)).toBeTruthy();
  });
});
