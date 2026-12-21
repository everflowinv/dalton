import { useId, useRef, useState, type DragEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { ClipboardPaste, FileArchive, FileText, Folder, FolderOpen, Upload } from 'lucide-react';
import { apiErrorStatus } from '@/api/errors';
import { Loader } from '@/components/ui/loader';
import { ModalShell } from '@/components/ui/ModalShell';
import { buttonSlot } from '@/components/ui/button-class';
import { toast } from '@/components/ui/use-toast';
import { useIsMobile } from '@/hooks/useIsMobile';
import { useLocale } from '@/hooks/useLocale';
import { formatBytes } from '@/lib/format';
import { cn } from '@/lib/utils';
import type { SkillLimits } from '@/pages/ChatAgent/utils/api';
import {
  declaredName,
  listFolder,
  pickedFolder,
  prepareFolder,
  prepareSkillMd,
  prepareZip,
  readDropped,
  skillZipCap,
  type Prepared,
  type PreparedSkill,
} from '@/pages/Plugins/components/skillUpload';
import { wantsExample } from '@/pages/Plugins/components/skillUploadProblems';
import {
  describeTeamUploadProblem,
  findTeamSkillClash,
  teamUploadProblemFromError,
  type BuiltinSkillItem,
  type TeamSkillItem,
  type TeamSkillUploadProblem,
} from '@/lib/dalton/teamSkills';

/**
 * Dalton thin wrapper mirroring upstream `SkillUploadModal.tsx` block-for-block
 * while keeping upstream untouched: reuses `skillUpload.ts` pure helpers, checks
 * clashes via `findTeamSkillClash` (team names + built-in names/commands only;
 * personal skills never trigger a "replace" warning), maps team error codes,
 * and stays on Settings after success.
 */

const NOOP = () => {};
const ICON = { zip: FileArchive, folder: Folder, file: FileText, paste: FileText } as const;
const FOLDER_PICKER = { webkitdirectory: '' } as object;
const WALK_CAP = 256;

const quietButton =
  'inline-flex items-center gap-1.5 px-2 py-1 text-xs rounded-md transition-colors hover:bg-foreground/10 disabled:opacity-50 disabled:pointer-events-none h-9 md:h-auto';

export function DaltonTeamSkillUploadModal({
  limits,
  existingTeamNames,
  builtinSkills,
  canWrite,
  onClose,
  onUpload,
}: {
  limits: SkillLimits | undefined;
  existingTeamNames: ReadonlySet<string>;
  builtinSkills: readonly BuiltinSkillItem[];
  canWrite: boolean;
  onClose: () => void;
  onUpload: (file: File, onProgress: (percent: number) => void) => Promise<TeamSkillItem>;
}) {
  const { t } = useTranslation();
  const locale = useLocale();
  const isMobile = useIsMobile();
  const titleId = useId();
  const pasteId = useId();
  const fileRef = useRef<HTMLInputElement>(null);
  const folderRef = useRef<HTMLInputElement>(null);
  const pickSeq = useRef(0);

  const [mode, setMode] = useState<'pick' | 'paste'>('pick');
  const [picked, setPicked] = useState<PreparedSkill | null>(null);
  const [reading, setReading] = useState(false);
  const [text, setText] = useState('');
  const [problem, setProblem] = useState<TeamSkillUploadProblem | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const close = uploading ? NOOP : onClose;

  const name = mode === 'paste' ? declaredName(text) : (picked?.name ?? null);
  const clashProblem = findTeamSkillClash(name, existingTeamNames, builtinSkills);
  const shown: TeamSkillUploadProblem | null = problem ?? clashProblem;
  const ready = mode === 'paste' ? text.trim() !== '' : picked !== null;
  const canUpload = canWrite && ready && !reading && !uploading && clashProblem === null;
  const example = `---\nname: earnings-recap\ndescription: ${t('plugins:skillUpload.exampleDescription')}\n---`;

  async function prepare(work: () => Promise<Prepared>) {
    const seq = ++pickSeq.current;
    setProblem(null);
    setPicked(null);
    setReading(true);
    let result: Prepared;
    try {
      result = await work();
    } catch {
      result = { problem: { kind: 'unreadable' } };
    }
    if (seq !== pickSeq.current) return;
    setReading(false);
    if (result.problem) setProblem({ kind: 'upload', inner: result.problem });
    else setPicked(result.skill);
  }

  function pickFile(file: File | undefined) {
    if (!file) return;
    const lower = file.name.toLowerCase();
    void prepare(async () => {
      if (lower.endsWith('.zip')) return prepareZip(file, limits);
      if (lower.endsWith('.md')) return prepareSkillMd('file', file.name, file, limits);
      return { problem: { kind: 'unsupported' } };
    });
  }

  function pickFolder(files: File[]) {
    if (files.length === 0) return;
    const { label, entries } = pickedFolder(files);
    void prepare(() => prepareFolder(label, entries, limits));
  }

  function drop(e: DragEvent<HTMLDivElement>) {
    e.preventDefault();
    setDragOver(false);
    if (uploading) return;
    const roots = Array.from(e.dataTransfer.items ?? [])
      .map((item) => (item.kind === 'file' ? item.webkitGetAsEntry() : null))
      .filter((entry): entry is FileSystemEntry => entry !== null);
    const first = e.dataTransfer.files?.[0];
    if (roots.length === 0 || (roots.length === 1 && roots[0].isFile)) {
      pickFile(first);
      return;
    }
    const folder = roots.length === 1 ? (roots[0] as FileSystemDirectoryEntry) : null;
    void prepare(async () => {
      const top = folder ? await listFolder(folder) : roots;
      const { entries, truncated } = await readDropped(top, WALK_CAP);
      return prepareFolder(folder?.name ?? null, entries, limits, truncated);
    });
  }

  async function upload() {
    if (!canWrite || !canUpload) return;
    setUploading(true);
    setProblem(null);
    let skill = picked;
    if (mode === 'paste') {
      const result = await prepareSkillMd('paste', null, text, limits).catch(
        (): Prepared => ({ problem: { kind: 'unreadable' } }),
      );
      if (result.problem) {
        setProblem({ kind: 'upload', inner: result.problem });
        setUploading(false);
        return;
      }
      skill = result.skill;
      const pasteClash = findTeamSkillClash(skill.name, existingTeamNames, builtinSkills);
      if (pasteClash) {
        setProblem(pasteClash);
        setUploading(false);
        return;
      }
    }
    if (!skill) {
      setUploading(false);
      return;
    }
    try {
      const added = await onUpload(skill.upload, setProgress);
      toast({
        title: t('plugins:skillUpload.added', { name: added.name }),
        duration: 6000,
      });
      onClose();
    } catch (err) {
      // 403 is handled by the parent (closes modal and refreshes identity).
      if (apiErrorStatus(err) === 403) return;
      setProblem(teamUploadProblemFromError(err, skill.name));
      setUploading(false);
      setProgress(0);
    }
  }

  const meta = picked
    ? [
        picked.name && picked.name !== picked.label ? picked.name : null,
        picked.fileCount !== null ? t('plugins:skillUpload.files', { count: picked.fileCount }) : null,
        formatBytes(picked.upload.size, locale),
      ]
        .filter(Boolean)
        .join(' · ')
    : '';
  const PickedIcon = picked ? ICON[picked.source] : Upload;
  const showExample = shown?.kind === 'upload' && wantsExample(shown.inner);

  const footer = (
    <div className="flex justify-end gap-2">
      <button
        type="button"
        {...buttonSlot('ghost')}
        onClick={close}
        disabled={uploading}
        className="px-3 py-1.5 text-xs rounded-md transition-colors hover:bg-foreground/10 disabled:opacity-50 disabled:pointer-events-none h-9 md:h-auto"
        style={{ color: 'var(--color-text-tertiary)' }}
      >
        {t('common.cancel')}
      </button>
      <button
        type="button"
        {...buttonSlot()}
        onClick={upload}
        disabled={!canUpload}
        className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs rounded-md transition-colors disabled:opacity-50 h-9 md:h-auto"
        style={{
          color: 'var(--color-btn-primary-text)',
          backgroundColor: 'var(--color-btn-primary-bg)',
        }}
      >
        {uploading && <Loader size={12} className="text-current" />}
        {uploading
          ? t('plugins:skillUpload.uploading', { percent: progress })
          : t('plugins:skillUpload.upload')}
      </button>
    </div>
  );

  return (
    <ModalShell
      labelId={titleId}
      title={t('plugins:addMenu.uploadSkill')}
      subtitle={
        limits
          ? t(isMobile ? 'plugins:skillUpload.hintTouch' : 'plugins:skillUpload.hint', {
              size: formatBytes(skillZipCap(limits), locale).replace(' ', '\u00a0'),
            })
          : t(isMobile ? 'plugins:skillUpload.hintTouchUnsized' : 'plugins:skillUpload.hintUnsized')
      }
      onClose={onClose}
      closeDisabled={uploading}
      width="narrow"
      footer={footer}
    >
      {mode === 'pick' ? (
        <div
          role="button"
          tabIndex={0}
          aria-disabled={uploading || undefined}
          data-testid="team-skill-upload-zone"
          onClick={() => {
            if (!uploading) fileRef.current?.click();
          }}
          onKeyDown={(e) => {
            if (e.key !== 'Enter' && e.key !== ' ') return;
            e.preventDefault();
            if (!uploading) fileRef.current?.click();
          }}
          onDragOver={(e) => {
            e.preventDefault();
            if (!uploading) setDragOver(true);
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={drop}
          className={cn(
            'flex flex-col items-center justify-center gap-1.5 rounded-md py-8 px-4 cursor-pointer text-center',
            'border border-dashed focus-visible:outline-hidden',
            dragOver ? 'border-[color:var(--color-accent-primary)]' : 'border-[color:var(--color-border-muted)]',
            '[:root:not([data-pointer-focus])_&:focus-visible]:border-solid [:root:not([data-pointer-focus])_&:focus-visible]:border-[color:var(--color-accent-primary)] [:root:not([data-pointer-focus])_&:focus-visible]:shadow-[inset_0_0_0_1px_var(--color-accent-soft)]',
          )}
          style={{ color: 'var(--color-text-tertiary)' }}
        >
          {reading ? (
            <>
              <Loader size={14} className="text-current" />
              <span className="text-xs">{t('plugins:skillUpload.reading')}</span>
            </>
          ) : picked ? (
            <>
              <PickedIcon className="h-5 w-5" />
              <span className="text-xs max-w-full truncate" style={{ color: 'var(--color-text-primary)' }}>
                {picked.label ?? picked.name ?? t('plugins:skillUpload.droppedItems')}
              </span>
              <span className="text-[0.6875rem] max-w-full truncate">{meta}</span>
            </>
          ) : (
            <>
              <Upload className="h-5 w-5" />
              <span className="text-xs">
                {isMobile ? t('plugins:skillUpload.zoneTouch') : t('plugins:skillUpload.zone')}
              </span>
              {!isMobile && (
                <span className="text-[0.6875rem]">{t('plugins:skillUpload.zoneClick')}</span>
              )}
            </>
          )}
        </div>
      ) : (
        <div className="flex flex-col gap-1.5">
          <label htmlFor={pasteId} className="text-xs" style={{ color: 'var(--color-text-secondary)' }}>
            {t('plugins:skillUpload.pasteLabel')}
          </label>
          <textarea
            id={pasteId}
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              setProblem(null);
            }}
            placeholder={`${example}\n\n${t('plugins:skillUpload.pasteBody')}`}
            rows={10}
            spellCheck={false}
            disabled={uploading}
            autoFocus
            data-testid="team-skill-upload-paste"
            className="w-full px-3 py-2 text-xs rounded-md bg-transparent font-mono resize-none"
            style={{ color: 'var(--color-text-primary)', border: '1px solid var(--color-border-muted)' }}
          />
        </div>
      )}

      {shown ? (
        <div className="flex flex-col gap-2" data-testid="team-skill-upload-problem">
          <p className="text-xs" style={{ color: 'var(--color-loss)' }}>
            {describeTeamUploadProblem(shown, t, locale)}
          </p>
          {showExample && (
            <pre
              className="text-[0.6875rem] font-mono px-3 py-2 rounded-md overflow-x-auto"
              style={{
                color: 'var(--color-text-secondary)',
                backgroundColor: 'var(--color-bg-card)',
                border: '1px solid var(--color-border-muted)',
              }}
            >
              {example}
            </pre>
          )}
        </div>
      ) : null}

      <div className="flex flex-wrap items-center gap-1 -mx-2" style={{ color: 'var(--color-text-secondary)' }}>
        {mode === 'pick' ? (
          <>
            {!isMobile && (
              <button
                type="button"
                className={quietButton}
                disabled={uploading}
                onClick={() => folderRef.current?.click()}
              >
                <FolderOpen className="h-3.5 w-3.5" />
                {t('plugins:skillUpload.chooseFolder')}
              </button>
            )}
            <button
              type="button"
              className={quietButton}
              disabled={uploading}
              onClick={() => {
                setMode('paste');
                setProblem(null);
              }}
            >
              <ClipboardPaste className="h-3.5 w-3.5" />
              {t('plugins:skillUpload.paste')}
            </button>
          </>
        ) : (
          <button
            type="button"
            className={quietButton}
            disabled={uploading}
            onClick={() => {
              setMode('pick');
              setProblem(null);
            }}
          >
            <Upload className="h-3.5 w-3.5" />
            {t('plugins:skillUpload.backToFiles')}
          </button>
        )}
      </div>

      <input
        ref={fileRef}
        type="file"
        accept=".zip,.md,application/zip,text/markdown"
        className="hidden"
        tabIndex={-1}
        data-testid="team-skill-upload-file"
        onChange={(e) => {
          pickFile(e.target.files?.[0]);
          e.target.value = '';
        }}
      />
      <input
        ref={folderRef}
        type="file"
        {...FOLDER_PICKER}
        className="hidden"
        tabIndex={-1}
        data-testid="team-skill-upload-folder"
        onChange={(e) => {
          pickFolder(Array.from(e.target.files ?? []));
          e.target.value = '';
        }}
      />
    </ModalShell>
  );
}
