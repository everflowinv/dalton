/**
 * Search index entries for remote MCP OAuth grants and Personal Access Tokens
 * under Settings -> Integrations, gated by the `mcp_gateway` capability.
 */
export const DALTON_MCP_SETTINGS = {
  daltonMcpGrants: {
    section: 'integrations',
    anchor: 'dalton-mcp-grants',
    labelKey: 'settings:dalton.mcpGrants.title',
    descKey: 'settings:dalton.mcpGrants.description',
    keywords: 'MCP 授权 OAuth 外部客户端 连接器 mcp grants oauth clients',
    capability: 'mcp_gateway',
  },
  daltonMcpPats: {
    section: 'integrations',
    anchor: 'dalton-mcp-pats',
    labelKey: 'settings:dalton.mcpPats.title',
    descKey: 'settings:dalton.mcpPats.description',
    keywords: '个人访问令牌 MCP PAT Bearer token dmcp personal access token',
    capability: 'mcp_gateway',
  },
} as const;
