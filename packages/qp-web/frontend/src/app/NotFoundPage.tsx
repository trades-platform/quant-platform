import { ChevronRight } from 'lucide-react';
import { Link } from 'react-router';

import { PageMasthead } from '@/components/domain/PageMasthead';
import { UiIcon } from '@/components/ui/UiIcon';

export function NotFoundPage({ path }: { path: string }) {
  return (
    <section aria-label="未找到页面">
      <PageMasthead
        eyebrow="控制台路由"
        title="未找到页面"
        sub={
          <>
            路径 <code className="font-mono">{path}</code> 不是控制台页面。
          </>
        }
        actions={
          <Link to="/" className="qp-btn" data-variant="primary">
            <span>返回运行总览</span>
            <UiIcon icon={ChevronRight} size={14} />
          </Link>
        }
      />
    </section>
  );
}
