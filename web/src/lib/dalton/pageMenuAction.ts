import type { ComponentType, ReactNode } from 'react';
import type { PageView } from '@/packs/slots/filePanel';

/**
 * Optional overflow-menu face for a `PageAction`, mounted outside menu content
 * so stateful hooks (e.g. pending mutations) survive close and reopen.
 */
export interface PageMenuActionProps extends PageView {
  disabled?: boolean;
}

export type PageMenuOffer = ComponentType<{
  page: PageMenuActionProps;
  children: (item: ReactNode) => ReactNode;
}>;
