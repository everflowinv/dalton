/** What `src/__tests__/hardcodedCopy.test.ts` accepts beyond upstream's own list, by file with its count. */
export const DALTON_KEEPS: Record<string, [count: number, why: string]> = {
  'api/oauth.ts': [3, 'product names'],
  'config/publicConfig.ts': [1, 'shown before the catalogs load, beside its Chinese'],
  'pages/ChatAgent/hooks/useChatMessages.ts': [1, 'stands in when the server gives no reason, worded as the server does'],
  'pages/ChatAgent/session/interrupts/buckets.ts': [2, "a tool's reply, matched"],
  'pages/ChatAgent/session/stream/processStreamEvent.ts': [1, 'stands in when the server gives no reason, worded as the server does'],
  'pages/ChatAgent/session/stream/steeringDelivery.ts': [1, 'stands in when the server gives no reason, worded as the server does'],
  'pages/Settings/sections.ts': [4, 'words a search matches'],
};

/** Dalton's own files, which word both languages side by side. */
export const DALTON_OWN = /(^|\/)dalton\//;
