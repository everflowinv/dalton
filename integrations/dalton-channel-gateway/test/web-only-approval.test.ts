import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { webOnlyApprovalText } from "../src/orchestrator.js";
import type { InboundChannelEvent } from "../src/types.js";
import {
  createTestHarness,
  makeSseEvents,
  RUN_ID,
  type TestHarness,
  THREAD_ID,
} from "./helpers.js";

function makeDmEvent(
  messageId: string,
  text = "买入 10 股 AAPL",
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

describe("web-only approval prompt", () => {
  it("uses backend-provided action_labels in Chinese and English and links the thread", () => {
    const link = "https://x/chat/t/1";
    expect(
      webOnlyApprovalText(
        { zh: "删除工作区", en: "Delete Workspace" },
        link,
        "zh",
      ),
    ).toBe("「删除工作区」需要在网页上确认，请打开：https://x/chat/t/1");
    expect(
      webOnlyApprovalText(
        { zh: "删除工作区", en: "Delete Workspace" },
        link,
        "en",
      ),
    ).toBe(
      '"Delete Workspace" requires confirmation in Web. Please open: https://x/chat/t/1',
    );
    expect(
      webOnlyApprovalText(
        { zh: "管理公司公共任务", en: "Manage Company Shared Task" },
        link,
        "zh",
      ),
    ).toBe("「管理公司公共任务」需要在网页上确认，请打开：https://x/chat/t/1");
    expect(
      webOnlyApprovalText({ zh: "下单", en: "Place Order" }, link, "zh"),
    ).toBe("「下单」需要在网页上确认，请打开：https://x/chat/t/1");
  });

  it("falls back to generic localized copy when action_labels are absent or empty", () => {
    const link = "https://x/chat/t/1";
    expect(webOnlyApprovalText(undefined, link, "zh")).toBe(
      "「确认操作」需要在网页上确认，请打开：https://x/chat/t/1",
    );
    expect(webOnlyApprovalText(null, link, "en")).toBe(
      '"Confirm action" requires confirmation in Web. Please open: https://x/chat/t/1',
    );
    expect(webOnlyApprovalText({}, link, "zh")).toBe(
      "「确认操作」需要在网页上确认，请打开：https://x/chat/t/1",
    );
  });
});

describe("web-fallback approval prompts reuse backend mint action_labels", () => {
  let h: TestHarness;

  beforeEach(() => {
    h = createTestHarness();
  });

  afterEach(async () => {
    await h.cleanup();
  });

  it("preserves backend mint action_labels on L3 web fallback and falls back to generic copy when omitted", async () => {
    const cases: Array<{
      messageId: string;
      text?: string;
      interruptId: string;
      payload: Record<string, unknown>;
      mintActionLabels?: Record<string, string> | null;
      expectedPrefix: string;
    }> = [
      {
        messageId: "m_ord_place",
        interruptId: "int_ord_place",
        payload: {
          thread_id: THREAD_ID,
          run_id: RUN_ID,
          interrupt_id: "int_ord_place",
          kind: "order_approval",
          action_requests: [
            {
              name: "place_equity_order",
              args: { symbol: "AAPL", side: "buy", quantity: 10 },
            },
          ],
        },
        mintActionLabels: { zh: "下单", en: "Place Order" },
        expectedPrefix: "「下单」需要在网页上确认，请打开：",
      },
      {
        messageId: "m_ord_modify",
        interruptId: "int_ord_modify",
        payload: {
          thread_id: THREAD_ID,
          run_id: "run_ord_modify",
          interrupt_id: "int_ord_modify",
          kind: "order_approval",
          action_requests: [{ name: "modify_order" }],
        },
        mintActionLabels: { zh: "改单", en: "Modify Order" },
        expectedPrefix: "「改单」需要在网页上确认，请打开：",
      },
      {
        messageId: "m_company_task_write",
        interruptId: "int_company_task_write",
        payload: {
          thread_id: THREAD_ID,
          run_id: "run_company_task_write",
          interrupt_id: "int_company_task_write",
          action_requests: [{ type: "dalton_company_task_write" }],
        },
        mintActionLabels: {
          zh: "管理公司公共任务",
          en: "Manage Company Shared Task",
        },
        expectedPrefix: "「管理公司公共任务」需要在网页上确认，请打开：",
      },
      {
        messageId: "m_unknown_zh",
        interruptId: "int_unknown_zh",
        payload: {
          thread_id: THREAD_ID,
          run_id: "run_unknown_zh",
          interrupt_id: "int_unknown_zh",
          kind: "order_approval",
          action_requests: [{ name: "broker_special_rebalance" }],
        },
        mintActionLabels: null,
        expectedPrefix: "「确认操作」需要在网页上确认，请打开：",
      },
      {
        messageId: "m_unknown_en",
        text: "Please rebalance my portfolio",
        interruptId: "int_unknown_en",
        payload: {
          thread_id: THREAD_ID,
          run_id: "run_unknown_en",
          interrupt_id: "int_unknown_en",
          kind: "order_approval",
          action_requests: [{ name: "broker_special_rebalance" }],
        },
        mintActionLabels: null,
        expectedPrefix:
          '"Confirm action" requires confirmation in Web. Please open: ',
      },
    ];

    for (const tc of cases) {
      vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
        ok: true,
        interactive_enabled: true,
        effective_tier: "L3",
        risk_tier: "L3",
        action_type: "order_approval",
        ...(tc.mintActionLabels ? { action_labels: tc.mintActionLabels } : {}),
        reason: "not_in_allowlist",
        token: null,
      });
      vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
        status: 200,
        isSse: true,
        events: makeSseEvents([
          {
            event: "metadata",
            data: JSON.stringify({
              thread_id: THREAD_ID,
              run_id: String(tc.payload.run_id),
              turn_index: 1,
            }),
          },
          {
            event: "interrupt",
            data: JSON.stringify(tc.payload),
          },
        ]),
      });

      await h.feishuAdapter.emitInbound(makeDmEvent(tc.messageId, tc.text));
      const delivered = h.feishuAdapter.sentTexts.at(-1)?.text ?? "";
      expect(delivered).toContain(tc.expectedPrefix);
      expect(delivered).toContain(THREAD_ID);

      const feedback = h.feishuAdapter.feedbackRecords.find(
        (r) => r.messageId === tc.messageId,
      );
      expect(feedback).toMatchObject({
        messageId: tc.messageId,
        settled: true,
        outcome: "interrupted",
      });
    }
  });

  it("uses backend-provided card_title, card_summary, and card_locale on interactive cards and L3 fallback even when the message is in Chinese", async () => {
    const sendCardSpy = vi.fn(async () => ({
      messageId: "om_card_en_1",
      channelId: "oc_dm_1",
      resolvedAddress: "feishu:user:ou_alice",
    }));
    h.feishuAdapter.sendApprovalCard = sendCardSpy;

    const cardSummary = [
      'Confirm: Turn on Auto-ingest for Workspace "Research"',
      '- Scope: Workspace "Research"',
      "- Auto-ingest: On",
    ].join("\n");

    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L2",
      risk_tier: "L2",
      action_type: "dalton_workspace_setting",
      action_labels: {
        zh: "修改自动入库或团队记忆开关",
        en: "Update Workspace Settings",
      },
      card_locale: "en",
      card_title: "Update Auto-ingest",
      card_summary: cardSummary,
      token_role: "direct",
      token_hash: "hash_en_1",
      token: "nonce_en_1",
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
    });
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: "run_card_en_1",
            turn_index: 1,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: "run_card_en_1",
            interrupt_id: "int_card_en_1",
            kind: "hitl_confirm",
            action_requests: [
              {
                type: "dalton_workspace_setting",
                name: "Update Auto-ingest",
                card_locale: "en",
                description: 'Confirm: Turn on Auto-ingest for Workspace "Research"',
                args: { Scope: 'Workspace "Research"', "Auto-ingest": "On" },
              },
            ],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(makeDmEvent("m_zh_to_en_card", "帮我开启自动入库"));
    expect(sendCardSpy).toHaveBeenCalledTimes(1);
    expect(sendCardSpy).toHaveBeenCalledWith(
      expect.objectContaining({
        actionLabel: "Update Auto-ingest",
        summary: cardSummary,
        locale: "en",
      }),
    );

    // Legacy mint without card_locale / card_title / card_summary preserves previous fallback logic.
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L2",
      risk_tier: "L2",
      action_type: "dalton_workspace_setting",
      action_labels: {
        zh: "修改自动入库或团队记忆开关",
        en: "Update Workspace Settings",
      },
      token_role: "direct",
      token_hash: "hash_legacy_1",
      token: "nonce_legacy_1",
      card_chat_type: "dm",
      card_delivery_address: "feishu:user:ou_alice",
    });
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: "run_card_legacy_1",
            turn_index: 2,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: "run_card_legacy_1",
            interrupt_id: "int_card_legacy_1",
            kind: "hitl_confirm",
            action_requests: [
              {
                type: "dalton_workspace_setting",
                name: "修改自动入库开关",
                description: "确认开启工作区「研究」的自动入库",
              },
            ],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(makeDmEvent("m_legacy_card", "开启自动入库"));
    expect(sendCardSpy).toHaveBeenCalledTimes(2);
    expect(sendCardSpy).toHaveBeenLastCalledWith(
      expect.objectContaining({
        actionLabel: "修改自动入库或团队记忆开关",
        summary: "确认开启工作区「研究」的自动入库",
        locale: "zh",
      }),
    );

    // L3 web fallback also honors card_title and card_locale when provided.
    vi.mocked(h.backend.mintActionToken).mockResolvedValueOnce({
      ok: true,
      interactive_enabled: true,
      effective_tier: "L3",
      risk_tier: "L3",
      action_type: "dalton_mandate_set",
      card_locale: "en",
      card_title: "Update Odds Hurdles",
      reason: "not_in_allowlist",
      token: null,
    });
    vi.mocked(h.backend.appendThreadMessages).mockResolvedValueOnce({
      status: 200,
      isSse: true,
      events: makeSseEvents([
        {
          event: "metadata",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: "run_l3_en_1",
            turn_index: 3,
          }),
        },
        {
          event: "interrupt",
          data: JSON.stringify({
            thread_id: THREAD_ID,
            run_id: "run_l3_en_1",
            interrupt_id: "int_l3_en_1",
            kind: "hitl_confirm",
            action_requests: [
              {
                type: "dalton_mandate_set",
                name: "Update Odds Hurdles",
                card_locale: "en",
                description: "Confirm odds hurdle update (Team set, before → after)",
              },
            ],
          }),
        },
      ]),
    });

    await h.feishuAdapter.emitInbound(makeDmEvent("m_l3_zh_to_en", "改一下赔率门槛"));
    const delivered = h.feishuAdapter.sentTexts.at(-1)?.text ?? "";
    expect(delivered).toContain(
      '"Update Odds Hurdles" requires confirmation in Web. Please open: ',
    );
  });
});
