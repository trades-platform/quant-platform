import { useEffect, useState } from 'react';

import { fetchWebSettings, type WebSettingsDoc } from '@/lib/api';

/** The Tier 1 qp-web settings, read once per mount; null while loading or when unavailable (defaults apply). */
export function useWebSettings(): WebSettingsDoc | null {
  const [doc, setDoc] = useState<WebSettingsDoc | null>(null);
  useEffect(() => {
    const ctl = new AbortController();
    void fetchWebSettings(ctl.signal).then((r) => {
      if (!ctl.signal.aborted && r.ok) setDoc(r.value);
    });
    return () => ctl.abort();
  }, []);
  return doc;
}
