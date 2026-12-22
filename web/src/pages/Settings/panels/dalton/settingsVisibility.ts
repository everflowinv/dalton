// Dalton Settings card & search visibility: the shared context type and every
// `canShowDalton*` predicate the upstream `sections.ts` gates entries with.
// Team Memory switch entry (team-memory-toggle) and Personal vs Team Management
// groups with minTier guards (settings-reorg) read these predicates.
import { CAPABILITY_IDS, hasRequiredCapability, type CapabilityId } from '@/hooks/useCapabilities';
import { useServerPacks } from '@/hooks/useServerPacks';
import type { OfferedPacks } from '@/packs/offered';
// Circular with sections.ts (which re-exports this file); both are only called at render time.
import { asSection, settingAt, type Section } from '../../sections';
import {
  canShowDaltonCosSharingCard,
  type DaltonSettingVisibilityContext,
} from './DaltonCosSharingCard';
import { canShowDaltonHomeTeamMemoryCard } from './DaltonHomeTeamMemoryCard';
import { canShowDaltonInviteAdminCard } from './DaltonInvitesCard';
import { canShowDaltonMembersCard } from '@/lib/dalton/budgetSettings';
import { canShowDaltonFeishuScopesCard } from './FeishuReadScopesCard';
import { canShowDaltonWeixinBindCard } from './weixinVisibility';
import { DALTON_FEATURE_TOGGLE_SETTINGS } from './featureToggles';

/** Discord channels card & search visibility: requires verified admin tier and channel_discord capability. */
export function canShowDaltonDiscordChannelsCard(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  if (!ctx) return false;
  if (!hasRequiredCapability(ctx.capabilities, 'channel_discord')) return false;
  if (ctx.discordChannelsAdmin !== undefined) {
    return ctx.discordChannelsAdmin;
  }
  return ctx.callerTier === 'admin';
}

/** Global ops notification targets card & search visibility: requires admin tier, channel_gateway, and an enabled sub-channel. */
export function canShowDaltonOpsNotifyTargetsCard(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  if (!ctx || ctx.capabilitiesLoading) return false;
  if (ctx.callerTier !== 'admin') return false;
  if (!hasRequiredCapability(ctx.capabilities, 'channel_gateway')) return false;
  return hasRequiredCapability(ctx.capabilities, [
    'channel_feishu',
    'channel_discord',
    'channel_weixin',
  ]);
}

const EMPTY_CAPABILITIES: ReadonlySet<CapabilityId> = new Set<CapabilityId>();

/**
 * First URL candidate whose visibility depends on capabilities while loading.
 * Candidates that are always hidden are skipped (matching `readSection` fallback),
 * and an always-visible candidate stops the scan immediately.
 */
export function resolvePendingCapabilitySection<S extends string>(
  viewKind: 'section' | 'portal' | 'away',
  candidates: readonly S[],
  isShown: (section: S, ctx: DaltonSettingVisibilityContext, offered?: OfferedPacks) => boolean,
  ctx: DaltonSettingVisibilityContext,
  offered?: OfferedPacks,
): S | null {
  if (viewKind !== 'section' || !ctx.capabilitiesLoading) return null;
  const allKnownCapabilities: ReadonlySet<CapabilityId> = new Set<CapabilityId>(CAPABILITY_IDS);
  for (const candidate of candidates) {
    const shownEmpty = isShown(candidate, { ...ctx, capabilities: EMPTY_CAPABILITIES }, offered);
    const shownAll = isShown(candidate, { ...ctx, capabilities: allKnownCapabilities }, offered);
    if (shownEmpty !== shownAll) return candidate;
    if (shownEmpty) return null;
  }
  return null;
}

/** React wrapper so Settings keeps its upstream `useServerPacks()` call intact. */
export function usePendingCapabilitySection<S extends string>(
  viewKind: 'section' | 'portal' | 'away',
  candidates: readonly S[],
  isShown: (section: S, ctx: DaltonSettingVisibilityContext, offered?: OfferedPacks) => boolean,
  ctx: DaltonSettingVisibilityContext,
): S | null {
  const serverPacks = useServerPacks();
  return resolvePendingCapabilitySection(viewKind, candidates, isShown, ctx, serverPacks);
}

/** Artifact inline-comment preferences visibility: hidden when deployment disables artifact publishing. */
export function canShowDaltonArtifactCommentSettings(
  ctx?: DaltonSettingVisibilityContext | null,
): boolean {
  return ctx?.artifactCommentsEnabled !== false;
}

export {
  canShowDaltonCosSharingCard,
  canShowDaltonHomeTeamMemoryCard,
  canShowDaltonInviteAdminCard,
  canShowDaltonMembersCard,
  canShowDaltonFeishuScopesCard,
  canShowDaltonWeixinBindCard,
  DALTON_FEATURE_TOGGLE_SETTINGS,
  type DaltonSettingVisibilityContext,
};

/** The sections a Settings URL asks for, in the order `readSection` tries them. */
export function sectionCandidates(params: URLSearchParams, hash: string): Section[] {
  const cleanHash = hash.replace(/^#/, '');
  return [settingAt(hash)?.section, asSection(cleanHash), asSection(params.get('tab'))].filter(
    (s): s is Section => Boolean(s),
  );
}
