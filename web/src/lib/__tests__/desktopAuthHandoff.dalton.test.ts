// @vitest-environment node
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { withShellReturn, shellHandoffUrl } from '@/lib/desktopAuthHandoff';

let shellScheme: string | undefined;
vi.mock('@/lib/desktop', () => ({
  get desktop() { return shellScheme === undefined ? undefined : { scheme: shellScheme }; },
  isDesktopShell: () => shellScheme !== undefined,
}));

beforeEach(() => {
  shellScheme = undefined;
});

describe('Everflow desktop auth handoff', () => {
  it('marks the Everflow shell with its own segment', () => {
    shellScheme = 'everflow';
    expect(withShellReturn('https://app.example.com/auth/confirm'))
      .toBe('https://app.example.com/auth/confirm/desktop-everflow');
  });

  it('hands the Everflow segment back to everflow://', () => {
    expect(shellHandoffUrl('/auth/confirm/desktop-everflow', '?token_hash=abc123&type=email'))
      .toBe('everflow://callback?token_hash=abc123&type=email');
  });

  it('does not expose a dalton:// segment (Core uses local auth)', () => {
    shellScheme = 'dalton';
    expect(withShellReturn('https://app.example.com/auth/confirm'))
      .toBe('https://app.example.com/auth/confirm');
    expect(shellHandoffUrl('/auth/confirm/desktop-dalton', '?token_hash=abc123&type=email'))
      .toBeNull();
  });
});
