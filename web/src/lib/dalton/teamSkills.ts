import type { TFunction } from 'i18next';
import { api } from '@/api/client';
import { apiErrorObject, apiErrorStatus, formatApiErrorDetail } from '@/api/errors';
import type { SkillContent, SkillLimits } from '@/pages/ChatAgent/utils/api';
import {
  describeProblem,
  problemFromError,
  type UploadProblem,
} from '@/pages/Plugins/components/skillUploadProblems';

export interface TeamSkillItem {
  name: string;
  description: string;
  command: string;
  origin: 'org';
  size_bytes: number;
  file_count: number;
  content_hash: string;
  uploaded_by: string | null;
  created_at: string | null;
  updated_at: string | null;
}

export interface BuiltinSkillItem {
  name: string;
  description: string;
  command: string;
  origin: 'platform';
  readonly: true;
}

export interface TeamSkillsListResponse {
  team_skills: TeamSkillItem[];
  builtin_skills: BuiltinSkillItem[];
  limits: SkillLimits;
}

const BASE = '/api/v1/dalton/team-skills';

export async function fetchTeamSkills(): Promise<TeamSkillsListResponse> {
  const { data } = await api.get<TeamSkillsListResponse>(BASE);
  return data;
}

export async function fetchTeamSkillContent(
  name: string,
  path = 'SKILL.md',
): Promise<SkillContent> {
  const { data } = await api.get<SkillContent>(
    `${BASE}/${encodeURIComponent(name)}/content`,
    { params: { path } },
  );
  return data;
}

export async function uploadTeamSkill(
  file: File,
  onProgress: ((percent: number) => void) | null = null,
): Promise<TeamSkillItem> {
  const formData = new FormData();
  formData.append('file', file);
  const { data } = await api.post<TeamSkillItem>(BASE, formData, {
    onUploadProgress: onProgress
      ? (e: { loaded: number; total?: number }) => {
          if (e.total) onProgress(Math.round((e.loaded / e.total) * 100));
        }
      : undefined,
  });
  return data;
}

export async function deleteTeamSkill(name: string): Promise<void> {
  await api.delete(`${BASE}/${encodeURIComponent(name)}`);
}

export type TeamSkillUploadProblem =
  | { kind: 'teamExists'; name: string }
  | { kind: 'teamReserved'; name: string }
  | { kind: 'loginRequired' }
  | { kind: 'sessionRequired' }
  | { kind: 'adminRequired' }
  | { kind: 'upload'; inner: UploadProblem };

/**
 * Single clash check for team uploads: compares against existing team skills
 * and built-ins (both `name` and `command`, matching `skillUpload.ts:findClash`).
 * Personal skills are intentionally excluded so admins never get a false replace notice.
 */
export function findTeamSkillClash(
  name: string | null,
  existingTeamNames: ReadonlySet<string>,
  builtinSkills: readonly BuiltinSkillItem[],
): TeamSkillUploadProblem | null {
  if (!name) return null;
  if (builtinSkills.some((b) => b.name === name || b.command === name)) {
    return { kind: 'teamReserved', name };
  }
  if (existingTeamNames.has(name)) {
    return { kind: 'teamExists', name };
  }
  return null;
}

/** Map upload refusals (team codes first, then upstream `skillUploadProblems`). */
export function teamUploadProblemFromError(err: unknown, fallbackName?: string | null): TeamSkillUploadProblem {
  const detail = apiErrorObject(err);
  const code = typeof detail?.code === 'string' ? detail.code : null;
  const name = typeof detail?.name === 'string' && detail.name ? detail.name : (fallbackName ?? '');
  if (code === 'team_skill_exists') return { kind: 'teamExists', name };
  if (code === 'skill_name_reserved') return { kind: 'teamReserved', name };
  if (code === 'login_mode_required') return { kind: 'loginRequired' };
  if (code === 'session_auth_required') return { kind: 'sessionRequired' };
  if (code === 'admin_required') return { kind: 'adminRequired' };
  return { kind: 'upload', inner: problemFromError(err) };
}

export function describeTeamUploadProblem(
  problem: TeamSkillUploadProblem,
  t: TFunction,
  locale: string,
): string {
  switch (problem.kind) {
    case 'teamExists':
      return t('settings:dalton.teamSkills.errorExists', { name: problem.name });
    case 'teamReserved':
      return t('settings:dalton.teamSkills.errorReserved', { name: problem.name });
    case 'loginRequired':
      return t('settings:dalton.teamSkills.errorLoginRequired');
    case 'sessionRequired':
      return t('settings:dalton.teamSkills.errorSessionRequired');
    case 'adminRequired':
      return t('settings:dalton.teamSkills.errorAdminRequired');
    case 'upload':
      return describeProblem(problem.inner, t, locale);
  }
}

/** Map delete/write failures to actionable localized text (502 stays retryable, 404 is localized). */
export function teamSkillErrorMessage(err: unknown, t: TFunction): string {
  const detail = apiErrorObject(err);
  const code = typeof detail?.code === 'string' ? detail.code : null;
  const status = apiErrorStatus(err);
  if (code === 'login_mode_required') return t('settings:dalton.teamSkills.errorLoginRequired');
  if (code === 'session_auth_required') return t('settings:dalton.teamSkills.errorSessionRequired');
  if (code === 'admin_required') return t('settings:dalton.teamSkills.errorAdminRequired');
  if (status === 404) return t('settings:dalton.teamSkills.deleteNotFound');
  if (status === 502 || status === 503) return t('settings:dalton.teamSkills.deleteRetryError');
  return formatApiErrorDetail(err) || t('settings:dalton.teamSkills.deleteRetryError');
}
