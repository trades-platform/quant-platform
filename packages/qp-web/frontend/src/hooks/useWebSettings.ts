import { useEffect, useState } from 'react';

import { fetchWebSettings, type WebSettingsDoc } from '@/lib/api';

export interface WebSettingsLoad {
  /** The read finished (successfully or not); `doc` is null when the settings are unavailable (defaults apply). */
  readonly loaded: boolean;
  readonly doc: WebSettingsDoc | null;
}

/** The Tier 1 qp-web settings, read once per mount, with whether the read has finished. */
export function useWebSettingsLoad(): WebSettingsLoad {
  const [state, setState] = useState<WebSettingsLoad>({ loaded: false, doc: null });
  useEffect(() => {
    const ctl = new AbortController();
    void fetchWebSettings(ctl.signal).then((r) => {
      if (!ctl.signal.aborted) setState({ loaded: true, doc: r.ok ? r.value : null });
    });
    return () => ctl.abort();
  }, []);
  return state;
}

/** The Tier 1 qp-web settings, read once per mount; null while loading or when unavailable (defaults apply). */
export function useWebSettings(): WebSettingsDoc | null {
  return useWebSettingsLoad().doc;
}
