import {
  chmodSync,
  mkdtempSync,
  rmSync,
  symlinkSync,
  writeFileSync,
} from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { describe, expect, it, vi } from "vitest";
import { prepareGatewayRuntime } from "../src/main.js";
import {
  createSubsystemLogger,
  type LoggerSink,
} from "../src/shared/logger.js";
import {
  loadFeishuCredentialsFromVault,
  loadSecureGatewayEnvFile,
  VaultBootstrapError,
} from "../src/vault-credentials.js";
import { TEST_SERVICE_TOKEN } from "./helpers.js";

const VAULT_ENV: NodeJS.ProcessEnv = {
  GATEWAY_HOST: "127.0.0.1",
  GATEWAY_PORT: "0",
  DALTON_GATEWAY_MODE: "outgoing",
  DALTON_BACKEND_URL: "http://127.0.0.1:8000",
  INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN,
  DALTON_FEISHU_ENABLED: "true",
  DALTON_FEISHU_CREDENTIAL_SOURCE: "vault",
};

describe("Gateway env-file security and legacy Vault bootstrap", () => {
  it("enforces owner-only regular file and rejects plaintext channel secrets without leaking values", () => {
    const dir = mkdtempSync(join(tmpdir(), "dalton-gw-vault-unit-"));
    try {
      const okPath = join(dir, "ok.env");
      writeFileSync(
        okPath,
        `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}\n`,
        { mode: 0o600 },
      );
      chmodSync(okPath, 0o600);
      expect(
        loadSecureGatewayEnvFile(okPath, {
          forbidPlaintextChannelCredentials: true,
        }),
      ).toEqual({ INTERNAL_SERVICE_TOKEN: TEST_SERVICE_TOKEN });

      const loosePath = join(dir, "loose.env");
      writeFileSync(
        loosePath,
        `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}\n`,
        { mode: 0o644 },
      );
      chmodSync(loosePath, 0o644);
      expect(() => loadSecureGatewayEnvFile(loosePath)).toThrow(
        /owner-only permissions/,
      );

      const linkPath = join(dir, "link.env");
      symlinkSync(okPath, linkPath);
      expect(() => loadSecureGatewayEnvFile(linkPath)).toThrow(
        /symlinks forbidden/,
      );

      const feishuPlainPath = join(dir, "feishu-plain.env");
      const fakeFeishuSecret = "test-secret-not-real-vault-file-0001";
      writeFileSync(
        feishuPlainPath,
        `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}\nDALTON_FEISHU_APP_SECRET=${fakeFeishuSecret}\n`,
        { mode: 0o600 },
      );
      chmodSync(feishuPlainPath, 0o600);
      let caughtVault: unknown;
      try {
        loadSecureGatewayEnvFile(feishuPlainPath, {
          forbidPlaintextFeishuCredentials: true,
        });
      } catch (err) {
        caughtVault = err;
      }
      expect(caughtVault).toBeInstanceOf(VaultBootstrapError);
      expect((caughtVault as VaultBootstrapError).code).toBe(
        "plaintext_feishu_credentials_forbidden",
      );
      expect((caughtVault as Error).message).not.toContain(fakeFeishuSecret);

      const discordPlainPath = join(dir, "discord-plain.env");
      const fakeDiscordToken = "test-secret-not-real-discord-file-0002";
      writeFileSync(
        discordPlainPath,
        `INTERNAL_SERVICE_TOKEN=${TEST_SERVICE_TOKEN}\nDALTON_DISCORD_BOT_TOKEN=${fakeDiscordToken}\n`,
        { mode: 0o600 },
      );
      chmodSync(discordPlainPath, 0o600);
      let caughtDeploy: unknown;
      try {
        loadSecureGatewayEnvFile(discordPlainPath, {
          forbidPlaintextChannelCredentials: true,
        });
      } catch (err) {
        caughtDeploy = err;
      }
      expect(caughtDeploy).toBeInstanceOf(VaultBootstrapError);
      expect((caughtDeploy as VaultBootstrapError).code).toBe(
        "plaintext_channel_credentials_forbidden",
      );
      expect((caughtDeploy as Error).message).not.toContain(fakeDiscordToken);
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it("loads legacy Feishu Vault credentials via fetchImpl and redacts secret values from logs", async () => {
    const fakeSecret = "test-secret-not-real-legacy-vault-0003";
    const logs: string[] = [];
    const sink: LoggerSink = {
      info: (line) => logs.push(line),
      warn: (line) => logs.push(line),
      error: (line) => logs.push(line),
    };
    const logger = createSubsystemLogger("test/vault-creds", { sink });

    const loaded = await loadFeishuCredentialsFromVault({
      backendUrl: "http://127.0.0.1:8000",
      serviceToken: TEST_SERVICE_TOKEN,
      logger,
      fetchImpl: async () =>
        new Response(
          JSON.stringify({
            credentials: {
              DALTON_FEISHU_APP_ID: "cli_legacy_vault_1",
              DALTON_FEISHU_APP_SECRET: fakeSecret,
            },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
    });

    expect(loaded).toEqual({
      appId: "cli_legacy_vault_1",
      appSecret: fakeSecret,
    });
    expect(logs.join("\n")).not.toContain(fakeSecret);
    expect(logs.join("\n")).not.toContain(TEST_SERVICE_TOKEN);

    await expect(
      loadFeishuCredentialsFromVault({
        backendUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => new Response("{}", { status: 401 }),
      }),
    ).rejects.toMatchObject({ code: "vault_auth_failed" });
  });

  it("retries startup Vault bootstrap with 2s/4s backoff when unreachable on attempts 1-2 and succeeds on attempt 3", async () => {
    vi.useFakeTimers();
    try {
      const fakeSecret = "test-secret-not-real-vault-backoff-0004";
      let calls = 0;
      const warns: string[] = [];
      const errors: string[] = [];
      const logger = createSubsystemLogger("test/vault-backoff", {
        sink: {
          info: () => {},
          warn: (line) => warns.push(line),
          error: (line) => errors.push(line),
        },
      });

      const runtimePromise = prepareGatewayRuntime({
        env: VAULT_ENV,
        fetchImpl: async () => {
          calls += 1;
          if (calls <= 2) {
            throw new Error("connect ECONNREFUSED 127.0.0.1:8000");
          }
          return new Response(
            JSON.stringify({
              credentials: {
                DALTON_FEISHU_APP_ID: "cli_retry_ok_1",
                DALTON_FEISHU_APP_SECRET: fakeSecret,
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        },
        logger,
      });

      await vi.advanceTimersByTimeAsync(1_999);
      expect(calls).toBe(1);

      await vi.advanceTimersByTimeAsync(1);
      expect(calls).toBe(2);

      await vi.advanceTimersByTimeAsync(3_999);
      expect(calls).toBe(2);

      await vi.advanceTimersByTimeAsync(1);
      const runtime = await runtimePromise;

      expect(calls).toBe(3);
      expect(runtime.adapters.has("feishu")).toBe(true);
      expect(warns).toHaveLength(2);
      expect(warns[0]).toContain("vault_unavailable");
      expect(errors).toHaveLength(0);
      expect(warns.join("\n")).not.toContain(fakeSecret);
    } finally {
      vi.useRealTimers();
    }
  });

  it("retries startup Vault bootstrap on vault_timeout and succeeds when backend responds", async () => {
    vi.useFakeTimers();
    try {
      const fakeSecret = "test-secret-not-real-vault-timeout-0005";
      let calls = 0;
      const warns: string[] = [];
      const logger = createSubsystemLogger("test/vault-timeout-retry", {
        sink: {
          info: () => {},
          warn: (line) => warns.push(line),
          error: () => {},
        },
      });

      const runtimePromise = prepareGatewayRuntime({
        env: VAULT_ENV,
        fetchImpl: async () => {
          calls += 1;
          if (calls === 1) {
            throw Object.assign(new Error("timed out"), { name: "TimeoutError" });
          }
          return new Response(
            JSON.stringify({
              credentials: {
                DALTON_FEISHU_APP_ID: "cli_timeout_retry_ok",
                DALTON_FEISHU_APP_SECRET: fakeSecret,
              },
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        },
        logger,
      });

      await vi.advanceTimersByTimeAsync(2_000);
      const runtime = await runtimePromise;

      expect(calls).toBe(2);
      expect(runtime.adapters.has("feishu")).toBe(true);
      expect(warns).toHaveLength(1);
      expect(warns[0]).toContain("vault_timeout");
    } finally {
      vi.useRealTimers();
    }
  });

  it("exhausts 2s/4s backoff (2 retries, 3 attempts total) when Vault remains unreachable, then logs and throws", async () => {
    vi.useFakeTimers();
    try {
      let calls = 0;
      const warns: string[] = [];
      const errors: string[] = [];
      const logger = createSubsystemLogger("test/vault-exhausted", {
        sink: {
          info: () => {},
          warn: (line) => warns.push(line),
          error: (line) => errors.push(line),
        },
      });

      const startupPromise = prepareGatewayRuntime({
        env: VAULT_ENV,
        fetchImpl: async () => {
          calls += 1;
          throw new Error("connect ECONNREFUSED 127.0.0.1:8000");
        },
        logger,
      });
      const rejection = expect(startupPromise).rejects.toSatisfy(
        (err: unknown) =>
          err instanceof VaultBootstrapError && err.code === "vault_unavailable",
      );

      await vi.advanceTimersByTimeAsync(1_999);
      expect(calls).toBe(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(calls).toBe(2);

      await vi.advanceTimersByTimeAsync(3_999);
      expect(calls).toBe(2);
      await vi.advanceTimersByTimeAsync(1);
      expect(calls).toBe(3);

      await rejection;
      expect(warns).toHaveLength(2);
      expect(errors).toHaveLength(1);
      expect(errors[0]).toContain("vault_unavailable");
    } finally {
      vi.useRealTimers();
    }
  });

  it("requests only once and exits without retrying on missing/half-pair/invalid/auth errors", async () => {
    for (const tc of [
      {
        label: "vault_credentials_missing",
        status: 503,
        body: JSON.stringify({
          code: "vault_credentials_missing",
          missing: ["DALTON_FEISHU_APP_ID", "DALTON_FEISHU_APP_SECRET"],
        }),
        expectedCode: "vault_credentials_missing",
        expectedMissing: ["DALTON_FEISHU_APP_ID", "DALTON_FEISHU_APP_SECRET"],
      },
      {
        label: "saved half-pair (saved_credentials_missing)",
        status: 503,
        body: JSON.stringify({
          code: "saved_credentials_missing",
          missing: ["DALTON_FEISHU_APP_SECRET"],
        }),
        expectedCode: "vault_credentials_missing",
        expectedMissing: ["DALTON_FEISHU_APP_SECRET"],
      },
      {
        label: "env half-pair (env_credentials_missing)",
        status: 503,
        body: JSON.stringify({
          code: "env_credentials_missing",
          missing: ["DALTON_FEISHU_APP_SECRET"],
        }),
        expectedCode: "vault_credentials_missing",
        expectedMissing: ["DALTON_FEISHU_APP_SECRET"],
      },
      {
        label: "200 response with only half credentials",
        status: 200,
        body: JSON.stringify({
          credentials: {
            DALTON_FEISHU_APP_ID: "cli_only_app_id",
            DALTON_FEISHU_APP_SECRET: "",
          },
        }),
        expectedCode: "vault_credentials_missing",
        expectedMissing: ["DALTON_FEISHU_APP_SECRET"],
      },
      {
        label: "env_credentials_invalid",
        status: 503,
        body: JSON.stringify({
          code: "env_credentials_invalid",
          missing: ["DALTON_FEISHU_APP_SECRET"],
        }),
        expectedCode: "vault_credentials_invalid",
        expectedMissing: ["DALTON_FEISHU_APP_SECRET"],
      },
      {
        label: "saved_credentials_invalid",
        status: 503,
        body: JSON.stringify({
          code: "saved_credentials_invalid",
          missing: ["DALTON_FEISHU_APP_SECRET"],
        }),
        expectedCode: "vault_credentials_invalid",
        expectedMissing: ["DALTON_FEISHU_APP_SECRET"],
      },
      {
        label: "vault_auth_failed",
        status: 401,
        body: "{}",
        expectedCode: "vault_auth_failed",
        expectedMissing: [],
      },
    ]) {
      let calls = 0;
      const warns: string[] = [];
      const errors: string[] = [];
      const logger = createSubsystemLogger(`test/vault-no-retry:${tc.label}`, {
        sink: {
          info: () => {},
          warn: (line) => warns.push(line),
          error: (line) => errors.push(line),
        },
      });

      await expect(
        prepareGatewayRuntime({
          env: VAULT_ENV,
          fetchImpl: async () => {
            calls += 1;
            return new Response(tc.body, {
              status: tc.status,
              headers: { "Content-Type": "application/json" },
            });
          },
          logger,
        }),
      ).rejects.toSatisfy(
        (err: unknown) =>
          err instanceof VaultBootstrapError &&
          err.code === tc.expectedCode &&
          JSON.stringify(err.missing) === JSON.stringify(tc.expectedMissing),
      );

      expect(calls).toBe(1);
      expect(warns).toHaveLength(0);
      expect(errors).toHaveLength(1);
    }
  });
});
