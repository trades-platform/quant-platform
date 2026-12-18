// Request key generation, SHA-256 body digest, and single-use frozen write envelopes (§4.7).

import { wireJson } from '@/lib/json';
import type { WriteBody, WriteContext } from '@/types/wire';

export type WriteRoutePath =
  | 'pause'
  | 'freeze'
  | 'withdraw'
  | 'shutdown'
  | 'shutdown-abort'
  | 'data-restart'
  | 'data-maint'
  | 'resume-manual'
  | 'strat-deploy'
  | 'strat-switch'
  | 'strat-start'
  | 'strat-stop'
  | 'strat-restart';

export function newRequestKey(rand: () => string = () => globalThis.crypto.randomUUID()): string {
  return `web.${rand()}`;
}

export async function sha256Hex(text: string): Promise<string> {
  const bytes = new TextEncoder().encode(text);
  const digest = await globalThis.crypto.subtle.digest('SHA-256', bytes);
  const view = new Uint8Array(digest);
  let hex = '';
  for (let i = 0; i < view.length; i += 1) {
    hex += (view[i] ?? 0).toString(16).padStart(2, '0');
  }
  return hex;
}

export interface FrozenEnvelope<P = Readonly<Record<string, unknown>>> {
  readonly route: WriteRoutePath;
  readonly action: string;
  readonly body: WriteBody<P>;
  readonly bodyJson: string;
  sent: boolean;
}

export interface FreezeEnvelopeInput<P> {
  readonly route: WriteRoutePath;
  readonly action?: string;
  readonly ctx: WriteContext;
  readonly scopeKey: string;
  readonly params: P;
  readonly requestKey?: string;
  readonly rand?: () => string;
}

/**
 * Freeze a write envelope when the operator opens the confirm dialog.
 * - Body keys are strictly { ctx, request_key, scope_key, params }.
 * - Validated through wireJson() immediately (rejects any JS number).
 * - Can only be marked sent once.
 */
export function freezeEnvelope<P>(input: FreezeEnvelopeInput<P>): FrozenEnvelope<P> {
  const requestKey = input.requestKey ?? newRequestKey(input.rand);
  const body: WriteBody<P> = Object.freeze({
    ctx: Object.freeze({
      env: input.ctx.env,
      execution_group: input.ctx.execution_group,
      db_id: input.ctx.db_id,
      boot_seq: input.ctx.boot_seq,
    }),
    request_key: requestKey,
    scope_key: input.scopeKey,
    params: input.params,
  });
  const bodyJson = wireJson(body);
  return {
    route: input.route,
    action: input.action ?? input.route,
    body,
    bodyJson,
    sent: false,
  };
}

export function consumeEnvelope<P>(env: FrozenEnvelope<P>): WriteBody<P> {
  if (env.sent) {
    throw new Error(`FrozenEnvelope already sent (${env.body.request_key}); never reuse a request_key`);
  }
  env.sent = true;
  return env.body;
}
