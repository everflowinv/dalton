import { lazy, Suspense, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Plus } from 'lucide-react';
import { Button } from '@/components/ui/button';
import ConfirmDialog from '@/components/ui/confirm-dialog';
import { ToggleSwitch } from '@/components/ui/switch';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import {
  DaltonInlineNotice,
  DaltonLoadingRow,
  DaltonRefreshButton,
  DaltonSettingsCard,
  DaltonStatusBadge,
} from '@/components/dalton/primitives';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import {
  fetchResearchSourceAccess,
  parseDeploymentSettingsError,
  updateResearchSourceAccess,
  type ResearchSourceAccessItem,
  type ResearchSourceAccessResponse,
} from '@/lib/dalton/deploymentCredentials';
import {
  invalidateTeamConnectorQueries,
  useDeleteTeamConnectorMutation,
  useTeamConnectorsQuery,
  useUpdateTeamConnectorMutation,
  type TeamConnectorItem,
} from '@/lib/dalton/teamConnectors';
import { AnimatePresence } from '@/lib/framer';
import { queryKeys } from '@/lib/queryKeys';
import type { ConflictReloadResult } from './DaltonTeamConnectorModal';

const DaltonTeamConnectorModal = lazy(() => import('./DaltonTeamConnectorModal'));

function localizedLabel(item: ResearchSourceAccessItem, isZh: boolean): string {
  return (isZh ? item.label_zh : item.label_en) || item.source_id;
}

function localizedDescription(item: ResearchSourceAccessItem, isZh: boolean): string {
  return (isZh ? item.description_zh : item.description_en) || '';
}

type FeedbackNotice = {
  tone: 'success' | 'warning' | 'error';
  text: string;
};

type ConnectorModalState =
  | {
      mode: 'create';
      revision: number;
    }
  | {
      mode: 'edit';
      connectorId: string;
      connector: TeamConnectorItem;
      revision: number;
    }
  | null;

export function DaltonDataSourceAccessPanel() {
  const { t, i18n } = useTranslation();
  const queryClient = useQueryClient();
  const identity = useCallerIdentity();
  const isAdmin = identity.status === 'ready' && identity.tier === 'admin';
  const isMultiUser = identity.isMultiUserAuth;
  const isZh = (i18n.resolvedLanguage || i18n.language || '').toLowerCase().startsWith('zh');

  const [pendingSourceId, setPendingSourceId] = useState<string | null>(null);
  const [pendingConnectorId, setPendingConnectorId] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<FeedbackNotice | null>(null);
  const [teamFeedback, setTeamFeedback] = useState<FeedbackNotice | null>(null);
  const [modalState, setModalState] = useState<ConnectorModalState>(null);
  const [deleteTarget, setDeleteTarget] = useState<TeamConnectorItem | null>(null);

  const query = useQuery<ResearchSourceAccessResponse>({
    queryKey: queryKeys.dalton.researchSourceAccess(),
    queryFn: fetchResearchSourceAccess,
    enabled: isAdmin,
    staleTime: 15_000,
  });

  const teamQuery = useTeamConnectorsQuery({
    enabled: isAdmin && isMultiUser,
  });

  const updateTeamConnectorMutation = useUpdateTeamConnectorMutation();
  const deleteTeamConnectorMutation = useDeleteTeamConnectorMutation();

  const mutation = useMutation({
    mutationFn: async (vars: {
      sourceId: string;
      nextValue: boolean | null;
      expectedRevision: number;
      origin: 'builtin' | 'team';
    }) => {
      if (vars.origin === 'team') {
        setPendingConnectorId(vars.sourceId);
        setTeamFeedback(null);
      } else {
        setPendingSourceId(vars.sourceId);
        setFeedback(null);
      }
      return updateResearchSourceAccess({
        expected_revision: vars.expectedRevision,
        overrides: { [vars.sourceId]: vars.nextValue },
      });
    },
    onSuccess: async (res, vars) => {
      queryClient.setQueryData<ResearchSourceAccessResponse>(
        queryKeys.dalton.researchSourceAccess(),
        (prev) => ({
          revision: res.revision,
          encryption_configured: prev?.encryption_configured ?? true,
          sources: res.sources,
        }),
      );
      if (isMultiUser) {
        await queryClient.invalidateQueries({ queryKey: queryKeys.dalton.teamConnectors() });
      }
      if (vars.origin === 'team') {
        setTeamFeedback({
          tone: 'success',
          text: t('settings:dalton.teamConnectors.savedNotice'),
        });
      } else {
        setFeedback({
          tone: 'success',
          text: t('settings:dalton.dataSourceAccess.savedNotice'),
        });
      }
    },
    onError: async (err, vars) => {
      const parsed = parseDeploymentSettingsError(err);
      const setTargetFeedback = vars.origin === 'team' ? setTeamFeedback : setFeedback;
      if (parsed.status === 409 && parsed.code === 'revision_conflict') {
        if (isMultiUser) {
          await invalidateTeamConnectorQueries(queryClient);
        } else {
          await queryClient.invalidateQueries({ queryKey: queryKeys.dalton.researchSourceAccess() });
        }
        setTargetFeedback({
          tone: 'warning',
          text:
            vars.origin === 'team'
              ? t('settings:dalton.teamConnectors.conflictNotice')
              : t('settings:dalton.dataSourceAccess.conflictNotice'),
        });
        return;
      }
      if (parsed.status === 503 && parsed.code === 'encryption_key_unconfigured') {
        setTargetFeedback({
          tone: 'warning',
          text: t('settings:dalton.dataSourceAccess.encryptionMissing'),
        });
        return;
      }
      if (parsed.status === 403) {
        setTargetFeedback({
          tone: 'warning',
          text: t('settings:adminRequiredDesc'),
        });
        return;
      }
      setTargetFeedback({
        tone: 'error',
        text:
          vars.origin === 'team'
            ? t('settings:dalton.teamConnectors.saveError')
            : t('settings:dalton.dataSourceAccess.saveError'),
      });
    },
    onSettled: (_data, _err, vars) => {
      if (vars.origin === 'team') {
        setPendingConnectorId(null);
      } else {
        setPendingSourceId(null);
      }
    },
  });

  const handleTeamError = async (err: unknown) => {
    const parsed = parseDeploymentSettingsError(err);
    if (parsed.status === 409 && parsed.code === 'revision_conflict') {
      await invalidateTeamConnectorQueries(queryClient);
      setTeamFeedback({
        tone: 'warning',
        text: t('settings:dalton.teamConnectors.conflictNotice'),
      });
      return;
    }
    if (parsed.status === 404) {
      await invalidateTeamConnectorQueries(queryClient);
      setTeamFeedback({
        tone: 'warning',
        text: t('settings:dalton.teamConnectors.notFoundNotice'),
      });
      return;
    }
    if (parsed.status === 503 && parsed.code === 'encryption_key_unconfigured') {
      setTeamFeedback({
        tone: 'warning',
        text: t('settings:dalton.dataSourceAccess.encryptionMissing'),
      });
      return;
    }
    if (parsed.status === 403) {
      setTeamFeedback({
        tone: 'warning',
        text: t('settings:adminRequiredDesc'),
      });
      return;
    }
    setTeamFeedback({
      tone: 'error',
      text: t('settings:dalton.teamConnectors.saveError'),
    });
  };

  if (identity.status === 'loading') {
    return (
      <div id="dalton-data-source-access" className="space-y-6">
        <DaltonSettingsCard title={t('settings:section.dataSourceAccess')}>
          <DaltonLoadingRow label={t('common.loading', { defaultValue: 'Loading...' })} />
        </DaltonSettingsCard>
      </div>
    );
  }

  if (!isAdmin) {
    return (
      <div id="dalton-data-source-access" className="space-y-6">
        <DaltonSettingsCard title={t('settings:section.dataSourceAccess')}>
          <DaltonInlineNotice tone="info" testId="data-source-access-admin-only">
            {t('settings:dalton.dataSourceAccess.adminOnlyNotice')}
          </DaltonInlineNotice>
        </DaltonSettingsCard>
      </div>
    );
  }

  const encryptionReady = query.data?.encryption_configured ?? true;
  const teamBusy =
    updateTeamConnectorMutation.isPending ||
    deleteTeamConnectorMutation.isPending ||
    mutation.isPending;

  const handleModalConflict = async (): Promise<ConflictReloadResult | null> => {
    const [teamResult] = await Promise.all([teamQuery.refetch(), query.refetch()]);
    const latest = teamResult.data;
    if (teamResult.isError || !latest) return null;
    if (modalState?.mode === 'edit') {
      const found = latest.connectors.find((c) => c.id === modalState.connectorId) ?? null;
      if (!found) {
        setModalState(null);
        setTeamFeedback({
          tone: 'warning',
          text: t('settings:dalton.teamConnectors.notFoundNotice'),
        });
        return { revision: latest.revision, connector: null, found: false };
      }
      setModalState({
        mode: 'edit',
        connectorId: found.id,
        connector: found,
        revision: latest.revision,
      });
      return { revision: latest.revision, connector: found, found: true };
    }
    if (modalState?.mode === 'create') {
      setModalState({ mode: 'create', revision: latest.revision });
      return { revision: latest.revision, connector: null, found: true };
    }
    return null;
  };

  const handleToggle = (item: ResearchSourceAccessItem) => {
    if (!query.data || !encryptionReady || teamBusy) return;
    mutation.mutate({
      sourceId: item.source_id,
      nextValue: !item.external_readable,
      expectedRevision: query.data.revision,
      origin: 'builtin',
    });
  };

  const handleReset = (item: ResearchSourceAccessItem) => {
    if (!query.data || !encryptionReady || teamBusy) return;
    mutation.mutate({
      sourceId: item.source_id,
      nextValue: null,
      expectedRevision: query.data.revision,
      origin: 'builtin',
    });
  };

  const handleTeamEnabledToggle = (item: TeamConnectorItem) => {
    if (!teamQuery.data || !encryptionReady || teamBusy) return;
    setPendingConnectorId(item.id);
    setTeamFeedback(null);
    updateTeamConnectorMutation.mutate(
      {
        connectorId: item.id,
        payload: {
          expected_revision: teamQuery.data.revision,
          enabled: !item.enabled,
        },
      },
      {
        onSuccess: () => {
          setTeamFeedback({
            tone: 'success',
            text: t('settings:dalton.teamConnectors.savedNotice'),
          });
        },
        onError: handleTeamError,
        onSettled: () => {
          updateTeamConnectorMutation.reset();
          setPendingConnectorId(null);
        },
      },
    );
  };

  const handleTeamExternalToggle = (item: TeamConnectorItem) => {
    if (!teamQuery.data || !encryptionReady || teamBusy) return;
    mutation.mutate({
      sourceId: item.id,
      nextValue: !item.external_readable,
      expectedRevision: teamQuery.data.revision,
      origin: 'team',
    });
  };

  const handleConfirmDelete = async () => {
    if (!deleteTarget || !teamQuery.data || !encryptionReady || deleteTeamConnectorMutation.isPending) {
      return;
    }
    const target = deleteTarget;
    setPendingConnectorId(target.id);
    setTeamFeedback(null);
    try {
      await deleteTeamConnectorMutation.mutateAsync({
        connectorId: target.id,
        payload: { expected_revision: teamQuery.data.revision },
      });
      setTeamFeedback({
        tone: 'success',
        text: t('settings:dalton.teamConnectors.deletedNotice', { name: target.name }),
      });
    } catch (err) {
      await handleTeamError(err);
    } finally {
      setPendingConnectorId(null);
    }
  };

  const renderBuiltInCard = () => {
    if (query.isPending) {
      return (
        <DaltonSettingsCard title={t('settings:section.dataSourceAccess')}>
          <DaltonLoadingRow label={t('common.loading', { defaultValue: 'Loading...' })} />
        </DaltonSettingsCard>
      );
    }

    if (!query.data) {
      return (
        <DaltonSettingsCard
          title={t('settings:section.dataSourceAccess')}
          action={
            <DaltonRefreshButton
              onClick={() => {
                void query.refetch();
              }}
              busy={query.isFetching}
            />
          }
        >
          <DaltonInlineNotice tone="error" testId="data-source-access-load-error">
            {t('settings:dalton.dataSourceAccess.loadError')}
          </DaltonInlineNotice>
        </DaltonSettingsCard>
      );
    }

    const { sources } = query.data;

    return (
      <DaltonSettingsCard
        title={t('settings:dalton.dataSourceAccess.cardTitle')}
        description={t('settings:dalton.dataSourceAccess.cardDesc')}
        action={
          <DaltonRefreshButton
            onClick={() => {
              setFeedback(null);
              void query.refetch();
            }}
            busy={query.isFetching}
          />
        }
      >
        <div className="space-y-4">
          <DaltonInlineNotice tone="info" testId="data-source-access-policy-note">
            {t('settings:dalton.dataSourceAccess.policyNote')}
          </DaltonInlineNotice>

          {!encryptionReady && (
            <DaltonInlineNotice tone="warning" testId="data-source-access-encryption-missing">
              {t('settings:dalton.dataSourceAccess.encryptionMissing')}
            </DaltonInlineNotice>
          )}

          {feedback && (
            <DaltonInlineNotice tone={feedback.tone} testId="data-source-access-feedback">
              {feedback.text}
            </DaltonInlineNotice>
          )}

          {sources.length === 0 ? (
            <p
              className="py-4 text-sm text-[var(--color-text-secondary)]"
              data-testid="data-source-access-empty"
            >
              {t('settings:dalton.dataSourceAccess.emptyList')}
            </p>
          ) : (
            <div className="divide-y divide-[var(--color-border-muted)]" data-testid="data-source-access-list">
              {sources.map((item) => {
                const label = localizedLabel(item, isZh);
                const desc = localizedDescription(item, isZh);
                const switchId = `data-source-access-switch-${item.source_id}`;
                const descId = desc ? `data-source-access-desc-${item.source_id}` : undefined;
                const isRowBusy = pendingSourceId === item.source_id;
                const defaultLabel = item.default_external_readable
                  ? t('settings:dalton.dataSourceAccess.defaultOpen')
                  : t('settings:dalton.dataSourceAccess.defaultTeamOnly');

                return (
                  <div
                    key={item.source_id}
                    className="flex flex-col gap-3 py-3.5 sm:flex-row sm:items-center sm:justify-between"
                    data-testid={`data-source-row-${item.source_id}`}
                  >
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex flex-wrap items-center gap-2">
                        <label
                          htmlFor={switchId}
                          className="text-sm font-medium text-[var(--color-text-primary)]"
                        >
                          {label}
                        </label>
                        <code className="rounded bg-[var(--color-bg-elevated)] px-1.5 py-0.5 text-[11px] text-[var(--color-text-secondary)]">
                          {item.source_id}
                        </code>
                        {item.is_extra_plugin && (
                          <DaltonStatusBadge
                            tone="accent"
                            label={t('settings:dalton.dataSourceAccess.pluginBadge')}
                            testId={`data-source-plugin-badge-${item.source_id}`}
                          />
                        )}
                        <DaltonStatusBadge
                          tone={item.overridden ? 'success' : 'neutral'}
                          label={
                            item.overridden
                              ? t('settings:dalton.dataSourceAccess.sourceAdminOverride')
                              : defaultLabel
                          }
                          testId={`data-source-origin-badge-${item.source_id}`}
                        />
                      </div>
                      {desc && (
                        <p id={descId} className="text-xs text-[var(--color-text-secondary)]">
                          {desc}
                        </p>
                      )}
                    </div>

                    <div className="flex shrink-0 items-center gap-3">
                      {item.overridden && (
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={!encryptionReady || teamBusy}
                          onClick={() => handleReset(item)}
                          data-testid={`data-source-reset-${item.source_id}`}
                        >
                          {t('settings:dalton.dataSourceAccess.resetDefault')}
                        </Button>
                      )}
                      <div className="flex items-center gap-2">
                        <span className="text-xs text-[var(--color-text-secondary)]">
                          {t('settings:dalton.dataSourceAccess.toggleLabel')}
                        </span>
                        <ToggleSwitch
                          id={switchId}
                          checked={item.external_readable}
                          onChange={() => handleToggle(item)}
                          disabled={!encryptionReady || teamBusy}
                          ariaLabel={`${label} — ${t('settings:dalton.dataSourceAccess.toggleLabel')}`}
                          ariaDescribedBy={descId}
                          ariaBusy={isRowBusy}
                          testId={`data-source-toggle-${item.source_id}`}
                        />
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </DaltonSettingsCard>
    );
  };

  const renderTeamConnectorsCard = () => {
    const connectors = teamQuery.data?.connectors ?? [];
    const headerActions = (
      <div className="flex items-center gap-1.5">
        <DaltonRefreshButton
          onClick={() => {
            setTeamFeedback(null);
            void teamQuery.refetch();
          }}
          busy={teamQuery.isFetching}
        />
        {connectors.length > 0 && (
          <Button
            type="button"
            variant="outline"
            size="sm"
            disabled={!encryptionReady || !teamQuery.data}
            onClick={() => {
              if (!teamQuery.data) return;
              setTeamFeedback(null);
              setModalState({ mode: 'create', revision: teamQuery.data.revision });
            }}
            className="tap-target h-9 gap-1 md:h-8"
            data-testid="team-connectors-add-button"
          >
            <Plus className="h-3.5 w-3.5" aria-hidden="true" />
            {t('settings:dalton.teamConnectors.addButton')}
          </Button>
        )}
      </div>
    );

    return (
      <DaltonSettingsCard
        testId="team-connectors-card"
        title={t('settings:dalton.teamConnectors.cardTitle')}
        description={t('settings:dalton.teamConnectors.cardDesc')}
        action={headerActions}
      >
        <div className="space-y-4">
          {teamFeedback && (
            <DaltonInlineNotice tone={teamFeedback.tone} testId="team-connectors-feedback">
              {teamFeedback.text}
            </DaltonInlineNotice>
          )}

          {teamQuery.isPending ? (
            <DaltonLoadingRow label={t('common.loading', { defaultValue: 'Loading...' })} />
          ) : !teamQuery.data ? (
            <DaltonInlineNotice tone="error" testId="team-connectors-load-error">
              {t('settings:dalton.teamConnectors.loadError')}
            </DaltonInlineNotice>
          ) : connectors.length === 0 ? (
            <div
              className="flex flex-col items-start gap-3 py-4 sm:flex-row sm:items-center sm:justify-between"
              data-testid="team-connectors-empty"
            >
              <p className="text-sm text-[var(--color-text-secondary)]">
                {t('settings:dalton.teamConnectors.emptyDesc')}
              </p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                disabled={!encryptionReady}
                onClick={() => {
                  if (!teamQuery.data) return;
                  setTeamFeedback(null);
                  setModalState({ mode: 'create', revision: teamQuery.data.revision });
                }}
                className="tap-target h-9 gap-1.5 md:h-8"
                data-testid="team-connectors-empty-add-button"
              >
                <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                {t('settings:dalton.teamConnectors.addButton')}
              </Button>
            </div>
          ) : (
            <div className="divide-y divide-[var(--color-border-muted)]" data-testid="team-connectors-list">
              {connectors.map((item) => {
                const isRowBusy = pendingConnectorId === item.id;
                const enabledSwitchId = `team-connector-enabled-switch-${item.id}`;
                const externalSwitchId = `team-connector-external-switch-${item.id}`;
                const authLabel =
                  item.auth === 'shared'
                    ? t('settings:dalton.teamConnectors.authShared')
                    : t('settings:dalton.teamConnectors.authMember');

                return (
                  <div
                    key={item.id}
                    className="flex flex-col gap-3 py-3.5 sm:flex-row sm:items-center sm:justify-between"
                    data-testid={`team-connector-row-${item.id}`}
                  >
                    <div className="min-w-0 flex-1 space-y-1">
                      <div className="flex min-w-0 flex-wrap items-center gap-2">
                        <span className="min-w-0 [overflow-wrap:anywhere] text-sm font-medium text-[var(--color-text-primary)]">
                          {item.name}
                        </span>
                        <span data-testid={`team-connector-auth-badge-${item.id}`}>
                          <TagBadge>{authLabel}</TagBadge>
                        </span>
                        {!item.enabled && (
                          <TagBadge tone="warning">
                            {t('settings:dalton.teamConnectors.disabledBadge')}
                          </TagBadge>
                        )}
                      </div>
                      <p className="min-w-0 [overflow-wrap:anywhere] text-xs text-[var(--color-text-tertiary)]">
                        {item.url}
                      </p>
                      {item.description && (
                        <p className="min-w-0 [overflow-wrap:anywhere] text-xs text-[var(--color-text-secondary)]">
                          {item.description}
                        </p>
                      )}
                    </div>

                    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 shrink-0">
                      <div className="flex items-center gap-2">
                        <label
                          htmlFor={enabledSwitchId}
                          className="text-xs text-[var(--color-text-secondary)]"
                        >
                          {t('settings:dalton.teamConnectors.enabledLabel')}
                        </label>
                        <ToggleSwitch
                          id={enabledSwitchId}
                          checked={item.enabled}
                          onChange={() => handleTeamEnabledToggle(item)}
                          disabled={!encryptionReady || teamBusy}
                          ariaLabel={`${item.name} — ${t('settings:dalton.teamConnectors.enabledLabel')}`}
                          ariaBusy={isRowBusy}
                          testId={`team-connector-enabled-toggle-${item.id}`}
                        />
                      </div>

                      <div className="flex items-center gap-2">
                        <label
                          htmlFor={externalSwitchId}
                          className="text-xs text-[var(--color-text-secondary)]"
                        >
                          {t('settings:dalton.teamConnectors.externalLabel')}
                        </label>
                        <ToggleSwitch
                          id={externalSwitchId}
                          checked={item.external_readable}
                          onChange={() => handleTeamExternalToggle(item)}
                          disabled={!encryptionReady || teamBusy}
                          ariaLabel={`${item.name} — ${t('settings:dalton.teamConnectors.externalLabel')}`}
                          ariaBusy={isRowBusy}
                          testId={`team-connector-external-toggle-${item.id}`}
                        />
                      </div>

                      <div className="flex items-center gap-1">
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={!encryptionReady || teamBusy}
                          onClick={() => {
                            if (!teamQuery.data) return;
                            setTeamFeedback(null);
                            setModalState({
                              mode: 'edit',
                              connectorId: item.id,
                              connector: item,
                              revision: teamQuery.data.revision,
                            });
                          }}
                          className="tap-target h-9 px-2 text-xs md:h-7"
                          data-testid={`team-connector-edit-${item.id}`}
                        >
                          {t('settings:dalton.teamConnectors.editButton')}
                        </Button>
                        <Button
                          type="button"
                          variant="ghost"
                          size="sm"
                          disabled={!encryptionReady || teamBusy}
                          onClick={() => {
                            setTeamFeedback(null);
                            setDeleteTarget(item);
                          }}
                          className="tap-target h-9 px-2 text-xs text-[var(--color-loss)] hover:text-[var(--color-loss)] md:h-7"
                          data-testid={`team-connector-delete-${item.id}`}
                        >
                          {t('settings:dalton.teamConnectors.deleteButton')}
                        </Button>
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </DaltonSettingsCard>
    );
  };

  return (
    <div id="dalton-data-source-access" className="space-y-6">
      {renderBuiltInCard()}
      {isMultiUser && renderTeamConnectorsCard()}

      {isMultiUser && (
        <Suspense fallback={null}>
          <AnimatePresence>
            {modalState !== null && teamQuery.data && (
              <DaltonTeamConnectorModal
                key={modalState.mode === 'edit' ? modalState.connectorId : 'create'}
                mode={modalState.mode}
                connector={modalState.mode === 'edit' ? modalState.connector : null}
                revision={modalState.revision}
                reservedNames={teamQuery.data.reserved_names}
                existingNames={teamQuery.data.connectors.map((c) => c.name)}
                encryptionReady={encryptionReady}
                onClose={() => setModalState(null)}
                onSaved={(message) => {
                  setTeamFeedback({ tone: 'success', text: message });
                }}
                onConflict={handleModalConflict}
                onNotFound={() => {
                  void invalidateTeamConnectorQueries(queryClient);
                  setModalState(null);
                  setTeamFeedback({
                    tone: 'warning',
                    text: t('settings:dalton.teamConnectors.notFoundNotice'),
                  });
                }}
              />
            )}
          </AnimatePresence>
        </Suspense>
      )}

      {isMultiUser && (
        <ConfirmDialog
          open={deleteTarget !== null}
          title={t('settings:dalton.teamConnectors.deleteConfirmTitle', {
            name: deleteTarget?.name ?? '',
          })}
          message={t('settings:dalton.teamConnectors.deleteConfirmMessage')}
          confirmLabel={t('settings:dalton.teamConnectors.deleteConfirmAction')}
          confirmDisabled={deleteTeamConnectorMutation.isPending}
          onConfirm={handleConfirmDelete}
          onOpenChange={(open) => {
            if (!open && !deleteTeamConnectorMutation.isPending) {
              setDeleteTarget(null);
            }
          }}
        />
      )}
    </div>
  );
}

export default DaltonDataSourceAccessPanel;
