import { Copy, SquareTerminal } from 'lucide-react';
import { useEffect, useState } from 'react';

import { Button } from '@/components/ui/Button';
import { Notice, type NoticeTone } from '@/components/ui/Notice';
import { UiIcon } from '@/components/ui/UiIcon';

const PLACEHOLDER = /("?<[^<>]+>"?)/g;
const NOTICE_MS = 4000;

/** Splits a command into plain text and `<placeholder>` runs that the operator must edit before running. */
export function splitPlaceholders(command: string): { readonly text: string; readonly ph: boolean }[] {
  return command
    .split(PLACEHOLDER)
    .filter((part) => part !== '')
    .map((part) => ({ text: part, ph: /^"?<[^<>]+>"?$/.test(part) }));
}

export interface CliCommandCardProps {
  readonly title: string;
  readonly command: string;
  readonly note?: string;
}

/** CLI-only action: plain-text command, highlighted placeholders, copy (never execute). */
export function CliCommandCard({ title, command, note }: CliCommandCardProps) {
  const [notice, setNotice] = useState<{ tone: NoticeTone; text: string } | null>(null);
  useEffect(() => {
    if (!notice) return undefined;
    const t = setTimeout(() => setNotice(null), NOTICE_MS);
    return () => clearTimeout(t);
  }, [notice]);

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(command);
      setNotice({ tone: 'ok', text: '已复制 · 复制不等于执行' });
    } catch {
      setNotice({ tone: 'error', text: '复制失败，请手动选中命令' });
    }
  };

  return (
    <div className="qp-cli-card">
      <div className="qp-cli-head">
        <span className="qp-cli-title">
          <UiIcon icon={SquareTerminal} size={16} />
          <span>{title}</span>
        </span>
        <Button size="sm" onClick={() => void copy()}>
          <UiIcon icon={Copy} size={14} />
          <span>复制命令</span>
        </Button>
      </div>
      <pre className="qp-cli-code">
        <code>
          {splitPlaceholders(command).map((part, i) =>
            part.ph ? (
              <span key={i} className="qp-cli-ph">
                {part.text}
              </span>
            ) : (
              <span key={i}>{part.text}</span>
            ),
          )}
        </code>
      </pre>
      <div className="qp-cli-foot">
        <span>{note ?? '仅限本机终端执行；网页不会代为执行。高亮的占位参数须人工替换。'}</span>
        <Notice tone={notice?.tone ?? 'ok'} text={notice?.text ?? null} />
      </div>
    </div>
  );
}
