import { describe, expect, it } from "vitest";
import { HttpBackendClient } from "../src/backend-client.js";
import { TEST_SERVICE_TOKEN } from "./helpers.js";

function makeCauseError(code: string, message = "fetch failed"): TypeError {
  const cause = Object.assign(new Error(code), { code });
  return new TypeError(message, { cause });
}

function makeDirectCodeError(code: string): Error {
  return Object.assign(new Error(code), { code });
}

describe("HttpBackendClient backendFetch socket-reset retry", () => {
  it("retries gateway lease heartbeat POST once on UND_ERR_SOCKET (cause.code and direct code) and ECONNRESET", async () => {
    for (const errFactory of [
      () => makeCauseError("UND_ERR_SOCKET"),
      () => makeDirectCodeError("UND_ERR_SOCKET"),
      () => makeCauseError("ECONNRESET"),
      () => makeDirectCodeError("ECONNRESET"),
    ]) {
      let calls = 0;
      const client = new HttpBackendClient({
        baseUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => {
          calls += 1;
          if (calls === 1) {
            throw errFactory();
          }
          return new Response(
            JSON.stringify({
              ok: true,
              epoch: 3,
              expires_at: "2026-12-14T12:00:00Z",
            }),
            {
              status: 200,
              headers: { "Content-Type": "application/json" },
            },
          );
        },
      });

      const resp = await client.heartbeatGatewayLease({
        instance_id: "gw-test",
        epoch: 3,
        ttl_seconds: 45,
      });
      expect(resp).toEqual({
        ok: true,
        epoch: 3,
        expires_at: "2026-12-14T12:00:00Z",
      });
      expect(calls).toBe(2);
    }
  });

  it("retries explicitly marked requests at most once when the retry also fails with UND_ERR_SOCKET", async () => {
    let calls = 0;
    const client = new HttpBackendClient({
      baseUrl: "http://127.0.0.1:8000",
      serviceToken: TEST_SERVICE_TOKEN,
      fetchImpl: async () => {
        calls += 1;
        throw makeCauseError("UND_ERR_SOCKET");
      },
    });

    await expect(
      client.heartbeatGatewayLease({
        instance_id: "gw-test",
        epoch: 3,
        ttl_seconds: 45,
      }),
    ).rejects.toThrow("fetch failed");
    expect(calls).toBe(2);
  });

  it("retries Weixin accounts reconcile POST once on UND_ERR_SOCKET and ECONNRESET", async () => {
    for (const errFactory of [
      () => makeCauseError("UND_ERR_SOCKET"),
      () => makeCauseError("ECONNRESET"),
    ]) {
      let calls = 0;
      const client = new HttpBackendClient({
        baseUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => {
          calls += 1;
          if (calls === 1) {
            throw errFactory();
          }
          return new Response(
            JSON.stringify({
              enabled: true,
              allow_external: false,
              accounts_revision: 4,
              changed: true,
              max_concurrent_accounts: 5,
              accounts: [],
            }),
            {
              status: 200,
              headers: { "Content-Type": "application/json" },
            },
          );
        },
      });

      const resp = await client.reconcileWeixinAccounts(3);
      expect(resp.accounts_revision).toBe(4);
      expect(resp.changed).toBe(true);
      expect(calls).toBe(2);
    }
  });

  it("does not retry explicitly marked requests on ECONNREFUSED or TimeoutError", async () => {
    for (const err of [
      makeCauseError("ECONNREFUSED"),
      Object.assign(new Error("The operation was aborted due to timeout"), {
        name: "TimeoutError",
      }),
    ]) {
      let calls = 0;
      const client = new HttpBackendClient({
        baseUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => {
          calls += 1;
          throw err;
        },
      });

      await expect(
        client.heartbeatGatewayLease({
          instance_id: "gw-test",
          epoch: 3,
          ttl_seconds: 45,
        }),
      ).rejects.toBe(err);
      expect(calls).toBe(1);
    }
  });

  it("does not retry unflagged GET requests (such as recoverState or getThreadStatus) on UND_ERR_SOCKET or ECONNRESET", async () => {
    for (const err of [
      makeCauseError("UND_ERR_SOCKET"),
      makeCauseError("ECONNRESET"),
    ]) {
      let recoverCalls = 0;
      const recoverClient = new HttpBackendClient({
        baseUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => {
          recoverCalls += 1;
          throw err;
        },
      });

      await expect(recoverClient.recoverState({ mode: "startup" })).rejects.toBe(
        err,
      );
      expect(recoverCalls).toBe(1);

      let statusCalls = 0;
      const statusClient = new HttpBackendClient({
        baseUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => {
          statusCalls += 1;
          throw err;
        },
      });

      await expect(
        statusClient.getThreadStatus("user-1", "thread-1"),
      ).rejects.toBe(err);
      expect(statusCalls).toBe(1);
    }
  });

  it("does not retry unflagged POST requests on UND_ERR_SOCKET or ECONNRESET", async () => {
    for (const err of [
      makeCauseError("UND_ERR_SOCKET"),
      makeCauseError("ECONNRESET"),
    ]) {
      let calls = 0;
      const client = new HttpBackendClient({
        baseUrl: "http://127.0.0.1:8000",
        serviceToken: TEST_SERVICE_TOKEN,
        fetchImpl: async () => {
          calls += 1;
          throw err;
        },
      });

      await expect(
        client.createThreadMessages("user-1", {
          workspace_id: "ws-1",
          messages: [{ role: "user", content: "hello" }],
        }),
      ).rejects.toBe(err);
      expect(calls).toBe(1);
    }
  });
});
