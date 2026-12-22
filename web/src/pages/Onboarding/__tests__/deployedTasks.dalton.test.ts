// DALTON-HOOK(onboarding-tasks): Dalton does not ship the desktop app, so its
// download task never reaches the getting-started checklist; in a browser the
// list (and with it the count and the progress ring) is six tasks.
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import type { GettingStartedTaskDef } from '../registry';

describe('Dalton getting-started tasks', () => {
  afterEach(() => {
    vi.doUnmock('@/lib/desktop');
    vi.unstubAllEnvs();
    vi.resetModules();
  });

  it('hides the desktop-app download task in DEPLOYED_TASKS even when DESKTOP_DOWNLOAD_URL is /download', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { DEPLOYED_TASKS, GETTING_STARTED_TASKS } = await import('../registry');
    // DALTON-HOOK(native-clients): GETTING_STARTED_TASKS now carries /download; DEPLOYED_TASKS still excludes desktopApp
    expect(GETTING_STARTED_TASKS.find((t) => t.id === 'desktopApp')?.to).toBe('/download');
    expect(DEPLOYED_TASKS.some((t) => t.id === 'desktopApp')).toBe(false);
  });

  it('offers six tasks in a browser in oss mode', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { DEPLOYED_TASKS } = await import('../registry');
    expect(DEPLOYED_TASKS.map((t) => t.id)).toEqual([
      'dashboard',
      'market',
      'profile',
      'createWorkspace',
      'firstChat',
      'models',
    ]);
  });

  it('skips rendering null-destination tasks and excludes desktopApp from DEPLOYED_TASKS in Dalton build', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { GETTING_STARTED_TASKS: daltonTasks, DEPLOYED_TASKS: daltonDeployed } = await import('../registry');
    const desktopDef = daltonTasks.find((t) => t.id === 'desktopApp');
    expect(desktopDef?.to).toBe('/download');
    expect(daltonDeployed.some((t) => t.id === 'desktopApp')).toBe(false);

    const { GettingStartedSection } = await import('../engine/GettingStarted');
    const onSelect = vi.fn<(def: GettingStartedTaskDef) => void>();
    const onDismiss = vi.fn<() => void>();
    const nullDestTask: GettingStartedTaskDef = {
      id: 'desktopApp',
      titleKey: 'onboarding.gettingStarted.tasks.desktopApp.title',
      descKey: 'onboarding.gettingStarted.tasks.desktopApp.desc',
      to: null,
    };
    render(
      React.createElement(
        MemoryRouter,
        null,
        React.createElement(GettingStartedSection, {
          tasks: [...daltonTasks.filter((t) => t.id !== 'desktopApp'), nullDestTask].map((def) => ({ def, done: false })),
          doneCount: 0,
          onSelect,
          onDismiss,
          defaultOpen: true,
        }),
      ),
    );

    expect(screen.queryByRole('button', { name: /desktopApp|Get the desktop app/i })).toBeNull();
  });

  // DALTON-HOOK(onboarding-tasks): remoteControl must also stay hidden in Dalton even if desktop shell is simulated
  it('hides remoteControl and desktopApp in Dalton build even under desktop shell', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.doMock('@/lib/desktop', () => ({ isDesktopShell: () => true }));
    vi.resetModules();

    const { DEPLOYED_TASKS: daltonDeployed } = await import('../registry');
    expect(daltonDeployed.some((t) => t.id === 'desktopApp')).toBe(false);
    expect(daltonDeployed.some((t) => t.id === 'remoteControl')).toBe(false);
    expect(daltonDeployed.some((t) => t.id === 'integrations')).toBe(false);
  });

  // DALTON-HOOK(onboarding-tasks): chat intro hides the Mac remote-control workspace step under Dalton
  it('hides the Mac remote-control workspace step from DEPLOYED_INTROS in Dalton build', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { DEPLOYED_INTROS: daltonIntros } = await import('../registry');
    const chatSteps = daltonIntros.find((i) => i.id === 'chat')?.steps.map((s) => s.id) ?? [];
    expect(chatSteps).not.toContain('workspace');

    vi.stubEnv('VITE_BRAND_MARK', 'langalpha');
    vi.resetModules();

    const { DEPLOYED_INTROS: upstreamIntros } = await import('../registry');
    const upstreamChatSteps = upstreamIntros.find((i) => i.id === 'chat')?.steps.map((s) => s.id) ?? [];
    expect(upstreamChatSteps).toContain('workspace');
  });
});
