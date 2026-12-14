/**
 * fetch for a request that may carry an undici `dispatcher` (connection pool Agent).
 *
 * A dispatcher only works with the fetch from the same undici release: Node's
 * built-in fetch bundles its own undici, whose handler API differs across Node
 * 22 / 24 / 26 (e.g. `invalid onError method`, `invalid onRequestStart method`). So a request with a dispatcher
 * uses the `undici` package's fetch, matching the Agent it was built with; any
 * other request uses the built-in fetch.
 */
export const dispatchFetch: typeof fetch = async (input, init) => {
  if ((init as { dispatcher?: unknown } | undefined)?.dispatcher === undefined) {
    return globalThis.fetch(input, init);
  }
  const { fetch: undiciFetch } = await import("undici");
  return (undiciFetch as unknown as typeof fetch)(input, init);
};
