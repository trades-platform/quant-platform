import { cleanup } from '@testing-library/react';
import { afterEach } from 'vitest';

import { installDomShim, resetDomShim } from './domShim';

// Some suites run with `@vitest-environment node`; only DOM suites get the shim and RTL cleanup.
if (typeof document !== 'undefined') {
  installDomShim();
  afterEach(() => {
    cleanup();
    resetDomShim();
  });
}
