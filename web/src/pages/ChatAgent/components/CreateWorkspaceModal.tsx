import React, { useState, useRef, useCallback, useEffect, useId } from 'react';
import { useTranslation } from 'react-i18next';
import { X, Upload, FileText, CheckCircle2, Circle, AlertCircle } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogFooter, DialogHeader, DialogTitle } from '@/components/ui/dialog';
import { InfoHint } from '@/components/ui/info-hint';
import { Loader } from '@/components/ui/loader';
import { ModalShell } from '@/components/ui/ModalShell';
// DALTON-HOOK(workspace-dedup): non-fatal toast when coverage unit auto-registration fails
import { toast } from '@/components/ui/use-toast';
import { Input } from '@/components/ui/input';
import { Select } from '@/components/ui/select';
// DALTON-HOOK(mobile-web): detect mobile viewport to skip autoFocus and mark sheet semantics
import { useIsMobile } from '@/hooks/useIsMobile';
import { useLocale } from '@/hooks/useLocale';
import { AnimatePresence } from '@/lib/framer';
import { formatBytes } from '@/lib/format';
import type { CoverageUnitKindChoice, Workspace } from '@/types/api';
import { startWorkspace, uploadWorkspaceFile } from '../utils/api';
import { isNeedsComputer, needsBackupOf } from '../utils/needsComputer';
import { useOpenComputers } from '../hooks/useOpenComputers';
import { ComputerRefusal, type ComputerRefusalKind } from './ComputerRefusal';
import { createWorkspaceDenialMessage, denialMessage } from '../utils/denialMessage';
import { clampWorkspaceName } from '../utils/workspaceName';
// DALTON-HOOK(workspace-dedup): duplicate company workspace check helper, coverage fields & notice cards
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { useCapabilities } from '@/hooks/useCapabilities';
import { CoverageSuggestionNotice } from './dalton/CoverageSuggestionNotice';
import { CoverageUnitFields } from './dalton/CoverageUnitFields';
import { formatCoverageUnitWarning } from './dalton/coverageWarningMessage';
import { DuplicateCompanyNotice } from './dalton/DuplicateCompanyNotice';
import {
  companyWorkspaceExistsOf,
  coverageSuggestionOf,
  type CompanyWorkspaceExistsInfo,
  type CoverageSuggestionInfo,
  type NewWorkspace,
} from '../hooks/useCreateWorkspace';
import { useComputers } from '../hooks/useComputers';
import { useComputerOptionLabel } from '../hooks/useComputerOptionLabel';
import { isComputerPreparing, liveComputers, takesWorkspaces } from '../utils/computerStatus';
import './CreateWorkspaceModal.css';

interface CreateWorkspaceModalProps {
  isOpen: boolean;
  /** From a picker, create and select without leaving the enclosing form. */
  pickerTrigger?: React.RefObject<HTMLButtonElement | null>;
  onClose: () => void;
  onCreate: (data: NewWorkspace) => Promise<Workspace>;
  /** Called with the created workspace once the modal is done with it. */
  onComplete?: (workspace: Workspace) => void;
  // DALTON-HOOK(mobile-web): where focus returns on close when the opener never took focus (Safari clicks)
  // DALTON-HOOK(dialog-focus-return): the control the click handler names; it outranks what holds focus when the dialog opens
  returnFocusTo?: HTMLElement | null;
  // DALTON-HOOK(workspace-dedup): close enclosing dialog when navigating to an existing duplicate workspace
  onLeave?: () => void;
}

type Phase = 'form' | 'progress';
type CreationStep = 'uploading' | 'done' | 'error';
type FileUploadStatus = 'pending' | 'uploading' | 'done' | 'failed';

/** Why the form can't go on: in words, or for want of a computer Home can live on. */
type FormRefusal =
  | { kind: 'message'; message: string }
  // DALTON-HOOK(workspace-dedup): non-fatal duplicate company workspace & coverage suggestion notices bound to requestedName
  | ({ kind: 'companyExists'; requestedName: string } & CompanyWorkspaceExistsInfo)
  | ({ kind: 'coverageSuggestion'; requestedName: string } & CoverageSuggestionInfo)
  | Exclude<ComputerRefusalKind, { kind: 'onlyComputer' }>;

/**
 * CreateWorkspaceModal.
 *
 * A picker selects the workspace immediately. Standalone, queued
 * uploads wait for the computer to start and the workspace folder to attach.
 * With more than one computer the user picks which one the folder goes on;
 * with one there is nothing to pick and the server uses the primary. A
 * computer still being prepared takes no workspace, so it cannot be picked,
 * and the form waits while it is the target.
 */
function CreateWorkspaceModal({ isOpen, onClose, onCreate, onComplete, pickerTrigger, returnFocusTo = null, onLeave }: CreateWorkspaceModalProps) {
  const { t } = useTranslation();
  const locale = useLocale();
  // DALTON-HOOK(mobile-web): avoid forcing software keyboard open on mount on mobile
  const isMobile = useIsMobile();

  // Form state
  const [name, setName] = useState('');
  // DALTON-HOOK(workspace-dedup): gate coverage unit fields on colleague_sharing capability and internal/admin member tier
  const { hasCapability } = useCapabilities();
  const { isInternal } = useCallerIdentity({ enabled: isOpen });
  const coverageUnitsEnabled = hasCapability('colleague_sharing') && isInternal;
  const coverageUnitsEnabledRef = useRef(coverageUnitsEnabled);
  coverageUnitsEnabledRef.current = coverageUnitsEnabled;
  const latestNameRef = useRef('');
  const [coverageKind, setCoverageKind] = useState<CoverageUnitKindChoice>('none');
  const coverageKindRef = useRef(coverageKind);
  coverageKindRef.current = coverageKind;
  const [coverageTicker, setCoverageTicker] = useState('');
  const [coverageDisplayName, setCoverageDisplayName] = useState('');
  const [coveragePrefilled, setCoveragePrefilled] = useState(false);
  const coverageUserEditedRef = useRef(false);
  const skipCoverageRegistrationRef = useRef(false);
  const [description, setDescription] = useState('');
  const [queuedFiles, setQueuedFiles] = useState<File[]>([]);
  // Why the form can't go on: in words, or for want of a computer (none is
  // built for this user, or the one they have can't hold Home with its
  // backup off), whose way out leads to the Computers dialog.
  const [refusal, setRefusal] = useState<FormRefusal | null>(null);
  const openComputers = useOpenComputers();
  const [pickedComputerId, setPickedComputerId] = useState<string | null>(null);
  const nameFieldId = useId();
  const descriptionFieldId = useId();
  const computerFieldId = useId();
  const formId = useId();
  // DALTON-HOOK(mobile-web): name input ref so desktop focus lands on the input without popping the mobile keyboard
  const nameInputRef = useRef<HTMLInputElement>(null);
  const progressRef = useRef<HTMLDivElement>(null); // DALTON-HOOK(mobile-web)
  const titleId = useId();

  // The list the gallery and the computer fan-out already hold, so opening
  // the modal usually reads the cache rather than the network.
  const { data: computerData } = useComputers({ enabled: isOpen });
  const computers = liveComputers(computerData?.computers);
  const choosesComputer = computers.length > 1;
  // Each option says what the machine runs on, so a Mac and a cloud sandbox
  // are told apart here too.
  const optionLabel = useComputerOptionLabel(computers, { enabled: isOpen && choosesComputer });
  // The machine the workspace would land on, named or not. A pick that has
  // left the list (deleted elsewhere) falls back to the primary. The fan-out
  // moves its row to running when the preparation ends, which lifts the hold.
  const target = computers.find((c) => c.computer_id === pickedComputerId)
    ?? computers.find((c) => c.is_primary)
    ?? computers[0]
    ?? null;
  const preparingTarget = isComputerPreparing(target) ? target : null;

  // Progress state
  const [phase, setPhase] = useState<Phase>('form');
  const [creationStep, setCreationStep] = useState<CreationStep>('uploading');
  const [submitting, setSubmitting] = useState(false);
  const [fileStatuses, setFileStatuses] = useState<Record<string, FileUploadStatus>>({});
  const [currentUploadProgress, setCurrentUploadProgress] = useState(0);
  const [currentUploadName, setCurrentUploadName] = useState('');
  const [createdWorkspace, setCreatedWorkspace] = useState<Workspace | null>(null);
  const [progressError, setProgressError] = useState<string | null>(null);

  // Drag state
  const [isDragging, setIsDragging] = useState(false);
  const dragCounter = useRef(0);
  const fileInputRef = useRef<HTMLInputElement>(null);

  // ---- File queue helpers ----

  const addFiles = useCallback((fileList: FileList) => {
    const incoming = Array.from(fileList);
    setRefusal(null);

    setQueuedFiles((prev) => {
      const existingNames = new Set(prev.map((f) => f.name));
      const deduped = incoming.filter((f) => !existingNames.has(f.name));
      return [...prev, ...deduped];
    });
  }, []);

  const removeFile = useCallback((fileName: string) => {
    setQueuedFiles((prev) => prev.filter((f) => f.name !== fileName));
  }, []);

  // ---- Drag-and-drop handlers ----

  const handleDragEnter = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounter.current += 1;
    if (dragCounter.current === 1) setIsDragging(true);
  };

  const handleDragLeave = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounter.current -= 1;
    if (dragCounter.current === 0) setIsDragging(false);
  };

  const handleDragOver = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
  };

  const handleDrop = (e: React.DragEvent) => {
    e.preventDefault();
    e.stopPropagation();
    dragCounter.current = 0;
    setIsDragging(false);
    if (e.dataTransfer.files?.length) {
      addFiles(e.dataTransfer.files);
    }
  };

  // ---- Submit ----

  const runUploads = async (workspace: Workspace) => {
    setCreationStep('uploading');
    setProgressError(null);

    const statuses: Record<string, FileUploadStatus> = {};
    queuedFiles.forEach((f) => { statuses[f.name] = 'pending'; });
    setFileStatuses({ ...statuses });
    // The blocking start also attaches a new folder on an already-running
    // computer. Retry must repeat it if the previous start failed.
    try {
      await startWorkspace(workspace.workspace_id, { reason: 'create' });
    } catch (err: unknown) {
      setProgressError(denialMessage(err, t));
      setCreationStep('error');
      return;
    }
    let failed = false;

    for (const file of queuedFiles) {
      setCurrentUploadName(file.name);
      setCurrentUploadProgress(0);
      setFileStatuses((prev) => ({ ...prev, [file.name]: 'uploading' }));

      try {
        await uploadWorkspaceFile(workspace.workspace_id, file, null, (pct: number) => {
          setCurrentUploadProgress(pct);
        });
        setFileStatuses((prev) => ({ ...prev, [file.name]: 'done' }));
      } catch (err: unknown) {
        failed = true;
        setFileStatuses((prev) => ({ ...prev, [file.name]: 'failed' }));
        const e = err as { response?: { status?: number } };
        if (e?.response?.status === 413) {
          const sizeMB = (file.size / (1024 * 1024)).toFixed(1);
          const detail = (err as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
          setProgressError(detail || t('workspaces:workspace.fileTooLarge', { name: file.name, size: sizeMB }));
        } else {
          setProgressError(denialMessage(err, t));
        }
      }
    }

    // The workspace exists either way; 'error' keeps the reason and the
    // retry on screen instead of a bare failed count.
    setCreationStep(failed ? 'error' : 'done');
  };

  // DALTON-HOOK(workspace-dedup): reset sticky skip-registration choice if modal closes externally
  useEffect(() => {
    if (!isOpen) {
      skipCoverageRegistrationRef.current = false;
    }
  }, [isOpen]);

  // DALTON-HOOK(workspace-dedup): apply suggestion prefill once coverage eligibility is enabled (handles query finishing after submit/409)
  const applySuggestionPrefill = useCallback(
    (suggestion: { coverage_kind?: string; ticker?: string | null; display_name?: string | null } | undefined) => {
      if (
        !coverageUnitsEnabledRef.current ||
        !suggestion ||
        (suggestion.coverage_kind !== 'company' && suggestion.coverage_kind !== 'sector') ||
        skipCoverageRegistrationRef.current ||
        coverageUserEditedRef.current ||
        coverageKindRef.current !== 'none'
      ) {
        return;
      }
      setCoverageKind(suggestion.coverage_kind);
      setCoverageTicker(suggestion.coverage_kind === 'company' ? (suggestion.ticker ?? '') : '');
      setCoverageDisplayName(suggestion.display_name ?? '');
      setCoveragePrefilled(true);
    },
    [],
  );

  useEffect(() => {
    if (!coverageUnitsEnabled || !refusal) return;
    if (refusal.kind !== 'coverageSuggestion' && refusal.kind !== 'companyExists') return;
    if (latestNameRef.current.trim() !== refusal.requestedName) return;
    applySuggestionPrefill(refusal.suggestion);
  }, [coverageUnitsEnabled, refusal, applySuggestionPrefill]);

  // DALTON-HOOK(workspace-dedup): support optional allowDuplicateCompany / skipCoverageSuggestion and lock override to the 409'd name
  const submitCreate = async (
    allowDuplicateCompany = false,
    overrideName?: string,
    skipCoverageSuggestion = false,
  ) => {
    const submittedName = (overrideName ?? name).trim();
    if (!submittedName || submitting || preparingTarget) {
      if (!submittedName) setRefusal({ kind: 'message', message: t('workspaces:workspace.workspaceNameRequired') });
      return;
    }

    const effectiveSkipCoverage = skipCoverageSuggestion || skipCoverageRegistrationRef.current;
    if (skipCoverageSuggestion) {
      skipCoverageRegistrationRef.current = true;
      setCoverageKind('none');
      setCoverageTicker('');
      setCoverageDisplayName('');
      setCoveragePrefilled(false);
      coverageUserEditedRef.current = false;
    }

    setSubmitting(true);
    setRefusal(null);

    let workspace: Workspace;
    try {
      const trimmedTicker = coverageTicker.trim();
      const trimmedDisplay = coverageDisplayName.trim();
      workspace = await onCreate({
        name: submittedName,
        description: description.trim(),
        ...(choosesComputer && target ? { computerId: target.computer_id } : {}),
        ...(allowDuplicateCompany ? { allowDuplicateCompany: true } : {}),
        ...(effectiveSkipCoverage ? { skipCoverageSuggestion: true } : {}),
        // DALTON-HOOK(workspace-dedup): attach coverage registration fields when company or sector is selected (unless user chose skip or gated off)
        ...(!effectiveSkipCoverage && coverageUnitsEnabledRef.current && coverageKind !== 'none'
          ? {
              coverageKind,
              ...(coverageKind === 'company' && trimmedTicker ? { ticker: trimmedTicker } : {}),
              ...(trimmedDisplay ? { displayName: trimmedDisplay } : {}),
            }
          : {}),
      });
    } catch (err: unknown) {
      // A refusal keeps the user on the form with their input intact. On a 429
      // the sentence is the quota service's, relayed as it arrived.
      setSubmitting(false);
      const backupOff = needsBackupOf(err);
      // DALTON-HOOK(workspace-dedup): parse 409 company_workspace_exists / coverage_suggestion before generic denial copy and prefill coverage fields
      const companyExists = companyWorkspaceExistsOf(err);
      const coverageSuggestion = coverageSuggestionOf(err);
      if (isNeedsComputer(err)) setRefusal({ kind: 'needsComputer' });
      else if (backupOff) setRefusal({ kind: 'needsBackup', ...backupOff });
      else if (companyExists) {
        if (latestNameRef.current.trim() === submittedName) {
          setRefusal({ kind: 'companyExists', requestedName: submittedName, ...companyExists });
          applySuggestionPrefill(companyExists.suggestion);
        }
      } else if (coverageSuggestion) {
        if (latestNameRef.current.trim() === submittedName) {
          setRefusal({
            kind: 'coverageSuggestion',
            requestedName: submittedName,
            ...coverageSuggestion,
          });
          applySuggestionPrefill(coverageSuggestion.suggestion);
        }
      } else setRefusal({ kind: 'message', message: createWorkspaceDenialMessage(err, t) });
      return;
    }

    // DALTON-HOOK(workspace-dedup): show non-fatal hint when workspace succeeded but coverage registration or dedup check did not
    if (workspace.dedup_warning) {
      toast({
        title: t('workspaces:workspace.dedup.unavailableTitle', '公司查重暂不可用'),
        description: workspace.dedup_warning,
      });
    }
    const coverageWarning = formatCoverageUnitWarning(t, workspace);
    if (coverageWarning) {
      toast({
        title: t('workspaces:workspace.coverage.registrationWarningTitle', 'Workspace created, coverage unit not registered'),
        description: coverageWarning,
      });
    }

    setCreatedWorkspace(workspace);
    setSubmitting(false);

    // Nothing to provision and nothing to upload: the workspace exists, so
    // open it rather than showing a progress screen with nothing on it.
    if (queuedFiles.length === 0) {
      resetAndClose();
      onComplete?.(workspace);
      return;
    }

    setPhase('progress');
    await runUploads(workspace);
  };

  // DALTON-HOOK(workspace-dedup): default form submit runs company dedup check
  const handleSubmit = async (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    // A portal still bubbles the submit to the form that opened the picker.
    if (pickerTrigger) e.stopPropagation();
    await submitCreate(false);
  };

  // ---- Retry (after an upload failure) ----

  const handleRetry = () => {
    if (createdWorkspace) void runUploads(createdWorkspace);
  };

  // ---- Reset & close ----

  const resetAndClose = () => {
    setName('');
    // DALTON-HOOK(workspace-dedup): clear tracked name ref & coverage fields when resetting modal
    latestNameRef.current = '';
    setCoverageKind('none');
    setCoverageTicker('');
    setCoverageDisplayName('');
    setCoveragePrefilled(false);
    coverageUserEditedRef.current = false;
    skipCoverageRegistrationRef.current = false;
    setDescription('');
    setQueuedFiles([]);
    setRefusal(null);
    setPickedComputerId(null);
    setPhase('form');
    setCreationStep('uploading');
    setSubmitting(false);
    setFileStatuses({});
    setCurrentUploadProgress(0);
    setCurrentUploadName('');
    setCreatedWorkspace(null);
    setProgressError(null);
    onClose();
  };

  const handleOpenWorkspace = () => {
    const workspace = createdWorkspace;
    resetAndClose();
    if (workspace) onComplete?.(workspace);
  };

  // ---- Computed ----

  const isInProgress = phase === 'progress' && creationStep === 'uploading';
  const canClose = !isInProgress && !submitting;

  const doneCount = Object.values(fileStatuses).filter((s) => s === 'done').length;

  // DALTON-HOOK(mobile-web): focus the name input on desktop mount (leaving mobile on the Close button so the keyboard stays closed), and keep focus inside the dialog during upload progress when all controls disappear
  React.useEffect(() => {
    if (!isOpen || pickerTrigger) return;
    if (phase === 'form' && !isMobile) {
      nameInputRef.current?.focus();
    } else if (phase === 'progress' && creationStep === 'uploading') {
      const dialog = progressRef.current?.closest<HTMLElement>('[role="dialog"]');
      if (dialog && !dialog.contains(document.activeElement)) {
        dialog.focus();
      }
    }
  }, [isOpen, pickerTrigger, phase, creationStep, isMobile]);

  const progress = (
      <div ref={progressRef} className="cwm-progress">
        {/* The upload operation includes preparing its destination. */}
        <div className="cwm-steps">
          <StepRow
            label={t('workspaces:workspace.uploadingFiles')}
            status={
              creationStep === 'uploading' ? 'active'
                : creationStep === 'done' ? 'done'
                  : 'error'
            }
          />
          <StepRow
            label={t('workspaces:workspace.ready')}
            status={creationStep === 'done' ? 'done' : 'pending'}
          />
        </div>

        {/* Per-file progress during uploading */}
        {creationStep === 'uploading' && (
          <div className="cwm-upload-detail">
            {queuedFiles.map((file) => {
              const status = fileStatuses[file.name] || 'pending';
              const isCurrentlyUploading = status === 'uploading' && currentUploadName === file.name;
              return (
                <div key={file.name}>
                  <div className="cwm-upload-file-row">
                    <FileText className="h-4 w-4 cwm-file-icon" />
                    <span className="cwm-upload-file-name">{file.name}</span>
                    <span className={`cwm-upload-file-status cwm-upload-file-status--${status}`}>
                      {status === 'done' ? t('common.done') : status === 'failed' ? t('common.failed') : status === 'uploading' ? `${currentUploadProgress}%` : ''}
                    </span>
                  </div>
                  {isCurrentlyUploading && (
                    <div className="cwm-progress-bar" style={{ marginTop: 4 }}>
                      <div className="cwm-progress-bar-fill" style={{ width: `${currentUploadProgress}%` }} />
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}

        {/* Done summary */}
        {creationStep === 'done' && queuedFiles.length > 0 && (
          <div className="cwm-done-summary">
            <div className="cwm-done-subtitle">
              {t('workspaces:filesUploaded', { count: doneCount })}
            </div>
          </div>
        )}
      </div>
  );

  // What holds the form, beside the button it holds.
  const formMessage = !refusal ? preparingTarget && (
    <span className="flex items-center gap-1.5">
      <Loader size={12} className="shrink-0 text-(--color-accent-primary)" />
      {t(
        'computers:computer.prepare.blocksWorkspace',
        "{{name}} is being prepared. You can create a workspace on it once it's ready.",
        { name: preparingTarget.name },
      )}
    </span>
  ) : refusal.kind === 'message' ? refusal.message : refusal.kind === 'companyExists' || refusal.kind === 'coverageSuggestion' ? null : (
    <ComputerRefusal
      refusal={refusal}
      message={refusal.kind === 'needsComputer'
        ? t(
          'computers:computer.needsComputer.body',
          "Workspaces live on a computer, and you don't have one yet. Add a computer, then create the workspace.",
        )
        : t('homePlacement.needsBackup', { name: refusal.name })}
      onOpen={(panel) => {
        resetAndClose();
        openComputers(panel);
      }}
    />
  );
  const formButtons = (
    <>
      <Button type="button" variant="ghost" disabled={submitting} onClick={resetAndClose}>
        {t('common.cancel')}
      </Button>
      <Button type="submit" form={formId} disabled={!name.trim() || submitting || !!preparingTarget} aria-busy={submitting} className="gap-1.5">
        {submitting && <Loader size={12} className="text-current" />}
        {submitting
          ? t('workspaces:workspace.creating', 'Creating...')
          : t(pickerTrigger ? 'workspaces:workspace.createAndSelect' : 'common.create')}
      </Button>
    </>
  );

  const form = (
    <form id={formId} onSubmit={handleSubmit} className="flex flex-col gap-4">
      {/* Name */}
      <div className="cwm-field">
        <label className="cwm-label" htmlFor={nameFieldId}>
          {t('workspace.workspaceName')} <span className="cwm-label-required">*</span>
        </label>
        <Input
          // DALTON-HOOK(mobile-web): focus imperatively in the standalone dialog effect on desktop so document.activeElement still points to the opener when the modal opens
          ref={nameInputRef}
          id={nameFieldId}
          aria-required="true"
          readOnly={submitting}
          type="text"
          value={name}
          onChange={(e) => {
            const nextName = clampWorkspaceName(e.target.value);
            setName(nextName);
            // DALTON-HOOK(workspace-dedup): keep tracked name current, clear dedup/suggestion refusal, skip choice & unedited prefill on edit
            latestNameRef.current = nextName;
            if (nextName !== name) {
              skipCoverageRegistrationRef.current = false;
            }
            if (refusal?.kind === 'companyExists' || refusal?.kind === 'coverageSuggestion') setRefusal(null);
            if (coveragePrefilled && !coverageUserEditedRef.current) {
              setCoverageKind('none');
              setCoverageTicker('');
              setCoverageDisplayName('');
              setCoveragePrefilled(false);
            }
          }}
          placeholder={t('workspaces:workspace.enterWorkspaceName')}
          className="w-full"
          style={{
            backgroundColor: 'var(--color-shell-fill, var(--color-bg-card))',
            border: '1px solid var(--color-shell-edge, var(--color-border-muted))',
            color: 'var(--color-text-primary)',
          }}
          autoFocus={!!pickerTrigger && !isMobile} // DALTON-HOOK(mobile-web): standalone ModalShell focuses imperatively after useDialogA11y captures the opener
        />
      </div>

      {/* DALTON-HOOK(workspace-dedup): workspace coverage type, ticker, and display name fields (hidden when disabled or external member) */}
      {coverageUnitsEnabled && (
        <CoverageUnitFields
          coverageKind={coverageKind}
          ticker={coverageTicker}
          displayName={coverageDisplayName}
          prefilled={coveragePrefilled}
          disabled={submitting}
          onChangeKind={(next) => {
            coverageUserEditedRef.current = true;
            if (next !== 'none') skipCoverageRegistrationRef.current = false;
            setCoveragePrefilled(false);
            setCoverageKind(next);
          }}
          onChangeTicker={(next) => {
            coverageUserEditedRef.current = true;
            setCoveragePrefilled(false);
            setCoverageTicker(next);
          }}
          onChangeDisplayName={(next) => {
            coverageUserEditedRef.current = true;
            setCoveragePrefilled(false);
            setCoverageDisplayName(next);
          }}
        />
      )}

      <div className="cwm-field">
        <label className="cwm-label" htmlFor={descriptionFieldId}>
          {t('common.description')} <span className="cwm-label-optional">{t('common.optional')}</span>
        </label>
        <textarea
          id={descriptionFieldId}
          readOnly={submitting}
          value={description}
          onChange={(e) => setDescription(e.target.value)}
          placeholder={t('workspaces:workspace.enterWorkspaceDesc')}
          rows={3}
          data-slot="input"
          className="cwm-textarea"
        />
      </div>

      {choosesComputer && (
        <div className="cwm-field">
          <div className="cwm-label cwm-label-row">
            <label htmlFor={computerFieldId}>{t('computer.computerLabel', 'Computer')}</label>
            <InfoHint id={`${computerFieldId}-hint`} name={t('computer.computerLabel', 'Computer')}>
              {t('computer.computerHint', 'Workspaces on one computer share its disk and start and stop together.')}
            </InfoHint>
          </div>
          <Select
            id={computerFieldId}
            aria-describedby={`${computerFieldId}-hint`}
            value={target?.computer_id ?? ''}
            onChange={(e) => setPickedComputerId(e.target.value)}
            disabled={submitting}
          >
            {computers.map((c) => (
              <option key={c.computer_id} value={c.computer_id} disabled={!takesWorkspaces(c)}>
                {optionLabel(c)}
              </option>
            ))}
          </Select>
        </div>
      )}

      {/* File dropzone */}
      {!pickerTrigger && (
        <div className="cwm-dropzone-wrapper">
          <div className="cwm-dropzone-label">{t('workspace.files')} <span className="cwm-label-optional">{t('common.optional')}</span></div>
          <div
            className={`cwm-dropzone ${isDragging ? 'cwm-dropzone-active' : ''}`}
            onClick={() => fileInputRef.current?.click()}
            onDragEnter={handleDragEnter}
            onDragLeave={handleDragLeave}
            onDragOver={handleDragOver}
            onDrop={handleDrop}
          >
            <Upload className="h-4 w-4 cwm-dropzone-icon" />
            <div className="cwm-dropzone-text">
              {t('workspace.dragFilesHere')}<span>{t('workspace.clickToBrowse')}</span>
              <div className="cwm-dropzone-sublabel">{t('workspace.filesUploadNote')}</div>
            </div>
            <input
              ref={fileInputRef}
              type="file"
              multiple
              style={{ display: 'none' }}
              onChange={(e) => {
                if (e.target.files?.length) addFiles(e.target.files);
                e.target.value = '';
              }}
            />
          </div>

          {/* Queued files */}
          {queuedFiles.length > 0 && (
            <div className="cwm-file-list">
              {queuedFiles.map((file) => (
                <div key={file.name} className="cwm-file-item">
                  <FileText className="h-4 w-4 cwm-file-icon" />
                  <span className="cwm-file-name">{file.name}</span>
                  <span className="cwm-file-size">{formatBytes(file.size, locale)}</span>
                  <button
                    type="button"
                    className="cwm-file-remove"
                    onClick={() => removeFile(file.name)}
                  >
                    <X className="h-3.5 w-3.5" />
                  </button>
                </div>
              ))}
            </div>
          )}
        </div>
      )}
      {/* DALTON-HOOK(workspace-dedup): duplicate company workspace & coverage suggestion notice cards */}
      {refusal?.kind === 'companyExists' && (
        <DuplicateCompanyNotice
          requestedName={refusal.requestedName}
          matches={refusal.matches}
          disabled={submitting || !!preparingTarget}
          onCloseModal={() => {
            resetAndClose();
            onLeave?.();
          }}
          onCreateAnyway={(requested) =>
            void submitCreate(true, requested, skipCoverageRegistrationRef.current)
          }
        />
      )}
      {refusal?.kind === 'coverageSuggestion' && (
        <CoverageSuggestionNotice
          requestedName={refusal.requestedName}
          suggestion={refusal.suggestion}
          currentCoverageKind={coverageKind}
          registrable={coverageUnitsEnabled}
          disabled={submitting || !!preparingTarget}
          onRegisterAndCreate={(requested) => void submitCreate(false, requested, false)}
          onCreateWithoutRegistering={(requested) => void submitCreate(false, requested, true)}
        />
      )}
      {pickerTrigger && <DialogFooter message={formMessage} messageTone={refusal ? 'refusal' : 'status'}>{formButtons}</DialogFooter>}
    </form>
  );

  if (pickerTrigger) {
    if (!isOpen) return null;
    return (
      <Dialog open onOpenChange={(open) => { if (!open && canClose) resetAndClose(); }}>
        <DialogContent
          className="sm:max-w-md"
          closeDisabled={!canClose}
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            pickerTrigger.current?.focus();
          }}
        >
          <DialogHeader>
            <DialogTitle className="title-font">{t('workspace.newWorkspace')}</DialogTitle>
          </DialogHeader>
          {form}
        </DialogContent>
      </Dialog>
    );
  }

  const uploading = phase === 'progress';
  const progressButtons = creationStep === 'done' ? (
    <Button type="button" onClick={handleOpenWorkspace}>{t('workspaces:workspace.openWorkspace')}</Button>
  ) : creationStep === 'error' ? (
    <>
      <Button type="button" variant="ghost" disabled={submitting} onClick={resetAndClose}>{t('common.cancel')}</Button>
      <Button type="button" onClick={handleRetry}>{t('common.retry')}</Button>
    </>
  ) : null;
  const buttons = uploading ? progressButtons : formButtons;

  return (
    <AnimatePresence>
      {isOpen && (
        <ModalShell
          labelId={titleId}
          title={!uploading ? t('workspace.createNewWorkspace')
            : creationStep === 'done' ? t('workspaces:workspace.workspaceReady') : t('workspaces:workspace.uploadingFiles')}
          onClose={resetAndClose}
          closeDisabled={!canClose}
          keyboardAware // DALTON-HOOK(mobile-web)
          returnFocusTo={returnFocusTo} // DALTON-HOOK(dialog-focus-return)
          footer={buttons && <div className="flex justify-end gap-2">{buttons}</div>}
          message={uploading ? creationStep === 'error' && progressError : formMessage}
          messageTone={uploading || refusal ? 'refusal' : 'status'}
        >
          {uploading ? progress : form}
        </ModalShell>
      )}
    </AnimatePresence>
  );
}

/**
 * Step indicator row for the progress phase
 */
type StepStatus = 'done' | 'active' | 'error' | 'pending';

interface StepRowProps {
  label: string;
  status: StepStatus;
}

function StepRow({ label, status }: StepRowProps) {
  let icon: React.ReactNode;
  let iconClass: string;
  let labelClass = '';

  switch (status) {
    case 'done':
      icon = <CheckCircle2 className="h-5 w-5" />;
      iconClass = 'cwm-step-icon--done';
      break;
    case 'active':
      icon = <Loader size={20} className="text-current" />;
      iconClass = 'cwm-step-icon--active';
      break;
    case 'error':
      icon = <AlertCircle className="h-5 w-5" />;
      iconClass = 'cwm-step-icon--error';
      break;
    default:
      icon = <Circle className="h-5 w-5" />;
      iconClass = 'cwm-step-icon--pending';
      labelClass = 'cwm-step-label--pending';
  }

  return (
    <div className="cwm-step">
      <div className={`cwm-step-icon ${iconClass}`}>{icon}</div>
      <span className={`cwm-step-label ${labelClass}`}>{label}</span>
    </div>
  );
}

export default CreateWorkspaceModal;
