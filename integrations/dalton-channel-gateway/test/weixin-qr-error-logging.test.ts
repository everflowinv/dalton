import { describe, expect, it, vi } from "vitest";
import { BackendHttpError } from "../src/backend-client.js";
import {
  WeixinChannelAdapter,
  WeixinQrLoginManager,
} from "../src/channels/weixin/index.js";
import { loadConfig } from "../src/config.js";
import { createGatewayApp } from "../src/server.js";
import { createSubsystemLogger, type LoggerSink } from "../src/shared/logger.js";
import type { ChannelPlatform } from "../src/types.js";
import {
  createMockBackend,
  fetchGatewayServer,
  TEST_SERVICE_TOKEN,
  USER_ID,
} from "./helpers.js";

function createRecordingLogger(subsystem = "weixin/qr-test") {
  const errorLines: string[] = [];
  const sink: LoggerSink = {
    info: () => {},
    warn: () => {},
    error: (line) => errorLines.push(line),
  };
  return {
    logger: createSubsystemLogger(subsystem, { sink }),
    errorLines,
  };
}

describe("Weixin QR login error logging", () => {
  it("logs stage, error_name, error_code, and undici cause_code without raw message text", async () => {
    const backend = createMockBackend();
    const { logger, errorLines } = createRecordingLogger();

    const manager = new WeixinQrLoginManager({
      backend,
      allowedApiDomains: ["ilinkai.weixin.qq.com"],
      checkResolvedIps: false,
      logger,
      fetchImpl: async () => {
        const inner = Object.assign(
          new Error("raw connect detail token=SECRET_TOKEN_111"),
          { code: "UND_ERR_CONNECT_TIMEOUT" },
        );
        throw new TypeError("fetch failed raw_msg_must_not_log", { cause: inner });
      },
    });

    await expect(
      manager.startQrLogin(USER_ID, {
        sessionKey: "12345678-aaaa-bbbb-cccc-000000000001",
      }),
    ).rejects.toThrow();

    expect(errorLines).toHaveLength(1);
    const line = errorLines[0]!;
    expect(line).toContain('"stage":"fetch_qr"');
    expect(line).toContain('"error_name":"WeixinApiError"');
    expect(line).toContain('"error_code":"network_error"');
    expect(line).toContain('"cause_code":"UND_ERR_CONNECT_TIMEOUT"');
    expect(line).toContain('"session_key_prefix":"12345678"');
    expect(line).not.toContain("fetch failed");
    expect(line).not.toContain("raw_msg_must_not_log");
    expect(line).not.toContain("SECRET_TOKEN_111");
    expect(line).not.toContain("12345678-aaaa-bbbb-cccc-000000000001");
  });

  it("logs http_status on non-2xx fetch_qr and poll_status responses without body or qrcode text", async () => {
    const backend = createMockBackend();
    const secretQrCode = "SECRET_QRCODE_PAYLOAD_555";
    vi.mocked(backend.getWeixinLoginSession).mockResolvedValue({
      session_key: "22345678-aaaa-bbbb-cccc-000000000002",
      user_id: USER_ID,
      status: "wait",
      login_version: 1,
      expected_bot_generation: 0,
      qrcode: secretQrCode,
      qrcode_img_content: `https://ilinkai.weixin.qq.com/qr/${secretQrCode}`,
      redirect_base_url: "https://ilinkai.weixin.qq.com",
      expires_at: new Date(Date.now() + 60_000).toISOString(),
    });

    const { logger, errorLines } = createRecordingLogger();
    const manager = new WeixinQrLoginManager({
      backend,
      allowedApiDomains: ["ilinkai.weixin.qq.com"],
      checkResolvedIps: false,
      logger,
      fetchImpl: async (input) =>
        String(input).includes("get_bot_qrcode")
          ? new Response("upstream bad gateway raw_body_502", { status: 502 })
          : new Response("service unavailable raw_body_503", { status: 503 }),
    });

    await expect(
      manager.startQrLogin(USER_ID, {
        sessionKey: "22345678-aaaa-bbbb-cccc-000000000002",
      }),
    ).rejects.toThrow();
    await expect(
      manager.waitQrLogin(USER_ID, "22345678-aaaa-bbbb-cccc-000000000002"),
    ).rejects.toThrow();

    expect(errorLines).toHaveLength(2);
    expect(errorLines[0]).toContain('"stage":"fetch_qr"');
    expect(errorLines[0]).toContain('"error_name":"WeixinApiError"');
    expect(errorLines[0]).toContain('"http_status":502');
    expect(errorLines[0]).not.toContain("raw_body_502");

    expect(errorLines[1]).toContain('"stage":"poll_status"');
    expect(errorLines[1]).toContain('"error_name":"WeixinApiError"');
    expect(errorLines[1]).toContain('"http_status":503');
    expect(errorLines[1]).not.toContain(secretQrCode);
    expect(errorLines[1]).not.toContain("raw_body_503");
  });

  it("does not log when poll_status is aborted by client disconnect", async () => {
    const backend = createMockBackend();
    vi.mocked(backend.getWeixinLoginSession).mockResolvedValue({
      session_key: "32345678-aaaa-bbbb-cccc-000000000003",
      user_id: USER_ID,
      status: "wait",
      login_version: 1,
      expected_bot_generation: 0,
      qrcode: "qr_abort_test",
      qrcode_img_content: "https://ilinkai.weixin.qq.com/qr/qr_abort_test",
      redirect_base_url: "https://ilinkai.weixin.qq.com",
      expires_at: new Date(Date.now() + 60_000).toISOString(),
    });

    const controller = new AbortController();
    const { logger, errorLines } = createRecordingLogger();
    const manager = new WeixinQrLoginManager({
      backend,
      allowedApiDomains: ["ilinkai.weixin.qq.com"],
      checkResolvedIps: false,
      logger,
      fetchImpl: async () => {
        controller.abort(new Error("client_disconnected"));
        throw new Error("aborted");
      },
    });

    await expect(
      manager.waitQrLogin(USER_ID, "32345678-aaaa-bbbb-cccc-000000000003", {
        signal: controller.signal,
      }),
    ).rejects.toThrow();

    expect(errorLines).toHaveLength(0);
  });

  it("deduplicates logged errors across HTTP routes and logs route-level fallback 500s", async () => {
    const backend = createMockBackend();
    vi.mocked(backend.patchWeixinLoginSession).mockRejectedValue(
      new BackendHttpError("raw backend err SECRET_BACKEND_TOKEN", 500, {
        code: "qr_login_error",
      }),
    );

    const { logger, errorLines } = createRecordingLogger("weixin");
    const wxAdapter = new WeixinChannelAdapter({
      backend,
      allowedApiDomains: ["ilinkai.weixin.qq.com"],
      checkResolvedIps: false,
      logger,
      fetchImpl: async () =>
        new Response(
          JSON.stringify({
            ret: 0,
            qrcode: "SECRET_ROUTE_QR",
            qrcode_img_content: "https://ilinkai.weixin.qq.com/qr/SECRET_ROUTE_QR",
          }),
          { status: 200, headers: { "content-type": "application/json" } },
        ),
    });

    const config = loadConfig({
      INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
      GATEWAY_MODE: "outgoing",
    });
    const app = createGatewayApp({
      config,
      backend,
      adapters: new Map<ChannelPlatform, WeixinChannelAdapter>([
        ["weixin", wxAdapter],
      ]),
      enableLease: false,
    });

    const stderrLines: string[] = [];
    const consoleErrorSpy = vi
      .spyOn(console, "error")
      .mockImplementation((line: unknown) => {
        stderrLines.push(String(line));
      });
    try {
      // 1) Failure inside WeixinQrLoginManager (save_qr 500) logs once via adapter logger, not serverLogger
      const startRes = await fetchGatewayServer(
        app,
        "http://127.0.0.1/internal/weixin/qrcode/start",
        {
          method: "POST",
          headers: {
            "x-service-token": TEST_SERVICE_TOKEN,
            "x-user-id": USER_ID,
            "content-type": "application/json",
          },
          body: JSON.stringify({
            user_id: USER_ID,
            session_key: "42345678-aaaa-bbbb-cccc-000000000004",
          }),
        },
      );
      expect(startRes.status).toBe(500);
      expect((await startRes.json()) as Record<string, unknown>).toMatchObject({
        code: "qr_login_error",
      });
      expect(stderrLines).toHaveLength(0);

      // 2) Failure before WeixinQrLoginManager (malformed JSON) hits route fallback log
      const badJsonRes = await fetchGatewayServer(
        app,
        "http://127.0.0.1/internal/weixin/qrcode/start",
        {
          method: "POST",
          headers: {
            "x-service-token": TEST_SERVICE_TOKEN,
            "x-user-id": USER_ID,
            "content-type": "application/json",
          },
          body: "{not-valid-json",
        },
      );
      expect(badJsonRes.status).toBe(500);
      expect((await badJsonRes.json()) as Record<string, unknown>).toMatchObject({
        code: "internal_error",
      });
    } finally {
      consoleErrorSpy.mockRestore();
    }

    expect(errorLines).toHaveLength(1);
    expect(errorLines[0]).toContain('"stage":"save_qr"');
    expect(errorLines[0]).toContain('"error_name":"BackendHttpError"');
    expect(errorLines[0]).toContain('"http_status":500');
    expect(errorLines[0]).not.toContain("raw backend err");
    expect(errorLines[0]).not.toContain("SECRET_BACKEND_TOKEN");

    expect(stderrLines).toHaveLength(1);
    expect(stderrLines[0]).toContain("[gateway-server] Weixin QR login route failed");
    expect(stderrLines[0]).toContain('"stage":"fetch_qr"');
    expect(stderrLines[0]).toContain('"error_name":"SyntaxError"');
    expect(stderrLines[0]).not.toContain(TEST_SERVICE_TOKEN);
  });
});
