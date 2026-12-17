import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import type * as Lark from "@larksuiteoapi/node-sdk";
import {
  type BackendClient,
  HttpBackendClient,
} from "../src/backend-client.js";
import type { ChannelAdapter } from "../src/channels/adapter.js";
import {
  FEISHU_CARD_IMAGE_FALLBACK_TEXT,
  FEISHU_CARD_IMAGE_MAX_CONCURRENCY,
  FEISHU_CARD_IMAGE_PHASE_TIMEOUT_MS,
  FEISHU_CARD_MAX_UNIQUE_IMAGES,
  FEISHU_GATEWAY_IMG_KEY_PROBE,
  FeishuCardImageUploader,
  applyFeishuCardImageSizeProbeToMarkdown,
  isCredentialParam,
  stripFeishuMarkdownImagesForMinimalCard,
  stripFeishuTicketsFromText,
} from "../src/channels/feishu/card-images.js";
import { buildMinimalMarkdownFallbackCardWithMeta } from "../src/channels/feishu/card-normalize.js";
import {
  buildStructuredCard,
  chunkFeishuOutboundText,
  FEISHU_CARD_MAX_BYTES,
} from "../src/channels/feishu/format.js";
import { FeishuChannelAdapter } from "../src/channels/feishu/monitor.js";
import { DataTaskNotificationService } from "../src/data-task-notifications.js";
import { DeliveryService } from "../src/delivery-service.js";
import { StaleGatewayEpochError } from "../src/gateway-lease.js";
import { rewriteSandboxLinks } from "../src/shared/sandbox-links.js";

const __dirname = dirname(fileURLToPath(import.meta.url));
const CREDENTIAL_FIXTURE = JSON.parse(
  readFileSync(
    resolve(__dirname, "../src/shared/credential-params.json"),
    "utf8",
  ),
) as {
  credential_names: string[];
  credential_parts: string[];
  cases: Array<[string, boolean]>;
  query_strip_cases: Array<[string, string]>;
};

afterEach(() => {
  vi.useRealTimers();
});

const PNG_BYTES = Buffer.concat([
  Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
  Buffer.alloc(32, 1),
]);
const PNG_BYTES_2 = Buffer.concat([
  Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
  Buffer.alloc(32, 2),
]);
const THREAD_UUID = "77777777-7777-4777-8777-777777777777";
const RESP_IMG = `private-media/response-images/${THREAD_UUID}/abcdef0123456789/plot.png`;

function makeMockLarkClient(options?: {
  onMessageCreate?: (args: {
    params?: Record<string, unknown>;
    data?: Record<string, unknown>;
  }) => Promise<unknown> | unknown;
  onImageCreate?: (args: unknown) => Promise<unknown> | unknown;
}): {
  client: Lark.Client;
  messageCreates: Array<{
    params?: Record<string, unknown>;
    data?: Record<string, unknown>;
  }>;
  imageCreates: unknown[];
} {
  const messageCreates: Array<{
    params?: Record<string, unknown>;
    data?: Record<string, unknown>;
  }> = [];
  const imageCreates: unknown[] = [];
  let imgSeq = 0;

  const client = {
    im: {
      message: {
        create: vi.fn(async (args) => {
          messageCreates.push(args);
          if (options?.onMessageCreate) {
            return await options.onMessageCreate(args);
          }
          return { code: 0, data: { message_id: `om_msg_${messageCreates.length}` } };
        }),
        reply: vi.fn(async (args) => {
          messageCreates.push(args);
          if (options?.onMessageCreate) {
            return await options.onMessageCreate(args);
          }
          return { code: 0, data: { message_id: `om_reply_${messageCreates.length}` } };
        }),
      },
      image: {
        create: vi.fn(async (args) => {
          imageCreates.push(args);
          if (options?.onImageCreate) {
            return await options.onImageCreate(args);
          }
          imgSeq += 1;
          return { image_key: `img_v3_uploaded_${imgSeq}_abcdef0123456789` };
        }),
      },
    },
  } as unknown as Lark.Client;

  return { client, messageCreates, imageCreates };
}

function makeFeishu200570Error(): Error {
  const err = new Error("Feishu API failed: ext=ErrCode: 200570; ErrMsg: invalid image key");
  (err as unknown as Record<string, unknown>).response = {
    status: 400,
    data: {
      code: 230099,
      msg: "Failed to create card content, ext=ErrCode: 200570; ErrMsg: invalid img_key",
    },
  };
  return err;
}

function makeFeishu200621Error(): Error {
  const err = new Error("Feishu API failed: code=200621");
  (err as unknown as Record<string, unknown>).response = {
    status: 400,
    data: {
      code: 200621,
      msg: "card parse error",
    },
  };
  return err;
}

describe("isCredentialParam parity with shared fixture & &amp; query stripping", () => {
  it.each(CREDENTIAL_FIXTURE.cases)("isCredentialParam(%s) === %s", (name, expected) => {
    expect(isCredentialParam(name)).toBe(expected);
  });

  it("matches every exact credential name and substring part from the shared fixture", () => {
    for (const name of CREDENTIAL_FIXTURE.credential_names) {
      expect(isCredentialParam(name)).toBe(true);
    }
    for (const part of CREDENTIAL_FIXTURE.credential_parts) {
      expect(isCredentialParam(`prefix_${part}_suffix`)).toBe(true);
    }
  });

  it.each(CREDENTIAL_FIXTURE.query_strip_cases)(
    "stripFeishuTicketsFromText strips credential query params including &amp;: %s",
    (input, expected) => {
      expect(stripFeishuTicketsFromText(input)).toBe(expected);
    },
  );
});

describe("unconditional ticket stripping & 620-line edge cases ③④", () => {
  it("strips dl_token, share_token, media_token, and presigned credentials everywhere including code blocks", () => {
    const raw = [
      "链接：https://app.example.com/api/v1/dalton/workspace-files/download?dl_token=secret123",
      "深链：https://app.example.com/chat/t/tid?file=charts%2Fa.png&dl_token=secret123&X-Amz-Signature=sig999",
      "分享：https://app.example.com/api/v1/public/shared/shareTok123/media/ref1",
      `媒体：/api/v1/threads/${THREAD_UUID}/media/mediaTok456`,
      "行内代码：`https://bucket.s3.example.com/a.png?X-Amz-Security-Token=tok789&v=1`",
      "```",
      `curl https://app.example.com/api/v1/threads/${THREAD_UUID}/media/mediaTokInCode?dl_token=codeTok`,
      "```",
    ].join("\n");

    const cleaned = stripFeishuTicketsFromText(raw);
    expect(cleaned).not.toContain("secret123");
    expect(cleaned).not.toContain("sig999");
    expect(cleaned).not.toContain("shareTok123");
    expect(cleaned).not.toContain("mediaTok456");
    expect(cleaned).not.toContain("tok789");
    expect(cleaned).not.toContain("mediaTokInCode");
    expect(cleaned).not.toContain("codeTok");
    // Non-credential ?file= parameter is preserved
    expect(cleaned).toContain("https://app.example.com/chat/t/tid?file=charts%2Fa.png");
  });

  it("minimal card keeps reference definitions shared by an image and a plain link", () => {
    const raw = ["![图][f]", "详见 [f]", "", "[f]: https://example.com/notice"].join("\n");
    const stripped = stripFeishuMarkdownImagesForMinimalCard(raw);
    expect(stripped).toContain("[f]: https://example.com/notice");
    expect(stripped).toContain("详见 [f]");
    expect(stripped).not.toContain("![");
  });

  it("closes 620-line edge cases ③ (<img alt with >) and ④ (parentheses in URL) in minimal cards", () => {
    const raw = [
      '<img alt="毛利率 > 50%" src="https://app.example.com/a.png?dl_token=leak1">',
      "![图](charts/营收_(Q3).png?dl_token=leak2)",
      "![引用][r1]",
      "",
      "[r1]: https://app.example.com/api/v1/public/shared/leak3/media/x.png",
    ].join("\n");

    const stripped = stripFeishuMarkdownImagesForMinimalCard(raw);
    expect(stripped).not.toContain("leak1");
    expect(stripped).not.toContain("leak2");
    expect(stripped).not.toContain("leak3");
    expect(stripped).not.toContain("src=");
    expect(stripped).not.toContain("<img");
    expect(stripped).not.toContain("_(Q3).png");
    expect(stripped).toContain("图");
    expect(stripped).toContain("引用");

    const { card } = buildMinimalMarkdownFallbackCardWithMeta({
      schema: "2.0",
      header: {
        title: {
          tag: "plain_text",
          content: "标题 https://app.example.com/api/v1/dalton/workspace-files/download?dl_token=hdrLeak",
        },
      },
      body: { elements: [{ tag: "markdown", content: raw }] },
    });
    const serialized = JSON.stringify(card);
    expect(serialized).not.toContain("hdrLeak");
    expect(serialized).not.toContain("leak1");
    expect(serialized).not.toContain("leak2");
    expect(serialized).not.toContain("leak3");
  });
});

describe("FeishuChannelAdapter outbound exits, upload cache, and 200570 handling", () => {
  it("uploads inline and HTML images (with > in alt), keeps reference images as plain text, degrades .tiff/.ico/.svg, and deduplicates cache", async () => {
    const { client, messageCreates, imageCreates } = makeMockLarkClient();
    const downloadCardMedia = vi.fn(async ({ path }: { path: string }) => ({
      content: path.includes("html.jpg") ? PNG_BYTES_2 : PNG_BYTES,
      mimeType: "image/png",
      filename: path.split("/").pop() ?? "img.png",
    }));

    const adapter = new FeishuChannelAdapter({
      appId: "cli_test_app",
      appSecret: "sec",
      clientFactory: () => client,
    });
    adapter.setBackendClient({
      downloadCardMedia,
    } as unknown as BackendClient);

    const card = {
      schema: "2.0",
      body: {
        elements: [
          {
            tag: "markdown",
            content: [
              "![内联](charts/营收_(Q3).png)",
              "![重复同图](charts/dup.png)",
              "![a][r] 与 [b][r]",
              '<img alt="同比 > 20%" src="charts/html.jpg">',
              `![会话图](${RESP_IMG})`,
              "![禁用格式1](charts/a.tiff)",
              "![禁用格式2](charts/a.ico)",
              "![禁用格式3](charts/a.svg)",
              "",
              "[r]: charts/ref.webp",
            ].join("\n"),
          },
        ],
      },
    };

    await adapter.sendCard({
      targetAddress: "feishu:chat:oc_grp_1",
      card,
      deliveryKey: "data_task:run1:feishu:oc_grp_1:item:0",
      deliveryAttempt: 1,
      webBaseUrl: "https://app.example.com",
      threadId: THREAD_UUID,
    });

    // Disallowed extensions (.tiff/.ico/.svg) and reference-style images never call downloadCardMedia
    const requestedPaths = downloadCardMedia.mock.calls.map((c) => c[0].path);
    expect(requestedPaths).not.toContain("charts/a.tiff");
    expect(requestedPaths).not.toContain("charts/a.ico");
    expect(requestedPaths).not.toContain("charts/a.svg");
    expect(requestedPaths).not.toContain("charts/ref.webp");
    expect(requestedPaths).toEqual(
      expect.arrayContaining([
        "charts/营收_(Q3).png",
        "charts/dup.png",
        "charts/html.jpg",
        RESP_IMG,
      ]),
    );
    // Only 2 distinct SHA-256 blobs -> only 2 im.image.create uploads!
    expect(imageCreates.length).toBe(2);

    const sentContent = String(messageCreates[0]!.data!.content);
    expect(sentContent).toContain("img_v3_uploaded_");
    expect(sentContent).toContain(FEISHU_CARD_IMAGE_FALLBACK_TEXT);
    expect(sentContent).toContain("![a][r] 与 [b][r]");
    expect(sentContent).toContain("[r]: charts/ref.webp");
    expect(sentContent).not.toContain("charts/营收_(Q3).png");
    expect(sentContent).not.toContain(RESP_IMG);

    // Reference-style images are untouched by the 64B size probe as well
    const refOnly = "![a][r] 与 [b][r]\n\n[r]: https://app.example.com/chat/t/tid?file=charts%2Fref.png";
    expect(applyFeishuCardImageSizeProbeToMarkdown(refOnly)).toBe(refOnly);
  });

  it("strips tickets on chart snapshot cards (no deliveryKey), plain post, and msg_type=text", async () => {
    const { client, messageCreates } = makeMockLarkClient();
    const downloadCardMedia = vi.fn();
    const adapter = new FeishuChannelAdapter({
      appId: "cli_test_app",
      appSecret: "sec",
      clientFactory: () => client,
    });
    adapter.setBackendClient({
      downloadCardMedia,
    } as unknown as BackendClient);

    // 1. Chart snapshot card without deliveryKey -> no backend fetch, tickets stripped in title & body
    await adapter.sendCard({
      targetAddress: "feishu:chat:oc_grp_1",
      card: {
        schema: "2.0",
        header: {
          title: {
            tag: "plain_text",
            content: "快照 https://app.example.com/api/v1/dalton/workspace-files/download?dl_token=snapTok",
          },
        },
        body: {
          elements: [
            {
              tag: "markdown",
              content: `![图](charts/snap.png)\nhttps://app.example.com/api/v1/public/shared/snapShare/files/a.png`,
            },
          ],
        },
      },
    });
    expect(downloadCardMedia).not.toHaveBeenCalled();
    const snapPayload = String(messageCreates[0]!.data!.content);
    expect(snapPayload).not.toContain("snapTok");
    expect(snapPayload).not.toContain("snapShare");

    // 2. Ordinary post message (no table/code) -> strips tickets and converts preserved `!` to link
    await adapter.sendTextChunk({
      targetAddress: "feishu:chat:oc_grp_1",
      text: `普通消息 ![图](https://app.example.com/chat/t/${THREAD_UUID}?file=charts%2Fa.png&dl_token=postTok)`,
      chunkIndex: 0,
      totalChunks: 1,
    });
    expect(messageCreates[1]!.data!.msg_type).toBe("post");
    const postPayload = String(messageCreates[1]!.data!.content);
    expect(postPayload).not.toContain("postTok");

    // 3. Plain text message (msg_type="text") -> strips tickets
    await adapter.sendTextMessage({
      targetAddress: "feishu:chat:oc_grp_1",
      text: `告警 /api/v1/threads/${THREAD_UUID}/media/textTok123?dl_token=textDlTok`,
    });
    expect(messageCreates[2]!.data!.msg_type).toBe("text");
    const textPayload = String(messageCreates[2]!.data!.content);
    expect(textPayload).not.toContain("textTok123");
    expect(textPayload).not.toContain("textDlTok");
  });

  it("handles 200570 by clearing cache & degrading images on full card when images exist, and minimal fallback when no images or 200621", async () => {
    // Case A: Card WITH markdown image -> 200570 clears cache and resends full card (tables intact!)
    let attempt = 0;
    const { client, messageCreates, imageCreates } = makeMockLarkClient({
      onMessageCreate: () => {
        attempt += 1;
        if (attempt === 1) {
          throw makeFeishu200570Error();
        }
        return { code: 0, data: { message_id: `om_ok_${attempt}` } };
      },
    });
    const downloadCardMedia = vi.fn(async () => ({
      content: PNG_BYTES,
      mimeType: "image/png",
      filename: "a.png",
    }));
    const adapter = new FeishuChannelAdapter({
      appId: "cli_test_app",
      appSecret: "sec",
      clientFactory: () => client,
    });
    adapter.setBackendClient({
      downloadCardMedia,
    } as unknown as BackendClient);

    const cardWithTableAndImage = {
      schema: "2.0",
      body: {
        elements: [
          { tag: "markdown", content: "![图](charts/a.png)" },
          {
            tag: "collapsible_panel",
            expanded: false,
            header: { title: { tag: "plain_text", content: "明细" } },
            elements: [{ tag: "markdown", content: "| A | B |\n|---|---|\n| 1 | 2 |" }],
          },
        ],
      },
    };
    await adapter.sendCard({
      targetAddress: "feishu:chat:oc_grp_1",
      card: cardWithTableAndImage,
      deliveryKey: "dk1",
      deliveryAttempt: 1,
    });

    expect(messageCreates.length).toBe(2);
    // Retry kept collapsible_panel & table (NOT collapsed to minimal card!) and replaced image with short text
    const retryCard = JSON.parse(String(messageCreates[1]!.data!.content));
    expect(JSON.stringify(retryCard)).toContain("collapsible_panel");
    expect(JSON.stringify(retryCard)).toContain(FEISHU_CARD_IMAGE_FALLBACK_TEXT);
    expect(JSON.stringify(retryCard)).not.toContain("img_v3_uploaded_");
    // Did NOT re-upload during 200570 retry
    expect(imageCreates.length).toBe(1);

    // Next delivery re-uploads because cache key was invalidated!
    await adapter.sendCard({
      targetAddress: "feishu:chat:oc_grp_1",
      card: cardWithTableAndImage,
      deliveryKey: "dk2",
      deliveryAttempt: 1,
    });
    expect(imageCreates.length).toBe(2);

    // Case B: Card WITH SendCardOptions.images (__img__ -> tag: "img") -> 200570 degrades tag: "img" on full card
    let imgCardAttempts = 0;
    const mockImg = makeMockLarkClient({
      onMessageCreate: () => {
        imgCardAttempts += 1;
        if (imgCardAttempts === 1) throw makeFeishu200570Error();
        return { code: 0, data: { message_id: "om_img_ok" } };
      },
    });
    const adapterImg = new FeishuChannelAdapter({
      appId: "cli_test_app",
      appSecret: "sec",
      clientFactory: () => mockImg.client,
    });
    await adapterImg.sendCard({
      targetAddress: "feishu:chat:oc_grp_1",
      card: {
        schema: "2.0",
        body: {
          elements: [
            { tag: "__img__", path: "chart_1" },
            {
              tag: "collapsible_panel",
              expanded: false,
              header: { title: { tag: "plain_text", content: "折叠面板" } },
              elements: [{ tag: "markdown", content: "保留内容" }],
            },
          ],
        },
      },
      images: [
        {
          placeholder: "chart_1",
          content: PNG_BYTES,
          mimeType: "image/png",
          filename: "chart_1.png",
        },
      ],
    });
    expect(mockImg.messageCreates.length).toBe(2);
    const retryImgCard = String(mockImg.messageCreates[1]!.data!.content);
    expect(retryImgCard).toContain("collapsible_panel");
    expect(retryImgCard).toContain(FEISHU_CARD_IMAGE_FALLBACK_TEXT);
    expect(retryImgCard).not.toContain('"tag":"img"');

    // Case C: Card WITHOUT any image receiving 200570 OR card receiving 200621 -> minimal fallback card
    for (const errFactory of [makeFeishu200570Error, makeFeishu200621Error]) {
      let cAttempts = 0;
      const mockNoImg = makeMockLarkClient({
        onMessageCreate: () => {
          cAttempts += 1;
          if (cAttempts === 1) throw errFactory();
          return { code: 0, data: { message_id: "om_min_ok" } };
        },
      });
      const adapterNoImg = new FeishuChannelAdapter({
        appId: "cli_test_app",
        appSecret: "sec",
        clientFactory: () => mockNoImg.client,
      });
      const res = await adapterNoImg.sendCard({
        targetAddress: "feishu:chat:oc_grp_1",
        card: {
          schema: "2.0",
          body: {
            elements: [
              {
                tag: "collapsible_panel",
                expanded: false,
                header: { title: { tag: "plain_text", content: "面板" } },
                elements: [{ tag: "markdown", content: "纯文字无图" }],
              },
            ],
          },
        },
      });
      expect(res.usedMarkdownFallback).toBe(true);
    }
  });

  it("clears in-flight upload entry on failure so subsequent send retries upload", async () => {
    let uploadTries = 0;
    const { client } = makeMockLarkClient({
      onImageCreate: () => {
        uploadTries += 1;
        if (uploadTries === 1) {
          throw new Error("transient network error");
        }
        return { image_key: "img_v3_recovered_0123456789abcdef" };
      },
    });
    const downloadCardMedia = vi.fn(async () => ({
      content: PNG_BYTES,
      mimeType: "image/png",
      filename: "a.png",
    }));
    const uploader = new FeishuCardImageUploader();
    const ctx = {
      client,
      backendClient: { downloadCardMedia } as unknown as BackendClient,
      appId: "cli_app",
      deliveryKey: "dk1",
      deliveryAttempt: 1,
    };

    const first = await uploader.resolveMarkdownInlineImages("![a](charts/a.png)", ctx);
    expect(first.markdown).toBe(FEISHU_CARD_IMAGE_FALLBACK_TEXT);
    const second = await uploader.resolveMarkdownInlineImages("![a](charts/a.png)", ctx);
    expect(second.markdown).toBe("![a](img_v3_recovered_0123456789abcdef)");
    expect(uploadTries).toBe(2);
  });
});

describe("Chain C end-to-end: DeliveryService + I-6 claim + FeishuChannelAdapter.sendTextChunk + 64B probe", () => {
  it("runs real I-6 claim -> DeliveryService -> FeishuChannelAdapter.sendTextChunk while leaving Discord unchanged", async () => {
    const { client, messageCreates } = makeMockLarkClient();
    const downloadCardMedia = vi.fn(async () => ({
      content: PNG_BYTES,
      mimeType: "image/png",
      filename: "chart.png",
    }));
    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_test_app",
      appSecret: "sec",
      outgoingOnly: true,
      clientFactory: () => client,
    });

    const discordSentTexts: string[] = [];
    const discordAdapter: ChannelAdapter = {
      platform: "discord",
      maxChunkChars: 2000,
      isConfigured: () => true,
      isConnected: () => true,
      start: async () => undefined,
      stop: async () => undefined,
      onInboundEvent: () => undefined,
      downloadAttachment: async () => ({
        content: Buffer.alloc(0),
        filename: "empty.bin",
        mimeType: "application/octet-stream",
      }),
      listAvailableChats: async () => ({ chats: [], complete: true, error: null }),
      sendTextChunk: async (opts) => {
        discordSentTexts.push(opts.text);
        return { messageId: "dc_msg_1" };
      },
      sendFile: async () => ({ messageId: "dc_f_1", status: "sent" }),
      splitTextChunks: (t) => [t],
      checkTargetLive: async ({ address }) => ({ ok: true, address, message: "ok" }),
    };

    const backendClient = {
      authorizeAndClaimDelivery: vi.fn(async (req: { target?: string | null }) => {
        const isDiscord = (req.target ?? "").startsWith("discord:");
        return {
          claim_status: "claimed",
          platform: isDiscord ? "discord" : "feishu",
          target_address: isDiscord ? "discord:channel:123" : "feishu:chat:oc_grp_1",
          recipient_id: isDiscord ? "123" : "oc_grp_1",
          delivery_attempt: 2,
          is_current: true,
        };
      }),
      updateDeliveryProgress: vi.fn(async () => ({ ok: true })),
      downloadCardMedia,
    } as unknown as BackendClient;

    feishuAdapter.setBackendClient(backendClient);
    vi.spyOn(feishuAdapter, "isConnected").mockReturnValue(true);
    vi.spyOn(feishuAdapter, "checkTargetLive").mockResolvedValue({
      ok: true,
      address: "feishu:chat:oc_grp_1",
      message: "ok",
    });

    const adapters = new Map<"feishu" | "discord" | "weixin", ChannelAdapter>([
      ["feishu", feishuAdapter],
      ["discord", discordAdapter],
    ]);
    const deliveryService = new DeliveryService({
      backend: backendClient,
      adapters,
      webBaseUrl: "https://app.example.com",
    });

    const replyMd = [
      "| 指标 | 数值 |",
      "|---|---|",
      "| 营收 | 100亿 |",
      "",
      "![执行图表](charts/exec_only.png)",
      `![会话图](${RESP_IMG})`,
    ].join("\n");

    // Feishu: preserves `!`, downloads both images with attempt=2, uploads img_key, sends card
    const feishuRes = await deliveryService.executeDelivery({
      deliveryKey: "run-1:tc-1",
      kind: "agent_send",
      userId: "user-alice",
      threadId: THREAD_UUID,
      runId: "11111111-1111-4111-8111-111111111111",
      platform: "feishu",
      target: "feishu:chat:oc_grp_1",
      text: replyMd,
      files: [],
    });
    expect(feishuRes).toMatchObject({ status: "sent" });
    expect(downloadCardMedia).toHaveBeenCalledWith(
      expect.objectContaining({
        deliveryKey: "run-1:tc-1",
        deliveryAttempt: 2,
        path: "charts/exec_only.png",
      }),
    );
    expect(downloadCardMedia).toHaveBeenCalledWith(
      expect.objectContaining({
        deliveryKey: "run-1:tc-1",
        deliveryAttempt: 2,
        path: RESP_IMG,
      }),
    );
    const feishuCardSent = String(messageCreates[0]!.data!.content);
    expect(feishuCardSent).toContain("img_v3_uploaded_");
    expect(feishuCardSent).toContain("| 指标 | 数值 |");

    // Discord: preservesOutboundImageSyntax is unset -> `!` stripped, exact legacy text!
    const discordRes = await deliveryService.executeDelivery({
      deliveryKey: "run-1:tc-dc",
      kind: "agent_send",
      userId: "user-alice",
      threadId: THREAD_UUID,
      runId: "11111111-1111-4111-8111-111111111111",
      platform: "discord",
      target: "discord:channel:123",
      text: replyMd,
      files: [],
    });
    expect(discordRes.status).toBe("sent");
    expect(discordSentTexts[0]).not.toContain("![执行图表]");
    expect(discordSentTexts[0]).toContain(
      `[执行图表](https://app.example.com/chat/t/${THREAD_UUID}?file=charts%2Fexec_only.png)`,
    );
  });

  it("reserves 64-byte image probe budget in chunkFeishuOutboundText so replaced cards fit single-card envelope", () => {
    expect(Buffer.byteLength(FEISHU_GATEWAY_IMG_KEY_PROBE, "utf8")).toBe(64);
    const table = "| A | B |\n|---|---|\n| 1 | 2 |\n\n";
    const imgs = Array.from({ length: 40 }, (_, i) => `![i${i}](a.png)`).join("\n");
    const md = `${table}${"x".repeat(28_000)}\n\n${imgs}`;

    // Raw card without probe might be near/under 30,720, but probed markdown is > 30,720
    expect(
      Buffer.byteLength(
        JSON.stringify(buildStructuredCard(applyFeishuCardImageSizeProbeToMarkdown(md))),
        "utf8",
      ),
    ).toBeGreaterThan(FEISHU_CARD_MAX_BYTES);

    const chunks = chunkFeishuOutboundText(md);
    expect(chunks.length).toBeGreaterThanOrEqual(2);
    for (const chunk of chunks) {
      const probedCard = buildStructuredCard(
        applyFeishuCardImageSizeProbeToMarkdown(chunk),
      );
      expect(Buffer.byteLength(JSON.stringify(probedCard), "utf8")).toBeLessThanOrEqual(
        FEISHU_CARD_MAX_BYTES,
      );
    }
  });

  it("rewriteSandboxLinks default leaves non-Feishu output unchanged while preserveImageSyntax keeps !", () => {
    const src = `![图](charts/a.png) and ![会话](${RESP_IMG})`;
    const defaultOut = rewriteSandboxLinks(
      src,
      "https://app.example.com",
      THREAD_UUID,
    );
    expect(defaultOut).not.toContain("![图]");
    expect(defaultOut).toContain(
      `[图](https://app.example.com/chat/t/${THREAD_UUID}?file=charts%2Fa.png)`,
    );

    const feishuOut = rewriteSandboxLinks(
      src,
      "https://app.example.com",
      THREAD_UUID,
      null,
      null,
      { preserveImageSyntax: true },
    );
    expect(feishuOut).toContain(
      `![图](https://app.example.com/chat/t/${THREAD_UUID}?file=charts%2Fa.png)`,
    );
    expect(feishuOut).toContain(`![会话](${RESP_IMG})`);
  });

  it("propagates 409 stale_gateway_epoch out of downloadCardMedia and aborts card send without calling Feishu", async () => {
    const { client, messageCreates } = makeMockLarkClient();
    const staleFetch = vi.fn(async () =>
      new Response(
        JSON.stringify({
          detail: { code: "stale_gateway_epoch", message: "Gateway epoch 1 is stale" },
        }),
        { status: 409, headers: { "content-type": "application/json" } },
      ),
    );
    const httpClient = new HttpBackendClient({
      baseUrl: "http://backend.internal",
      serviceToken: "svc-tok",
      fetchImpl: staleFetch as unknown as typeof fetch,
    });
    httpClient.setGatewayEpoch(1);

    const adapter = new FeishuChannelAdapter({
      appId: "cli_stale_app",
      appSecret: "sec",
      clientFactory: () => client,
    });
    adapter.setBackendClient(httpClient);

    // 1. sendCard aborts with StaleGatewayEpochError and never sends the card
    await expect(
      adapter.sendCard({
        targetAddress: "feishu:chat:oc_grp_1",
        card: {
          schema: "2.0",
          body: { elements: [{ tag: "markdown", content: "![图](charts/a.png)" }] },
        },
        deliveryKey: "data_task:run-stale:item:0",
        deliveryAttempt: 1,
      }),
    ).rejects.toBeInstanceOf(StaleGatewayEpochError);
    expect(messageCreates).toHaveLength(0);

    // 2. sendTextChunk (card path) also aborts with StaleGatewayEpochError and never sends
    await expect(
      adapter.sendTextChunk({
        targetAddress: "feishu:chat:oc_grp_1",
        text: "| A | B |\n|---|---|\n| 1 | 2 |\n\n![图](charts/a.png)",
        chunkIndex: 0,
        totalChunks: 1,
        deliveryKey: "run-stale:tc-1",
        deliveryAttempt: 1,
      }),
    ).rejects.toBeInstanceOf(StaleGatewayEpochError);
    expect(messageCreates).toHaveLength(0);
  });

  it("enforces per-card 20 unique image cap, max concurrency 4, and 20s phase timeout", async () => {
    const { client, messageCreates } = makeMockLarkClient();
    const uploader = new FeishuCardImageUploader();

    // A. Per-card 20 unique image cap (plus duplicate of image 0 still resolves via dedup)
    const capDownloads: string[] = [];
    const capBackend = {
      downloadCardMedia: vi.fn(async ({ path }: { path: string }) => {
        capDownloads.push(path);
        const idx = Number.parseInt(path.replace(/\D+/g, ""), 10) || 0;
        const blob = Buffer.concat([PNG_BYTES, Buffer.from([idx & 0xff])]);
        return { content: blob, mimeType: "image/png", filename: path };
      }),
    } as unknown as BackendClient;

    const lines = Array.from({ length: 22 }, (_, i) => `![图${i}](charts/img_${i}.png)`);
    lines.push("![复图0](charts/img_0.png)");
    const capRes = await uploader.resolveCardInlineImages(
      {
        schema: "2.0",
        body: {
          elements: [
            { tag: "markdown", content: lines.slice(0, 12).join("\n") },
            { tag: "markdown", content: lines.slice(12).join("\n") },
          ],
        },
      },
      {
        client,
        backendClient: capBackend,
        appId: "cli_cap",
        deliveryKey: "cap-key",
        deliveryAttempt: 1,
      },
    );
    expect(capDownloads).toHaveLength(FEISHU_CARD_MAX_UNIQUE_IMAGES);
    const capJson = JSON.stringify(capRes.card);
    expect(capJson).toContain("![复图0](img_v3_uploaded_");
    expect(capJson).not.toContain("charts/img_20.png");
    expect(capJson).not.toContain("charts/img_21.png");
    expect(capJson).toContain(FEISHU_CARD_IMAGE_FALLBACK_TEXT);

    // B. Max concurrency 4 across 8 distinct images
    let active = 0;
    let peak = 0;
    const concBackend = {
      downloadCardMedia: vi.fn(async ({ path }: { path: string }) => {
        active += 1;
        peak = Math.max(peak, active);
        await new Promise((r) => setTimeout(r, 15));
        active -= 1;
        return { content: PNG_BYTES, mimeType: "image/png", filename: path };
      }),
    } as unknown as BackendClient;
    const concMd = Array.from({ length: 8 }, (_, i) => `![c${i}](charts/c_${i}.png)`).join("\n");
    await new FeishuCardImageUploader().resolveMarkdownInlineImages(concMd, {
      client,
      backendClient: concBackend,
      appId: "cli_conc",
      deliveryKey: "conc-key",
      deliveryAttempt: 1,
    });
    expect(peak).toBeGreaterThan(1);
    expect(peak).toBeLessThanOrEqual(FEISHU_CARD_IMAGE_MAX_CONCURRENCY);

    // C. 20s total phase timeout degrades unfinished images in place and still sends the card
    vi.useFakeTimers();
    const adapter = new FeishuChannelAdapter({
      appId: "cli_timeout",
      appSecret: "sec",
      clientFactory: () => client,
    });
    const timeoutBackend = {
      downloadCardMedia: vi.fn(
        ({ path, signal }: { path: string; signal?: AbortSignal }) => {
          if (path.includes("fast")) {
            return Promise.resolve({
              content: PNG_BYTES,
              mimeType: "image/png",
              filename: "fast.png",
            });
          }
          return new Promise<never>((_resolve, reject) => {
            signal?.addEventListener("abort", () => reject(new Error("aborted")));
          });
        },
      ),
    } as unknown as BackendClient;
    adapter.setBackendClient(timeoutBackend);

    const sendPromise = adapter.sendCard({
      targetAddress: "feishu:chat:oc_grp_1",
      card: {
        schema: "2.0",
        body: {
          elements: [
            {
              tag: "markdown",
              content: "![快图](charts/fast.png)\n![卡住图](charts/hang.png)",
            },
          ],
        },
      },
      deliveryKey: "timeout-key",
      deliveryAttempt: 1,
    });
    await vi.advanceTimersByTimeAsync(FEISHU_CARD_IMAGE_PHASE_TIMEOUT_MS + 50);
    await sendPromise;
    vi.useRealTimers();

    expect(messageCreates).toHaveLength(1);
    const timeoutSent = String(messageCreates[0]!.data!.content);
    expect(timeoutSent).toContain("![快图](img_v3_uploaded_");
    expect(timeoutSent).not.toContain("charts/hang.png");
    expect(timeoutSent).toContain(FEISHU_CARD_IMAGE_FALLBACK_TEXT);
  });

  it("Link C passes claimed workspaceId to sendTextChunk and degrades cross-workspace deep links without fetching", async () => {
    const WS_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
    const WS_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
    const { client, messageCreates } = makeMockLarkClient();
    const downloadCardMedia = vi.fn(async ({ path }: { path: string }) => ({
      content: PNG_BYTES,
      mimeType: "image/png",
      filename: path.split("/").pop() ?? "img.png",
    }));

    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_ws_guard",
      appSecret: "sec",
      outgoingOnly: true,
      clientFactory: () => client,
    });
    const backendClient = {
      authorizeAndClaimDelivery: vi.fn(async () => ({
        claim_status: "claimed",
        platform: "feishu",
        target_address: "feishu:chat:oc_grp_1",
        recipient_id: "oc_grp_1",
        workspace_id: WS_A,
        delivery_attempt: 1,
        is_current: true,
      })),
      updateDeliveryProgress: vi.fn(async () => ({ ok: true })),
      downloadCardMedia,
    } as unknown as BackendClient;

    feishuAdapter.setBackendClient(backendClient);
    vi.spyOn(feishuAdapter, "isConnected").mockReturnValue(true);
    vi.spyOn(feishuAdapter, "checkTargetLive").mockResolvedValue({
      ok: true,
      address: "feishu:chat:oc_grp_1",
      message: "ok",
    });

    const deliveryService = new DeliveryService({
      backend: backendClient,
      adapters: new Map<"feishu" | "discord" | "weixin", ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      webBaseUrl: "https://app.example.com",
    });

    const res = await deliveryService.executeDelivery({
      deliveryKey: "run-ws:tc-1",
      kind: "agent_send",
      userId: "user-alice",
      threadId: THREAD_UUID,
      workspaceId: WS_A,
      runId: "11111111-1111-4111-8111-111111111111",
      platform: "feishu",
      target: "feishu:chat:oc_grp_1",
      text: [
        "| 项 | 值 |",
        "|---|---|",
        "| 状态 | OK |",
        "",
        `![他工作区图](https://app.example.com/chat/${WS_B}?file=charts%2Fsame.png)`,
      ].join("\n"),
      files: [],
    });

    expect(res).toMatchObject({ status: "sent" });
    // Cross-workspace deep link MUST NOT trigger a download of WS_A's same-named file
    expect(downloadCardMedia).not.toHaveBeenCalled();
    const sentPayload = String(messageCreates[0]!.data!.content);
    expect(sentPayload).not.toContain("img_v3_uploaded_");
    expect(sentPayload).toContain(FEISHU_CARD_IMAGE_FALLBACK_TEXT);
  });

  it("DataTaskNotificationService.deliverAuthorizedPlan rethrows StaleGatewayEpochError from sendCard without recording progress or returning delivery_uncertain", async () => {
    const { client, messageCreates } = makeMockLarkClient();
    const feishuAdapter = new FeishuChannelAdapter({
      appId: "cli_dt_stale",
      appSecret: "sec",
      outgoingOnly: true,
      clientFactory: () => client,
    });
    const staleErr = new StaleGatewayEpochError("Gateway epoch 1 is stale", {
      status: 409,
      epoch: 1,
    });
    const updateDeliveryProgress = vi.fn(async () => ({ ok: true }));
    const backendClient = {
      authorizeAndClaimDelivery: vi.fn(async () => ({
        claim_status: "claimed",
        platform: "feishu",
        target_address: "feishu:chat:oc_grp_1",
        recipient_id: "oc_grp_1",
        delivery_attempt: 1,
        is_current: false,
        home_workspace_id: "00000000-0000-0000-0000-000000000001",
        weixin_context_token: null,
      })),
      updateDeliveryProgress,
      downloadCardMedia: vi.fn(async () => {
        throw staleErr;
      }),
    } as unknown as BackendClient;

    feishuAdapter.setBackendClient(backendClient);
    vi.spyOn(feishuAdapter, "isConnected").mockReturnValue(true);
    vi.spyOn(feishuAdapter, "checkTargetLive").mockResolvedValue({
      ok: true,
      address: "feishu:chat:oc_grp_1",
      message: "ok",
    });

    const svc = new DataTaskNotificationService({
      backend: backendClient,
      adapters: new Map<"feishu" | "discord" | "weixin", ChannelAdapter>([
        ["feishu", feishuAdapter],
      ]),
      webBaseUrl: "https://app.example.com",
    });

    const tracker = {
      claimedAnyItem: false,
      itemsTotal: 0,
      itemsSent: 0,
      resolvedPlatform: null,
      outcomes: [],
    };
    const rawPlan = {
      authorized: true,
      run_id: "11111111-1111-4111-8111-111111111111",
      job_key: "daily-report",
      owner_user_id: "user-alice",
      platform: "feishu",
      target_kind: "group",
      requested_target: "feishu:chat:oc_grp_1",
      canonical_target_address: "feishu:chat:oc_grp_1",
      recipient_id: "oc_grp_1",
      thread_id: THREAD_UUID,
      items: [
        {
          item_index: 0,
          delivery_key: "data_task:run-stale:feishu:oc_grp_1:item:0",
          kind: "feishu_card",
          card: {
            schema: "2.0",
            body: {
              elements: [{ tag: "markdown", content: "![图](charts/a.png)" }],
            },
          },
          images: [],
        },
      ],
    };

    await expect(
      svc.deliverAuthorizedPlan(
        "11111111-1111-4111-8111-111111111111",
        "feishu:chat:oc_grp_1",
        tracker,
        { rawPlan },
      ),
    ).rejects.toBe(staleErr);
    expect(updateDeliveryProgress).not.toHaveBeenCalled();
    expect(messageCreates).toHaveLength(0);
  });

  it("__img__ placeholders share the per-card 20-image cap, concurrency 4, and 20s deadline with inline images", async () => {
    vi.useFakeTimers();
    let activeUploads = 0;
    let peakUploads = 0;
    let uploadCalls = 0;
    const { client, messageCreates } = makeMockLarkClient({
      onImageCreate: async () => {
        uploadCalls += 1;
        const callIndex = uploadCalls;
        activeUploads += 1;
        peakUploads = Math.max(peakUploads, activeUploads);
        if (callIndex === 1) {
          // One slow/hung placeholder image that exceeds the 20s budget
          return new Promise<never>(() => undefined);
        }
        await new Promise((r) => setTimeout(r, 10));
        activeUploads -= 1;
        return { image_key: `img_v3_ph_${callIndex}_abcdef0123456789` };
      },
    });
    const downloadCardMedia = vi.fn(async () => ({
      content: PNG_BYTES,
      mimeType: "image/png",
      filename: "inline.png",
    }));
    const adapter = new FeishuChannelAdapter({
      appId: "cli_ph_budget",
      appSecret: "sec",
      clientFactory: () => client,
    });
    adapter.setBackendClient({
      downloadCardMedia,
    } as unknown as BackendClient);

    const placeholders = Array.from({ length: 21 }, (_, i) => ({
      placeholder: `ph_${i}`,
      filename: `ph_${i}.png`,
      mimeType: "image/png",
      content: Buffer.concat([PNG_BYTES, Buffer.from([i])]),
    }));
    const card = {
      schema: "2.0",
      body: {
        elements: [
          ...placeholders.map((p) => ({ tag: "__img__", path: p.placeholder })),
          { tag: "markdown", content: "![额外行内图](charts/extra.png)" },
        ],
      },
    };

    const startedAt = Date.now();
    const sendPromise = adapter.sendCard({
      targetAddress: "feishu:chat:oc_grp_1",
      card,
      images: placeholders,
      deliveryKey: "ph-budget-key",
      deliveryAttempt: 1,
    });
    await vi.advanceTimersByTimeAsync(FEISHU_CARD_IMAGE_PHASE_TIMEOUT_MS + 50);
    await sendPromise;
    const elapsedMs = Date.now() - startedAt;
    vi.useRealTimers();

    expect(uploadCalls).toBeLessThanOrEqual(FEISHU_CARD_MAX_UNIQUE_IMAGES);
    expect(peakUploads).toBeLessThanOrEqual(FEISHU_CARD_IMAGE_MAX_CONCURRENCY);
    // The 20-image budget was fully consumed by placeholders -> inline image was degraded without fetching
    expect(downloadCardMedia).not.toHaveBeenCalled();
    expect(elapsedMs).toBeLessThan(FEISHU_CARD_IMAGE_PHASE_TIMEOUT_MS + 1000);
    expect(messageCreates).toHaveLength(1);
    const sent = String(messageCreates[0]!.data!.content);
    expect(sent).toContain("img_v3_ph_");
    expect(sent).toContain(FEISHU_CARD_IMAGE_FALLBACK_TEXT);
    expect(sent).not.toContain("__img__");
  });

  it("buildMinimalMarkdownFallbackCardWithMeta retains ordinary reference link definitions", () => {
    const { card } = buildMinimalMarkdownFallbackCardWithMeta({
      schema: "2.0",
      body: {
        elements: [
          {
            tag: "markdown",
            content: [
              "详见 [公告][f]",
              "",
              "[f]: https://example.com/notice",
            ].join("\n"),
          },
        ],
      },
    });
    const md = card.body.elements[0]!.content;
    expect(md).toContain("详见 [公告][f]");
    expect(md).toContain("[f]: https://example.com/notice");
  });
});
