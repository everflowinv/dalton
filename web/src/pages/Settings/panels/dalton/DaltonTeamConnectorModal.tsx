import { useId, useState, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Plus, Trash2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Loader } from '@/components/ui/loader';
import { ModalShell } from '@/components/ui/ModalShell';
import { SegmentedControl } from '@/components/ui/segmented-control';
import { Select } from '@/components/ui/select';
import { Textarea } from '@/components/ui/textarea';
import { Field, FieldError } from '@/components/mcp/McpPrimitives';
import { DaltonAdvancedFold, DaltonInlineNotice } from '@/components/dalton/primitives';
import { parseDeploymentSettingsError } from '@/lib/dalton/deploymentCredentials';
import {
  mapTeamConnectorValidationErrors,
  useCreateTeamConnectorMutation,
  useUpdateTeamConnectorMutation,
  type TeamConnectorAuth,
  type TeamConnectorFieldName,
  type TeamConnectorItem,
} from '@/lib/dalton/teamConnectors';
import {
  HEADER_CHOICES,
  choiceLabel,
  joinHeader,
  type HeaderChoiceId,
} from '@/pages/ChatAgent/components/mcp/mcpHeaderNames';
import { DESCRIPTION_MAX, serverNameError } from '@/pages/ChatAgent/components/mcp/mcpSchemas';

interface ConnectorHeaderRow {
  id: number;
  choice: HeaderChoiceId;
  customName: string;
  inner: string;
}

export interface ConflictReloadResult {
  revision: number;
  connector: TeamConnectorItem | null;
  found: boolean;
}

export interface DaltonTeamConnectorModalProps {
  mode: 'create' | 'edit';
  connector?: TeamConnectorItem | null;
  revision: number;
  reservedNames: readonly string[];
  existingNames: readonly string[];
  encryptionReady: boolean;
  onClose: () => void;
  onSaved: (message: string) => void;
  onConflict: () => Promise<ConflictReloadResult | null>;
  onNotFound: () => void;
}

function emptyPrimaryRow(): ConnectorHeaderRow {
  return { id: 0, choice: 'bearer', customName: '', inner: '' };
}

export function DaltonTeamConnectorModal({
  mode,
  connector,
  revision,
  reservedNames,
  existingNames,
  encryptionReady,
  onClose,
  onSaved,
  onConflict,
  onNotFound,
}: DaltonTeamConnectorModalProps) {
  const { t } = useTranslation();
  const isEdit = mode === 'edit' && Boolean(connector);

  const titleId = useId();
  const nameId = useId();
  const urlId = useId();
  const descId = useId();
  const authLabelId = useId();
  const tokenId = useId();

  const [name, setName] = useState(isEdit ? (connector?.name ?? '') : '');
  const [url, setUrl] = useState(isEdit ? (connector?.url ?? '') : '');
  const [description, setDescription] = useState(isEdit ? (connector?.description ?? '') : '');
  const [auth, setAuth] = useState<TeamConnectorAuth>(
    isEdit ? (connector?.auth ?? 'shared') : 'shared',
  );
  const [primaryHeader, setPrimaryHeader] = useState<ConnectorHeaderRow>(emptyPrimaryRow);
  const [extraRows, setExtraRows] = useState<ConnectorHeaderRow[]>([]);
  const [nextRowId, setNextRowId] = useState(1);
  const [isReloading, setIsReloading] = useState(false);
  const [fieldErrors, setFieldErrors] = useState<Partial<Record<TeamConnectorFieldName, string>>>({});
  const [formNotice, setFormNotice] = useState<{
    tone: 'warning' | 'error';
    text: string;
  } | null>(null);

  const createMutation = useCreateTeamConnectorMutation();
  const updateMutation = useUpdateTeamConnectorMutation();
  const isPending = createMutation.isPending || updateMutation.isPending || isReloading;

  const trimmedUrl = url.trim();
  const urlChanged = isEdit && connector ? trimmedUrl !== connector.url.trim() : false;
  const switchedToShared = isEdit && connector ? connector.auth !== 'shared' && auth === 'shared' : false;
  const requiresCredentials =
    auth === 'shared' && (!isEdit || urlChanged || switchedToShared);

  const clearFieldError = (field: TeamConnectorFieldName) => {
    setFieldErrors((prev) => {
      if (!prev[field]) return prev;
      const next = { ...prev };
      delete next[field];
      return next;
    });
  };

  const resetCredentials = () => {
    setPrimaryHeader(emptyPrimaryRow());
    setExtraRows([]);
  };

  const handleAddHeaderRow = () => {
    setExtraRows((prev) => [...prev, { id: nextRowId, choice: 'x-api-key', customName: '', inner: '' }]);
    setNextRowId((id) => id + 1);
    clearFieldError('headers');
  };

  const handleUpdateExtraRow = (
    id: number,
    patch: Partial<Pick<ConnectorHeaderRow, 'choice' | 'customName' | 'inner'>>,
  ) => {
    setExtraRows((prev) => prev.map((row) => (row.id === id ? { ...row, ...patch } : row)));
    clearFieldError('headers');
  };

  const handleRemoveExtraRow = (id: number) => {
    setExtraRows((prev) => prev.filter((row) => row.id !== id));
    clearFieldError('headers');
  };

  const handleSaveError = async (err: unknown) => {
    const parsed = parseDeploymentSettingsError(err);
    if (parsed.status === 409 && parsed.code === 'revision_conflict') {
      setIsReloading(true);
      try {
        const reloaded = await onConflict();
        if (!reloaded) {
          setFormNotice({
            tone: 'warning',
            text: t('settings:dalton.teamConnectors.conflictNotice'),
          });
          return;
        }
        if (!reloaded.found) {
          return;
        }
        if (reloaded.connector && isEdit) {
          setName(reloaded.connector.name);
          setUrl(reloaded.connector.url);
          setDescription(reloaded.connector.description);
          setAuth(reloaded.connector.auth);
        }
        resetCredentials();
        setFieldErrors({});
        setFormNotice({
          tone: 'warning',
          text: t('settings:dalton.teamConnectors.conflictReloadedNotice'),
        });
      } finally {
        setIsReloading(false);
      }
      return;
    }
    if (parsed.status === 422 && parsed.errors.length > 0) {
      const mapped = mapTeamConnectorValidationErrors(parsed.errors, t);
      setFieldErrors(mapped.fieldErrors);
      if (mapped.formError) {
        setFormNotice({ tone: 'error', text: mapped.formError });
      }
      return;
    }
    if (parsed.status === 403) {
      setFormNotice({
        tone: 'warning',
        text: t('settings:adminRequiredDesc'),
      });
      return;
    }
    if (parsed.status === 404) {
      onNotFound();
      return;
    }
    if (parsed.status === 503 && parsed.code === 'encryption_key_unconfigured') {
      setFormNotice({
        tone: 'warning',
        text: t('settings:dalton.dataSourceAccess.encryptionMissing'),
      });
      return;
    }
    setFormNotice({
      tone: 'error',
      text: t('settings:dalton.teamConnectors.saveError'),
    });
  };

  const validateAndBuildHeaders = (): {
    headers: Record<string, string> | undefined;
    error: string | null;
  } => {
    if (auth !== 'shared') {
      return { headers: undefined, error: null };
    }

    const out: Record<string, string> = {};
    const seen = new Set<string>();
    const allRows = [primaryHeader, ...extraRows];

    for (const row of allRows) {
      const trimmedCustom = row.customName.trim();
      const trimmedInner = row.inner.trim();
      if (row.choice === 'custom') {
        if (!trimmedCustom && !trimmedInner) continue;
        if (!trimmedCustom || !trimmedInner) {
          return {
            headers: undefined,
            error: t('settings:dalton.teamConnectors.errors.headerIncomplete'),
          };
        }
      } else if (!trimmedInner) {
        continue;
      }

      const { key, value } = joinHeader(row.choice, trimmedCustom, trimmedInner);
      const trimmedKey = key.trim();
      if (!trimmedKey || !value) {
        return {
          headers: undefined,
          error: t('settings:dalton.teamConnectors.errors.headerIncomplete'),
        };
      }
      const lower = trimmedKey.toLowerCase();
      if (seen.has(lower)) {
        return {
          headers: undefined,
          error: t('settings:dalton.teamConnectors.errors.headerDuplicateName', {
            name: trimmedKey,
          }),
        };
      }
      seen.add(lower);
      out[trimmedKey] = value;
    }

    if (Object.keys(out).length === 0) {
      if (requiresCredentials) {
        return {
          headers: undefined,
          error: t('settings:dalton.teamConnectors.errors.missingCredentials'),
        };
      }
      return { headers: undefined, error: null };
    }

    return { headers: out, error: null };
  };

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault();
    if (isPending || !encryptionReady) return;

    setFormNotice(null);
    const nextErrors: Partial<Record<TeamConnectorFieldName, string>> = {};
    const trimmedName = name.trim();
    const trimmedDesc = description.trim();
    const keepName = isEdit ? connector?.name : null;

    if (!trimmedName) {
      nextErrors.name = t('settings:dalton.teamConnectors.errors.nameRequired');
    } else if (serverNameError(trimmedName, keepName) !== null) {
      nextErrors.name = t('settings:dalton.teamConnectors.errors.invalidName');
    } else if (trimmedName !== keepName && reservedNames.includes(trimmedName)) {
      nextErrors.name = t('settings:dalton.teamConnectors.errors.reservedName');
    } else if (trimmedName !== keepName && existingNames.includes(trimmedName)) {
      nextErrors.name = t('settings:dalton.teamConnectors.errors.duplicateName');
    }

    if (!trimmedUrl) {
      nextErrors.url = t('settings:dalton.teamConnectors.errors.urlRequired');
    } else {
      try {
        const parsed = new URL(trimmedUrl);
        if (parsed.protocol !== 'https:') {
          nextErrors.url = t('settings:dalton.teamConnectors.errors.invalidUrl');
        }
      } catch {
        nextErrors.url = t('settings:dalton.teamConnectors.errors.invalidUrl');
      }
    }

    if (trimmedDesc.length > DESCRIPTION_MAX) {
      nextErrors.description = t('settings:dalton.teamConnectors.errors.descriptionTooLong');
    }

    const { headers, error: headersError } = validateAndBuildHeaders();
    if (headersError) {
      nextErrors.headers = headersError;
    }

    if (Object.keys(nextErrors).length > 0) {
      setFieldErrors(nextErrors);
      return;
    }

    setFieldErrors({});

    try {
      if (isEdit && connector) {
        await updateMutation.mutateAsync({
          connectorId: connector.id,
          payload: {
            expected_revision: revision,
            name: trimmedName,
            ...(urlChanged ? { url: trimmedUrl } : {}),
            auth,
            description: trimmedDesc,
            ...(auth === 'shared' && headers ? { headers } : {}),
          },
        });
      } else {
        await createMutation.mutateAsync({
          expected_revision: revision,
          name: trimmedName,
          url: trimmedUrl,
          auth,
          enabled: true,
          description: trimmedDesc,
          ...(auth === 'shared' && headers ? { headers } : {}),
        });
      }
      resetCredentials();
      onSaved(t('settings:dalton.teamConnectors.savedNotice'));
      onClose();
    } catch (err) {
      await handleSaveError(err);
    } finally {
      createMutation.reset();
      updateMutation.reset();
    }
  };

  const credentialHint = !isEdit
    ? t('settings:dalton.teamConnectors.tokenHintCreate')
    : urlChanged
      ? t('settings:dalton.teamConnectors.tokenHintUrlChanged')
      : switchedToShared
        ? t('settings:dalton.teamConnectors.tokenHintAuthSwitched')
        : t('settings:dalton.teamConnectors.tokenHintKeep');

  const formId = `${titleId}-form`;

  const footer = (
    <div className="flex justify-end gap-2">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        disabled={isPending}
        onClick={onClose}
        className="h-9 md:h-8"
      >
        {t('common.cancel')}
      </Button>
      <Button
        type="submit"
        form={formId}
        size="sm"
        disabled={isPending || !encryptionReady}
        className="inline-flex h-9 md:h-8 items-center gap-1.5"
        data-testid="team-connector-modal-submit"
      >
        {isPending && <Loader size={12} className="text-current" />}
        {isPending
          ? t('settings:dalton.teamConnectors.saving')
          : isEdit
            ? t('settings:dalton.teamConnectors.saveEdit')
            : t('settings:dalton.teamConnectors.saveCreate')}
      </Button>
    </div>
  );

  return (
    <ModalShell
      labelId={titleId}
      title={
        isEdit
          ? t('settings:dalton.teamConnectors.modalEditTitle')
          : t('settings:dalton.teamConnectors.modalCreateTitle')
      }
      subtitle={t('settings:dalton.teamConnectors.modalSubtitle')}
      onClose={onClose}
      closeDisabled={isPending}
      width="standard"
      keyboardAware
      footer={footer}
    >
      <form id={formId} onSubmit={handleSubmit} noValidate className="space-y-4">
        {formNotice && (
          <DaltonInlineNotice tone={formNotice.tone} testId="team-connector-modal-notice">
            {formNotice.text}
          </DaltonInlineNotice>
        )}

        <Field
          label={t('settings:dalton.teamConnectors.nameLabel')}
          hint={t('settings:dalton.teamConnectors.nameHint')}
          htmlFor={nameId}
        >
          <Input
            id={nameId}
            type="text"
            value={name}
            onChange={(e) => {
              setName(e.target.value);
              clearFieldError('name');
            }}
            placeholder={t('settings:dalton.teamConnectors.namePlaceholder')}
            disabled={isPending}
            aria-invalid={Boolean(fieldErrors.name) || undefined}
            className="h-9"
            data-testid="team-connector-name-input"
          />
          {fieldErrors.name && (
            <div data-testid="team-connector-error-name">
              <FieldError error={{ message: fieldErrors.name }} />
            </div>
          )}
        </Field>

        <Field label={t('settings:dalton.teamConnectors.urlLabel')} htmlFor={urlId}>
          <Input
            id={urlId}
            type="url"
            value={url}
            onChange={(e) => {
              const nextUrl = e.target.value;
              if (isEdit && nextUrl.trim() !== trimmedUrl) {
                resetCredentials();
              }
              setUrl(nextUrl);
              clearFieldError('url');
              clearFieldError('headers');
            }}
            placeholder={t('settings:dalton.teamConnectors.urlPlaceholder')}
            disabled={isPending}
            aria-invalid={Boolean(fieldErrors.url) || undefined}
            className="h-9"
            data-testid="team-connector-url-input"
          />
          {fieldErrors.url && (
            <div data-testid="team-connector-error-url">
              <FieldError error={{ message: fieldErrors.url }} />
            </div>
          )}
        </Field>

        <Field label={t('settings:dalton.teamConnectors.descriptionLabel')} htmlFor={descId}>
          <Textarea
            id={descId}
            value={description}
            onChange={(e) => {
              setDescription(e.target.value);
              clearFieldError('description');
            }}
            placeholder={t('settings:dalton.teamConnectors.descriptionPlaceholder')}
            maxLength={DESCRIPTION_MAX}
            rows={2}
            disabled={isPending}
            aria-invalid={Boolean(fieldErrors.description) || undefined}
            className="min-h-0 text-base sm:text-sm"
            data-testid="team-connector-description-input"
          />
          {fieldErrors.description && (
            <div data-testid="team-connector-error-description">
              <FieldError error={{ message: fieldErrors.description }} />
            </div>
          )}
        </Field>

        <div className="flex flex-col gap-1.5">
          <span
            id={authLabelId}
            className="text-xs font-medium"
            style={{ color: 'var(--color-text-secondary)' }}
          >
            {t('settings:dalton.teamConnectors.authLabel')}
          </span>
          <div>
            <SegmentedControl<TeamConnectorAuth>
              value={auth}
              onChange={(next) => {
                setAuth(next);
                clearFieldError('auth');
                clearFieldError('headers');
              }}
              labelledBy={authLabelId}
              disabled={isPending}
              options={[
                {
                  value: 'shared',
                  label: t('settings:dalton.teamConnectors.authShared'),
                  testId: 'team-connector-auth-shared',
                },
                {
                  value: 'member',
                  label: t('settings:dalton.teamConnectors.authMember'),
                  testId: 'team-connector-auth-member',
                },
              ]}
            />
          </div>
          {fieldErrors.auth && (
            <div data-testid="team-connector-error-auth">
              <FieldError error={{ message: fieldErrors.auth }} />
            </div>
          )}
        </div>

        {auth === 'shared' && (
          <div className="space-y-3">
            <Field
              label={t('settings:dalton.teamConnectors.tokenLabel')}
              hint={credentialHint}
              htmlFor={tokenId}
            >
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-[auto_1fr]">
                <Select
                  value={primaryHeader.choice}
                  onChange={(e) => {
                    setPrimaryHeader((prev) => ({
                      ...prev,
                      choice: e.target.value as HeaderChoiceId,
                    }));
                    clearFieldError('headers');
                  }}
                  aria-label={t('settings:dalton.teamConnectors.headerTypeLabel')}
                  disabled={isPending}
                  data-testid="team-connector-header-choice-primary"
                >
                  {HEADER_CHOICES.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.id === 'custom'
                        ? t('settings:dalton.teamConnectors.headerCustom')
                        : choiceLabel(c)}
                    </option>
                  ))}
                </Select>
                {primaryHeader.choice === 'custom' ? (
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                    <Input
                      type="text"
                      value={primaryHeader.customName}
                      onChange={(e) => {
                        setPrimaryHeader((prev) => ({ ...prev, customName: e.target.value }));
                        clearFieldError('headers');
                      }}
                      placeholder={t('settings:dalton.teamConnectors.headerNamePlaceholder')}
                      aria-label={t('settings:dalton.teamConnectors.headerNamePlaceholder')}
                      disabled={isPending}
                      className="h-9"
                      data-testid="team-connector-header-name-primary"
                    />
                    <Input
                      id={tokenId}
                      type="password"
                      autoComplete="new-password"
                      value={primaryHeader.inner}
                      onChange={(e) => {
                        setPrimaryHeader((prev) => ({ ...prev, inner: e.target.value }));
                        clearFieldError('headers');
                      }}
                      placeholder={t('settings:dalton.teamConnectors.tokenPlaceholder')}
                      disabled={isPending}
                      aria-invalid={Boolean(fieldErrors.headers) || undefined}
                      className="h-9"
                      data-testid="team-connector-token-input"
                    />
                  </div>
                ) : (
                  <Input
                    id={tokenId}
                    type="password"
                    autoComplete="new-password"
                    value={primaryHeader.inner}
                    onChange={(e) => {
                      setPrimaryHeader((prev) => ({ ...prev, inner: e.target.value }));
                      clearFieldError('headers');
                    }}
                    placeholder={t('settings:dalton.teamConnectors.tokenPlaceholder')}
                    disabled={isPending}
                    aria-invalid={Boolean(fieldErrors.headers) || undefined}
                    className="h-9"
                    data-testid="team-connector-token-input"
                  />
                )}
              </div>
              {fieldErrors.headers && (
                <div data-testid="team-connector-error-headers">
                  <FieldError error={{ message: fieldErrors.headers }} />
                </div>
              )}
            </Field>

            <DaltonAdvancedFold
              label={t('settings:dalton.teamConnectors.advancedHeaders')}
              testId="team-connector-advanced-headers"
            >
              <p className="text-xs text-[var(--color-text-tertiary)]">
                {t('settings:dalton.teamConnectors.advancedHeadersDesc')}
              </p>
              <div className="space-y-2">
                {extraRows.map((row, idx) => (
                  <div
                    key={row.id}
                    className="grid grid-cols-1 gap-2 sm:grid-cols-[auto_1fr_auto] sm:items-center"
                  >
                    <Select
                      value={row.choice}
                      onChange={(e) =>
                        handleUpdateExtraRow(row.id, { choice: e.target.value as HeaderChoiceId })
                      }
                      aria-label={t('settings:dalton.teamConnectors.headerTypeLabel')}
                      disabled={isPending}
                      data-testid={`team-connector-header-choice-${idx}`}
                    >
                      {HEADER_CHOICES.map((c) => (
                        <option key={c.id} value={c.id}>
                          {c.id === 'custom'
                            ? t('settings:dalton.teamConnectors.headerCustom')
                            : choiceLabel(c)}
                        </option>
                      ))}
                    </Select>
                    <div
                      className={
                        row.choice === 'custom'
                          ? 'grid grid-cols-1 gap-2 sm:grid-cols-2'
                          : 'grid grid-cols-1'
                      }
                    >
                      {row.choice === 'custom' && (
                        <Input
                          type="text"
                          value={row.customName}
                          onChange={(e) =>
                            handleUpdateExtraRow(row.id, { customName: e.target.value })
                          }
                          placeholder={t('settings:dalton.teamConnectors.headerNamePlaceholder')}
                          aria-label={t('settings:dalton.teamConnectors.headerNamePlaceholder')}
                          disabled={isPending}
                          className="h-9"
                          data-testid={`team-connector-header-name-${idx}`}
                        />
                      )}
                      <Input
                        type="password"
                        autoComplete="new-password"
                        value={row.inner}
                        onChange={(e) => handleUpdateExtraRow(row.id, { inner: e.target.value })}
                        placeholder={t('settings:dalton.teamConnectors.headerValuePlaceholder')}
                        aria-label={t('settings:dalton.teamConnectors.headerValuePlaceholder')}
                        disabled={isPending}
                        className="h-9"
                        data-testid={`team-connector-header-value-${idx}`}
                      />
                    </div>
                    <Button
                      type="button"
                      variant="ghost"
                      size="icon"
                      onClick={() => handleRemoveExtraRow(row.id)}
                      disabled={isPending}
                      aria-label={t('settings:dalton.teamConnectors.removeHeader')}
                      className="tap-target h-9 w-9 justify-self-end md:h-8 md:w-8"
                      data-testid={`team-connector-header-remove-${idx}`}
                    >
                      <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    </Button>
                  </div>
                ))}
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  onClick={handleAddHeaderRow}
                  disabled={isPending}
                  className="tap-target h-9 gap-1.5 md:h-8"
                  data-testid="team-connector-add-header"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  {t('settings:dalton.teamConnectors.addHeader')}
                </Button>
              </div>
            </DaltonAdvancedFold>
          </div>
        )}
      </form>
    </ModalShell>
  );
}

export default DaltonTeamConnectorModal;
