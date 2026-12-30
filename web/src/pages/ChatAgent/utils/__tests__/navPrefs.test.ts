import { beforeEach, describe, expect, it, vi } from 'vitest';
import {
  NAV_PREFS_DEFAULTS,
  getNavPrefs,
  reloadNavPrefs,
  resetNavPrefs,
  setNavPrefs,
} from '../navPrefs';

describe('navPrefs', () => {
  beforeEach(() => {
    localStorage.clear();
    resetNavPrefs();
  });

  it('returns defaults including coverage and standalone prefs when storage is empty', () => {
    expect(reloadNavPrefs()).toEqual(NAV_PREFS_DEFAULTS);
    expect(getNavPrefs()).toEqual({
      workspaceLimit: 'all',
      threadPageSize: 10,
      orderBy: 'custom',
      botThreadsIn: 'bot',
      botThreadsOrder: 'activity',
      botThreadsOpen: true,
      coverageLimit: 'all',
      coverageOrderBy: 'custom',
      standaloneLimit: 'all',
      standaloneOrderBy: 'custom',
      foldedSections: [],
    });
  });

  it('persists coverage and standalone display prefs to localStorage and reloads them', () => {
    setNavPrefs({
      coverageLimit: 5,
      coverageOrderBy: 'activity',
      standaloneLimit: 10,
      standaloneOrderBy: 'name',
    });

    const stored = JSON.parse(localStorage.getItem('nav.display') ?? '{}');
    expect(stored).toMatchObject({
      coverageLimit: 5,
      coverageOrderBy: 'activity',
      standaloneLimit: 10,
      standaloneOrderBy: 'name',
    });

    // Mutate in-memory state via reset-then-restore-storage to simulate a fresh page load.
    const savedRaw = localStorage.getItem('nav.display') as string;
    resetNavPrefs();
    localStorage.setItem('nav.display', savedRaw);

    expect(reloadNavPrefs()).toMatchObject({
      coverageLimit: 5,
      coverageOrderBy: 'activity',
      standaloneLimit: 10,
      standaloneOrderBy: 'name',
    });
  });

  it('fills defaults (custom order) when loading legacy nav.display missing coverage and standalone fields', () => {
    localStorage.setItem(
      'nav.display',
      JSON.stringify({
        workspaceLimit: 5,
        threadPageSize: 20,
        orderBy: 'activity',
      }),
    );

    expect(reloadNavPrefs()).toEqual({
      workspaceLimit: 5,
      threadPageSize: 20,
      orderBy: 'activity',
      botThreadsIn: 'bot',
      botThreadsOrder: 'activity',
      botThreadsOpen: true,
      coverageLimit: 'all',
      coverageOrderBy: 'custom',
      standaloneLimit: 'all',
      standaloneOrderBy: 'custom',
      foldedSections: [],
    });
  });

  it('falls back to defaults for invalid field values or malformed JSON', () => {
    localStorage.setItem(
      'nav.display',
      JSON.stringify({
        workspaceLimit: 10,
        coverageLimit: -3,
        coverageOrderBy: 'unknown',
        standaloneLimit: 'invalid',
        standaloneOrderBy: 123,
      }),
    );

    expect(reloadNavPrefs()).toEqual({
      ...NAV_PREFS_DEFAULTS,
      workspaceLimit: 10,
    });

    localStorage.setItem('nav.display', '{not-valid-json');
    expect(reloadNavPrefs()).toEqual(NAV_PREFS_DEFAULTS);
  });
});

/** The display options as a page load reads them, over what this device has kept. */
async function loaded(saved: unknown) {
  localStorage.setItem('nav.display', typeof saved === 'string' ? saved : JSON.stringify(saved));
  vi.resetModules();
  return import('../navPrefs');
}

describe('the saved display options', () => {
  beforeEach(() => localStorage.clear());

  it('come back as they were set', async () => {
    const set = {
      workspaceLimit: 5, threadPageSize: 20, orderBy: 'name', botThreadsIn: 'both',
      botThreadsOrder: 'created', botThreadsOpen: false,
      coverageLimit: 5, coverageOrderBy: 'activity', standaloneLimit: 10, standaloneOrderBy: 'name',
      foldedSections: ['shared'],
    } as const;
    (await loaded({})).setNavPrefs(set);
    const again = await loaded(localStorage.getItem('nav.display'));
    expect(again.getNavPrefs()).toEqual(set);
  });

  it('fall back one by one where a value is none of the choices', async () => {
    const { getNavPrefs, NAV_PREFS_DEFAULTS } = await loaded({
      workspaceLimit: 0, threadPageSize: 2.5, orderBy: 'size', botThreadsIn: 3,
      botThreadsOrder: null, botThreadsOpen: 'no', foldedSections: 'bots',
    });
    expect(getNavPrefs()).toEqual(NAV_PREFS_DEFAULTS);
    expect((await loaded({ workspaceLimit: 'some', orderBy: 'name' })).getNavPrefs())
      .toEqual({ ...NAV_PREFS_DEFAULTS, orderBy: 'name' });
  });

  it.each(['null', '[]', '{bad'])('start over from %s', async (raw) => {
    const { getNavPrefs, NAV_PREFS_DEFAULTS } = await loaded(raw);
    expect(getNavPrefs()).toEqual(NAV_PREFS_DEFAULTS);
  });

  it('take over the switch that listed bot threads in their workspace only', async () => {
    expect((await loaded({ groupBotThreads: false })).getNavPrefs().botThreadsIn).toBe('workspace');
    expect((await loaded({ groupBotThreads: true })).getNavPrefs().botThreadsIn).toBe('bot');
    expect((await loaded({ groupBotThreads: false, botThreadsIn: 'both' })).getNavPrefs().botThreadsIn).toBe('both');
  });

  it('keep only the sections there are', async () => {
    expect((await loaded({ foldedSections: ['shared', 'gone', 'bots'] })).getNavPrefs().foldedSections)
      .toEqual(['bots', 'shared']);
  });
});
