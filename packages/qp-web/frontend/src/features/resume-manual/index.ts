// Shared "解除 MANUAL 暂停" flow for strategy-detail, control and overview (§4.1 features/resume-manual).
// The dialog itself lives in components/domain so that domain-level callers (overview's TierAResumeDialog)
// can use it without breaking the features → components/domain layer fence.

export {
  ResumeManualDialog,
  resumePreviewKey,
  type ResumeManualDialogProps,
  type ResumeManualPause,
} from '@/components/domain/TierAResumeDialog';
export { buildResumeManualParams, confirmCheck, previewDeadline, previewExpired } from '@/lib/domain/preview';
export { resumeSecondLock, type ResumeSecondLockInput } from '@/lib/writes/submit';
