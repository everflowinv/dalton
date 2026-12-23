import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import type { TFunction } from 'i18next';
import { api } from '@/api/client';
import {
  DEPLOYMENT_SETTINGS_ENDPOINT,
  type DeploymentValidationErrorItem,
} from '@/lib/dalton/deploymentCredentials';
import { useCallerIdentity } from '@/hooks/useCallerIdentity';
import { queryKeys } from '@/lib/queryKeys';
import type { OrgConnector } from '@/pages/ChatAgent/utils/api';

export type TeamConnectorAuth = 'shared' | 'member';

export interface TeamConnectorItem {
  id: string;
  name: string;
  url: string;
  auth: TeamConnectorAuth;
  enabled: boolean;
  external_readable: boolean;
  description: string;
  has_credential: boolean;
  connector_revision: number;
}

export interface TeamConnectorsResponse {
  revision: number;
  reserved_names: string[];
  connectors: TeamConnectorItem[];
}

export interface TeamConnectorCreatePayload {
  expected_revision: number;
  name: string;
  url: string;
  auth: TeamConnectorAuth;
  enabled?: boolean;
  description?: string;
  headers?: Record<string, string>;
}

export interface TeamConnectorUpdatePayload {
  expected_revision: number;
  name?: string;
  url?: string;
  auth?: TeamConnectorAuth;
  enabled?: boolean;
  description?: string;
  headers?: Record<string, string>;
}

export interface TeamConnectorDeletePayload {
  expected_revision: number;
}

export interface TeamConnectorMutationResponse {
  revision: number;
  connector: TeamConnectorItem;
}

export interface TeamConnectorDeleteResponse {
  revision: number;
  deleted_id: string;
}

export type TeamConnectorFieldName = 'name' | 'url' | 'description' | 'auth' | 'headers';

export const TEAM_CONNECTORS_ENDPOINT = `${DEPLOYMENT_SETTINGS_ENDPOINT}/team-connectors`;

export async function fetchTeamConnectors(): Promise<TeamConnectorsResponse> {
  const { data } = await api.get<TeamConnectorsResponse>(TEAM_CONNECTORS_ENDPOINT);
  return data;
}

export async function createTeamConnector(
  payload: TeamConnectorCreatePayload,
): Promise<TeamConnectorMutationResponse> {
  const { data } = await api.post<TeamConnectorMutationResponse>(TEAM_CONNECTORS_ENDPOINT, payload);
  return data;
}

export async function updateTeamConnector(
  connectorId: string,
  payload: TeamConnectorUpdatePayload,
): Promise<TeamConnectorMutationResponse> {
  const { data } = await api.patch<TeamConnectorMutationResponse>(
    `${TEAM_CONNECTORS_ENDPOINT}/${encodeURIComponent(connectorId)}`,
    payload,
  );
  return data;
}

export async function deleteTeamConnector(
  connectorId: string,
  payload: TeamConnectorDeletePayload,
): Promise<TeamConnectorDeleteResponse> {
  const { data } = await api.delete<TeamConnectorDeleteResponse>(
    `${TEAM_CONNECTORS_ENDPOINT}/${encodeURIComponent(connectorId)}`,
    { data: payload },
  );
  return data;
}

/** Invalidate both cards' queries and wait for active refetches so back-to-back writes see the new revision. */
export async function invalidateTeamConnectorQueries(
  queryClient: ReturnType<typeof useQueryClient>,
): Promise<void> {
  await Promise.all([
    queryClient.invalidateQueries({ queryKey: queryKeys.dalton.teamConnectors() }),
    queryClient.invalidateQueries({ queryKey: queryKeys.dalton.researchSourceAccess() }),
  ]);
}

export function useTeamConnectorsQuery(options: { enabled: boolean }) {
  return useQuery<TeamConnectorsResponse>({
    queryKey: queryKeys.dalton.teamConnectors(),
    queryFn: fetchTeamConnectors,
    enabled: options.enabled,
    staleTime: 15_000,
  });
}

export function useCreateTeamConnectorMutation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: [...queryKeys.dalton.teamConnectors(), 'create'],
    gcTime: 0,
    mutationFn: (payload: TeamConnectorCreatePayload) => createTeamConnector(payload),
    onSuccess: async () => {
      await invalidateTeamConnectorQueries(queryClient);
    },
  });
}

export function useUpdateTeamConnectorMutation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: [...queryKeys.dalton.teamConnectors(), 'update'],
    gcTime: 0,
    mutationFn: (vars: { connectorId: string; payload: TeamConnectorUpdatePayload }) =>
      updateTeamConnector(vars.connectorId, vars.payload),
    onSuccess: async () => {
      await invalidateTeamConnectorQueries(queryClient);
    },
  });
}

export function useDeleteTeamConnectorMutation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (vars: { connectorId: string; payload: TeamConnectorDeletePayload }) =>
      deleteTeamConnector(vars.connectorId, vars.payload),
    onSuccess: async () => {
      await invalidateTeamConnectorQueries(queryClient);
    },
  });
}

const FIELD_NAMES = new Set<string>(['name', 'url', 'description', 'auth', 'headers']);

function describeValidationReason(
  field: string,
  reason: string,
  t: TFunction,
): string {
  switch (reason) {
    case 'invalid_name':
      return t('settings:dalton.teamConnectors.errors.invalidName');
    case 'reserved_name':
      return t('settings:dalton.teamConnectors.errors.reservedName');
    case 'duplicate_name':
      return t('settings:dalton.teamConnectors.errors.duplicateName');
    case 'invalid_url':
      return t('settings:dalton.teamConnectors.errors.invalidUrl');
    case 'reserved_connector_host':
      return t('settings:dalton.teamConnectors.errors.reservedConnectorHost');
    case 'blocked_url':
      return t('settings:dalton.teamConnectors.errors.blockedUrl');
    case 'missing_credentials':
      return t('settings:dalton.teamConnectors.errors.missingCredentials');
    case 'invalid_headers':
      return t('settings:dalton.teamConnectors.errors.invalidHeaders');
    case 'not_allowed':
      return t('settings:dalton.teamConnectors.errors.headersNotAllowed');
    case 'value_too_long':
      return field === 'description'
        ? t('settings:dalton.teamConnectors.errors.descriptionTooLong')
        : t('settings:dalton.teamConnectors.errors.valueTooLong');
    case 'limit_exceeded':
      return t('settings:dalton.teamConnectors.errors.limitExceeded');
    case 'non_printable':
      return t('settings:dalton.teamConnectors.errors.invalidCharacters');
    default:
      return t('settings:dalton.teamConnectors.errors.saveError');
  }
}

export function mapTeamConnectorValidationErrors(
  errors: readonly DeploymentValidationErrorItem[],
  t: TFunction,
): {
  fieldErrors: Partial<Record<TeamConnectorFieldName, string>>;
  formError: string | null;
} {
  const fieldErrors: Partial<Record<TeamConnectorFieldName, string>> = {};
  let formError: string | null = null;

  for (const item of errors) {
    const message = describeValidationReason(item.setting_name, item.reason, t);
    if (FIELD_NAMES.has(item.setting_name)) {
      const key = item.setting_name as TeamConnectorFieldName;
      if (!fieldErrors[key]) {
        fieldErrors[key] = message;
      }
    } else if (!formError) {
      formError = message;
    }
  }

  return { fieldErrors, formError };
}

/** True when the app is running in Dalton multi-user mode (not single-user OSS or upstream platform). */
export function useTeamConnectorsMode(): boolean {
  return useCallerIdentity().isMultiUserAuth;
}

/** Copy for the Plugins connectors section: upstream wording outside Dalton multi-user mode. */
export function getTeamConnectorSectionCopy({
  isTeamMode,
  hasOrganizationName,
  orgT,
  t,
}: {
  isTeamMode: boolean;
  hasOrganizationName: boolean;
  orgT: (key: string) => string;
  t: TFunction;
}): {
  title: string;
  note: string;
  unreadable: string;
} {
  if (!isTeamMode) {
    return {
      title: t('org:organization.connectors.title'),
      note: orgT('org:organization.connectors.setUpBy'),
      unreadable: t('org:organization.connectors.unreadable'),
    };
  }
  return {
    title: t('org:organization.connectors.teamTitle'),
    note: hasOrganizationName
      ? orgT('org:organization.connectors.setUpBy')
      : t('org:organization.connectors.setUpByTeamAdmin'),
    unreadable: t('org:organization.connectors.teamUnreadable'),
  };
}

/** Origin badge label for an `origin === 'org'` row in a workspace MCP list. */
export function teamConnectorBadgeLabel(t: TFunction, isTeamMode: boolean): string {
  return isTeamMode ? t('mcp:row.team') : t('mcp:row.account');
}

/** True when a workspace `org` row matches a `member` connector the user has never signed in to. */
export function teamConnectorNeedsSignIn(
  server: { name: string; id?: string },
  connectors: readonly OrgConnector[] | undefined,
): boolean {
  if (!connectors || connectors.length === 0) return false;
  const match = connectors.find(
    (c) => (server.id ? c.id === server.id : false) || c.name === server.name,
  );
  return !!match && match.auth === 'member' && match.connection_status === null;
}
