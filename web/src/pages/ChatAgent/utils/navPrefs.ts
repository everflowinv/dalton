import { useSyncExternalStore } from 'react';

/**
 * Navigation panel display preferences, persisted to localStorage.
 * Module-level store (like the panel's pin state) so every panel instance —
 * one mounts per cached ChatView — sees the same values.
 */
/** Workspace & sidebar section ordering — mirrors the workspace gallery's sort modes. */
export type NavOrderBy = 'activity' | 'name' | 'custom';

/** Display count cap for a sidebar section; `'all'` disables truncation. */
export type DisplayLimit = number | 'all';

/** Where the threads a person's bots handed work to are listed: under the
 *  bot, in their workspace, or in both. */
export type BotThreadsPlace = 'bot' | 'workspace' | 'both';

const NAV_SECTIONS = ['bots', 'workspaces', 'shared'] as const;
/** A section of the panel's list, each folded on its own. */
export type NavSectionName = (typeof NAV_SECTIONS)[number];

export interface NavDisplayPrefs {
  /** Workspaces visible before the "Load all" row; 'all' shows everything. */
  workspaceLimit: DisplayLimit;
  /** Threads fetched/shown per workspace page ("Show more" loads another page). */
  threadPageSize: number;
  /** Workspace order: recency ('activity'), alphabetical ('name'), or the
   *  manual/pinned arrangement ('custom', synced with the gallery). */
  orderBy: NavOrderBy;
  /** Where a bot's handed-off threads are listed. With 'workspace' a bot is
   *  one row; with 'bot' its workspace's list leaves them out. */
  botThreadsIn: BotThreadsPlace;
  // DALTON-HOOK(coverage-sidebar): display prefs for coverage tree & standalone companies sections
  /** Top-level sectors visible in the coverage tree before "Show more"; 'all' shows everything. */
  coverageLimit: DisplayLimit;
  /** Ordering for the coverage tree ('custom' keeps API/document order; 'name'/'activity' re-sort siblings). */
  coverageOrderBy: NavOrderBy;
  /** Standalone companies visible before "Show more"; 'all' shows everything. */
  standaloneLimit: DisplayLimit;
  /** Ordering for the standalone companies list ('custom' keeps API order). */
  standaloneOrderBy: NavOrderBy;
  /** Sections folded to their header. */
  foldedSections: readonly NavSectionName[];
}

const STORAGE_KEY = 'nav.display';

export const NAV_PREFS_DEFAULTS: NavDisplayPrefs = {
  // 'all' by default so the nav reads as a browsable workspace tree. Only names
  // are paged (100 at a time beyond the first 20) and threads stay lazy per
  // expand, so the first-load cost is metadata-only — intentional, not a cap bug.
  workspaceLimit: 'all',
  threadPageSize: 10,
  orderBy: 'custom',
  botThreadsIn: 'bot',
  // DALTON-HOOK(coverage-sidebar): default limits & ordering for Dalton sidebar sections
  coverageLimit: 'all',
  coverageOrderBy: 'custom',
  standaloneLimit: 'all',
  standaloneOrderBy: 'custom',
  foldedSections: [],
};

function isValidLimit(value: unknown): value is DisplayLimit {
  return value === 'all' || (typeof value === 'number' && Number.isInteger(value) && value > 0);
}

function isValidOrderBy(value: unknown): value is NavOrderBy {
  return value === 'activity' || value === 'name' || value === 'custom';
}

function sanitize(raw: unknown): NavDisplayPrefs {
  const prefs = { ...NAV_PREFS_DEFAULTS };
  if (raw && typeof raw === 'object') {
    const {
      workspaceLimit,
      threadPageSize,
      orderBy,
      botThreadsIn,
      groupBotThreads,
      foldedSections,
      // DALTON-HOOK(coverage-sidebar)
      coverageLimit,
      coverageOrderBy,
      standaloneLimit,
      standaloneOrderBy,
    } = raw as Record<string, unknown>;
    if (isValidLimit(workspaceLimit)) {
      prefs.workspaceLimit = workspaceLimit;
    }
    if (typeof threadPageSize === 'number' && Number.isInteger(threadPageSize) && threadPageSize > 0) {
      prefs.threadPageSize = threadPageSize;
    }
    if (isValidOrderBy(orderBy)) {
      prefs.orderBy = orderBy;
    }
    if (botThreadsIn === 'bot' || botThreadsIn === 'workspace' || botThreadsIn === 'both') {
      prefs.botThreadsIn = botThreadsIn;
    } else if (groupBotThreads === false) {
      // The switch this choice replaced: off listed them in their workspace only.
      prefs.botThreadsIn = 'workspace';
    }
    // DALTON-HOOK(coverage-sidebar)
    if (isValidLimit(coverageLimit)) {
      prefs.coverageLimit = coverageLimit;
    }
    if (isValidOrderBy(coverageOrderBy)) {
      prefs.coverageOrderBy = coverageOrderBy;
    }
    if (isValidLimit(standaloneLimit)) {
      prefs.standaloneLimit = standaloneLimit;
    }
    if (isValidOrderBy(standaloneOrderBy)) {
      prefs.standaloneOrderBy = standaloneOrderBy;
    }
    if (Array.isArray(foldedSections)) {
      prefs.foldedSections = NAV_SECTIONS.filter((section) => foldedSections.includes(section));
    }
  }
  return prefs;
}

function load(): NavDisplayPrefs {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    return raw ? sanitize(JSON.parse(raw)) : { ...NAV_PREFS_DEFAULTS };
  } catch {
    return { ...NAV_PREFS_DEFAULTS };
  }
}

let _prefs: NavDisplayPrefs = load();
const _listeners = new Set<() => void>();

export function getNavPrefs(): NavDisplayPrefs {
  return _prefs;
}

export function setNavPrefs(update: Partial<NavDisplayPrefs>): void {
  _prefs = sanitize({ ..._prefs, ...update });
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(_prefs));
  } catch {
    // Storage unavailable (private mode) — prefs still apply for the session.
  }
  _listeners.forEach((fn) => fn());
}

export function resetNavPrefs(): void {
  _prefs = { ...NAV_PREFS_DEFAULTS };
  try {
    localStorage.removeItem(STORAGE_KEY);
  } catch {
    // ignore
  }
  _listeners.forEach((fn) => fn());
}

// DALTON-HOOK(coverage-sidebar): test helper to re-read navPrefs from localStorage
/** Re-read preferences from localStorage (used by tests simulating a page reload). */
export function reloadNavPrefs(): NavDisplayPrefs {
  _prefs = load();
  _listeners.forEach((fn) => fn());
  return _prefs;
}

function subscribe(fn: () => void): () => void {
  _listeners.add(fn);
  return () => _listeners.delete(fn);
}

export function useNavPrefs(): NavDisplayPrefs {
  return useSyncExternalStore(subscribe, getNavPrefs);
}

export function useSectionFolded(section: NavSectionName): boolean {
  return useSyncExternalStore(subscribe, () => _prefs.foldedSections.includes(section));
}

export function setSectionFolded(section: NavSectionName, folded: boolean): void {
  if (_prefs.foldedSections.includes(section) === folded) return;
  const others = _prefs.foldedSections.filter((name) => name !== section);
  setNavPrefs({ foldedSections: folded ? [...others, section] : others });
}
