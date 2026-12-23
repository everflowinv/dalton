import { describe, expect, it } from 'vitest';
import { threadShareMode } from '../threadShareMode';

const thread = (startedBy: string | null, owner: string | null) => ({ thread_user_id: startedBy, workspace_owner_id: owner });

describe('threadShareMode', () => {
  it.each([
    ['my own thread in my workspace', thread('me', 'me'), 'full'],
    ['a thread with no starter recorded in my workspace', thread(null, 'me'), 'full'],
    ["a colleague's thread in my workspace", thread('peer', 'me'), 'knowledge'],
    ["my thread in a colleague's workspace", thread('me', 'peer'), 'knowledge'],
    ["a colleague's thread in their own workspace", thread('peer', 'peer'), 'none'],
  ])('%s', (_name, row, mode) => {
    expect(threadShareMode('me', row)).toBe(mode);
  });

  it('answers nothing before the viewer or the workspace owner is known', () => {
    expect(threadShareMode(null, thread('me', 'me'))).toBeUndefined();
    expect(threadShareMode('me', thread('me', null))).toBeUndefined();
    expect(threadShareMode('me', undefined)).toBeUndefined();
  });
});
