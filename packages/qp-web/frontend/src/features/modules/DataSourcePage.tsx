import { Link } from 'react-router';

import { PageMasthead } from '@/components/domain/PageMasthead';
import { DATA_MODULE_HREF } from '@/lib/domain';

/** `/modules/data/sources/:sourceId`: one qp-data market-data source (id already validated by the route matcher). */
export function DataSourcePage({ sourceId }: { sourceId: string }) {
  return (
    <section aria-label={`行情源 ${sourceId}`} className="qp-page" data-testid="data-source-page">
      <PageMasthead
        eyebrow={
          <>
            <Link to="/modules" className="qp-section-link">
              内部模块
            </Link>
            <span className="qp-route-sep" aria-hidden="true">
              /
            </span>
            <Link to={DATA_MODULE_HREF} className="qp-section-link">
              qp-data
            </Link>
          </>
        }
        title={sourceId}
      />
    </section>
  );
}
