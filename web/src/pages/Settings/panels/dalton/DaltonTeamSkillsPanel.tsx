import { useId, useMemo, useState } from 'react';
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { Trash2, Upload } from 'lucide-react';
import { apiErrorStatus } from '@/api/errors';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import { DropdownMenuItem, DropdownMenuSeparator } from '@/components/ui/dropdown-menu';
import { Loader } from '@/components/ui/loader';
import { ModalShell } from '@/components/ui/ModalShell';
import { toast } from '@/components/ui/use-toast';
import { HeaderButton } from '@/components/mcp/McpPrimitives';
import { DaltonInlineNotice } from '@/components/dalton/primitives';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { invalidateSkillFanout } from '@/hooks/useSkills';
import { isAdminLoginUnavailable } from '@/lib/dalton/adminLoginMode';
import {
  deleteTeamSkill,
  fetchTeamSkillContent,
  fetchTeamSkills,
  teamSkillErrorMessage,
  uploadTeamSkill,
  type BuiltinSkillItem,
  type TeamSkillItem,
  type TeamSkillsListResponse,
} from '@/lib/dalton/teamSkills';
import { AnimatePresence } from '@/lib/framer';
import { queryKeys } from '@/lib/queryKeys';
import { BrandMark } from '@/pages/ChatAgent/components/mcp/BrandMark';
import { DetailAsideBlock, DetailHeader } from '@/pages/Plugins/components/DetailPage';
import { EmptyState } from '@/pages/Plugins/components/EmptyState';
import { PluginListFrame } from '@/pages/Plugins/components/PluginListFrame';
import { MetaLine } from '@/pages/Plugins/components/pluginsPage/parts';
import { SkillDocument } from '@/pages/Plugins/components/pluginsPage/SkillDocument';
import { SkillFiles } from '@/pages/Plugins/components/pluginsPage/SkillFiles';
import {
  CellMenu,
  CellState,
  CommandChip,
  SurfaceCell,
  SurfaceGrid,
  SurfaceSection,
} from '@/pages/Plugins/components/surface/Surface';
import { usePluginListSurface } from '@/pages/Plugins/hooks/usePluginListSurface';
import type { BulkActions } from '@/pages/Plugins/utils/bulkActions';
import { matchesFilter } from '@/pages/Plugins/utils/groupOrigins';
import '@/pages/Plugins/components/pluginsPage/pluginsPage.css';
import { DaltonTeamSkillUploadModal } from './DaltonTeamSkillUploadModal';

type AnyRow = TeamSkillItem | BuiltinSkillItem;

const EMPTY_BULK: BulkActions = { actions: [], count: 0, selectionKey: '', note: null };

function contentQueryKey(name: string | undefined, path: string) {
  return [...queryKeys.dalton.teamSkills(), 'content', name, path] as const;
}

/**
 * Lazy-loaded Settings -> Team Management -> Team Skills panel.
 *
 * Uses upstream Plugins list/detail primitives (`PluginListFrame`, `SurfaceSection`,
 * `SurfaceGrid`, `SurfaceCell`, `CellState`, `CellMenu`, `EmptyState`,
 * `DetailHeader`, `DetailAsideBlock`, `SkillFiles`, `SkillDocument`, `ModalShell`,
 * `Dialog`) with zero custom CSS.
 */
export default function DaltonTeamSkillsPanel() {
  const { t } = useTranslation();
  const queryClient = useQueryClient();
  const identity = useCallerIdentity({ revalidateOnOpen: true });

  const isOssMode = isAdminLoginUnavailable(identity);
  const canWrite = !isOssMode && identity.status === 'ready' && identity.isAdmin;

  const [uploadOpen, setUploadOpen] = useState(false);
  const [previewItem, setPreviewItem] = useState<AnyRow | null>(null);
  const [previewPath, setPreviewPath] = useState('SKILL.md');
  const [deleteTarget, setDeleteTarget] = useState<string | null>(null);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [deleteNotFound, setDeleteNotFound] = useState(false);
  const previewTitleId = useId();

  // Reset open write dialogs immediately during render if write permission is revoked.
  if (!canWrite && (uploadOpen || deleteTarget !== null || deleteError !== null || deleteNotFound)) {
    if (uploadOpen) setUploadOpen(false);
    if (deleteTarget !== null) setDeleteTarget(null);
    if (deleteError !== null) setDeleteError(null);
    if (deleteNotFound) setDeleteNotFound(false);
  }

  const listQuery = useQuery<TeamSkillsListResponse>({
    queryKey: queryKeys.dalton.teamSkills(),
    queryFn: fetchTeamSkills,
    staleTime: 30_000,
  });

  // Match SkillDetail.tsx: both queries share the same key for SKILL.md so first open fires one request.
  const listingQuery = useQuery({
    queryKey: contentQueryKey(previewItem?.name, 'SKILL.md'),
    queryFn: () => fetchTeamSkillContent(previewItem!.name, 'SKILL.md'),
    enabled: previewItem !== null,
  });

  const contentQuery = useQuery({
    queryKey: contentQueryKey(previewItem?.name, previewPath),
    queryFn: () => fetchTeamSkillContent(previewItem!.name, previewPath),
    enabled: previewItem !== null,
  });

  const teamSkills = useMemo(() => listQuery.data?.team_skills ?? [], [listQuery.data]);
  const builtinSkills = useMemo(() => listQuery.data?.builtin_skills ?? [], [listQuery.data]);
  const allRows = useMemo<AnyRow[]>(() => [...teamSkills, ...builtinSkills], [teamSkills, builtinSkills]);
  const existingTeamNames = useMemo(() => new Set(teamSkills.map((s) => s.name)), [teamSkills]);
  const files = listingQuery.data?.files ?? [];

  const list = usePluginListSurface<AnyRow>({
    rows: allRows,
    matches: (row, query) => matchesFilter(query, row.name, row.description, row.command),
    key: (row) => `${row.origin}:${row.name}`,
    name: (row) => row.name,
    isOn: () => true,
    justAdded: 'skill',
    startWhen: false,
  });

  const invalidateAll = () => {
    void queryClient.invalidateQueries({ queryKey: queryKeys.dalton.teamSkills() });
    invalidateSkillFanout(queryClient);
  };

  const handleForbidden = (err: unknown): boolean => {
    if (apiErrorStatus(err) !== 403) return false;
    setUploadOpen(false);
    setDeleteTarget(null);
    setDeleteError(null);
    setDeleteNotFound(false);
    toast({ title: teamSkillErrorMessage(err, t), duration: 6000 });
    void identity.revalidate();
    return true;
  };

  const deleteMutation = useMutation({
    mutationFn: async (name: string) => {
      if (!canWrite) throw new Error('Permission denied');
      return deleteTeamSkill(name);
    },
    onSuccess: (_data, name) => {
      setDeleteError(null);
      setDeleteNotFound(false);
      setDeleteTarget(null);
      toast({
        title: t('settings:dalton.teamSkills.deleteSuccess', { name }),
        duration: 6000,
      });
      invalidateAll();
    },
    onError: (err) => {
      if (handleForbidden(err)) return;
      if (apiErrorStatus(err) === 404) {
        setDeleteNotFound(true);
        setDeleteError(teamSkillErrorMessage(err, t));
        invalidateAll();
        return;
      }
      setDeleteNotFound(false);
      setDeleteError(teamSkillErrorMessage(err, t));
    },
  });

  const openPreview = (row: AnyRow) => {
    setPreviewPath('SKILL.md');
    setPreviewItem(row);
  };

  const handleUpload = async (file: File, onProgress: (percent: number) => void) => {
    if (!canWrite) throw new Error('Permission denied');
    try {
      const added = await uploadTeamSkill(file, onProgress);
      invalidateAll();
      return added;
    } catch (err) {
      handleForbidden(err);
      throw err;
    }
  };

  const confirmDelete = () => {
    if (!canWrite || !deleteTarget || deleteNotFound || deleteMutation.isPending) return;
    setDeleteError(null);
    deleteMutation.mutate(deleteTarget);
  };

  const closeDeleteDialog = () => {
    if (deleteMutation.isPending) return;
    setDeleteTarget(null);
    setDeleteError(null);
    setDeleteNotFound(false);
  };

  const teamVisible = list.visible.filter((r): r is TeamSkillItem => r.origin === 'org');
  const builtinVisible = list.visible.filter((r): r is BuiltinSkillItem => r.origin === 'platform');
  const foldBuiltins = list.fold(3, builtinVisible.map((s) => s.name));

  return (
    <div
      id="dalton-team-skills"
      className="max-md:[&_.surface-cell-kebab]:h-9 max-md:[&_.surface-cell-kebab]:w-9 max-md:[&_.surface-cell-name]:whitespace-normal max-md:[&_.surface-cell-name]:break-words md:[&_.surface-cell-name]:whitespace-nowrap max-md:[&_.surface-cell-l2]:whitespace-normal max-md:[&_.surface-cell-l2]:break-words md:[&_.surface-cell-l2]:whitespace-nowrap"
    >
      <PluginListFrame
        list={{ ...list, controls: null }}
        query={listQuery}
        loadFailed={t('settings:dalton.teamSkills.loadError')}
        noun={t('plugins:filter.nounSkills')}
        bulk={EMPTY_BULK}
        hidden={false}
        className="pp-list"
      >
        {isOssMode ? (
          <DaltonInlineNotice tone="warning" className="mb-4" testId="team-skills-oss-notice">
            {t('settings:dalton.teamSkills.errorLoginRequired')}
          </DaltonInlineNotice>
        ) : identity.status === 'ready' && !identity.isAdmin ? (
          <DaltonInlineNotice tone="info" className="mb-4" testId="team-skills-readonly-notice">
            {t('settings:dalton.teamSkills.readonlyNotice')}
          </DaltonInlineNotice>
        ) : null}

        <SurfaceSection
          title={t('settings:dalton.teamSkills.teamGroupTitle')}
          count={teamVisible.length || undefined}
          action={
            canWrite && teamVisible.length > 0 ? (
              <HeaderButton
                icon={Upload}
                className="tap-target"
                onClick={() => setUploadOpen(true)}
              >
                {t('plugins:addMenu.uploadSkill')}
              </HeaderButton>
            ) : undefined
          }
        >
          {teamVisible.length > 0 ? (
            <SurfaceGrid>
              {teamVisible.map((skill) => {
                const command = skill.command && skill.command !== skill.name ? skill.command : null;
                return (
                  <SurfaceCell
                    key={skill.name}
                    mark={<BrandMark name={skill.name} kind="skill" size="md" />}
                    name={skill.name}
                    label={t('settings:dalton.teamSkills.viewAria', { name: skill.name })}
                    meta={command ? <CommandChip command={command} /> : null}
                    line={skill.description || null}
                    onOpen={() => openPreview(skill)}
                    menu={
                      <CellMenu label={t('mcp:row.actionsAria', { name: skill.name })}>
                        <p className="pp-menu-note">
                          {canWrite
                            ? t('settings:dalton.teamSkills.teamRowNote')
                            : t('settings:dalton.teamSkills.readonlyNotice')}
                        </p>
                        {canWrite && (
                          <>
                            <DropdownMenuSeparator />
                            <DropdownMenuItem
                              variant="destructive"
                              onSelect={() => {
                                setDeleteError(null);
                                setDeleteNotFound(false);
                                setDeleteTarget(skill.name);
                              }}
                            >
                              <Trash2 className="h-3.5 w-3.5" aria-hidden />
                              {t('plugins:skillsPage.remove')}
                            </DropdownMenuItem>
                          </>
                        )}
                      </CellMenu>
                    }
                  />
                );
              })}
            </SurfaceGrid>
          ) : (
            <EmptyState
              compact
              message={t('settings:dalton.teamSkills.teamEmpty')}
              action={
                canWrite ? (
                  <HeaderButton
                    variant="secondary"
                    icon={Upload}
                    className="tap-target"
                    onClick={() => setUploadOpen(true)}
                  >
                    {t('plugins:addMenu.uploadSkill')}
                  </HeaderButton>
                ) : undefined
              }
            />
          )}
        </SurfaceSection>

        {builtinVisible.length > 0 && (
          <SurfaceSection
            title={t('settings:dalton.teamSkills.builtinGroupTitle')}
            count={builtinVisible.length}
          >
            <SurfaceGrid {...foldBuiltins}>
              {builtinVisible.map((skill) => {
                const command = skill.command && skill.command !== skill.name ? skill.command : null;
                return (
                  <SurfaceCell
                    key={skill.name}
                    mark={<BrandMark name={skill.name} kind="skill" size="md" />}
                    name={skill.name}
                    label={t('settings:dalton.teamSkills.viewAria', { name: skill.name })}
                    meta={command ? <CommandChip command={command} /> : null}
                    line={skill.description || null}
                    trailing={
                      <CellState
                        state="off"
                        label={t('settings:dalton.teamSkills.builtinReadonlyBadge')}
                      />
                    }
                    onOpen={() => openPreview(skill)}
                    menu={
                      <CellMenu label={t('mcp:row.actionsAria', { name: skill.name })}>
                        <p className="pp-menu-note">{t('settings:dalton.teamSkills.builtinRowNote')}</p>
                      </CellMenu>
                    }
                  />
                );
              })}
            </SurfaceGrid>
          </SurfaceSection>
        )}
      </PluginListFrame>

      <AnimatePresence>
        {uploadOpen && canWrite && (
          <DaltonTeamSkillUploadModal
            limits={listQuery.data?.limits}
            existingTeamNames={existingTeamNames}
            builtinSkills={builtinSkills}
            canWrite={canWrite}
            onClose={() => setUploadOpen(false)}
            onUpload={handleUpload}
          />
        )}
      </AnimatePresence>

      <AnimatePresence>
        {previewItem !== null && (
          <ModalShell
            labelId={previewTitleId}
            density="reading"
            width="wide"
            onClose={() => setPreviewItem(null)}
            header={
              <div className="pr-12">
                <DetailHeader
                  name={previewItem.name}
                  labelId={previewTitleId}
                  kind="skill"
                  meta={
                    <MetaLine
                      parts={[
                        <span key="source">
                          {previewItem.origin === 'org'
                            ? t('settings:dalton.teamSkills.sourceTeam')
                            : t('settings:dalton.teamSkills.sourceBuiltin')}
                        </span>,
                      ]}
                    />
                  }
                  description={previewItem.description || undefined}
                />
              </div>
            }
          >
            <div className="detail-page max-md:[&_.pp-seg>button]:min-h-[44px] max-md:[&_.pp-seg>button]:px-3">
              <div
                className={
                  files.length > 1
                    ? 'detail-page-body max-md:[&_.pp-file]:h-9 md:[&_.pp-file]:h-7'
                    : 'detail-page-body is-single'
                }
              >
                <div className="detail-page-main">
                  <SkillDocument
                    key={previewPath}
                    path={previewPath}
                    content={contentQuery.data?.content}
                    size={contentQuery.data?.size ?? 0}
                    loading={contentQuery.isLoading}
                    failed={contentQuery.isError}
                  />
                </div>
                {files.length > 1 && (
                  <aside className="detail-page-aside">
                    <DetailAsideBlock title={t('plugins:skillsPage.files')}>
                      <SkillFiles files={files} selected={previewPath} onSelect={setPreviewPath} />
                    </DetailAsideBlock>
                  </aside>
                )}
              </div>
            </div>
          </ModalShell>
        )}
      </AnimatePresence>

      <Dialog
        open={deleteTarget !== null}
        onOpenChange={(open) => {
          if (!open) closeDeleteDialog();
        }}
      >
        <DialogContent
          closeDisabled={deleteMutation.isPending}
          className="sm:max-w-sm max-md:[&>button.absolute.right-4.top-4]:min-h-[44px] max-md:[&>button.absolute.right-4.top-4]:min-w-[44px] max-md:[&>button.absolute.right-4.top-4]:grid max-md:[&>button.absolute.right-4.top-4]:place-items-center"
        >
          <DialogHeader>
            <DialogTitle className="title-font">
              {t('settings:dalton.teamSkills.deleteConfirmTitle', { name: deleteTarget ?? '' })}
            </DialogTitle>
            <DialogDescription>
              {deleteNotFound ? deleteError : t('settings:dalton.teamSkills.deleteConfirmDesc')}
            </DialogDescription>
          </DialogHeader>
          {deleteError && !deleteNotFound && (
            <DaltonInlineNotice tone="error" testId="team-skills-delete-error">
              {deleteError}
            </DaltonInlineNotice>
          )}
          <DialogFooter className="pt-2">
            {deleteNotFound ? (
              <Button
                type="button"
                variant="outline"
                onClick={closeDeleteDialog}
                className="h-9 md:h-auto tap-target"
              >
                {t('common.close')}
              </Button>
            ) : (
              <>
                <Button
                  type="button"
                  variant="outline"
                  onClick={closeDeleteDialog}
                  disabled={deleteMutation.isPending}
                  className="h-9 md:h-auto"
                >
                  {t('common.cancel')}
                </Button>
                <Button
                  type="button"
                  variant="destructive"
                  onClick={confirmDelete}
                  disabled={deleteMutation.isPending || !canWrite}
                  className="inline-flex items-center gap-1.5 h-9 md:h-auto"
                >
                  {deleteMutation.isPending && <Loader size={12} className="text-current" />}
                  {deleteError
                    ? t('common.retry')
                    : t('settings:dalton.teamSkills.deleteButton')}
                </Button>
              </>
            )}
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
