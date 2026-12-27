import type { StructuredError } from '@/utils/rateLimitError';

type Translate = (key: string) => string;

export interface DaltonResumeRefusal {
  banner: string | StructuredError;
  answered: boolean;
}

const matchesCode = (errorInfo: Record<string, unknown> | undefined, target: string): boolean =>
  errorInfo?.type === target || errorInfo?.code === target;

/** Whether `errorInfo` is Dalton's `catalog_route_changed` compare-and-reject refusal. */
export const isCatalogRouteChanged = (errorInfo: Record<string, unknown> | undefined): boolean =>
  matchesCode(errorInfo, 'catalog_route_changed');

/**
 * Localized failure handling for Dalton resume-verification error codes
 * (`resume_verification_unavailable` and `catalog_route_changed`), patterned
 * after `channelSettledRefusalNotice`. Returns `null` for non-matching errors.
 */
export function daltonResumeRefusal(
  errorInfo: Record<string, unknown> | undefined,
  t: Translate,
): DaltonResumeRefusal | null {
  if (matchesCode(errorInfo, 'resume_verification_unavailable')) {
    return {
      banner: t('chatView:chat.resumeVerificationUnavailable'),
      answered: false,
    };
  }
  if (matchesCode(errorInfo, 'catalog_route_changed')) {
    return {
      banner: {
        message: t('chatView:chat.catalogRouteChanged'),
        kind: 'notice',
      },
      answered: true,
    };
  }
  return null;
}
