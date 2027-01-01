import { createContext, useContext, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import type { ListedModel } from '@/api/model';
import type { ModelPickerState } from '@/components/modelAccess/useModelPicker';
import { useProviderCatalog } from '@/hooks/useProviderCatalog';
import {
  shouldShowUnpricedNoCapForListed,
  shouldShowUnpricedNoCapForModel,
  useIsPersonalApiKeyPicker,
} from '@/lib/dalton/personalCredentials';

const PersonalApiKeyPickerContext = createContext(false);

/**
 * Provides the personal API-key status once per `ModelPickerList` so row badges
 * read a single React Query cache subscription without prop-drilling through
 * upstream picker sub-components.
 */
export function PersonalApiKeyPickerProvider({
  picker,
  children,
}: {
  picker: ModelPickerState;
  children: ReactNode;
}) {
  const { entryFor } = useProviderCatalog();
  const entry = entryFor(picker.provider);
  const isLocal = entry?.dynamic_models === true;
  const isPersonalApiKey = useIsPersonalApiKeyPicker(picker.provider, entry, isLocal);
  return (
    <PersonalApiKeyPickerContext.Provider value={isPersonalApiKey}>
      {children}
    </PersonalApiKeyPickerContext.Provider>
  );
}

/**
 * Renders the upstream `TagBadge` ("无价格，不计入限额" / "Unpriced · excluded from cap")
 * only when the active picker runs on a member's personal API key for a built-in
 * catalog provider and the model row carries no known price.
 */
export function UnpricedNoCapBadge({
  picker,
  model,
  name,
}: {
  picker: ModelPickerState;
  model?: ListedModel;
  name?: string;
}) {
  const { t } = useTranslation();
  const isPersonalApiKey = useContext(PersonalApiKeyPickerContext);
  const show = model
    ? shouldShowUnpricedNoCapForListed(picker, model, isPersonalApiKey)
    : name
      ? shouldShowUnpricedNoCapForModel(picker, name, isPersonalApiKey)
      : false;
  if (!show) return null;
  return <TagBadge soft>{t('settings:modelAccess.models.unpricedNoCap')}</TagBadge>;
}
