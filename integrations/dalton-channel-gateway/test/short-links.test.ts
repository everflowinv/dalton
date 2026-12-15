import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  buildChartLayerDeepLink,
  buildHtmlWidgetDeepLink,
  deliverTurnChartsAndWidgets,
} from "../src/chart-snapshots.js";
import { ChannelDeliveryError } from "../src/channels/adapter.js";
import {
  buildPublicThreadDeepLink,
  buildWorkspaceFileDeepLinkLine,
  rewriteSandboxLinks,
} from "../src/shared/sandbox-links.js";
import { buildSurfaceRules, type InboundChannelEvent } from "../src/types.js";
import {
  createTestHarness,
  makeCompletedTurnSseEvents,
  makeSseEventsFromFixture,
  RUN_ID,
  type TestHarness,
  THREAD_ID,
  USER_ID,
  WORKSPACE_ID,
} from "./helpers.js";

const WEB_BASE = "https://app.example.com";
const THREAD_HANDLE = "nvda-4821";

function makeDmInbound(
  messageId: string,
  text = "请继续分析",
): InboundChannelEvent {
  return {
    platform: "feishu",
    platformUserId: "ou_alice",
    chatType: "dm",
    chatAddress: "feishu:@me",
    chatId: "oc_dm_1",
    threadScopeKey: "dm:ou_alice",
    messageId,
    text,
  };
}

function makeGroupInbound(
  messageId: string,
  text = "请继续分析",
): InboundChannelEvent {
  return {
    platform: "feishu",
    platformUserId: "ou_alice",
    chatType: "group",
    chatAddress: "feishu:oc_group_1",
    chatId: "oc_group_1",
    threadScopeKey: "chat:oc_group_1",
    messageId,
    text,
    isGroupTrigger: true,
  };
}

describe("short thread links — unit helpers", () => {
  it("buildChartLayerDeepLink prefers threadHandle while preserving chart & layer params, and falls back to UUID", () => {
    expect(
      buildChartLayerDeepLink(
        WEB_BASE,
        THREAD_ID,
        "chart_nvda_1",
        "layer_ma_20",
        THREAD_HANDLE,
      ),
    ).toBe(
      `${WEB_BASE}/chat/t/${THREAD_HANDLE}?chart=chart_nvda_1&layer=layer_ma_20`,
    );

    expect(
      buildChartLayerDeepLink(
        WEB_BASE,
        THREAD_ID,
        "chart_nvda_1",
        "layer_ma_20",
        null,
      ),
    ).toBe(
      `${WEB_BASE}/chat/t/${THREAD_ID}?chart=chart_nvda_1&layer=layer_ma_20`,
    );
  });

  it("buildHtmlWidgetDeepLink prefers threadHandle for non-monitor widgets and keeps /monitors/... unchanged", () => {
    expect(
      buildHtmlWidgetDeepLink(
        WEB_BASE,
        THREAD_ID,
        "w_dcf_1",
        null,
        THREAD_HANDLE,
      ),
    ).toBe(`${WEB_BASE}/chat/t/${THREAD_HANDLE}?widget=w_dcf_1`);

    expect(
      buildHtmlWidgetDeepLink(WEB_BASE, THREAD_ID, "w_dcf_1", null, undefined),
    ).toBe(`${WEB_BASE}/chat/t/${THREAD_ID}?widget=w_dcf_1`);

    expect(
      buildHtmlWidgetDeepLink(
        WEB_BASE,
        THREAD_ID,
        "w_mon_1",
        "nvda-earnings-monitor",
        THREAD_HANDLE,
      ),
    ).toBe(`${WEB_BASE}/monitors/nvda-earnings-monitor`);
  });

  it("rewriteSandboxLinks and buildWorkspaceFileDeepLinkLine prefer threadHandle and fall back to UUID", () => {
    const md = "完整报告见 [研报](results/nvda_report.md)。";
    expect(
      rewriteSandboxLinks(md, WEB_BASE, THREAD_ID, WORKSPACE_ID, THREAD_HANDLE),
    ).toBe(
      `完整报告见 [研报](${WEB_BASE}/chat/t/${THREAD_HANDLE}?file=results%2Fnvda_report.md)。`,
    );

    expect(
      rewriteSandboxLinks(md, WEB_BASE, THREAD_ID, WORKSPACE_ID, null),
    ).toBe(
      `完整报告见 [研报](${WEB_BASE}/chat/t/${THREAD_ID}?file=results%2Fnvda_report.md)。`,
    );

    expect(
      buildWorkspaceFileDeepLinkLine(
        "report.html",
        "results/report.html",
        WEB_BASE,
        THREAD_ID,
        WORKSPACE_ID,
        WORKSPACE_ID,
        THREAD_HANDLE,
      ),
    ).toContain(
      `${WEB_BASE}/chat/t/${THREAD_HANDLE}?file=results%2Freport.html`,
    );

    expect(
      buildWorkspaceFileDeepLinkLine(
        "report.html",
        "results/report.html",
        WEB_BASE,
        THREAD_ID,
        WORKSPACE_ID,
        WORKSPACE_ID,
        null,
      ),
    ).toContain(`${WEB_BASE}/chat/t/${THREAD_ID}?file=results%2Freport.html`);
  });

  it("shared buildPublicThreadDeepLink rejects localhost and *.localhost consistently across links, charts, and widgets", () => {
    expect(buildPublicThreadDeepLink(WEB_BASE, THREAD_ID, THREAD_HANDLE)).toBe(
      `${WEB_BASE}/chat/t/${THREAD_HANDLE}`,
    );
    expect(buildPublicThreadDeepLink(WEB_BASE, THREAD_ID, null)).toBe(
      `${WEB_BASE}/chat/t/${THREAD_ID}`,
    );
    expect(
      buildPublicThreadDeepLink("https://app.localhost", THREAD_ID, THREAD_HANDLE),
    ).toBeNull();
    expect(
      buildChartLayerDeepLink(
        "https://app.localhost",
        THREAD_ID,
        "chart_nvda_1",
        "layer_ma_20",
        THREAD_HANDLE,
      ),
    ).toBeNull();
    expect(
      buildHtmlWidgetDeepLink(
        "https://app.localhost",
        THREAD_ID,
        "w_dcf_1",
        null,
        THREAD_HANDLE,
      ),
    ).toBeNull();
  });

  it("buildSurfaceRules uses <handle or thread_id> only for DM and <thread_id> for group chats", () => {
    const dmRules = buildSurfaceRules("feishu", WEB_BASE, "dm");
    expect(dmRules).toContain(`${WEB_BASE}/chat/t/<handle or thread_id>`);

    const groupRules = buildSurfaceRules("feishu", WEB_BASE, "group");
    expect(groupRules).toContain(`${WEB_BASE}/chat/t/<thread_id>`);
    expect(groupRules).not.toContain("<handle or thread_id>");

    const localDmRules = buildSurfaceRules(
      "discord",
      "http://localhost:5173",
      "dm",
    );
    expect(localDmRules).toContain("(/chat/t/<handle or thread_id>)");
    expect(localDmRules).not.toContain("localhost");

    const localGroupRules = buildSurfaceRules(
      "discord",
      "https://app.localhost",
      "group",
    );
    expect(localGroupRules).toContain("(/chat/t/<thread_id>)");
    expect(localGroupRules).not.toContain("localhost");
  });
});

describe("short thread links — orchestrator live turns, approval cards, charts & history replay", () => {
  let h: TestHarness;

  beforeEach(() => {
    h = createTestHarness({
      env: { WEB_BASE_URL: WEB_BASE },
    });
  });

  afterEach(async () => {
    await h.cleanup();
  });

  it("first-turn new DM conversation without thread_handle falls back to UUID for links and approval prompts", async () => {
    const origRegister = h.backend.registerAndResolveInbound;
    vi.mocked(h.backend.registerAndResolveInbound).mockImplementationOnce(
      async (req) => ({
        ...(await origRegister(req)),
        thread_id: null,
        thread_handle: null,
      }),
    );

    vi.mocked(h.backend.createThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeCompletedTurnSseEvents({
        threadId: THREAD_ID,
        runId: RUN_ID,
        content: "请查看 [初稿](results/draft.md)",
      }),
    });

    await h.app.orchestrator.handleInboundEvent(
      makeDmInbound("m_first_turn_no_handle", "写份初稿"),
    );

    expect(h.backend.createCalls).toHaveLength(1);
    expect(h.backend.createCalls[0]!.payload.surface_rules).toContain(
      `${WEB_BASE}/chat/t/<handle or thread_id>`,
    );
    expect(h.feishuAdapter.sentTexts.map((t) => t.text).join("\n")).toContain(
      `${WEB_BASE}/chat/t/${THREAD_ID}?file=results%2Fdraft.md`,
    );
  });

  it("DM interactive approval card uses thread_handle for web_url & terminal patch while keeping UUID on mintActionToken", async () => {
    const origRegister = h.backend.registerAndResolveInbound;
    vi.mocked(h.backend.registerAndResolveInbound).mockImplementationOnce(
      async (req) => ({
        ...(await origRegister(req)),
        thread_id: THREAD_ID,
        thread_handle: THREAD_HANDLE,
      }),
    );

    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEventsFromFixture([
        {
          event: "metadata",
          data: { thread_id: THREAD_ID, run_id: RUN_ID, turn_index: 2 },
        },
        {
          event: "interrupt",
          data: {
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_dm_short_1",
            kind: "hitl_confirm",
            prompt: "确认推送卡片",
            action_requests: [{ type: "dalton_card_push" }],
          },
        },
      ]),
    });

    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L1",
      risk_tier: "L1",
      token: "apv_tok_short_1",
      token_hash: "hash_short_1",
      action_labels: { zh: "推送卡片", en: "Push Card" },
      card_chat_type: "dm",
      card_delivery_address: "feishu:@me",
    });

    await h.app.orchestrator.handleInboundEvent(
      makeDmInbound("m_dm_apv_1", "推送这张卡片"),
    );

    expect(h.backend.mintActionToken).toHaveBeenCalledWith(
      expect.objectContaining({
        thread_id: THREAD_ID,
        prompt_summary: expect.objectContaining({
          web_url: `${WEB_BASE}/chat/t/${THREAD_HANDLE}`,
        }),
      }),
    );
    expect(h.feishuAdapter.sentApprovalCards).toHaveLength(1);
    expect(h.feishuAdapter.sentApprovalCards[0]!.webUrl).toBe(
      `${WEB_BASE}/chat/t/${THREAD_HANDLE}`,
    );
    expect(h.feishuAdapter.sentApprovalCards[0]!.threadId).toBe(THREAD_ID);

    // Terminal card patch after button resume preserves the short-link webUrl
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeCompletedTurnSseEvents({
        threadId: THREAD_ID,
        runId: "run_after_approve",
        content: "已完成推送，见 [卡片报告](results/card.md)",
      }),
    });

    await h.feishuAdapter.emitApprovalResumeClaimed({
      platform: "feishu",
      decision: "approve",
      actorPlatformUserId: "ou_alice",
      actorName: "Alice",
      cardMessageId: h.feishuAdapter.sentApprovalCards[0]!.messageId,
      cardChannelId: h.feishuAdapter.sentApprovalCards[0]!.channelId ?? undefined,
      claimId: "claim_short_1",
      requestKey: "rk_claim_short_1",
      threadId: THREAD_ID,
      runId: RUN_ID,
      interruptId: "int_dm_short_1",
      tokenHash: "hash_short_1",
      resumePayload: {
        hitl_response: {
          int_dm_short_1: { decisions: [{ type: "approve" }] },
        },
      },
    });

    expect(h.feishuAdapter.patchedApprovalCards).toHaveLength(1);
    expect(h.feishuAdapter.patchedApprovalCards[0]!.webUrl).toBe(
      `${WEB_BASE}/chat/t/${THREAD_HANDLE}`,
    );
    expect(h.feishuAdapter.sentTexts.map((t) => t.text).join("\n")).toContain(
      `${WEB_BASE}/chat/t/${THREAD_HANDLE}?file=results%2Fcard.md`,
    );
  });

  it("group chat approval card and charts keep UUID even if thread_handle is present", async () => {
    const origRegister = h.backend.registerAndResolveInbound;
    vi.mocked(h.backend.registerAndResolveInbound).mockImplementationOnce(
      async (req) => ({
        ...(await origRegister(req)),
        thread_id: THREAD_ID,
        thread_handle: THREAD_HANDLE,
      }),
    );

    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEventsFromFixture([
        {
          event: "metadata",
          data: { thread_id: THREAD_ID, run_id: RUN_ID, turn_index: 2 },
        },
        {
          event: "interrupt",
          data: {
            thread_id: THREAD_ID,
            run_id: RUN_ID,
            interrupt_id: "int_grp_1",
            kind: "order_approval",
            action_requests: [{ name: "place_equity_order" }],
          },
        },
      ]),
    });

    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: false,
      effective_tier: "L3",
      risk_tier: "L3",
      token: null,
      action_labels: { zh: "下单", en: "Place Order" },
    });

    await h.app.orchestrator.handleInboundEvent(
      makeGroupInbound("m_grp_apv_1", "帮我下单"),
    );

    expect(h.backend.appendCalls.at(-1)?.payload.surface_rules).toContain(
      `${WEB_BASE}/chat/t/<thread_id>`,
    );
    expect(h.backend.appendCalls.at(-1)?.payload.surface_rules).not.toContain(
      "<handle or thread_id>",
    );

    const groupTexts = h.feishuAdapter.sentTexts.map((t) => t.text).join("\n");
    expect(groupTexts).toContain(`${WEB_BASE}/chat/t/${THREAD_ID}`);
    expect(groupTexts).not.toContain(THREAD_HANDLE);

    // Chart delivery to group target also keeps UUID
    const sentCards: Array<Record<string, unknown>> = [];
    const groupAdapter = {
      ...h.feishuAdapter,
      sendCard: vi.fn(async (opts: { card: Record<string, unknown> }) => {
        sentCards.push(opts.card);
        return { messageId: "card_grp_1" };
      }),
    };
    const adaptersMap = new Map(h.adapters);
    adaptersMap.set("feishu", groupAdapter as unknown as typeof h.feishuAdapter);

    await deliverTurnChartsAndWidgets({
      backend: h.backend,
      adapters: adaptersMap,
      webBaseUrl: WEB_BASE,
      userId: USER_ID,
      threadId: THREAD_ID,
      threadHandle: THREAD_HANDLE,
      runId: "run_chart_grp_1",
      platform: "feishu",
      targetAddress: "feishu:oc_group_1",
      charts: [
        {
          chartId: "chart_nvda_1",
          layerId: "layer_vol_1",
          title: "NVDA",
        },
      ],
      widgets: [],
    });

    expect(JSON.stringify(sentCards[0])).toContain(
      `${WEB_BASE}/chat/t/${THREAD_ID}?chart=chart_nvda_1&layer=layer_vol_1`,
    );
    expect(JSON.stringify(sentCards[0])).not.toContain(THREAD_HANDLE);
  });

  it("history replay (deliverReplayFallback) fetches DM thread_handle via I-4 for file links, partial notice, and chart cards", async () => {
    const baseState = await h.backend.getChannelState({ user_id: USER_ID });
    vi.mocked(h.backend.getChannelState).mockResolvedValue({
      ...baseState,
      thread_handle: THREAD_HANDLE,
      current_conversation: {
        address: "feishu:@me",
        platform: "feishu",
        thread_id: THREAD_ID,
        thread_handle: THREAD_HANDLE,
        run_id: "run_replay_short_1",
        external_thread_id: "feishu:dm:ou_alice:gen:1",
        thread_scope_key: "dm:ou_alice",
      },
    });

    const sentCards: Array<Record<string, unknown>> = [];
    h.feishuAdapter.sendCard = vi.fn(
      async (opts: { card: Record<string, unknown> }) => {
        sentCards.push(opts.card);
        return { messageId: "card_replay_dm_1" };
      },
    );

    // Simulate a partial delivery on chunk 1 so the truncation/partial notice fires
    const origSendTextChunk = h.feishuAdapter.sendTextChunk.bind(h.feishuAdapter);
    let chunkCalls = 0;
    h.feishuAdapter.sendTextChunk = async (opts) => {
      if (opts.deliveryKey === "fallback:run_replay_short_1") {
        chunkCalls += 1;
        if (chunkCalls === 2) {
          throw new ChannelDeliveryError("chunk 2 permanent fail", {
            outcome: "failed",
            code: "content_rejected",
          });
        }
      }
      return await origSendTextChunk(opts);
    };

    const longReply = `${"A".repeat(2500)} [历史报告](results/hist.md)`;
    vi.mocked(h.backend.replayThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEventsFromFixture([
        {
          event: "history_page",
          data: { first_turn_index: 1, has_more: false },
        },
        {
          event: "user_message",
          data: {
            turn_index: 1,
            run_id: "run_replay_short_1",
            completed_at: "2026-12-15T00:00:00Z",
          },
        },
        {
          event: "message_chunk",
          data: {
            turn_index: 1,
            run_id: "run_replay_short_1",
            agent: "main",
            content_type: "text",
            content: longReply,
          },
        },
        {
          event: "artifact",
          data: {
            turn_index: 1,
            response_id: "run_replay_short_1",
            artifact_type: "chart_layer",
            payload: {
              chart_id: "chart_nvda_2",
              layer_id: "layer_eps_2",
              title: "NVDA EPS",
            },
          },
        },
        {
          event: "replay_done",
          data: { thread_id: THREAD_ID, latest_run_id: "run_replay_short_1" },
        },
      ]),
    });

    const settled = await h.app.orchestrator.deliverReplayFallback({
      userId: USER_ID,
      threadId: THREAD_ID,
      runId: "run_replay_short_1",
      turnIndex: 1,
      platform: "feishu",
      targetAddress: "feishu:@me",
      scopeKey: "dm:ou_alice",
    });

    expect(settled).toBe(true);
    expect(h.backend.getChannelState).toHaveBeenCalledWith({
      user_id: USER_ID,
      thread_id: THREAD_ID,
      platform: "feishu",
    });

    const deliveredTexts = h.feishuAdapter.sentTexts.map((t) => t.text);
    // Partial truncation notice uses short handle
    expect(
      deliveredTexts.some((t) =>
        t.includes(`后续内容未能发送，请在网页查看：${WEB_BASE}/chat/t/${THREAD_HANDLE}`),
      ),
    ).toBe(true);

    // Chart snapshot card delivered during replay also uses short handle & preserves layer
    expect(sentCards).toHaveLength(1);
    expect(JSON.stringify(sentCards[0])).toContain(
      `${WEB_BASE}/chat/t/${THREAD_HANDLE}?chart=chart_nvda_2&layer=layer_eps_2`,
    );
  });

  it("does not cache thread handles across deliveries when a later DM turn or replay receives null handle", async () => {
    const origRegister = h.backend.registerAndResolveInbound;
    vi.mocked(h.backend.registerAndResolveInbound).mockImplementationOnce(
      async (req) => ({
        ...(await origRegister(req)),
        thread_id: THREAD_ID,
        thread_handle: THREAD_HANDLE,
      }),
    );
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeCompletedTurnSseEvents({
        threadId: THREAD_ID,
        runId: "run_cached_1",
        content: "第一次见 [初版](results/v1.md)",
      }),
    });

    await h.app.orchestrator.handleInboundEvent(
      makeDmInbound("m_no_cache_1", "第一轮"),
    );
    expect(h.feishuAdapter.sentTexts.at(-1)?.text).toContain(
      `${WEB_BASE}/chat/t/${THREAD_HANDLE}?file=results%2Fv1.md`,
    );

    // Next turn on the same thread with thread_handle: null (e.g. handle revoked/unavailable)
    // MUST fall back to UUID instead of reusing any process-local cached handle.
    vi.mocked(h.backend.registerAndResolveInbound).mockImplementationOnce(
      async (req) => ({
        ...(await origRegister(req)),
        thread_id: THREAD_ID,
        thread_handle: null,
      }),
    );
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeCompletedTurnSseEvents({
        threadId: THREAD_ID,
        runId: "run_cached_2",
        content: "第二次见 [终版](results/v2.md)",
      }),
    });

    await h.app.orchestrator.handleInboundEvent(
      makeDmInbound("m_no_cache_2", "第二轮"),
    );
    expect(h.feishuAdapter.sentTexts.at(-1)?.text).toContain(
      `${WEB_BASE}/chat/t/${THREAD_ID}?file=results%2Fv2.md`,
    );
    expect(h.feishuAdapter.sentTexts.at(-1)?.text).not.toContain(THREAD_HANDLE);
  });
});
