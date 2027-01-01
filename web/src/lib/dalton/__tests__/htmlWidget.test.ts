// @vitest-environment node
import { describe, it, expect } from 'vitest';
import type { HtmlWidgetData, MessageRecord } from '@/pages/ChatAgent/hooks/utils/types';
import { applyHtmlWidget } from '@/pages/ChatAgent/session/stream/htmlWidget';

function bubble(id: string, overrides: Partial<MessageRecord> = {}): MessageRecord {
  return { id, role: 'assistant', content: '', contentSegments: [], htmlWidgetProcesses: {}, ...overrides };
}

describe('Dalton widget artifact fields', () => {
  const bubbleId = 'ast-1';
  const artifactId = 'w-abc';
  const segmentId = `widget-${artifactId}`;
  const draw = (initial: MessageRecord[], payload: HtmlWidgetData) => {
    let messages = initial;
    applyHtmlWidget((update) => { messages = update(messages); }, bubbleId, artifactId, payload, 42);
    return messages;
  };

  // Migrated from deleted htmlWidgetHandlers.test.ts (DALTON-HOOK: channel-deep-links / share-redaction).
  it('preserves persistent widget_id and redacted flag when applying a widget artifact', () => {
    const persistentId = 'widget_deadbeef';
    const [message] = draw([bubble(bubbleId)], {
      html: '<p>interactive</p>',
      title: 'Interactive',
      widget_id: `  ${persistentId}  `,
      redacted: true,
    });
    expect(message.htmlWidgetProcesses).toMatchObject({
      [segmentId]: { widget_id: persistentId, redacted: true },
    });
  });
});
