import React from 'react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@testing-library/jest-dom';
import i18n from '@/i18n';
import { queryKeys } from '@/lib/queryKeys';
import { renderWithProviders } from '@/test/utils';
import type { CapabilityId } from '@/hooks/useCapabilities';
import type { ReportProfileConfig } from '@/types/automation';
import ChannelTargetPicker from '../ChannelTargetPicker';
import ReportDeliveryConfirmDialog from '../ReportDeliveryConfirmDialog';
import ReportProfileFields from '../ReportProfileFields';
import { setReportProfileCatalog } from '@/lib/dalton/reportProfileCatalog';
import { EVERFLOW_REPORT_PROFILE_CATALOG } from '@/lib/dalton/__tests__/reportProfileCatalogFixture';

const h = vi.hoisted(() => ({
  capabilities: new Set<CapabilityId>(['channel_gateway', 'channel_feishu', 'channel_discord', 'channel_weixin']),
  isAdmin: true,
  preferences: {
    model_preference: {} as Record<string, unknown>,
    other_preference: {} as Record<string, unknown>,
  },
  groups: [] as Array<{ chat_id: string; name: string }>,
  bindings: null as Record<string, unknown> | null,
  fetchGroups: vi.fn(),
  fetchBindings: vi.fn(),
}));

vi.mock('@/hooks/useCallerIdentity', () => ({
  useCallerIdentity: () => ({
    isAdmin: h.isAdmin,
    isInternal: true,
    isExternal: false,
    tier: h.isAdmin ? 'admin' : 'internal',
    status: 'ready',
  }),
}));

vi.mock('@/hooks/useCapabilities', () => ({
  useCapabilities: () => ({
    capabilities: h.capabilities,
    hasCapability: (req: CapabilityId | readonly CapabilityId[] | null | undefined) => {
      if (!req) return true;
      if (typeof req === 'string') return h.capabilities.has(req);
      return req.some((cap) => h.capabilities.has(cap));
    },
  }),
}));

vi.mock('@/hooks/usePreferences', () => ({
  usePreferences: () => ({
    preferences: h.preferences,
    isLoading: false,
    isLoaded: true,
  }),
}));

vi.mock('@/pages/Settings/utils/daltonApi', () => ({
  fetchDaltonFeishuGroups: () => h.fetchGroups(),
  fetchDaltonChannelBindings: () => h.fetchBindings(),
}));

function StatefulPicker({
  initial = [],
  ariaLabel = '报告卡片目标',
  onChangeSpy,
}: {
  initial?: string[];
  ariaLabel?: string;
  onChangeSpy?: (next: string[]) => void;
}) {
  const [targets, setTargets] = React.useState<string[]>(initial);
  return (
    <ChannelTargetPicker
      ariaLabel={ariaLabel}
      value={targets}
      onChange={(next) => {
        setTargets(next);
        onChangeSpy?.(next);
      }}
    />
  );
}

beforeEach(() => {
  setReportProfileCatalog(EVERFLOW_REPORT_PROFILE_CATALOG);
});

describe('ChannelTargetPicker', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.isAdmin = true;
    h.capabilities = new Set<CapabilityId>([
      'channel_gateway',
      'channel_feishu',
      'channel_discord',
      'channel_weixin',
    ]);
    h.preferences = {
      model_preference: {},
      other_preference: {},
    };
    h.groups = [
      { chat_id: 'oc_eve_1', name: 'Eve tracking' },
      { chat_id: 'oc_morning', name: '投研晨会群' },
    ];
    h.bindings = {
      user_id: 'user-1',
      user_tier: 'internal',
      home_workspace_id: 'ws-home',
      bindings: {
        feishu: {
          linked: true,
          platform: 'feishu',
          platform_user_id: 'ou_me_1',
          platform_username: '张三',
          updated_at: null,
        },
        discord: {
          linked: true,
          platform: 'discord',
          platform_user_id: '990011',
          platform_username: 'AliceDC',
          updated_at: null,
        },
      },
      identities: {},
      settings: {
        version: 'v1',
        apps: {
          discord: {
            chats: {
              'discord:123456789012345678': { name: '投研同步频道' },
            },
          },
        },
      },
      chat_bindings: [],
      weixin_account: {
        linked: true,
        platform: 'weixin',
        status: 'active',
        channel_enabled: true,
        member_allowed: true,
        deny_reason: null,
        account_id: 'acc-1',
        platform_user_id: 'wx_user_1',
        masked_ilink_user_id: 'wx***1',
        platform_username: null,
        ilink_username: '微信小张',
        active_push_ready: true,
        last_inbound_at: null,
        updated_at: null,
      },
    };
    h.fetchGroups.mockReset();
    h.fetchGroups.mockImplementation(async () => ({ ok: true, groups: h.groups }));
    h.fetchBindings.mockReset();
    h.fetchBindings.mockImplementation(async () => h.bindings);
  });

  it('displays grouped channel options with readable names and toggles multi-selection', async () => {
    const onChangeSpy = vi.fn();
    renderWithProviders(<StatefulPicker onChangeSpy={onChangeSpy} />);

    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));

    // Grouped by channel: Feishu (DM + groups), Discord (DM + channel), WeChat
    expect(await screen.findByText('飞书')).toBeInTheDocument();
    expect(screen.getByText('Discord')).toBeInTheDocument();
    expect(screen.getByText('微信')).toBeInTheDocument();

    // Unique options display readable names only, without raw target IDs
    const eveOption = screen.getByRole('checkbox', { name: 'Eve tracking' });
    const dmOption = screen.getByRole('checkbox', { name: '我的飞书私聊（张三）' });
    const discordOption = screen.getByRole('checkbox', { name: '投研同步频道' });
    expect(screen.queryByText('feishu:chat:oc_eve_1')).not.toBeInTheDocument();
    expect(screen.queryByText('feishu:user:ou_me_1')).not.toBeInTheDocument();
    expect(screen.queryByText('discord:channel:123456789012345678')).not.toBeInTheDocument();

    fireEvent.click(eveOption);
    fireEvent.click(dmOption);
    fireEvent.click(discordOption);

    expect(onChangeSpy).toHaveBeenLastCalledWith([
      'feishu:chat:oc_eve_1',
      'feishu:user:ou_me_1',
      'discord:channel:123456789012345678',
    ]);

    // Selected targets render as removable chips with readable names
    const removeEve = screen.getByRole('button', { name: '移除 Eve tracking' });
    fireEvent.click(removeEve);
    expect(onChangeSpy).toHaveBeenLastCalledWith([
      'feishu:user:ou_me_1',
      'discord:channel:123456789012345678',
    ]);
  });

  it('wraps long names to two lines in the list and gives the chip remove button a larger hit area', async () => {
    const longName = 'TMT 半导体与 AI 产业链核心跟踪研究讨论群（长名称用于检查折行）';
    h.groups = [{ chat_id: 'oc_long_1', name: longName }];
    const onChangeSpy = vi.fn();
    renderWithProviders(<StatefulPicker onChangeSpy={onChangeSpy} />);

    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));
    const option = await screen.findByRole('checkbox', { name: new RegExp(longName) });
    expect(option).not.toBeChecked();
    const row = option.closest('label') as HTMLElement;
    const name = within(row).getByText(longName);
    expect(name).toHaveClass('line-clamp-2');
    expect(name).not.toHaveClass('truncate');
    expect(row).toHaveClass('min-h-10');

    fireEvent.click(option);
    expect(onChangeSpy).toHaveBeenLastCalledWith(['feishu:chat:oc_long_1']);
    expect(screen.getByRole('checkbox', { name: new RegExp(longName) })).toBeChecked();

    const remove = screen.getByRole('button', { name: `移除 ${longName}` });
    expect(remove).toHaveClass('tap-target');
    fireEvent.click(remove);
    expect(onChangeSpy).toHaveBeenLastCalledWith([]);
  });

  it('keeps unknown target IDs intact and renders their raw ID on chips', async () => {
    const onChangeSpy = vi.fn();
    renderWithProviders(
      <StatefulPicker
        initial={['feishu:chat:oc_unknown_999', 'feishu:chat:oc_eve_1']}
        onChangeSpy={onChangeSpy}
      />,
    );

    // Known target resolves to group name; unknown target stays verbatim
    expect(await screen.findByText('Eve tracking')).toBeInTheDocument();
    expect(screen.getByText('feishu:chat:oc_unknown_999')).toBeInTheDocument();

    // Selecting another target preserves the unknown ID
    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /投研晨会群/ }));

    expect(onChangeSpy).toHaveBeenLastCalledWith([
      'feishu:chat:oc_unknown_999',
      'feishu:chat:oc_eve_1',
      'feishu:chat:oc_morning',
    ]);

    // Unknown chip can still be removed explicitly
    fireEvent.click(screen.getByRole('button', { name: '移除 feishu:chat:oc_unknown_999' }));
    expect(onChangeSpy).toHaveBeenLastCalledWith([
      'feishu:chat:oc_eve_1',
      'feishu:chat:oc_morning',
    ]);
  });

  it('supports adding custom targets through the secondary manual input entry', async () => {
    const onChangeSpy = vi.fn();
    renderWithProviders(<StatefulPicker onChangeSpy={onChangeSpy} />);

    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));
    await screen.findByRole('checkbox', { name: /Eve tracking/ });

    // Secondary manual input starts collapsed when channel options exist
    expect(screen.queryByLabelText('手动输入目标 ID')).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: '手动输入目标' }));
    const manualInput = screen.getByLabelText('手动输入目标 ID');
    fireEvent.change(manualInput, {
      target: { value: 'feishu:chat:oc_custom_1, feishu:user:ou_custom_2' },
    });
    fireEvent.click(screen.getByRole('button', { name: '添加' }));

    expect(onChangeSpy).toHaveBeenLastCalledWith([
      'feishu:chat:oc_custom_1',
      'feishu:user:ou_custom_2',
    ]);
    expect(screen.getByText('feishu:chat:oc_custom_1')).toBeInTheDocument();
    expect(screen.getByText('feishu:user:ou_custom_2')).toBeInTheDocument();

    // Pressing Enter adds without duplicating existing entries
    fireEvent.change(manualInput, {
      target: { value: 'feishu:chat:oc_custom_1, discord:channel:555666777' },
    });
    fireEvent.keyDown(manualInput, { key: 'Enter' });

    expect(onChangeSpy).toHaveBeenLastCalledWith([
      'feishu:chat:oc_custom_1',
      'feishu:user:ou_custom_2',
      'discord:channel:555666777',
    ]);
  });

  it('omits Feishu options and skips Feishu group fetch when channel_feishu capability is disabled', async () => {
    h.capabilities = new Set<CapabilityId>(['channel_gateway', 'channel_discord']);
    const onChangeSpy = vi.fn();
    renderWithProviders(
      <StatefulPicker initial={['feishu:chat:oc_legacy_1']} onChangeSpy={onChangeSpy} />,
    );

    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));

    expect(await screen.findByText('Discord')).toBeInTheDocument();
    expect(screen.queryByText('飞书')).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: /Eve tracking/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: /我的飞书私聊/ })).not.toBeInTheDocument();
    expect(h.fetchGroups).not.toHaveBeenCalled();

    // Existing raw ID chip is still preserved and removable
    expect(screen.getByText('feishu:chat:oc_legacy_1')).toBeInTheDocument();
  });

  it('remains usable via manual input when no channel capabilities are enabled (core profile)', async () => {
    h.capabilities = new Set<CapabilityId>();
    const onChangeSpy = vi.fn();
    renderWithProviders(<StatefulPicker onChangeSpy={onChangeSpy} />);

    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));

    await waitFor(() => {
      expect(screen.getByLabelText('手动输入目标 ID')).toBeInTheDocument();
    });
    expect(h.fetchGroups).not.toHaveBeenCalled();
    expect(h.fetchBindings).not.toHaveBeenCalled();
    expect(screen.queryByText('飞书')).not.toBeInTheDocument();

    const manualInput = screen.getByLabelText('手动输入目标 ID');
    fireEvent.change(manualInput, { target: { value: 'custom:room:42' } });
    fireEvent.click(screen.getByRole('button', { name: '添加' }));

    expect(onChangeSpy).toHaveBeenLastCalledWith(['custom:room:42']);
    expect(screen.getByText('custom:room:42')).toBeInTheDocument();
  });

  it('auto-adds unsubmitted manual input when closing the popover and shows hint', async () => {
    const onChangeSpy = vi.fn();
    renderWithProviders(<StatefulPicker onChangeSpy={onChangeSpy} />);

    const trigger = screen.getByRole('button', { name: /选择目标/ });
    fireEvent.click(trigger);
    await screen.findByRole('checkbox', { name: /Eve tracking/ });

    fireEvent.click(screen.getByRole('button', { name: '手动输入目标' }));
    expect(screen.getByText('关闭弹窗时会自动添加')).toBeInTheDocument();

    const manualInput = screen.getByLabelText('手动输入目标 ID');
    fireEvent.change(manualInput, {
      target: { value: 'feishu:chat:oc_unclicked_1, feishu:user:ou_unclicked_2' },
    });

    // Close popover without clicking "添加"
    fireEvent.click(trigger);

    expect(onChangeSpy).toHaveBeenLastCalledWith([
      'feishu:chat:oc_unclicked_1',
      'feishu:user:ou_unclicked_2',
    ]);
    expect(screen.getByText('feishu:chat:oc_unclicked_1')).toBeInTheDocument();
    expect(screen.getByText('feishu:user:ou_unclicked_2')).toBeInTheDocument();
  });

  it('shows manual input editor even while channel queries are still loading', async () => {
    h.fetchGroups.mockImplementation(() => new Promise(() => {}));
    h.fetchBindings.mockImplementation(() => new Promise(() => {}));
    const onChangeSpy = vi.fn();
    renderWithProviders(<StatefulPicker onChangeSpy={onChangeSpy} />);

    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));

    expect(screen.getByText('正在加载可选目标…')).toBeInTheDocument();
    const manualInput = screen.getByLabelText('手动输入目标 ID');
    fireEvent.change(manualInput, { target: { value: 'feishu:chat:oc_loading_1' } });
    fireEvent.click(screen.getByRole('button', { name: '添加' }));

    expect(onChangeSpy).toHaveBeenLastCalledWith(['feishu:chat:oc_loading_1']);
  });

  it('keeps a half-typed manual target visible when options finish loading', async () => {
    let resolveGroups: (v: unknown) => void = () => {};
    h.fetchGroups.mockImplementation(() => new Promise((r) => { resolveGroups = r; }));
    const onChangeSpy = vi.fn();
    renderWithProviders(<StatefulPicker onChangeSpy={onChangeSpy} />);

    fireEvent.click(screen.getByRole('button', { name: /选择目标/ }));
    const manualInput = screen.getByLabelText('手动输入目标 ID');
    fireEvent.change(manualInput, { target: { value: 'feishu:user:ou_partial' } });

    resolveGroups({ ok: true, groups: [{ chat_id: 'oc_eve_1', name: 'Eve tracking' }] });
    await screen.findByRole('checkbox', { name: /Eve tracking/ });

    expect(screen.getByLabelText('手动输入目标 ID')).toHaveValue('feishu:user:ou_partial');
  });

  it('portals the target picker popover outside an overflow-hidden container and closes on Escape', async () => {
    renderWithProviders(
      <div data-testid="clipped-parent" style={{ overflow: 'hidden' }}>
        <StatefulPicker />
      </div>,
    );

    const clipped = screen.getByTestId('clipped-parent');
    const trigger = screen.getByRole('button', { name: /选择目标/ });
    expect(trigger).toHaveAttribute('aria-expanded', 'false');

    fireEvent.click(trigger);
    const dialog = await screen.findByRole('dialog');
    expect(trigger).toHaveAttribute('aria-expanded', 'true');
    expect(dialog).toHaveAttribute('data-slot', 'popover');
    expect(clipped.contains(dialog)).toBe(false);
    expect(await within(dialog).findByRole('checkbox', { name: /Eve tracking/ })).toBeInTheDocument();

    fireEvent.keyDown(dialog, { key: 'Escape' });
    await waitFor(() => {
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    });
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
  });

  it('shows distinguishing target IDs directly in popover options and chips only when two groups share the same name', async () => {
    h.groups = [
      { chat_id: 'oc_dup_1', name: '投研讨论群' },
      { chat_id: 'oc_dup_2', name: '投研讨论群' },
      { chat_id: 'oc_unique_1', name: '宏观早报群' },
    ];
    const onChangeSpy = vi.fn();
    renderWithProviders(
      <StatefulPicker
        initial={['feishu:chat:oc_dup_1', 'feishu:chat:oc_dup_2']}
        onChangeSpy={onChangeSpy}
      />,
    );

    const group = screen.getByRole('group', { name: '报告卡片目标' });
    expect(await within(group).findAllByText('投研讨论群')).toHaveLength(2);
    expect(within(group).getByText('feishu:chat:oc_dup_1')).toBeInTheDocument();
    expect(within(group).getByText('feishu:chat:oc_dup_2')).toBeInTheDocument();

    // Popover options show target IDs for the two duplicate-name groups, but omit ID for the unique group
    fireEvent.click(within(group).getByRole('button', { name: /选择目标/ }));
    const dialog = await screen.findByRole('dialog');
    expect(within(dialog).getByRole('checkbox', { name: /投研讨论群.*feishu:chat:oc_dup_1/ })).toBeInTheDocument();
    expect(within(dialog).getByRole('checkbox', { name: /投研讨论群.*feishu:chat:oc_dup_2/ })).toBeInTheDocument();
    expect(within(dialog).getByRole('checkbox', { name: '宏观早报群' })).toBeInTheDocument();
    expect(within(dialog).queryByText('feishu:chat:oc_unique_1')).not.toBeInTheDocument();
    fireEvent.keyDown(dialog, { key: 'Escape' });

    const removeButtons = within(group).getAllByRole('button', { name: '移除 投研讨论群' });
    expect(removeButtons).toHaveLength(2);
    fireEvent.click(removeButtons[0]);
    expect(onChangeSpy).toHaveBeenLastCalledWith(['feishu:chat:oc_dup_2']);
  });
});

describe('ReportProfileFields with ChannelTargetPicker', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.isAdmin = true;
    h.capabilities = new Set<CapabilityId>([
      'channel_gateway',
      'channel_feishu',
      'channel_discord',
      'channel_weixin',
    ]);
    h.preferences = { model_preference: {}, other_preference: {} };
    h.groups = [
      { chat_id: 'oc_eve_1', name: 'Eve tracking' },
      { chat_id: 'oc_ops_1', name: '运维告警群' },
    ];
    h.bindings = {
      user_id: 'user-1',
      user_tier: 'admin',
      home_workspace_id: 'ws-home',
      bindings: {
        feishu: {
          linked: true,
          platform: 'feishu',
          platform_user_id: 'ou_me_1',
          platform_username: null,
          updated_at: null,
        },
        discord: {
          linked: true,
          platform: 'discord',
          platform_user_id: '990011',
          platform_username: 'AliceDC',
          updated_at: null,
        },
      },
      identities: {},
      settings: {
        version: 'v1',
        apps: {
          discord: {
            chats: {
              'discord:123456789012345678': { name: '投研同步频道' },
            },
          },
        },
      },
      chat_bindings: [],
      weixin_account: {
        linked: true,
        platform: 'weixin',
        status: 'active',
        channel_enabled: true,
        member_allowed: true,
        deny_reason: null,
        account_id: 'acc-1',
        platform_user_id: 'wx_user_1',
        masked_ilink_user_id: 'wx***1',
        platform_username: null,
        ilink_username: '微信小张',
        active_push_ready: true,
        last_inbound_at: null,
        updated_at: null,
      },
    };
    h.fetchGroups.mockReset();
    h.fetchGroups.mockImplementation(async () => ({ ok: true, groups: h.groups }));
    h.fetchBindings.mockReset();
    h.fetchBindings.mockImplementation(async () => h.bindings);
  });

  it('picks targets by name for report cards, custom plain-text, and custom failure alerts while keeping mode selectors', async () => {
    const snapshots: Array<ReportProfileConfig | null> = [];
    function Host() {
      const [cfg, setCfg] = React.useState<ReportProfileConfig | null>(null);
      return (
        <ReportProfileFields
          value={cfg}
          onChange={(next) => {
            setCfg(next);
            snapshots.push(next);
          }}
        />
      );
    }

    renderWithProviders(<Host />);

    const configure = screen.getByRole('button', { name: '设置报告卡片推送' });
    // Enabled once preferences and the caller's bindings have loaded.
    await waitFor(() => expect(configure).toBeEnabled());
    fireEvent.click(configure);
    fireEvent.change(screen.getByLabelText('报告类型'), {
      target: { value: 'daily-filing-alert' },
    });

    // Pick Feishu group for report card targets
    const reportGroup = screen.getByRole('group', { name: '报告卡片目标' });
    const reportTrigger = within(reportGroup).getByRole('button', { name: /选择目标/ });
    fireEvent.click(reportTrigger);
    fireEvent.click(await screen.findByRole('checkbox', { name: /Eve tracking/ }));
    expect(within(reportGroup).getByText('Eve tracking')).toBeInTheDocument();
    fireEvent.click(reportTrigger);

    // Plain-text and failure settings sit in the folded "Advanced" section
    expect(screen.queryByLabelText('纯文本发送方式')).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId('report-delivery-advanced-toggle'));

    // Plain-text mode starts as inherit (no custom picker shown)
    expect(screen.queryByRole('group', { name: '纯文本目标' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('纯文本发送方式'), { target: { value: 'custom' } });
    const textGroup = screen.getByRole('group', { name: '纯文本目标' });
    const textTrigger = within(textGroup).getByRole('button', { name: /选择目标/ });
    fireEvent.click(textTrigger);
    fireEvent.click(await screen.findByRole('checkbox', { name: /我的飞书私聊/ }));
    expect(within(textGroup).getByText('我的飞书私聊')).toBeInTheDocument();
    fireEvent.click(textTrigger);

    // Failure alert mode switches to custom and selects ops group
    expect(screen.queryByRole('group', { name: '失败提醒目标' })).not.toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('失败提醒方式'), { target: { value: 'custom' } });
    const failureGroup = screen.getByRole('group', { name: '失败提醒目标' });
    fireEvent.click(within(failureGroup).getByRole('button', { name: /选择目标/ }));
    fireEvent.click(await screen.findByRole('checkbox', { name: /运维告警群/ }));

    expect(snapshots[snapshots.length - 1]).toEqual({
      profile: 'daily-filing-alert',
      report_targets: ['feishu:chat:oc_eve_1'],
      text_targets: ['feishu:user:ou_me_1'],
      failure_targets: ['feishu:chat:oc_ops_1'],
    });
  });

  it('restores custom plain-text and failure alert drafts across custom -> none/inherit -> custom toggles', async () => {
    const snapshots: Array<ReportProfileConfig | null> = [];
    function Host() {
      const [cfg, setCfg] = React.useState<ReportProfileConfig | null>({
        profile: 'daily-filing-alert',
        report_targets: ['feishu:chat:oc_eve_1'],
        text_targets: ['feishu:user:ou_me_1'],
        failure_targets: ['feishu:chat:oc_ops_1'],
      });
      return (
        <ReportProfileFields
          value={cfg}
          onChange={(next) => {
            setCfg(next);
            snapshots.push(next);
          }}
        />
      );
    }

    renderWithProviders(<Host />);

    const textMode = screen.getByLabelText('纯文本发送方式');
    const failureMode = screen.getByLabelText('失败提醒方式');

    // Plain-text: custom -> none -> custom restores original targets
    fireEvent.change(textMode, { target: { value: 'none' } });
    expect(snapshots[snapshots.length - 1]?.text_targets).toEqual([]);
    fireEvent.change(textMode, { target: { value: 'custom' } });
    expect(snapshots[snapshots.length - 1]?.text_targets).toEqual(['feishu:user:ou_me_1']);

    // Plain-text: custom -> inherit -> custom restores original targets
    fireEvent.change(textMode, { target: { value: 'inherit' } });
    expect('text_targets' in (snapshots[snapshots.length - 1] ?? {})).toBe(false);
    fireEvent.change(textMode, { target: { value: 'custom' } });
    expect(snapshots[snapshots.length - 1]?.text_targets).toEqual(['feishu:user:ou_me_1']);

    // Failure alerts: custom -> none -> custom restores original targets
    fireEvent.change(failureMode, { target: { value: 'none' } });
    expect(snapshots[snapshots.length - 1]?.failure_targets).toEqual([]);
    fireEvent.change(failureMode, { target: { value: 'custom' } });
    expect(snapshots[snapshots.length - 1]?.failure_targets).toEqual(['feishu:chat:oc_ops_1']);
  });

  it('restricts report card dropdown to Feishu while preserving already-loaded non-Feishu chips', async () => {
    const snapshots: Array<ReportProfileConfig | null> = [];
    function Host() {
      const [cfg, setCfg] = React.useState<ReportProfileConfig | null>({
        profile: 'daily-filing-alert',
        report_targets: ['discord:channel:123456789012345678'],
      });
      return (
        <ReportProfileFields
          value={cfg}
          onChange={(next) => {
            setCfg(next);
            snapshots.push(next);
          }}
        />
      );
    }

    renderWithProviders(<Host />);

    const reportGroup = screen.getByRole('group', { name: '报告卡片目标' });
    // Existing non-Feishu target stays visible as a removable chip
    expect(within(reportGroup).getByText('discord:channel:123456789012345678')).toBeInTheDocument();

    fireEvent.click(within(reportGroup).getByRole('button', { name: /选择目标/ }));
    expect(await screen.findByText('飞书')).toBeInTheDocument();
    expect(screen.queryByText('Discord')).not.toBeInTheDocument();
    expect(screen.queryByText('微信')).not.toBeInTheDocument();

    // Selecting a Feishu group keeps the pre-existing non-Feishu value until removed
    fireEvent.click(screen.getByRole('checkbox', { name: /Eve tracking/ }));
    expect(snapshots[snapshots.length - 1]?.report_targets).toEqual([
      'discord:channel:123456789012345678',
      'feishu:chat:oc_eve_1',
    ]);

    // Pre-existing non-Feishu chip can still be removed manually
    fireEvent.click(
      within(reportGroup).getByRole('button', {
        name: '移除 discord:channel:123456789012345678',
      }),
    );
    expect(snapshots[snapshots.length - 1]?.report_targets).toEqual(['feishu:chat:oc_eve_1']);
  });

  it('hides group options for non-admin users while keeping personal DM and manual input', async () => {
    h.isAdmin = false;
    function Host() {
      const [cfg, setCfg] = React.useState<ReportProfileConfig | null>({
        profile: 'daily-filing-alert',
        report_targets: [],
      });
      return <ReportProfileFields value={cfg} onChange={setCfg} />;
    }

    renderWithProviders(<Host />);

    const reportGroup = screen.getByRole('group', { name: '报告卡片目标' });
    fireEvent.click(within(reportGroup).getByRole('button', { name: /选择目标/ }));

    expect(await screen.findByRole('checkbox', { name: /我的飞书私聊/ })).toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: /Eve tracking/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('checkbox', { name: /运维告警群/ })).not.toBeInTheDocument();
    expect(h.fetchGroups).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: '手动输入目标' })).toBeInTheDocument();
  });

  it('gates general-card-report on fund_automations and offers catalog profiles only', async () => {
    // 1. With fund_automations disabled, general-card-report is hidden; no manual profile entry
    h.capabilities = new Set<CapabilityId>(['channel_gateway', 'channel_feishu']);
    const snapshotsOff: Array<ReportProfileConfig | null> = [];
    function HostOff() {
      const [cfg, setCfg] = React.useState<ReportProfileConfig | null>({
        profile: 'daily-filing-alert',
        report_targets: ['feishu:chat:oc_eve_1'],
      });
      return (
        <ReportProfileFields
          value={cfg}
          onChange={(next) => {
            setCfg(next);
            snapshotsOff.push(next);
          }}
        />
      );
    }

    const { unmount } = renderWithProviders(<HostOff />);
    const selectOff = screen.getByLabelText('报告类型') as HTMLSelectElement;
    expect(within(selectOff).queryByRole('option', { name: '通用卡片报告' })).not.toBeInTheDocument();

    expect(within(selectOff).queryByRole('option', { name: /手动输入/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('textbox', { name: /报告类型/ })).not.toBeInTheDocument();
    expect(snapshotsOff).toHaveLength(0);
    unmount();

    // A saved profile outside the catalog stays the current value, shown by its tracker label
    function HostTracker() {
      const [cfg, setCfg] = React.useState<ReportProfileConfig | null>({
        profile: 'msft-tracker',
        report_targets: ['feishu:chat:oc_eve_1'],
      });
      return <ReportProfileFields value={cfg} onChange={setCfg} />;
    }
    const tracker = renderWithProviders(<HostTracker />);
    const trackerSelect = screen.getByLabelText('报告类型') as HTMLSelectElement;
    expect(trackerSelect.value).toBe('msft-tracker');
    expect(within(trackerSelect).getByRole('option', { name: 'MSFT 多空跟踪报告' })).toBeInTheDocument();
    tracker.unmount();

    // 2. With fund_automations enabled, general-card-report is selectable in zh-CN and en-US
    h.capabilities = new Set<CapabilityId>(['channel_gateway', 'channel_feishu', 'fund_automations']);
    const snapshotsOn: Array<ReportProfileConfig | null> = [];
    function HostOn() {
      const [cfg, setCfg] = React.useState<ReportProfileConfig | null>(null);
      return (
        <ReportProfileFields
          value={cfg}
          onChange={(next) => {
            setCfg(next);
            snapshotsOn.push(next);
          }}
        />
      );
    }

    renderWithProviders(<HostOn />);
    const configure = screen.getByRole('button', { name: '设置报告卡片推送' });
    // Enabled once preferences and the caller's bindings have loaded.
    await waitFor(() => expect(configure).toBeEnabled());
    fireEvent.click(configure);
    const profileSelect = screen.getByLabelText('报告类型') as HTMLSelectElement;
    expect(within(profileSelect).getByRole('option', { name: '通用卡片报告' })).toHaveValue(
      'general-card-report',
    );

    fireEvent.change(profileSelect, { target: { value: 'general-card-report' } });
    expect(snapshotsOn[snapshotsOn.length - 1]?.profile).toBe('general-card-report');
    expect(screen.getByText(/适用于常规自动化，报告以飞书卡片发送，请至少选择一个飞书接收对象/)).toBeInTheDocument();

    // English locale shows General Card Report option
    await i18n.changeLanguage('en-US');
    const enSelect = screen.getByLabelText('Report profile') as HTMLSelectElement;
    expect(within(enSelect).getByRole('option', { name: 'General Card Report' })).toHaveValue(
      'general-card-report',
    );
  });
});

describe('ReportDeliveryConfirmDialog target names', () => {
  beforeEach(async () => {
    await i18n.changeLanguage('zh-CN');
    h.isAdmin = true;
    h.capabilities = new Set<CapabilityId>(['channel_gateway', 'channel_feishu']);
    h.preferences = { model_preference: {}, other_preference: {} };
    h.groups = [{ chat_id: 'oc_eve_1', name: 'Eve tracking' }];
    h.bindings = {
      user_id: 'user-1',
      user_tier: 'internal',
      home_workspace_id: 'ws-home',
      bindings: {
        feishu: {
          linked: true,
          platform: 'feishu',
          platform_user_id: 'ou_me_1',
          platform_username: '张三',
          updated_at: null,
        },
      },
      identities: {},
      settings: { version: 'v1', apps: {} },
      chat_bindings: [],
      weixin_account: null,
    };
    h.fetchGroups.mockReset();
    h.fetchGroups.mockImplementation(async () => ({ ok: true, groups: h.groups }));
    h.fetchBindings.mockReset();
    h.fetchBindings.mockImplementation(async () => h.bindings);
  });

  it('prefers directory readable label for unique targets without showing raw ID, falls back to server target_labels, then raw ID', async () => {
    renderWithProviders(
      <ReportDeliveryConfirmDialog
        open
        loading={false}
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
        precheck={{
          needs_confirmation: true,
          action: 'update',
          automation_id: 'auto-1',
          automation_name: '每日简报',
          config_version: 2,
          profile: 'daily-filing-alert',
          report_targets: ['feishu:chat:oc_eve_1', 'feishu:chat:oc_unknown_404'],
          text_targets: ['feishu:user:ou_me_1'],
          failure_targets: ['feishu:user:ou_other_9'],
          group_targets: ['feishu:chat:oc_eve_1', 'feishu:chat:oc_unknown_404'],
          non_caller_dm_targets: ['feishu:user:ou_other_9'],
          target_labels: {
            'feishu:chat:oc_eve_1': 'Eve tracking（群，feishu:chat:oc_eve_1）',
            'feishu:user:ou_other_9': 'feishu:user:ou_other_9（非本人私信）',
          },
        }}
      />,
    );

    // Unique targets resolved from directory display readable names only, never leaking raw IDs
    expect(await screen.findByText('Eve tracking')).toBeInTheDocument();
    expect(screen.queryByText(/feishu:chat:oc_eve_1/)).not.toBeInTheDocument();
    expect(await screen.findByText('我的飞书私聊（张三）')).toBeInTheDocument();
    expect(screen.queryByText(/feishu:user:ou_me_1/)).not.toBeInTheDocument();
    // Missing from directory -> falls back to server target_labels
    expect(screen.getByText('feishu:user:ou_other_9（非本人私信）')).toBeInTheDocument();
    // Missing from both -> falls back to raw ID
    expect(screen.getByText('feishu:chat:oc_unknown_404')).toBeInTheDocument();
  });

  it('displays distinguishing target IDs directly in secondary text for same-name groups even when server labels embed IDs', async () => {
    h.groups = [
      { chat_id: 'oc_same_1', name: '投研周报群' },
      { chat_id: 'oc_same_2', name: '投研周报群' },
    ];
    renderWithProviders(
      <ReportDeliveryConfirmDialog
        open
        loading={false}
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
        precheck={{
          needs_confirmation: true,
          action: 'create',
          automation_id: null,
          automation_name: '周度行业跟踪',
          config_version: null,
          profile: 'daily-filing-alert',
          report_targets: ['feishu:chat:oc_same_1', 'feishu:chat:oc_same_2'],
          text_targets: [],
          failure_targets: [],
          group_targets: ['feishu:chat:oc_same_1', 'feishu:chat:oc_same_2'],
          non_caller_dm_targets: [],
          target_labels: {
            'feishu:chat:oc_same_1': '投研周报群（群，feishu:chat:oc_same_1）',
            'feishu:chat:oc_same_2': '投研周报群（群，feishu:chat:oc_same_2）',
          },
        }}
      />,
    );

    const dialog = await screen.findByRole('dialog');
    await waitFor(() => {
      const items = within(dialog).getAllByRole('listitem');
      expect(items).toHaveLength(2);
      expect(within(items[0]).getByText('投研周报群')).toBeInTheDocument();
      expect(within(items[0]).getByText('feishu:chat:oc_same_1')).toBeInTheDocument();
      expect(within(items[1]).getByText('投研周报群')).toBeInTheDocument();
      expect(within(items[1]).getByText('feishu:chat:oc_same_2')).toBeInTheDocument();
    });
  });

  it('displays localized profile name alongside profile ID for general-card-report', async () => {
    renderWithProviders(
      <ReportDeliveryConfirmDialog
        open
        loading={false}
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
        precheck={{
          needs_confirmation: true,
          action: 'update',
          automation_id: 'auto-2',
          automation_name: '机构会议增量整理入库',
          config_version: 1,
          profile: 'general-card-report',
          report_targets: ['feishu:chat:oc_eve_1'],
          text_targets: null,
          failure_targets: [],
          group_targets: ['feishu:chat:oc_eve_1'],
          non_caller_dm_targets: [],
          target_labels: {
            'feishu:chat:oc_eve_1': 'Eve tracking',
          },
        }}
      />,
    );

    expect(await screen.findByText('通用卡片报告 (general-card-report)')).toBeInTheDocument();
  });

  it('uses backend target_names for pure group names when group directory fails (502) and still disambiguates duplicate names', async () => {
    h.fetchGroups.mockRejectedValue(new Error('502 Bad Gateway'));
    const { queryClient } = renderWithProviders(
      <ReportDeliveryConfirmDialog
        open
        loading={false}
        onCancel={vi.fn()}
        onConfirm={vi.fn()}
        precheck={{
          needs_confirmation: true,
          action: 'update',
          automation_id: 'auto-3',
          automation_name: '早盘跟踪',
          config_version: 1,
          profile: 'daily-filing-alert',
          report_targets: [
            'feishu:chat:oc_solo_1',
            'feishu:chat:oc_id_named',
            'discord:channel:12345',
          ],
          text_targets: ['feishu:chat:oc_same_1', 'feishu:chat:oc_same_2'],
          failure_targets: ['feishu:user:ou_other_9'],
          group_targets: [
            'feishu:chat:oc_solo_1',
            'feishu:chat:oc_id_named',
            'discord:channel:12345',
            'feishu:chat:oc_same_1',
            'feishu:chat:oc_same_2',
          ],
          non_caller_dm_targets: ['feishu:user:ou_other_9'],
          target_names: {
            'feishu:chat:oc_solo_1': 'Research Group',
            'feishu:chat:oc_id_named': 'feishu:chat:oc_id_named',
            'discord:channel:12345': 'Alerts',
            'feishu:chat:oc_same_1': '投研周报群',
            'feishu:chat:oc_same_2': '投研周报群',
          },
          target_labels: {
            'feishu:chat:oc_solo_1': 'Research Group（群，feishu:chat:oc_solo_1）',
            'feishu:chat:oc_id_named': 'feishu:chat:oc_id_named（群）',
            'discord:channel:12345': 'Alerts（频道，discord:channel:12345）',
            'feishu:chat:oc_same_1': '投研周报群（群，feishu:chat:oc_same_1）',
            'feishu:chat:oc_same_2': '投研周报群（群，feishu:chat:oc_same_2）',
            'feishu:user:ou_other_9': 'feishu:user:ou_other_9（非本人私信）',
          },
        }}
      />,
    );

    const dialog = await screen.findByRole('dialog');
    await waitFor(() => {
      expect(h.fetchGroups).toHaveBeenCalledTimes(1);
      expect(queryClient.getQueryState(queryKeys.dalton.feishuGroups())?.status).toBe('error');
    });

    // Unique groups show pure names from target_names without raw IDs or kind suffixes.
    expect(within(dialog).getByText('Research Group')).toBeInTheDocument();
    expect(within(dialog).queryByText(/feishu:chat:oc_solo_1/)).not.toBeInTheDocument();
    expect(within(dialog).getByText('feishu:chat:oc_id_named')).toBeInTheDocument();
    expect(within(dialog).queryByText('feishu:chat:oc_id_named（群）')).not.toBeInTheDocument();
    expect(within(dialog).getByText('Alerts')).toBeInTheDocument();
    expect(within(dialog).queryByText(/discord:channel:12345/)).not.toBeInTheDocument();

    // Duplicate group names still show distinguishing target IDs in secondary text.
    const sameItems = within(dialog).getAllByText('投研周报群');
    expect(sameItems).toHaveLength(2);
    expect(within(dialog).getByText('feishu:chat:oc_same_1')).toBeInTheDocument();
    expect(within(dialog).getByText('feishu:chat:oc_same_2')).toBeInTheDocument();

    // Non-caller DM (not in target_names) falls back to target_labels.
    expect(within(dialog).getByText('feishu:user:ou_other_9（非本人私信）')).toBeInTheDocument();
  });
});
