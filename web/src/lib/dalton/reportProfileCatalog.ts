/**
 * Report profiles declared by the skills this deployment exposes, read once from
 * `GET /api/v1/dalton/report-profiles` (`useReportProfileCatalog`) and shared by
 * the report-type picker, the profile labels and the Radar helpers. Until it
 * loads, or when the request fails, the catalog is empty and callers fall back
 * to the static profiles. This module holds no API import, so plain helpers
 * (`industryReportRadar.ts`, the automation form) stay free of the client.
 */
import i18n from '@/i18n';
import type { Automation } from '@/types/automation';
import type { ManageTask } from '@/pages/Automations/utils/taskKind';

export type ReportRadar = 'industry_weekly' | 'owner_watchlist';

export interface ReportProfileEntry {
  profile: string;
  skill: string;
  /** Display names keyed by locale (`zh-CN`, `en-US`). */
  label: Record<string, string> | null;
  radar: ReportRadar | null;
}

export interface ReportProfileCatalog {
  profiles: ReportProfileEntry[];
  radar_skills: Array<{ skill: string; radar: ReportRadar }>;
}

const EMPTY_CATALOG: ReportProfileCatalog = { profiles: [], radar_skills: [] };

let catalog: ReportProfileCatalog = EMPTY_CATALOG;
/** In-flight or settled load; `null` means the next mount fetches. */
export const catalogLoad: { pending: Promise<void> | null } = { pending: null };
const listeners = new Set<() => void>();

export function getReportProfileCatalog(): ReportProfileCatalog {
  return catalog;
}

export function publishReportProfileCatalog(next: ReportProfileCatalog): void {
  catalog = next;
  listeners.forEach((listener) => listener());
}

/** Use this catalog without fetching (tests). */
export function setReportProfileCatalog(next: ReportProfileCatalog): void {
  catalogLoad.pending = Promise.resolve();
  publishReportProfileCatalog(next);
}

/** Drop the catalog so the next mount fetches again (tests). */
export function resetReportProfileCatalog(): void {
  catalogLoad.pending = null;
  publishReportProfileCatalog(EMPTY_CATALOG);
}

export function subscribeReportProfileCatalog(listener: () => void): () => void {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

export function catalogProfileLabel(profile: string, source: ReportProfileCatalog = catalog): string | null {
  const entry = source.profiles.find((item) => item.profile === profile);
  if (!entry?.label) return null;
  const lng = i18n.language || '';
  return entry.label[lng] ?? entry.label[lng.startsWith('zh') ? 'zh-CN' : 'en-US'] ?? null;
}

export function radarProfiles(radar: ReportRadar, source: ReportProfileCatalog = catalog): Set<string> {
  return new Set(source.profiles.filter((item) => item.radar === radar).map((item) => item.profile));
}

export function radarSkills(radar: ReportRadar, source: ReportProfileCatalog = catalog): string[] {
  return source.radar_skills.filter((item) => item.radar === radar).map((item) => item.skill);
}

export function extractReportProfileName(metadata: Record<string, unknown> | null | undefined): string {
  if (!metadata || typeof metadata !== 'object') return '';
  const rp = metadata.report_profile;
  if (typeof rp === 'string') return rp.trim().toLowerCase();
  if (rp && typeof rp === 'object' && 'profile' in rp) {
    return String((rp as { profile?: unknown }).profile ?? '').trim().toLowerCase();
  }
  return '';
}

/** Return true only for company automations whose report skill reads the owner's personal watchlist
 *  (`radar: owner_watchlist` in the report-profile catalog).
 *  Matches strictly by `metadata.report_profile` or skill name in `instruction` (never by task `name`).
 */
export function isOwnerWatchlistCompanyTask(
  automation:
    | (Pick<Automation, 'name' | 'instruction' | 'metadata'> & { scope?: string | null })
    | ManageTask
    | null
    | undefined,
  catalogSource: ReportProfileCatalog = getReportProfileCatalog(),
): boolean {
  if (!automation) return false;
  const scope = 'scope' in automation ? automation.scope : undefined;
  if (scope !== 'company') return false;
  const meta = 'metadata' in automation ? automation.metadata : undefined;
  const profile = extractReportProfileName(meta);
  if (profile && radarProfiles('owner_watchlist', catalogSource).has(profile)) return true;
  const instruction = 'instruction' in automation ? String(automation.instruction ?? '').toLowerCase() : '';
  return radarSkills('owner_watchlist', catalogSource).some((skill) => instruction.includes(skill));
}
