import { ScrollText } from 'lucide-react';

import { UiIcon } from '@/components/ui/UiIcon';

/** Plain-text log tail (never parsed as HTML), scrolled to its own box, with an explicit truncation note. */
export function LogViewer({ text, title = '日志尾部', truncatedNote }: { text: string | null | undefined; title?: string; truncatedNote?: string }) {
  const lines = text ? text.replace(/\n$/, '').split('\n') : [];
  return (
    <figure className="qp-log">
      <figcaption className="qp-log-head">
        <UiIcon icon={ScrollText} size={14} />
        <span>{title}</span>
        <span className="qp-log-meta">{lines.length} 行{truncatedNote ? ` · ${truncatedNote}` : ''}</span>
      </figcaption>
      {lines.length > 0 ? (
        <pre className="qp-log-body" tabIndex={0}>
          <code>{lines.join('\n')}</code>
        </pre>
      ) : (
        <p className="qp-log-empty">暂无日志输出</p>
      )}
    </figure>
  );
}
