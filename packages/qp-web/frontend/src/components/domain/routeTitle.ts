import { createContext } from 'react';

export const APP_TITLE = 'QP 平台控制台';

/**
 * TopBar slot that hosts the current route's h1. `undefined` = rendered outside the app shell (inline fallback);
 * `null` = shell present but the slot is not mounted yet.
 */
export const RouteTitleSlot = createContext<HTMLElement | null | undefined>(undefined);
