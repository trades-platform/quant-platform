import { GitCompare } from 'lucide-react';
import { useId, useMemo, useState } from 'react';

import { Badge, type BadgeTone } from '@/components/ui/Badge';
import { UiIcon } from '@/components/ui/UiIcon';
import { escapeJsonString, JsonNum, stringifyJson, type JsonValue } from '@/lib/json';

import { checkJsonText } from './JsonEditor';

export type DiffKind = 'added' | 'removed' | 'changed' | 'same';

export interface DiffEntry {
  /** JSONPath-like location, e.g. `$.risk.max_pos` or `$.symbols[2]`. */
  readonly path: string;
  readonly kind: DiffKind;
  /** Compact lossless JSON text of the left/right value (numbers keep their original digits). */
  readonly left: string | null;
  readonly right: string | null;
}

const IDENT = /^[A-Za-z_][A-Za-z0-9_]*$/;

function childPath(path: string, key: string): string {
  return IDENT.test(key) ? `${path}.${key}` : `${path}[${escapeJsonString(key)}]`;
}

function isContainer(v: JsonValue): v is Map<string, JsonValue> | JsonValue[] {
  return v instanceof Map || Array.isArray(v);
}

function leafEqual(a: JsonValue, b: JsonValue): boolean {
  if (a instanceof JsonNum && b instanceof JsonNum) return a.raw === b.raw;
  return a === b;
}

function walk(a: JsonValue, b: JsonValue, path: string, out: DiffEntry[]): void {
  if (a instanceof Map && b instanceof Map) {
    if (a.size === 0 && b.size === 0) {
      out.push({ path, kind: 'same', left: '{}', right: '{}' });
      return;
    }
    for (const [k, av] of a) {
      const p = childPath(path, k);
      if (b.has(k)) walk(av, b.get(k) as JsonValue, p, out);
      else out.push({ path: p, kind: 'removed', left: stringifyJson(av), right: null });
    }
    for (const [k, bv] of b) {
      if (!a.has(k)) out.push({ path: childPath(path, k), kind: 'added', left: null, right: stringifyJson(bv) });
    }
    return;
  }
  if (Array.isArray(a) && Array.isArray(b)) {
    if (a.length === 0 && b.length === 0) {
      out.push({ path, kind: 'same', left: '[]', right: '[]' });
      return;
    }
    const n = Math.max(a.length, b.length);
    for (let i = 0; i < n; i += 1) {
      const p = `${path}[${i}]`;
      if (i >= a.length) out.push({ path: p, kind: 'added', left: null, right: stringifyJson(b[i] as JsonValue) });
      else if (i >= b.length) out.push({ path: p, kind: 'removed', left: stringifyJson(a[i] as JsonValue), right: null });
      else walk(a[i] as JsonValue, b[i] as JsonValue, p, out);
    }
    return;
  }
  const left = stringifyJson(a);
  const right = stringifyJson(b);
  const same = !isContainer(a) && !isContainer(b) && leafEqual(a, b);
  out.push({ path, kind: same ? 'same' : 'changed', left, right });
}

/**
 * Lossless structural diff of two parsed JSON documents (lib/json/lossless values).
 * Numbers compare by their original text, so `1` vs `1.0` and big integers beyond 2^53 are never conflated.
 */
export function diffJson(a: JsonValue, b: JsonValue): DiffEntry[] {
  const out: DiffEntry[] = [];
  walk(a, b, '$', out);
  return out;
}

export interface DiffCounts {
  readonly added: number;
  readonly removed: number;
  readonly changed: number;
  readonly same: number;
}

export function countDiff(entries: readonly DiffEntry[]): DiffCounts {
  let added = 0;
  let removed = 0;
  let changed = 0;
  let same = 0;
  for (const e of entries) {
    if (e.kind === 'added') added += 1;
    else if (e.kind === 'removed') removed += 1;
    else if (e.kind === 'changed') changed += 1;
    else same += 1;
  }
  return { added, removed, changed, same };
}

const KIND_META: Record<DiffKind, { tone: BadgeTone; glyph: string; text: string }> = {
  added: { tone: 'ok', glyph: '+', text: '新增' },
  removed: { tone: 'danger', glyph: '−', text: '删除' },
  changed: { tone: 'warn', glyph: '~', text: '变更' },
  same: { tone: 'neutral', glyph: '=', text: '未变' },
};

export interface JsonDiffProps {
  readonly title: string;
  readonly leftLabel: string;
  readonly rightLabel: string;
  /** Raw JSON text (e.g. config_blob body); `null` while loading. */
  readonly left: string | null | undefined;
  readonly right: string | null | undefined;
  /** Shown instead of the table while a side is not available. */
  readonly pendingText?: string;
  readonly testId?: string;
}

/** Side-by-side lossless structural diff of two JSON documents (strategy params / book_config across generations). */
export function JsonDiff({ title, leftLabel, rightLabel, left, right, pendingText, testId }: JsonDiffProps) {
  const [showSame, setShowSame] = useState(false);
  const toggleId = useId();

  const result = useMemo(() => {
    if (left === null || left === undefined || right === null || right === undefined) return null;
    const a = checkJsonText(left);
    const b = checkJsonText(right);
    if (!a.ok || !b.ok) return { kind: 'error', a, b } as const;
    return { kind: 'diff', entries: diffJson(a.value, b.value), identicalText: left === right } as const;
  }, [left, right]);

  let body;
  if (result === null) {
    body = <p className="qp-empty-line m-0">{pendingText ?? '等待两侧配置原文…'}</p>;
  } else if (result.kind === 'error') {
    const { a, b } = result;
    body = (
      <div className="flex flex-col gap-1" role="status">
        {!a.ok ? (
          <p className="qp-field-err m-0">
            {leftLabel} 无法按严格 JSON 解析：第 {a.line} 行第 {a.col} 列 · {a.message}
          </p>
        ) : null}
        {!b.ok ? (
          <p className="qp-field-err m-0">
            {rightLabel} 无法按严格 JSON 解析：第 {b.line} 行第 {b.col} 列 · {b.message}
          </p>
        ) : null}
      </div>
    );
  } else {
    const counts = countDiff(result.entries);
    const rows = showSame ? result.entries : result.entries.filter((e) => e.kind !== 'same');
    const differs = counts.added + counts.removed + counts.changed;
    body = (
      <>
        <div className="flex flex-wrap items-center gap-3 text-xs text-[var(--fg-2)]">
          <span data-testid={testId ? `${testId}-counts` : undefined}>
            新增 {counts.added} · 删除 {counts.removed} · 变更 {counts.changed} · 未变 {counts.same}
          </span>
          {differs === 0 ? (
            <span>{result.identicalText ? '两侧原文逐字节相同' : '结构与取值相同（仅空白/键序不同）'}</span>
          ) : null}
          <label htmlFor={toggleId} className="inline-flex items-center gap-1">
            <input id={toggleId} type="checkbox" checked={showSame} onChange={(e) => setShowSame(e.currentTarget.checked)} />
            <span>显示未变项</span>
          </label>
        </div>
        {rows.length > 0 ? (
          <div className="qp-table-wrap">
            <table className="qp-table" aria-label={`${title}：${leftLabel} 与 ${rightLabel}`}>
              <thead>
                <tr>
                  <th scope="col">变化</th>
                  <th scope="col">路径</th>
                  <th scope="col">{leftLabel}</th>
                  <th scope="col">{rightLabel}</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((e) => {
                  const m = KIND_META[e.kind];
                  return (
                    <tr key={`${e.kind}:${e.path}`} data-kind={e.kind}>
                      <td>
                        <Badge tone={m.tone}>
                          <span aria-hidden="true">{m.glyph}</span>
                          <span>{m.text}</span>
                        </Badge>
                      </td>
                      <td className="font-mono text-xs">{e.path}</td>
                      <td className="font-mono text-xs break-all">{e.left ?? '—'}</td>
                      <td className="font-mono text-xs break-all">{e.right ?? '—'}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        ) : null}
      </>
    );
  }

  return (
    <section className="flex flex-col gap-2" data-testid={testId} aria-label={title}>
      <h3 className="m-0 inline-flex items-center gap-2 text-[13px] font-semibold text-[var(--fg)]">
        <UiIcon icon={GitCompare} size={16} />
        <span>{title}</span>
      </h3>
      {body}
    </section>
  );
}
