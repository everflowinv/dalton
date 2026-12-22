/** The curated setup fields of a `GET /api/v1/models` response, shared by the setup tests. */
export const CURATED_SETUP_RESPONSE = {
  dalton_setup_candidates: [
    'gemini-4-neon-high-oauth',
    'gemini-4-carbon-medium-oauth',
    'claude-opus-5-6-oauth',
    'gpt-6.3-astra-oauth',
    'gpt-6.2-sol-oauth',
  ],
  dalton_setup_fallbacks: { 'claude-opus-5-6-oauth': 'claude-opus-5-5-medium-oauth' } as Record<string, string>,
  dalton_curated_providers: ['antigravity-oauth', 'claude-oauth', 'codex-oauth'],
};
