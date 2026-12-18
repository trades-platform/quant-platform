import { Link } from 'react-router';

import { PageMasthead } from '@/components/domain/PageMasthead';

/** `/modules/data`: qp-data internals. */
export function DataModulePage() {
  return (
    <section aria-label="qp-data 内部" className="qp-page" data-testid="data-module-page">
      <PageMasthead
        eyebrow={
          <Link to="/modules" className="qp-section-link">
            内部模块
          </Link>
        }
        title="qp-data 内部"
      />
    </section>
  );
}
