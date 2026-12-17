import { fireEvent, render, screen, within } from '@testing-library/react';
import { useState } from 'react';
import { describe, expect, it } from 'vitest';

import { parseJson } from '@/lib/json';

import { checkJsonText, JsonEditor } from './JsonEditor';
import { countDiff, diffJson, JsonDiff } from './JsonDiff';
import { TriggerPlanPanel, triggerPlanRows } from './TriggerPlanPanel';

describe('domain/JsonEditor lossless validation', () => {
  it.each([
    ['duplicate key', '{"a": 1, "a": 2}', 'DUPLICATE_KEY', '重复的键'],
    ['line comment', '{"a": 1 // note\n}', 'EXPECTED_"}"', '不允许注释'],
    ['block comment', '/* c */ {"a": 1}', 'UNEXPECTED_TOKEN', '不允许注释'],
    ['trailing comma (object)', '{"a": 1,}', 'EXPECTED_KEY', '不允许尾逗号'],
    ['trailing comma (array)', '{"a": [1, 2,]}', 'UNEXPECTED_TOKEN', '不允许尾逗号'],
    ['leading zero', '{"qty": 007}', 'BAD_NUMBER', '不允许前导零'],
    ['NaN', '{"x": NaN}', 'UNEXPECTED_TOKEN', '不允许 NaN/Infinity'],
    ['lone surrogate escape', '{"s": "\\ud800"}', 'LONE_SURROGATE', '孤立代理'],
  ])('rejects %s', (_name, text, code, message) => {
    const r = checkJsonText(text);
    expect(r.ok).toBe(false);
    if (!r.ok) {
      expect(r.code).toBe(code);
      expect(r.message).toContain(message);
    }
  });

  it('reports the exact line and column of the problem', () => {
    const r = checkJsonText('{\n  "a": 1,\n  "a": 2\n}');
    expect(r).toMatchObject({ ok: false, code: 'DUPLICATE_KEY', line: 3, col: 3 });
  });

  it('keeps big integers and decimals as their original digits and requires an object when asked', () => {
    const r = checkJsonText('{"n": 90071992547409930000, "p": 1.50}', { requireObject: true });
    expect(r.ok).toBe(true);
    expect(checkJsonText('[1]', { requireObject: true })).toMatchObject({ ok: false, code: 'NOT_OBJECT' });
    expect(checkJsonText('   ')).toMatchObject({ ok: false, code: 'EMPTY' });
  });

  it('never rewrites the operator text and flags invalid input with aria-invalid', () => {
    const raw = '{ "n" : 90071992547409930000 ,\n  "p": 1.50 }';
    function Host() {
      const [text, setText] = useState(raw);
      return <JsonEditor label="参数" value={text} onChange={setText} requireObject testId="ed" />;
    }
    render(<Host />);
    const area = screen.getByLabelText('参数') as HTMLTextAreaElement;
    expect(area.value).toBe(raw);
    expect(screen.getByTestId('ed').getAttribute('data-valid')).toBe('true');

    const bad = `${raw.slice(0, -1)}, }`;
    fireEvent.change(area, { target: { value: bad } });
    expect(area.value).toBe(bad);
    expect(area.getAttribute('aria-invalid')).toBe('true');
    expect(screen.getByTestId('ed').getAttribute('data-valid')).toBe('false');
    expect(screen.getByRole('status').textContent).toContain('不允许尾逗号');
  });
});

describe('domain/JsonDiff', () => {
  const v = (t: string) => parseJson(t);

  it('compares numbers by their original text (no IEEE-754 collapse)', () => {
    const d = diffJson(v('{"n": 9007199254740993, "x": 1.0}'), v('{"n": 9007199254740992, "x": 1.0}'));
    expect(d.filter((e) => e.kind === 'changed')).toEqual([
      { path: '$.n', kind: 'changed', left: '9007199254740993', right: '9007199254740992' },
    ]);
  });

  it('reports added, removed and nested changes with stable paths; key order alone is not a change', () => {
    const a = v('{"risk": {"max_pos": 100, "tags": ["a", "b"]}, "old": true, "odd key": 1}');
    const b = v('{"odd key": 1, "risk": {"tags": ["a", "c", "d"], "max_pos": 100}, "new": null}');
    const d = diffJson(a, b);
    const byPath = Object.fromEntries(d.map((e) => [e.path, e]));
    expect(byPath['$.risk.max_pos']?.kind).toBe('same');
    expect(byPath['$.risk.tags[1]']).toMatchObject({ kind: 'changed', left: '"b"', right: '"c"' });
    expect(byPath['$.risk.tags[2]']).toMatchObject({ kind: 'added', left: null, right: '"d"' });
    expect(byPath['$.old']).toMatchObject({ kind: 'removed', left: 'true', right: null });
    expect(byPath['$.new']).toMatchObject({ kind: 'added', right: 'null' });
    expect(byPath['$["odd key"]']?.kind).toBe('same');
    expect(countDiff(d)).toEqual({ added: 2, removed: 1, changed: 1, same: 3 });
  });

  it('renders only differences by default and explains a parse failure instead of guessing', () => {
    const { rerender } = render(
      <JsonDiff title="参数差异" leftLabel="#1" rightLabel="#2" left='{"a": 1, "b": 2}' right='{"a": 1, "b": 3}' testId="d" />,
    );
    expect(screen.getByTestId('d-counts').textContent).toBe('新增 0 · 删除 0 · 变更 1 · 未变 1');
    const rows = within(screen.getByRole('table')).getAllByRole('row');
    expect(rows).toHaveLength(2);
    expect(rows[1]?.getAttribute('data-kind')).toBe('changed');
    fireEvent.click(screen.getByLabelText('显示未变项'));
    expect(within(screen.getByRole('table')).getAllByRole('row')).toHaveLength(3);

    rerender(<JsonDiff title="参数差异" leftLabel="#1" rightLabel="#2" left='{"a": 1, "a": 2}' right="{}" testId="d" />);
    expect(screen.queryByRole('table')).toBeNull();
    expect(screen.getByRole('status').textContent).toContain('#1 无法按严格 JSON 解析');

    rerender(<JsonDiff title="参数差异" leftLabel="#1" rightLabel="#2" left={null} right="{}" testId="d" />);
    expect(screen.getByText('等待两侧配置原文…')).toBeTruthy();
  });
});

describe('domain/TriggerPlanPanel', () => {
  const plan = {
    schedules: [{ id: 'open_rebal', at: '09:31:00' }],
    windows: [{ id: 'bars', periods: ['5m', '60m'], symbol_count: '1200' }],
  };
  const counters = {
    dispatched: '42',
    missed_start: '1',
    missed_late: '0',
    halted: '0',
    skipped_windows: '0',
    max_delay_ms: '850',
    clock_suspect: true,
    last_callback: 'open_rebal',
    last_callback_ms: '12',
  };

  it('lists fixed-time and bar-close triggers read-only', () => {
    expect(triggerPlanRows(plan).map((r) => `${r.kind}:${r.id}:${r.when}`)).toEqual([
      'FIXED_TIME:open_rebal:09:31:00',
      'BAR_CLOSE:bars:5m + 60m',
    ]);
    render(<TriggerPlanPanel plan={plan} counters={counters} planHash={'f'.repeat(64)} />);
    const rows = within(screen.getByRole('table', { name: '触发计划' })).getAllByRole('row');
    expect(rows[1]?.getAttribute('data-kind')).toBe('FIXED_TIME');
    expect(rows[2]?.textContent).toContain('1,200');
    expect(screen.queryByRole('button')).toBeNull();
  });

  it('flags missed triggers and a suspect clock, and is explicit when the session supplies nothing', () => {
    const { rerender } = render(<TriggerPlanPanel plan={plan} counters={counters} />);
    const counter = (k: string) => document.querySelector(`[data-counter="${k}"] dd`);
    expect(counter('missed_start')?.getAttribute('data-warn')).toBe('true');
    expect(counter('missed_late')?.getAttribute('data-warn')).toBeNull();
    expect(counter('clock_suspect')?.textContent).toContain('时钟可疑');
    expect(counter('dispatched')?.querySelector('[data-raw]')?.getAttribute('data-raw')).toBe('42');

    rerender(<TriggerPlanPanel plan={null} counters={undefined} />);
    expect(screen.getByText(/当前视图不供给触发计划/)).toBeTruthy();
    expect(screen.getByText(/当前视图不供给触发计数/)).toBeTruthy();
  });
});
