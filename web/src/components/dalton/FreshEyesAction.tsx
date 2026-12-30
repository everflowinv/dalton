import React, { useEffect, useId, useMemo, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { useNavigate } from 'react-router';
import { ChevronDown, FileText, Image as ImageIcon, Paperclip, ScanEye, X } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover';
import { ComposerPopoverHost } from '@/components/ui/chat-input.composerPopover';
import { ModelPicker } from '@/components/ui/chat-input.modelPicker';
import { getModelDisplayName } from '@/components/ui/chat-input.helpers';
import { MarkedModelName } from '@/components/model/ModelMark';
import { TagBadge } from '@/components/mcp/McpPrimitives';
import { toast } from '@/components/ui/use-toast';
import { DaltonInlineNotice, DaltonLoadingRow } from '@/components/dalton/primitives/DaltonStatusBadge';
import { useIsMobile } from '@/hooks/useIsMobile';
import { useLocale } from '@/hooks/useLocale';
import { useModelPickerOptions } from '@/hooks/useModelPickerOptions';
import { usePreferenceKey } from '@/hooks/usePreferenceKey';
import { useWorkspaceId } from '@/pages/ChatAgent/contexts/WorkspaceContext';
import { EditMessageField } from '@/pages/ChatAgent/components/messageList/EditMessageField';
import { resolveAntigravitySeriesSelection } from '@/lib/dalton/antigravityPicker';
import { formatBytes } from '@/lib/format';
import { effortLabelFor } from '@/lib/modelTuning';
import { isImeComposing } from '@/lib/ime';
import { cn } from '@/lib/utils';
import type { TurnModel } from '@/types/chat';
import {
  createFreshEyes,
  fetchFreshEyesOptions,
  type FreshEyesAttachmentOption,
  type FreshEyesOptionsResponse,
} from '@/lib/dalton/freshEyesApi';
import {
  defaultReasoningEffortFor,
  filterClaudeCodeGroups,
  FRESH_EYES_PREF_KEY,
  pickDefaultFreshEyesModel,
  readFreshEyesPreference,
} from '@/lib/dalton/freshEyesSelection';
import { writeFreshEyesRecord } from '@/lib/dalton/freshEyesStore';

export interface FreshEyesActionProps {
  threadId: string;
  turnIndex: number;
  responseId: string;
  turnModel?: TurnModel;
  defaultOpen?: boolean;
  buttonClassName: string;
  iconClassName: string;
  iconStyle: React.CSSProperties;
}

function AttachmentIcon({ kind }: { kind: FreshEyesAttachmentOption['kind'] }) {
  if (kind === 'image') return <ImageIcon className="h-3.5 w-3.5 shrink-0 text-(--color-text-tertiary)" aria-hidden />;
  if (kind === 'pdf' || kind === 'text') return <FileText className="h-3.5 w-3.5 shrink-0 text-(--color-text-tertiary)" aria-hidden />;
  return <Paperclip className="h-3.5 w-3.5 shrink-0 text-(--color-text-tertiary)" aria-hidden />;
}

function isAttachmentSupportedByModel(
  att: FreshEyesAttachmentOption,
  modalities: readonly string[] | undefined,
): boolean {
  if (att.kind === 'unsupported') return false;
  if (att.kind === 'text' || !Array.isArray(modalities)) return true;
  if (att.kind === 'image') return modalities.includes('image');
  if (att.kind === 'pdf') return modalities.includes('pdf') || modalities.includes('file');
  return true;
}

interface FreshEyesFormProps {
  threadId: string;
  responseId: string;
  turnModelId?: string;
  isMobile: boolean;
  onClose: () => void;
  hostEl: HTMLElement | null;
}

function FreshEyesForm({
  threadId,
  responseId,
  turnModelId,
  isMobile,
  onClose,
  hostEl,
}: FreshEyesFormProps) {
  const { t } = useTranslation();
  const locale = useLocale();
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const workspaceId = useWorkspaceId();
  const savedPref = usePreferenceKey(FRESH_EYES_PREF_KEY, readFreshEyesPreference);
  const questionId = useId();

  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState(false);
  const [options, setOptions] = useState<FreshEyesOptionsResponse | null>(null);
  const [question, setQuestion] = useState('');
  const [removedIndexes, setRemovedIndexes] = useState<Set<number>>(() => new Set());
  const [userSelection, setUserSelection] = useState<{ modelName: string; reasoningEffort: string | null } | null>(null);
  const [pickerOpen, setPickerOpen] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [submitError, setSubmitError] = useState<string | null>(null);

  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const modelButtonRef = useRef<HTMLButtonElement>(null);

  const claudeCodeAvailable = options?.claude_code_available ?? false;
  const picker = useModelPickerOptions({
    surface: 'handoff',
    workspaceId: workspaceId ?? null,
    claudeCodeAllowed: claudeCodeAvailable,
  });

  const visibleGroups = useMemo(
    () => filterClaudeCodeGroups(picker.list.groups, picker.list.metadata, claudeCodeAvailable),
    [picker.list.groups, picker.list.metadata, claudeCodeAvailable],
  );

  useEffect(() => {
    let active = true;
    fetchFreshEyesOptions(threadId, responseId)
      .then((res) => {
        if (!active) return;
        setOptions(res);
        setQuestion(res.question);
        setLoading(false);
      })
      .catch(() => {
        if (!active) return;
        setLoadError(true);
        setLoading(false);
      });
    return () => {
      active = false;
    };
  }, [threadId, responseId]);

  const computedDefault = useMemo(() => {
    if (!options || picker.isLoading || !savedPref.isLoaded) return null;
    return pickDefaultFreshEyesModel({
      saved: savedPref.value,
      turnModelId: options.turn_model ?? turnModelId,
      groups: picker.list.groups,
      metadata: picker.list.metadata,
      claudeCodeAvailable: options.claude_code_available,
      rowStatus: picker.list.rowStatus,
    });
  }, [
    options,
    picker.isLoading,
    picker.list.groups,
    picker.list.metadata,
    picker.list.rowStatus,
    savedPref.isLoaded,
    savedPref.value,
    turnModelId,
  ]);

  const selectedModel = userSelection?.modelName ?? computedDefault?.modelName ?? null;
  const rawReasoningEffort = userSelection
    ? userSelection.reasoningEffort
    : (computedDefault?.reasoningEffort ?? null);
  const defaultReason = userSelection ? 'saved' : (computedDefault?.source ?? 'saved');

  const seriesSelection = useMemo(
    () =>
      resolveAntigravitySeriesSelection(selectedModel, {
        seriesCatalog: picker.list.seriesCatalog,
        selectableSeries: picker.list.selectableSeries,
        rawMetadata: picker.list.rawMetadata,
        customModels: picker.list.customModels,
      }),
    [
      selectedModel,
      picker.list.seriesCatalog,
      picker.list.selectableSeries,
      picker.list.rawMetadata,
      picker.list.customModels,
    ],
  );

  const selectedModalities = useMemo(() => {
    if (!selectedModel) return undefined;
    const rawEntry = picker.list.rawMetadata?.[selectedModel] as { input_modalities?: string[] } | undefined;
    if (Array.isArray(rawEntry?.input_modalities)) return rawEntry.input_modalities;
    const customEntry = picker.list.customModels?.find((m) => m.name === selectedModel);
    return Array.isArray(customEntry?.input_modalities) ? customEntry.input_modalities : undefined;
  }, [selectedModel, picker.list.rawMetadata, picker.list.customModels]);

  const keptAttachments = useMemo(
    () => (options?.attachments ?? []).filter((att) => !removedIndexes.has(att.index)),
    [options, removedIndexes],
  );

  const selectedMeta = selectedModel ? picker.list.metadata[selectedModel] : undefined;
  const modelLabel = seriesSelection
    ? seriesSelection.displayName
    : selectedModel
      ? getModelDisplayName(selectedModel, picker.list.metadata)
      : t('dalton:freshEyes.dialog.modelPlaceholder');
  const displayEffort = seriesSelection ? seriesSelection.effort : rawReasoningEffort;
  const effortLabel = selectedModel ? effortLabelFor(t, displayEffort) : null;
  const modelDefaultEffort = seriesSelection
    ? seriesSelection.defaultEffort
    : defaultReasoningEffortFor(picker.list.metadata, selectedModel);

  const canSubmit = Boolean(
    !loading &&
    !loadError &&
    !submitting &&
    question.trim().length > 0 &&
    selectedModel,
  );

  const handleSubmit = async () => {
    if (!canSubmit || !selectedModel) return;
    setSubmitting(true);
    setSubmitError(null);
    const attachmentIndexes = keptAttachments
      .filter((att) => isAttachmentSupportedByModel(att, selectedModalities))
      .map((att) => att.index);
    const submittedEffort = seriesSelection ? null : rawReasoningEffort;

    try {
      const created = await createFreshEyes({
        parent_thread_id: threadId,
        parent_response_id: responseId,
        question: question.trim(),
        model_name: selectedModel,
        reasoning_effort: submittedEffort,
        attachment_indexes: attachmentIndexes,
      });
      await writeFreshEyesRecord(queryClient, created);
      void savedPref.write(() => ({
        next: {
          model_name: selectedModel,
          reasoning_effort: submittedEffort,
        },
      }));
      onClose();
    } catch {
      setSubmitError(t('dalton:freshEyes.dialog.submitError'));
      toast({ variant: 'destructive', title: t('dalton:freshEyes.dialog.submitError') });
    } finally {
      setSubmitting(false);
    }
  };

  if (loading) {
    return (
      <div className="py-4">
        <DaltonLoadingRow label={t('common.loading', 'Loading…')} />
      </div>
    );
  }

  if (loadError) {
    return (
      <DaltonInlineNotice tone="error">
        {t('dalton:freshEyes.dialog.loadError')}
      </DaltonInlineNotice>
    );
  }

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col gap-1.5">
        <label htmlFor={questionId} className="text-xs font-medium text-(--color-text-secondary)">
          {t('dalton:freshEyes.dialog.questionLabel')}
        </label>
        <div
          className="owns-its-edge max-h-48 overflow-y-auto rounded-xl px-3 py-2 transition-[border-color,box-shadow] ease-out max-md:min-h-9"
          style={{
            border: '1px solid var(--color-border-input)',
            backgroundColor: 'transparent',
            color: 'var(--color-text-primary)',
          }}
        >
          <EditMessageField
            id={questionId}
            textareaRef={textareaRef}
            value={question}
            onChange={setQuestion}
            onKeyDown={(e) => {
              if (isImeComposing(e)) return;
              if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                e.preventDefault();
                void handleSubmit();
              }
            }}
          />
        </div>
      </div>

      {keptAttachments.length > 0 && (
        <div className="flex flex-col gap-1.5">
          <span className="text-xs font-medium text-(--color-text-secondary)">
            {t('dalton:freshEyes.attachments.heading')}
          </span>
          <ul className="flex flex-col gap-1.5">
            {keptAttachments.map((att) => {
              const unsupported = !isAttachmentSupportedByModel(att, selectedModalities);
              return (
                <li
                  key={att.index}
                  data-testid={`fresh-eyes-attachment-${att.index}`}
                  className="flex min-w-0 items-center gap-2 rounded-lg border px-2.5 py-1.5 text-xs"
                  style={{
                    borderColor: unsupported ? 'var(--color-warning)' : 'var(--color-border-muted)',
                    backgroundColor: unsupported ? 'var(--color-warning-soft)' : 'var(--color-bg-subtle)',
                  }}
                >
                  <AttachmentIcon kind={att.kind} />
                  <span className="min-w-0 flex-1 truncate text-(--color-text-primary)">{att.name}</span>
                  {att.size > 0 && (
                    <span className="shrink-0 text-(--color-text-tertiary)">{formatBytes(att.size, locale)}</span>
                  )}
                  {unsupported && (
                    <TagBadge soft tone="warning">
                      {t('dalton:freshEyes.attachments.unsupported')}
                    </TagBadge>
                  )}
                  <button
                    type="button"
                    aria-label={t('dalton:freshEyes.attachments.remove', { name: att.name })}
                    className="tap-target inline-flex h-6 w-6 shrink-0 items-center justify-center rounded hover:bg-(--color-bg-hover)"
                    onClick={() =>
                      setRemovedIndexes((prev) => {
                        const next = new Set(prev);
                        next.add(att.index);
                        return next;
                      })
                    }
                  >
                    <X className="h-3.5 w-3.5 text-(--color-text-tertiary)" aria-hidden />
                  </button>
                </li>
              );
            })}
          </ul>
        </div>
      )}

      <div className="flex flex-col gap-1.5">
        <span className="text-xs font-medium text-(--color-text-secondary)">
          {t('dalton:freshEyes.dialog.modelLabel')}
        </span>
        <div className="flex flex-wrap items-center gap-2">
          <button
            ref={modelButtonRef}
            type="button"
            data-testid="fresh-eyes-model-trigger"
            onClick={() => setPickerOpen((open) => !open)}
            className={cn(
              'inline-flex min-w-0 flex-1 items-center justify-between gap-2 rounded-lg border px-2.5 text-left text-xs transition-colors hover:bg-(--color-bg-hover)',
              isMobile ? 'h-9' : 'h-8',
            )}
            style={{
              borderColor: 'var(--color-border-input)',
              color: selectedModel ? 'var(--color-text-primary)' : 'var(--color-text-tertiary)',
            }}
          >
            <span className="flex min-w-0 items-center gap-1.5 truncate">
              {selectedModel ? (
                <MarkedModelName
                  name={modelLabel}
                  provider={selectedMeta?.provider}
                  nameClassName="truncate"
                />
              ) : (
                <span className="truncate">{modelLabel}</span>
              )}
              {effortLabel && (
                <span className="shrink-0 text-(--color-text-tertiary)">· {effortLabel}</span>
              )}
            </span>
            <ChevronDown className="h-3.5 w-3.5 shrink-0 text-(--color-text-tertiary)" aria-hidden />
          </button>

          <ModelPicker
            {...picker.list}
            groups={visibleGroups}
            selectedModel={selectedModel}
            recent={selectedModel ? [selectedModel] : []}
            triggerRef={modelButtonRef}
            isOpen={pickerOpen}
            onOpenChange={setPickerOpen}
            direction="up"
            align="start"
            container={hostEl}
            onPick={(model) => {
              const nextSeries = resolveAntigravitySeriesSelection(model, {
                seriesCatalog: picker.list.seriesCatalog,
                selectableSeries: picker.list.selectableSeries,
                rawMetadata: picker.list.rawMetadata,
                customModels: picker.list.customModels,
              });
              setUserSelection({
                modelName: model,
                reasoningEffort: nextSeries ? null : defaultReasoningEffortFor(picker.list.metadata, model),
              });
            }}
            onManage={() => navigate('/settings?tab=model')}
            tuning={
              seriesSelection
                ? {
                    speed: 'standard',
                    reasoningEffort: seriesSelection.effort,
                    defaultEffort: seriesSelection.defaultEffort,
                    reasoningEfforts: seriesSelection.menuReasoningEfforts,
                    exactEffort: true,
                    readOnlyEffort: seriesSelection.readOnlyEffort,
                    onReasoningEffortChange: (effort) => {
                      const targetKey = seriesSelection.resolveVariantKey(effort);
                      if (targetKey) {
                        setUserSelection({ modelName: targetKey, reasoningEffort: null });
                      }
                    },
                  }
                : {
                    reasoningEffort: rawReasoningEffort,
                    defaultEffort: modelDefaultEffort,
                    exactEffort: true,
                    speed: 'standard',
                    onReasoningEffortChange: (effort) => {
                      if (!selectedModel) return;
                      setUserSelection({ modelName: selectedModel, reasoningEffort: effort });
                    },
                  }
            }
          />
        </div>
        {!selectedModel && defaultReason === 'none' && (
          <p className="text-xs text-(--color-text-tertiary)">
            {t('dalton:freshEyes.dialog.noModelHint')}
          </p>
        )}
      </div>

      {submitError && (
        <DaltonInlineNotice tone="error">{submitError}</DaltonInlineNotice>
      )}

      <div className="flex items-center justify-end gap-2 pt-1">
        <Button type="button" variant="outline" size="sm" onClick={onClose} disabled={submitting}>
          {t('dalton:freshEyes.actions.cancel')}
        </Button>
        <Button
          type="button"
          size="sm"
          disabled={!canSubmit}
          aria-busy={submitting || undefined}
          onClick={() => void handleSubmit()}
        >
          {submitting ? t('dalton:freshEyes.actions.starting') : t('dalton:freshEyes.actions.start')}
        </Button>
      </div>
    </div>
  );
}

export function FreshEyesAction({
  threadId,
  responseId,
  turnModel,
  defaultOpen = false,
  buttonClassName,
  iconClassName,
  iconStyle,
}: FreshEyesActionProps): React.ReactElement | null {
  const { t } = useTranslation();
  const isMobile = useIsMobile();
  const [open, setOpen] = useState(defaultOpen);
  const [hostEl, setHostEl] = useState<HTMLElement | null>(null);

  if (!responseId) return null;

  const triggerLabel = t('dalton:freshEyes.trigger');
  const triggerHint = t('dalton:freshEyes.triggerHint');

  const triggerButton = (
    <button
      type="button"
      data-testid="fresh-eyes-trigger"
      className={buttonClassName}
      title={triggerHint}
      aria-label={triggerLabel}
      aria-expanded={open}
      onClick={isMobile ? () => setOpen(true) : undefined}
    >
      <ScanEye className={iconClassName} style={iconStyle} aria-hidden />
    </button>
  );

  if (isMobile) {
    return (
      <>
        {triggerButton}
        <Dialog open={open} onOpenChange={setOpen}>
          <DialogContent
            ref={setHostEl}
            variant="default"
            className="gap-3"
            onClick={(e) => e.stopPropagation()}
          >
            <DialogHeader className="text-left">
              <DialogTitle className="text-sm font-medium">{t('dalton:freshEyes.dialog.title')}</DialogTitle>
              <DialogDescription className="text-xs text-(--color-text-tertiary)">
                {t('dalton:freshEyes.dialog.description')}
              </DialogDescription>
            </DialogHeader>
            <ComposerPopoverHost value={hostEl}>
              {open && (
                <FreshEyesForm
                  threadId={threadId}
                  responseId={responseId}
                  turnModelId={turnModel?.id}
                  isMobile
                  hostEl={hostEl}
                  onClose={() => setOpen(false)}
                />
              )}
            </ComposerPopoverHost>
          </DialogContent>
        </Dialog>
      </>
    );
  }

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>{triggerButton}</PopoverTrigger>
      <PopoverContent
        ref={setHostEl}
        align="start"
        className="w-[26rem] max-w-[calc(100vw-2rem)] p-4"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="mb-3 flex flex-col gap-0.5">
          <div className="text-sm font-medium text-(--color-text-primary)">
            {t('dalton:freshEyes.dialog.title')}
          </div>
          <p className="text-xs text-(--color-text-tertiary)">
            {t('dalton:freshEyes.dialog.description')}
          </p>
        </div>
        <ComposerPopoverHost value={hostEl}>
          {open && (
            <FreshEyesForm
              threadId={threadId}
              responseId={responseId}
              turnModelId={turnModel?.id}
              isMobile={false}
              hostEl={hostEl}
              onClose={() => setOpen(false)}
            />
          )}
        </ComposerPopoverHost>
      </PopoverContent>
    </Popover>
  );
}

export default FreshEyesAction;
