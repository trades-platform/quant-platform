import { Copy, SquareTerminal } from 'lucide-react';
import { useEffect, useState } from 'react';

import { Button } from '@/components/ui/Button';
import { Notice, type NoticeTone } from '@/components/ui/Notice';
import { UiIcon } from '@/components/ui/UiIcon';
import {
  CLI_STATUS,
  cliBarrierClose,
  cliResume,
  cliShutdownVerify,
  type CliBarrierInput,
  type CliResumeInput,
  type CliShutdownVerifyInput,
} from '@/lib/domain/cli';

const PLACEHOLDER = /("?<[^<>]+>"?)/g;
const NOTICE_MS = 4000;

/** Splits a command into plain text and `<placeholder>` runs that the operator must edit before running. */
export function splitPlaceholders(command: string): { readonly text: string; readonly ph: boolean }[] {
  return command
    .split(PLACEHOLDER)
    .filter((part) => part !== '')
    .map((part) => ({ text: part, ph: /^"?<[^<>]+>"?$/.test(part) }));
}

/** CLI-only actions (§4.6: zero buttons, zero routes) rendered from the `lib/domain/cli.ts` templates. */
export type CliCommandSpec =
  | { readonly kind: 'status' }
  | { readonly kind: 'resume'; readonly pause: CliResumeInput }
  | { readonly kind: 'barrier-close'; readonly barrier: CliBarrierInput }
  | { readonly kind: 'shutdown-verify'; readonly pause: CliShutdownVerifyInput };

export function cliCommand(spec: CliCommandSpec): string {
  switch (spec.kind) {
    case 'status':
      return CLI_STATUS;
    case 'resume':
      return cliResume(spec.pause);
    case 'barrier-close':
      return cliBarrierClose(spec.barrier);
    case 'shutdown-verify':
      return cliShutdownVerify(spec.pause);
  }
}

export const CLI_COPY_NOTE = '复制非执行：网页只复制命令文本，不会代为执行；请在本机终端替换高亮的占位参数后运行。';

export type CliCommandCardProps = {
  readonly title: string;
  readonly note?: string;
} & ({ readonly command: string; readonly spec?: never } | { readonly spec: CliCommandSpec; readonly command?: never });

/** CLI-only action: plain-text command, highlighted placeholders, copy (never execute). */
export function CliCommandCard({ title, note, ...src }: CliCommandCardProps) {
  const command = src.spec ? cliCommand(src.spec) : (src.command ?? '');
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
    <div className="qp-cli-card" data-testid="cli-command-card">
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
              <span key={i} className="qp-cli-ph" title="占位参数：须人工替换">
                {part.text}
              </span>
            ) : (
              <span key={i}>{part.text}</span>
            ),
          )}
        </code>
      </pre>
      <div className="qp-cli-foot">
        <span>{note ? `${note} · 复制非执行` : CLI_COPY_NOTE}</span>
        <Notice tone={notice?.tone ?? 'ok'} text={notice?.text ?? null} />
      </div>
    </div>
  );
}
