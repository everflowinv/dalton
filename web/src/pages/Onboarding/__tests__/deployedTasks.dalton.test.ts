// DALTON-HOOK(onboarding-tasks): in a browser the getting-started checklist offers
// the apps' download page when the build has one, and leaves the task out otherwise.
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

  it('offers the download page in a browser, done once it is opened', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { deployedTasksFor } = await import('../registry');
    const deployedTasks = deployedTasksFor();
    expect(deployedTasks.map((t) => t.id)).toEqual([
      'dashboard',
      'market',
      'profile',
      'createWorkspace',
      'firstChat',
      'models',
      'desktopApp',
    ]);
    const task = deployedTasks.find((t) => t.id === 'desktopApp');
    expect(task).toMatchObject({ to: '/download', external: true, titleKey: 'sidebar.downloadApps' });
    expect(task?.doneWhen).toBeUndefined();
  });

  it('leaves the task out of a Core build that names no download page', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_DALTON_PROFILE', 'core');
    vi.stubEnv('VITE_DOWNLOAD_URL', '');
    vi.resetModules();

    const { deployedTasksFor } = await import('../registry');
    expect(deployedTasksFor().some((t) => t.id === 'desktopApp')).toBe(false);
  });

  it('skips rendering null-destination tasks', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { GETTING_STARTED_TASKS: daltonTasks } = await import('../registry');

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

    const { deployedTasksFor } = await import('../registry');
    const daltonDeployed = deployedTasksFor();
    expect(daltonDeployed.some((t) => t.id === 'desktopApp')).toBe(false);
    expect(daltonDeployed.some((t) => t.id === 'remoteControl')).toBe(false);
    expect(daltonDeployed.some((t) => t.id === 'integrations')).toBe(false);
  });

  // DALTON-HOOK(onboarding-tasks): chat intro hides the Mac remote-control workspace step under Dalton
  it('hides the Mac remote-control workspace step from deployedIntrosFor in Dalton build', async () => {
    vi.stubEnv('VITE_HOST_MODE', 'oss');
    vi.stubEnv('VITE_BRAND_MARK', 'everflow');
    vi.resetModules();

    const { deployedIntrosFor: daltonIntrosFor } = await import('../registry');
    const chatSteps = daltonIntrosFor().find((i) => i.id === 'chat')?.steps.map((s) => s.id) ?? [];
    expect(chatSteps).not.toContain('workspace');

    vi.stubEnv('VITE_BRAND_MARK', 'langalpha');
    vi.resetModules();

    const { deployedIntrosFor: upstreamIntrosFor } = await import('../registry');
    const upstreamChatSteps = upstreamIntrosFor().find((i) => i.id === 'chat')?.steps.map((s) => s.id) ?? [];
    expect(upstreamChatSteps).toContain('workspace');
  });
});
