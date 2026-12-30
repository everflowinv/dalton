import { afterEach, describe, expect, it, vi } from "vitest";
import type {
  I3SessionCommandRequest,
  I3SessionCommandResponse,
  I7InboundProgressRequest,
  SseEvent,
  ThreadMessageDispatchPayload,
} from "../src/backend-client.js";
import {
  DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
  DISCORD_COMMAND_OPTION_TYPE_STRING,
  DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND,
  DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND_AUTOCOMPLETE,
  mapDiscordNativeCommandToSlashCommand,
  parseDiscordInteractionCreate,
} from "../src/channels/discord/interactions.js";
import {
  CHIEF_OF_STAFF_DISPLAY_NAME,
  formatSlashCommandHelp,
  formatWorkspaceSwitchCommand,
  parseSlashCommand,
} from "../src/commands.js";
import {
  buildDiscordCreatePayload,
  buildDiscordManagedCommands,
  DALTON_NATIVE_COMMANDS,
  diffDiscordApplicationCommand,
  DISCORD_DM_ONLY_CONTEXTS,
} from "../src/native-commands/manifest.js";
import {
  buildSurfaceRules,
  type InboundChannelEvent,
  type NativeCommandInteractionEvent,
  type NativeCommandResponder,
  type NativeModalSubmitInteractionEvent,
} from "../src/types.js";
import {
  createTestHarness,
  HOME_WS_ID,
  makeCompletedTurnSseEvents,
  makeSseEvents,
  type TestHarness,
  USER_ID,
} from "./helpers.js";

const APP_ID = "123456789012345678";
const DISCORD_USER_ID = "dc_user_1001";
const FEISHU_USER_ID = "ou_user_1001";
const BOT_ID_1 = "11111111-aaaa-4bbb-8ccc-000000000001";
const BOT_ID_2 = "11111111-aaaa-4bbb-8ccc-000000000002";
const BOT_THREAD_1 = "22222222-aaaa-4bbb-8ccc-000000000001";
const BOT_THREAD_2 = "22222222-aaaa-4bbb-8ccc-000000000002";

function waitForActiveInboundTurns(harness: TestHarness): Promise<unknown> {
  const active = (
    harness.app.orchestrator as unknown as {
      activeInboundTurns: Set<Promise<void>>;
    }
  ).activeInboundTurns;
  return Promise.allSettled([...active]);
}

function makeResponder(
  ackOutcome: "acknowledged" | "failed" | "unknown" = "acknowledged",
): {
  responder: NativeCommandResponder;
  replies: Array<{ text: string; components?: Array<Record<string, unknown>> }>;
} {
  const replies: Array<{
    text: string;
    components?: Array<Record<string, unknown>>;
  }> = [];
  const now = Date.now();
  const responder: NativeCommandResponder = {
    ackResult: { outcome: ackOutcome },
    receivedAtMs: now,
    expiresAtMs: now + 15 * 60_000,
    isExpired: () => false,
    sendPrivateReply: vi.fn(async (text, options) => {
      replies.push({ text, components: options?.components });
      return { outcome: "sent" as const };
    }),
  };
  return { responder, replies };
}

describe("Slash commands & /help copy for /bot", () => {
  it("parses /bot, /bot @handle, /bot handle and rejects multi-token or empty @ arguments", () => {
    expect(parseSlashCommand("/bot", "dm", "feishu")).toEqual({
      kind: "session",
      cmd: "bot_list",
      canonicalCommand: "/bot",
    });
    expect(parseSlashCommand("/BOT", "dm", "discord")).toEqual({
      kind: "session",
      cmd: "bot_list",
      canonicalCommand: "/bot",
    });
    expect(parseSlashCommand("/bot @ops-bot", "dm", "feishu")).toEqual({
      kind: "session",
      cmd: "bot_switch",
      botHandle: "ops-bot",
      canonicalCommand: "/bot @ops-bot",
    });
    expect(parseSlashCommand("/bot ops-bot", "dm", "discord")).toEqual({
      kind: "session",
      cmd: "bot_switch",
      botHandle: "ops-bot",
      canonicalCommand: "/bot @ops-bot",
    });
    expect(parseSlashCommand("/bot @", "dm", "feishu")).toMatchObject({
      kind: "invalid",
      reason: "unexpected_arguments",
    });
    expect(parseSlashCommand("/bot foo bar", "dm", "feishu")).toMatchObject({
      kind: "invalid",
      reason: "unexpected_arguments",
    });
    expect(formatWorkspaceSwitchCommand("bot")).toBe("/workspace bot");
  });

  it("omits hardcoded Chinese product title from /help, uses default name constant, and documents /bot", () => {
    const help = formatSlashCommandHelp();
    expect(help).not.toContain("研究总监");
    expect(help).toContain(CHIEF_OF_STAFF_DISPLAY_NAME);
    expect(help).toContain("/bot");
    expect(help).toContain("/bot @短名");
  });

  it("declares bot in DALTON_NATIVE_COMMANDS with optional string option, autocomplete=false, and DM-only Discord scope", () => {
    const botSpec = DALTON_NATIVE_COMMANDS.find((c) => c.name === "bot");
    expect(botSpec).toBeDefined();
    expect(botSpec!.description).not.toContain("研究总监");
    expect(botSpec!.options).toEqual([
      {
        name: "bot",
        description: expect.any(String),
        type: "string",
        required: false,
        autocomplete: false,
      },
    ]);
    expect(botSpec!.discordContexts).toEqual(DISCORD_DM_ONLY_CONTEXTS);

    const globalPayload = buildDiscordCreatePayload(botSpec!, { kind: "global" });
    expect(globalPayload.contexts).toEqual([1]);

    const diffFromGuildAndDm = diffDiscordApplicationCommand(
      {
        id: "cmd_bot_remote",
        type: 1,
        name: "bot",
        description: botSpec!.description,
        integration_types: [0],
        contexts: [0, 1],
        options: [
          {
            name: "bot",
            description: botSpec!.options[0]!.description,
            type: 3,
            required: false,
            autocomplete: false,
          },
        ],
      },
      botSpec!,
      { kind: "global" },
    );
    expect(diffFromGuildAndDm.needsUpdate).toBe(true);
    expect(diffFromGuildAndDm.changedFields).toEqual(["contexts"]);
    expect(diffFromGuildAndDm.patchBody).toEqual({ contexts: [1] });

    const globalManaged = buildDiscordManagedCommands("Dalton", { kind: "global" });
    expect(globalManaged.some((c) => c.name === "bot")).toBe(true);

    const guildManaged = buildDiscordManagedCommands("Dalton", {
      kind: "guild",
      guildId: "987654321098765432",
    });
    expect(guildManaged.some((c) => c.name === "bot")).toBe(false);
    expect(guildManaged.map((c) => c.name)).toEqual([
      "main",
      "workspace",
      "new",
      "stop",
      "转入 Dalton 研判",
    ]);
  });
});

describe("Discord native interaction payloads for /bot", () => {
  const harnesses: TestHarness[] = [];
  afterEach(async () => {
    while (harnesses.length > 0) {
      await harnesses.pop()!.cleanup();
    }
  });

  it("parses raw Discord DM /bot (no args) and /bot @handle payloads and delivers ephemeral list & switch replies via orchestrator", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    const sessionCalls: I3SessionCommandRequest[] = [];
    vi.mocked(harness.backend.sessionCommand).mockImplementation(
      async (req: I3SessionCommandRequest): Promise<I3SessionCommandResponse> => {
        sessionCalls.push(req);
        if (req.cmd === "bot_list") {
          return {
            ok: true,
            linked: true,
            allowed: true,
            dalton_user_id: USER_ID,
            bots_enabled: true,
            bots: [
              {
                bot_id: BOT_ID_1,
                name: "Ops Assistant",
                handle: "ops",
                thread_id: BOT_THREAD_1,
                workspace_id: HOME_WS_ID,
                reply_style: "messages",
              },
              {
                bot_id: BOT_ID_2,
                name: "Macro Brief",
                handle: "macro",
                thread_id: BOT_THREAD_2,
                workspace_id: HOME_WS_ID,
                reply_style: "one_answer",
              },
            ],
            current_target_type: "home",
            current_bot: null,
            override_bot_id: null,
            default_target_name: CHIEF_OF_STAFF_DISPLAY_NAME,
            is_home: true,
            home_workspace_id: HOME_WS_ID,
            generation: 1,
          };
        }
        if (req.cmd === "bot_switch") {
          return {
            ok: true,
            linked: true,
            allowed: true,
            dalton_user_id: USER_ID,
            bot_id: BOT_ID_1,
            bot_name: "Ops Assistant",
            bot_handle: "ops",
            bot_reply_style: "messages",
            override_bot_id: BOT_ID_1,
            override_workspace_id: null,
            workspace_id: HOME_WS_ID,
            workspace_name: CHIEF_OF_STAFF_DISPLAY_NAME,
            home_workspace_id: HOME_WS_ID,
            is_home: false,
            thread_id: BOT_THREAD_1,
            external_thread_id: null,
            generation: 2,
            switched: true,
          };
        }
        return { ok: true, dalton_user_id: USER_ID };
      },
    );

    // 1. Raw Discord INTERACTION_CREATE payload for empty-arg `/bot` in DM
    const rawListPayload = {
      id: "inter-bot-list-1",
      application_id: APP_ID,
      type: DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND,
      token: "tok-list-1",
      channel_id: "dm-chan-1",
      channel: { id: "dm-chan-1", type: 1 },
      user: { id: DISCORD_USER_ID, username: "alice" },
      data: {
        id: "cmd_bot_1",
        name: "bot",
        type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
        options: [],
      },
    };
    const parsedList = await parseDiscordInteractionCreate(rawListPayload, {
      verifiedApplicationId: APP_ID,
    });
    expect(parsedList.ok).toBe(true);
    if (!parsedList.ok || parsedList.interaction.kind !== "command") {
      throw new Error("Expected parsed Discord command interaction");
    }
    expect(parsedList.interaction.commandName).toBe("bot");
    expect(parsedList.interaction.parsedCommand).toEqual({
      kind: "session",
      cmd: "bot_list",
      canonicalCommand: "/bot",
    });

    const listResp = makeResponder();
    const listEvent: NativeCommandInteractionEvent = {
      kind: "command",
      platform: "discord",
      interactionId: parsedList.interaction.interactionId,
      requestKey: parsedList.interaction.requestKey,
      applicationId: parsedList.interaction.applicationId,
      commandName: parsedList.interaction.commandName,
      cmd: parsedList.interaction.parsedCommand.cmd,
      targetKind: parsedList.interaction.parsedCommand.targetKind,
      workspaceId: parsedList.interaction.parsedCommand.workspaceId,
      workspaceQuery: parsedList.interaction.parsedCommand.workspaceQuery,
      botHandle: parsedList.interaction.parsedCommand.botHandle,
      platformUserId: parsedList.interaction.platformUserId,
      platformUsername: parsedList.interaction.platformUsername,
      chatType: parsedList.interaction.chatType,
      chatAddress: parsedList.interaction.chatAddress,
      chatId: parsedList.interaction.chatId,
      chatName: parsedList.interaction.chatName,
      threadScopeKey: parsedList.interaction.threadScopeKey,
      rawPayload: parsedList.interaction.sanitizedRawPayload,
      responder: listResp.responder,
    };
    await harness.app.orchestrator.handleNativeInteraction(listEvent);

    expect(sessionCalls[0]).toMatchObject({
      cmd: "bot_list",
      platform: "discord",
      chat_type: "dm",
      message_id: "inter-bot-list-1",
      scope_key: `dm:${DISCORD_USER_ID}`,
    });
    expect(listResp.replies).toHaveLength(1);
    expect(listResp.replies[0]!.text).toContain("Ops Assistant");
    expect(listResp.replies[0]!.text).toContain("@ops");
    expect(listResp.replies[0]!.text).toContain("Macro Brief");
    expect(listResp.replies[0]!.text).toContain("@macro");
    expect(listResp.replies[0]!.text).toContain(CHIEF_OF_STAFF_DISPLAY_NAME);
    expect(listResp.replies[0]!.text).not.toContain("研究总监");

    // 2. Raw Discord INTERACTION_CREATE payload for `/bot @ops` in DM
    const rawSwitchPayload = {
      id: "inter-bot-switch-1",
      application_id: APP_ID,
      type: DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND,
      token: "tok-switch-1",
      channel_id: "dm-chan-1",
      channel: { id: "dm-chan-1", type: 1 },
      user: { id: DISCORD_USER_ID, username: "alice" },
      data: {
        id: "cmd_bot_1",
        name: "bot",
        type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
        options: [
          {
            name: "bot",
            type: DISCORD_COMMAND_OPTION_TYPE_STRING,
            value: "@ops",
          },
        ],
      },
    };
    const parsedSwitch = await parseDiscordInteractionCreate(rawSwitchPayload, {
      verifiedApplicationId: APP_ID,
    });
    expect(parsedSwitch.ok).toBe(true);
    if (!parsedSwitch.ok || parsedSwitch.interaction.kind !== "command") {
      throw new Error("Expected parsed Discord command interaction");
    }
    expect(parsedSwitch.interaction.parsedCommand).toEqual({
      kind: "session",
      cmd: "bot_switch",
      botHandle: "ops",
      canonicalCommand: "/bot @ops",
    });

    const switchResp = makeResponder();
    await harness.app.orchestrator.handleNativeInteraction({
      kind: "command",
      platform: "discord",
      interactionId: parsedSwitch.interaction.interactionId,
      requestKey: parsedSwitch.interaction.requestKey,
      applicationId: parsedSwitch.interaction.applicationId,
      commandName: parsedSwitch.interaction.commandName,
      cmd: parsedSwitch.interaction.parsedCommand.cmd,
      targetKind: parsedSwitch.interaction.parsedCommand.targetKind,
      workspaceId: parsedSwitch.interaction.parsedCommand.workspaceId,
      workspaceQuery: parsedSwitch.interaction.parsedCommand.workspaceQuery,
      botHandle: parsedSwitch.interaction.parsedCommand.botHandle,
      platformUserId: parsedSwitch.interaction.platformUserId,
      platformUsername: parsedSwitch.interaction.platformUsername,
      chatType: parsedSwitch.interaction.chatType,
      chatAddress: parsedSwitch.interaction.chatAddress,
      chatId: parsedSwitch.interaction.chatId,
      chatName: parsedSwitch.interaction.chatName,
      threadScopeKey: parsedSwitch.interaction.threadScopeKey,
      rawPayload: parsedSwitch.interaction.sanitizedRawPayload,
      responder: switchResp.responder,
    });

    expect(sessionCalls[1]).toMatchObject({
      cmd: "bot_switch",
      platform: "discord",
      chat_type: "dm",
      message_id: "inter-bot-switch-1",
      bot_handle: "ops",
    });
    expect(switchResp.replies).toHaveLength(1);
    expect(switchResp.replies[0]!.text).toContain("Ops Assistant");
    expect(switchResp.replies[0]!.text).toContain("@ops");
    expect(switchResp.replies[0]!.text).toContain(CHIEF_OF_STAFF_DISPLAY_NAME);
    expect(switchResp.replies[0]!.text).not.toContain("研究总监");
  });

  it("rejects Discord autocomplete, extra options, wrong option name, and non-string option on /bot", async () => {
    const base = {
      id: "inter-bad-1",
      application_id: APP_ID,
      token: "tok-bad",
      channel_id: "dm-chan-1",
      channel: { id: "dm-chan-1", type: 1 },
      user: { id: DISCORD_USER_ID, username: "alice" },
    };

    const autoRes = await parseDiscordInteractionCreate(
      {
        ...base,
        type: DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND_AUTOCOMPLETE,
        data: {
          name: "bot",
          type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
          options: [
            {
              name: "bot",
              type: DISCORD_COMMAND_OPTION_TYPE_STRING,
              value: "op",
              focused: true,
            },
          ],
        },
      },
      { verifiedApplicationId: APP_ID },
    );
    expect(autoRes).toMatchObject({ ok: false, reason: "invalid_command_options" });

    const twoOpts = await parseDiscordInteractionCreate(
      {
        ...base,
        type: DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND,
        data: {
          name: "bot",
          type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
          options: [
            { name: "bot", type: DISCORD_COMMAND_OPTION_TYPE_STRING, value: "ops" },
            { name: "extra", type: DISCORD_COMMAND_OPTION_TYPE_STRING, value: "x" },
          ],
        },
      },
      { verifiedApplicationId: APP_ID },
    );
    expect(twoOpts).toMatchObject({ ok: false, reason: "invalid_command_options" });

    const wrongName = await parseDiscordInteractionCreate(
      {
        ...base,
        type: DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND,
        data: {
          name: "bot",
          type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
          options: [
            { name: "workspace", type: DISCORD_COMMAND_OPTION_TYPE_STRING, value: "ops" },
          ],
        },
      },
      { verifiedApplicationId: APP_ID },
    );
    expect(wrongName).toMatchObject({ ok: false, reason: "invalid_command_options" });

    expect(mapDiscordNativeCommandToSlashCommand("bot", "ops\nnext")).toBeNull();

    // Preserves `/workspace` focused option requirement on autocomplete
    const unfocusedWsAuto = await parseDiscordInteractionCreate(
      {
        ...base,
        type: DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND_AUTOCOMPLETE,
        data: {
          name: "workspace",
          type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
          options: [
            {
              name: "workspace",
              type: DISCORD_COMMAND_OPTION_TYPE_STRING,
              value: "alpha",
              focused: false,
            },
          ],
        },
      },
      { verifiedApplicationId: APP_ID },
    );
    expect(unfocusedWsAuto).toMatchObject({
      ok: false,
      reason: "invalid_command_options",
    });

    const focusedWsAuto = await parseDiscordInteractionCreate(
      {
        ...base,
        type: DISCORD_INTERACTION_TYPE_APPLICATION_COMMAND_AUTOCOMPLETE,
        data: {
          name: "workspace",
          type: DISCORD_APPLICATION_COMMAND_TYPE_CHAT_INPUT,
          options: [
            {
              name: "workspace",
              type: DISCORD_COMMAND_OPTION_TYPE_STRING,
              value: "alpha",
              focused: true,
            },
          ],
        },
      },
      { verifiedApplicationId: APP_ID },
    );
    expect(focusedWsAuto).toMatchObject({
      ok: true,
      interaction: {
        kind: "autocomplete",
        commandName: "workspace",
        focusedOptionName: "workspace",
        query: "alpha",
      },
    });
  });
});

describe("Group chat rejection, WeChat DM, and /main reset", () => {
  const harnesses: TestHarness[] = [];
  afterEach(async () => {
    while (harnesses.length > 0) {
      await harnesses.pop()!.cleanup();
    }
  });

  it("rejects /bot in a Feishu group and a Discord native guild command without calling I-3", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    // 1. Feishu group `/bot`
    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "group",
      chatAddress: "feishu:oc_grp_1",
      chatId: "oc_grp_1",
      threadScopeKey: "chat:oc_grp_1",
      messageId: "om_grp_bot_1",
      text: "/bot",
      isGroupTrigger: true,
    });
    expect(harness.backend.sessionCommand).not.toHaveBeenCalled();
    expect(harness.feishuAdapter.sentTexts.at(-1)?.text).toContain("direct messages");

    // 2. Discord guild native `/bot`
    const guildResp = makeResponder();
    await harness.app.orchestrator.handleNativeInteraction({
      kind: "command",
      platform: "discord",
      interactionId: "inter-guild-bot-1",
      requestKey: "rk-guild-bot-1",
      applicationId: APP_ID,
      commandName: "bot",
      cmd: "bot_list",
      platformUserId: DISCORD_USER_ID,
      chatType: "group",
      chatAddress: "discord:guild1/chan1",
      chatId: "guild1/chan1",
      threadScopeKey: "chat:guild1/chan1",
      rawPayload: { native_interaction: true },
      responder: guildResp.responder,
    });
    expect(harness.backend.sessionCommand).not.toHaveBeenCalled();
    expect(guildResp.replies).toHaveLength(1);
    expect(guildResp.replies[0]!.text).toContain("direct messages");
  });

  it("passes /bot from a WeChat DM to I-3", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);
    await harness.app.orchestrator.handleInboundEvent({
      platform: "weixin",
      platformUserId: "wx_user_1",
      chatType: "dm",
      chatAddress: "weixin:@me",
      chatId: "wx_user_1",
      threadScopeKey: "dm:wx_user_1",
      messageId: "wx_bot_1",
      text: "/bot @ops",
      weixinAccountId: "wx_acc_1",
      weixinContextToken: "wx_ctx_tok_1",
    });
    expect(harness.backend.sessionCommand).toHaveBeenCalledWith(
      expect.objectContaining({
        cmd: "bot_switch",
        platform: "weixin",
        bot_handle: "ops",
        weixin_account_id: "wx_acc_1",
      }),
    );
  });

  it("resets session back to Home via /main and uses default name constant", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    vi.mocked(harness.backend.sessionCommand).mockResolvedValueOnce({
      ok: true,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      workspace_id: HOME_WS_ID,
      workspace_name: CHIEF_OF_STAFF_DISPLAY_NAME,
      is_home: true,
      override_workspace_id: null,
      override_bot_id: null,
      home_workspace_id: HOME_WS_ID,
      generation: 4,
      switched: true,
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_main_reset_1",
      text: "/main",
    });

    expect(harness.backend.sessionCommand).toHaveBeenCalledWith(
      expect.objectContaining({
        cmd: "workspace_switch",
        target_kind: "home",
        platform: "feishu",
        message_id: "om_main_reset_1",
      }),
    );
    const reply = harness.feishuAdapter.sentTexts.at(-1)?.text ?? "";
    expect(reply).toContain(CHIEF_OF_STAFF_DISPLAY_NAME);
    expect(reply).not.toContain("研究总监");
  });

  it("handles Feishu DM /bot empty list, bots_disabled, bot_not_found, and /new bot_continuous_conversation without hardcoded Chinese product title", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    vi.mocked(harness.backend.sessionCommand)
      .mockResolvedValueOnce({
        ok: true,
        linked: true,
        allowed: true,
        dalton_user_id: USER_ID,
        bots_enabled: false,
        bots: [],
        current_target_type: "home",
        current_bot: null,
        default_target_name: CHIEF_OF_STAFF_DISPLAY_NAME,
        is_home: true,
        home_workspace_id: HOME_WS_ID,
        generation: 1,
      })
      .mockResolvedValueOnce({
        ok: false,
        linked: true,
        allowed: false,
        dalton_user_id: USER_ID,
        deny_reason: "bot_not_found",
        bot_handle: "missing",
      })
      .mockResolvedValueOnce({
        ok: false,
        linked: true,
        allowed: false,
        dalton_user_id: USER_ID,
        deny_reason: "bot_continuous_conversation",
        bot_handle: "ops",
        message: `You are currently in the continuous conversation with @ops. To start a new thread, use /main (${CHIEF_OF_STAFF_DISPLAY_NAME}) or /workspace <name>.`,
      });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_fs_bot_disabled",
      text: "/bot",
    });
    const disabledReply = harness.feishuAdapter.sentTexts.at(-1)?.text ?? "";
    expect(disabledReply).toContain("Bots → +");
    expect(disabledReply).toContain(CHIEF_OF_STAFF_DISPLAY_NAME);
    expect(disabledReply).not.toContain("研究总监");

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_fs_bot_missing",
      text: "/bot @missing",
    });
    const notFoundReply = harness.feishuAdapter.sentTexts.at(-1)?.text ?? "";
    expect(notFoundReply).toContain("@missing");
    expect(notFoundReply).not.toContain("研究总监");

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_fs_new_in_bot",
      text: "/new",
    });
    const newReply = harness.feishuAdapter.sentTexts.at(-1)?.text ?? "";
    expect(newReply).toContain("@ops");
    expect(newReply).toContain(CHIEF_OF_STAFF_DISPLAY_NAME);
    expect(newReply).not.toContain("研究总监");
  });
});

describe("Cross-DM active watch handover with differing generations", () => {
  const harnesses: TestHarness[] = [];
  afterEach(async () => {
    while (harnesses.length > 0) {
      await harnesses.pop()!.cleanup();
    }
  });

  it("hands over active watch platform/targetAddress/scopeKey/generation so the later DM (even with smaller generation) receives subsequent report-backs", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    // Keep watchThread stream open across both DM turns, then emit a background report-back
    let emitReportBack!: (ev: SseEvent) => void;
    let closeWatch!: () => void;
    const watchQueue: SseEvent[] = [];
    let watchWaiter: (() => void) | null = null;
    let watchClosed = false;

    emitReportBack = (ev: SseEvent) => {
      watchQueue.push(ev);
      watchWaiter?.();
      watchWaiter = null;
    };
    closeWatch = () => {
      watchClosed = true;
      watchWaiter?.();
      watchWaiter = null;
    };

    vi.mocked(harness.backend.watchThread).mockImplementation(async () => ({
      isSse: true,
      status: 200,
      events: (async function* (): AsyncGenerator<SseEvent, void, unknown> {
        while (!watchClosed || watchQueue.length > 0) {
          if (watchQueue.length > 0) {
            yield watchQueue.shift()!;
            continue;
          }
          await new Promise<void>((resolve) => {
            watchWaiter = resolve;
          });
        }
      })(),
    }));

    // Keep watch alive after each turn (armed wakeup)
    vi.mocked(harness.backend.getThreadWakeups).mockResolvedValue([
      { wakeup_id: "wk_1", state: "armed" },
    ]);

    // Turn 1: Feishu DM (generation = 7) talks to BOT_THREAD_1
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      existing_status: null,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: "rk-fs-1",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "one_answer",
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 7,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {},
      pending_interrupt: null,
    });
    vi.mocked(harness.backend.appendThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeCompletedTurnSseEvents({
        threadId: BOT_THREAD_1,
        runId: "run-fs-1",
        content: "Feishu reply 1",
        turnIndex: 1,
      }),
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_bot_turn_1",
      text: "Kick off analysis",
    });
    await waitForActiveInboundTurns(harness);

    const handleAfterFeishu = harness.app.orchestrator.activeWatches.get(BOT_THREAD_1);
    expect(handleAfterFeishu).toBeDefined();
    expect(handleAfterFeishu!.platform).toBe("feishu");
    expect(handleAfterFeishu!.targetAddress).toBe("feishu:@me");
    expect(handleAfterFeishu!.scopeKey).toBe(`dm:${FEISHU_USER_ID}`);
    expect(handleAfterFeishu!.generation).toBe(7);

    // Turn 2: Discord DM (generation = 2, SMALLER than Feishu's 7!) speaks to the same BOT_THREAD_1
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      existing_status: null,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: "rk-dc-2",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "one_answer",
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 2,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {},
      pending_interrupt: null,
    });
    vi.mocked(harness.backend.appendThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeCompletedTurnSseEvents({
        threadId: BOT_THREAD_1,
        runId: "run-dc-2",
        content: "Discord reply 2",
        turnIndex: 2,
      }),
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "discord",
      platformUserId: DISCORD_USER_ID,
      chatType: "dm",
      chatAddress: "discord:@me",
      chatId: "@me",
      threadScopeKey: `dm:${DISCORD_USER_ID}`,
      messageId: "dc_bot_turn_2",
      text: "Follow up from Discord",
    });
    await waitForActiveInboundTurns(harness);

    // Active watch handle MUST have handed over all 4 routing fields to Discord DM
    const handleAfterDiscord = harness.app.orchestrator.activeWatches.get(BOT_THREAD_1);
    expect(handleAfterDiscord).toBe(handleAfterFeishu);
    expect(handleAfterDiscord!.platform).toBe("discord");
    expect(handleAfterDiscord!.targetAddress).toBe("discord:@me");
    expect(handleAfterDiscord!.scopeKey).toBe(`dm:${DISCORD_USER_ID}`);
    expect(handleAfterDiscord!.generation).toBe(2);

    // Subsequent background report-back arrives on the live watch
    const feishuBeforeReport = harness.feishuAdapter.sentTexts.length;
    const discordBeforeReport = harness.discordAdapter.sentTexts.length;

    vi.mocked(harness.backend.streamThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeCompletedTurnSseEvents({
        threadId: BOT_THREAD_1,
        runId: "run-report-back-3",
        content: "Background report-back delivered to latest DM.",
        turnIndex: 3,
      }),
    });

    emitReportBack({
      event: "workflow_started",
      data: JSON.stringify({
        thread_id: BOT_THREAD_1,
        run_id: "run-report-back-3",
        status: "running",
        turn_index: 3,
      }),
    });

    await vi.waitFor(() => {
      expect(harness.discordAdapter.sentTexts.length).toBeGreaterThan(discordBeforeReport);
    });

    expect(
      harness.discordAdapter.sentTexts
        .slice(discordBeforeReport)
        .some((m) => m.text.includes("Background report-back delivered to latest DM.")),
    ).toBe(true);
    expect(harness.feishuAdapter.sentTexts.length).toBe(feishuBeforeReport);

    closeWatch();
  });

  it("hands over active watch immediately on I-1 Bot resolution even when the second DM only steers (steering_accepted without metadata/turn_start)", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    const watchQueue: SseEvent[] = [];
    let watchWaiter: (() => void) | null = null;
    let watchClosed = false;
    const emitWatchEvent = (ev: SseEvent) => {
      watchQueue.push(ev);
      watchWaiter?.();
      watchWaiter = null;
    };
    const closeWatch = () => {
      watchClosed = true;
      watchWaiter?.();
      watchWaiter = null;
    };

    vi.mocked(harness.backend.watchThread).mockImplementation(async () => ({
      isSse: true,
      status: 200,
      events: (async function* (): AsyncGenerator<SseEvent, void, unknown> {
        while (!watchClosed || watchQueue.length > 0) {
          if (watchQueue.length > 0) {
            yield watchQueue.shift()!;
            continue;
          }
          await new Promise<void>((resolve) => {
            watchWaiter = resolve;
          });
        }
      })(),
    }));
    vi.mocked(harness.backend.getThreadWakeups).mockResolvedValue([
      { wakeup_id: "wk_steer_1", state: "armed" },
    ]);

    // Turn 1: Feishu DM (gen = 6) creates active watch on BOT_THREAD_1
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      existing_status: null,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: "rk-fs-steer-1",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "one_answer",
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 6,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {},
      pending_interrupt: null,
    });
    vi.mocked(harness.backend.appendThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeCompletedTurnSseEvents({
        threadId: BOT_THREAD_1,
        runId: "run-fs-steer-1",
        content: "Initial Feishu reply",
        turnIndex: 1,
      }),
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_steer_handover_1",
      text: "Start research",
    });
    await waitForActiveInboundTurns(harness);

    const watchHandle = harness.app.orchestrator.activeWatches.get(BOT_THREAD_1);
    expect(watchHandle).toBeDefined();
    expect(watchHandle!.platform).toBe("feishu");
    expect(watchHandle!.generation).toBe(6);

    // Turn 2: Discord DM (gen = 1, smaller) hits busy Bot thread and ONLY receives `steering_accepted`
    // (real admission_gate.py:422 shape, no `metadata` / `turn_start`!).
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      existing_status: null,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: "rk-dc-steer-2",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "one_answer",
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 1,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {},
      pending_interrupt: null,
    });
    vi.mocked(harness.backend.appendThreadMessages)
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "error",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              error:
                "The turn is still running. Wait a moment, then retry — or use /reconnect to continue streaming, or /cancel to stop it.",
              type: "workflow_error",
              error_type: "admission_conflict",
              error_class: "HTTPException",
              code: "running",
            }),
          },
        ]),
      })
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "steering_accepted",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              content: [{ type: "text", text: "Add segment breakdown too" }],
              position: 1,
            }),
          },
        ]),
      });
    vi.mocked(harness.backend.reconcileSteer).mockResolvedValueOnce({
      ok: true,
      reconcile_status: "consumed",
      outcome: "delivered",
      run_status: "completed",
      inbound_status: "steered",
      resubmitted_request_key: null,
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "discord",
      platformUserId: DISCORD_USER_ID,
      chatType: "dm",
      chatAddress: "discord:@me",
      chatId: "@me",
      threadScopeKey: `dm:${DISCORD_USER_ID}`,
      messageId: "dc_steer_handover_2",
      text: "Add segment breakdown too",
    });
    await waitForActiveInboundTurns(harness);

    // Even with ONLY `steering_accepted`, the active watch MUST already point to Discord DM
    expect(watchHandle!.platform).toBe("discord");
    expect(watchHandle!.targetAddress).toBe("discord:@me");
    expect(watchHandle!.scopeKey).toBe(`dm:${DISCORD_USER_ID}`);
    expect(watchHandle!.generation).toBe(1);

    const feishuCountBefore = harness.feishuAdapter.sentTexts.length;
    const discordCountBefore = harness.discordAdapter.sentTexts.length;

    vi.mocked(harness.backend.streamThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeCompletedTurnSseEvents({
        threadId: BOT_THREAD_1,
        runId: "run-report-after-steer",
        content: "Report-back after steer routed to Discord DM.",
        turnIndex: 2,
      }),
    });

    emitWatchEvent({
      event: "workflow_started",
      data: JSON.stringify({
        thread_id: BOT_THREAD_1,
        run_id: "run-report-after-steer",
        status: "running",
        turn_index: 2,
      }),
    });

    await vi.waitFor(() => {
      expect(harness.discordAdapter.sentTexts.length).toBeGreaterThan(
        discordCountBefore,
      );
    });
    expect(
      harness.discordAdapter.sentTexts
        .slice(discordCountBefore)
        .some((m) =>
          m.text.includes("Report-back after steer routed to Discord DM."),
        ),
    ).toBe(true);
    expect(harness.feishuAdapter.sentTexts.length).toBe(feishuCountBefore);

    closeWatch();
  });

  it("does not revert active watch back to Feishu when an earlier pending Feishu message is replayed after Discord took over", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    const watchQueue: SseEvent[] = [];
    let watchWaiter: (() => void) | null = null;
    let watchClosed = false;
    const emitWatchEvent = (ev: SseEvent) => {
      watchQueue.push(ev);
      watchWaiter?.();
      watchWaiter = null;
    };
    const closeWatch = () => {
      watchClosed = true;
      watchWaiter?.();
      watchWaiter = null;
    };

    vi.mocked(harness.backend.watchThread).mockImplementation(async () => ({
      isSse: true,
      status: 200,
      events: (async function* (): AsyncGenerator<SseEvent, void, unknown> {
        while (!watchClosed || watchQueue.length > 0) {
          if (watchQueue.length > 0) {
            yield watchQueue.shift()!;
            continue;
          }
          await new Promise<void>((resolve) => {
            watchWaiter = resolve;
          });
        }
      })(),
    }));
    vi.mocked(harness.backend.getThreadWakeups).mockResolvedValue([
      { wakeup_id: "wk_replay_1", state: "armed" },
    ]);

    // 1. Feishu DM (gen = 5) starts watching BOT_THREAD_1
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      existing_status: null,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: "rk-fs-orig-1",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "one_answer",
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 5,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {},
      pending_interrupt: null,
    });
    vi.mocked(harness.backend.appendThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeCompletedTurnSseEvents({
        threadId: BOT_THREAD_1,
        runId: "run-fs-orig-1",
        content: "Feishu initial answer",
        turnIndex: 1,
      }),
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_fs_orig_1",
      text: "Initial question",
    });
    await waitForActiveInboundTurns(harness);

    // 2. Discord DM (gen = 2) takes over BOT_THREAD_1 (newly registered I-1 row, steers into busy bot)
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      existing_status: null,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: "rk-dc-takeover-2",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "one_answer",
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 2,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {},
      pending_interrupt: null,
    });
    vi.mocked(harness.backend.appendThreadMessages)
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "error",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              error:
                "The turn is still running. Wait a moment, then retry — or use /reconnect to continue streaming, or /cancel to stop it.",
              type: "workflow_error",
              error_type: "admission_conflict",
              error_class: "HTTPException",
              code: "running",
            }),
          },
        ]),
      })
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "steering_accepted",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              content: [{ type: "text", text: "Discord takeover steer" }],
              position: 1,
            }),
          },
        ]),
      });
    vi.mocked(harness.backend.reconcileSteer).mockResolvedValueOnce({
      ok: true,
      reconcile_status: "consumed",
      outcome: "delivered",
      run_status: "in_progress",
      inbound_status: "steered",
      resubmitted_request_key: null,
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "discord",
      platformUserId: DISCORD_USER_ID,
      chatType: "dm",
      chatAddress: "discord:@me",
      chatId: "@me",
      threadScopeKey: `dm:${DISCORD_USER_ID}`,
      messageId: "dc_takeover_2",
      text: "Discord takeover steer",
    });
    await waitForActiveInboundTurns(harness);

    const watchHandle = harness.app.orchestrator.activeWatches.get(BOT_THREAD_1);
    expect(watchHandle).toBeDefined();
    expect(watchHandle!.platform).toBe("discord");
    expect(watchHandle!.targetAddress).toBe("discord:@me");
    expect(watchHandle!.scopeKey).toBe(`dm:${DISCORD_USER_ID}`);
    expect(watchHandle!.generation).toBe(2);

    // 3. Feishu redelivers an earlier pending message (`existing_status: "pending"` from I-1 replay).
    // Backend keeps DB watch on Discord; gateway MUST NOT revert the in-memory watch back to Feishu!
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      existing_status: "pending",
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: "rk-fs-pending-old",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "one_answer",
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 5,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {},
      pending_interrupt: null,
    });
    vi.mocked(harness.backend.appendThreadMessages)
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "error",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              error:
                "The turn is still running. Wait a moment, then retry — or use /reconnect to continue streaming, or /cancel to stop it.",
              type: "workflow_error",
              error_type: "admission_conflict",
              error_class: "HTTPException",
              code: "running",
            }),
          },
        ]),
      })
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "steering_accepted",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              content: [{ type: "text", text: "Replayed pending Feishu message" }],
              position: 2,
            }),
          },
        ]),
      });
    vi.mocked(harness.backend.reconcileSteer).mockResolvedValueOnce({
      ok: true,
      reconcile_status: "consumed",
      outcome: "delivered",
      run_status: "in_progress",
      inbound_status: "steered",
      resubmitted_request_key: null,
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_fs_pending_old",
      text: "Replayed pending Feishu message",
    });
    await waitForActiveInboundTurns(harness);

    // Watch handle MUST still point to Discord DM!
    expect(watchHandle!.platform).toBe("discord");
    expect(watchHandle!.targetAddress).toBe("discord:@me");
    expect(watchHandle!.scopeKey).toBe(`dm:${DISCORD_USER_ID}`);
    expect(watchHandle!.generation).toBe(2);

    const feishuCountBefore = harness.feishuAdapter.sentTexts.length;
    const discordCountBefore = harness.discordAdapter.sentTexts.length;

    vi.mocked(harness.backend.streamThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeCompletedTurnSseEvents({
        threadId: BOT_THREAD_1,
        runId: "run-report-stays-discord",
        content: "Background report-back stays on Discord DM.",
        turnIndex: 2,
      }),
    });

    emitWatchEvent({
      event: "workflow_started",
      data: JSON.stringify({
        thread_id: BOT_THREAD_1,
        run_id: "run-report-stays-discord",
        status: "running",
        turn_index: 2,
      }),
    });

    await vi.waitFor(() => {
      expect(harness.discordAdapter.sentTexts.length).toBeGreaterThan(
        discordCountBefore,
      );
    });
    expect(
      harness.discordAdapter.sentTexts
        .slice(discordCountBefore)
        .some((m) =>
          m.text.includes("Background report-back stays on Discord DM."),
        ),
    ).toBe(true);
    expect(harness.feishuAdapter.sentTexts.length).toBe(feishuCountBefore);

    closeWatch();
  });
});

describe("buildSurfaceRules botReplyStyle propagation across all 6 orchestrator call sites", () => {
  const harnesses: TestHarness[] = [];
  afterEach(async () => {
    while (harnesses.length > 0) {
      await harnesses.pop()!.cleanup();
    }
  });

  const SEND_MSG_RULE = "Call `send_message(text=..., files=[...])` only when";

  it("omits conflicting send_message rule only when botReplyStyle is 'messages'", () => {
    const messagesRules = buildSurfaceRules(
      "feishu",
      "https://app.example.com",
      "dm",
      "messages",
    );
    const oneAnswerRules = buildSurfaceRules(
      "feishu",
      "https://app.example.com",
      "dm",
      "one_answer",
    );
    const defaultRules = buildSurfaceRules(
      "feishu",
      "https://app.example.com",
      "dm",
    );

    expect(messagesRules).not.toContain(SEND_MSG_RULE);
    expect(oneAnswerRules).toContain(SEND_MSG_RULE);
    expect(defaultRules).toContain(SEND_MSG_RULE);
  });

  it("propagates bot_reply_style='messages' through all 6 orchestrator dispatch/retry/resume/steer/recovery call sites", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    const capturedSurfaceRules: Array<{ site: string; rules: string }> = [];

    const dmEvent = (id: string, text = "Continue"): InboundChannelEvent => ({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: id,
      text,
    });

    const baseMessagesBotResolved = {
      existing_status: null,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: "rk-msg-bot",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "messages" as const,
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 1,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: { bot_reply_style: "messages" },
      pending_interrupt: null,
    };

    // Site 5: dispatchConversationTurn (`POST /threads/{id}/messages`)
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      ...baseMessagesBotResolved,
    });
    vi.mocked(harness.backend.appendThreadMessages).mockImplementationOnce(
      async (_u: string, _t: string, payload: ThreadMessageDispatchPayload) => {
        capturedSurfaceRules.push({
          site: "dispatchConversationTurn",
          rules: payload.surface_rules ?? "",
        });
        return {
          isSse: true,
          status: 200,
          events: makeCompletedTurnSseEvents({
            threadId: BOT_THREAD_1,
            runId: "run-s5",
            content: "ok",
            turnIndex: 1,
          }),
        };
      },
    );
    await harness.app.orchestrator.handleInboundEvent(dmEvent("om_s5", "Hello bot"));
    await waitForActiveInboundTurns(harness);

    // Site 1: dispatchHitlResumeTurn (`ask_user_question` resume)
    vi.mocked(harness.backend.getThreadStatus).mockResolvedValueOnce({
      status: "interrupted",
      run_id: "run-prev-1",
      latest_turn_index: 1,
    });
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      ...baseMessagesBotResolved,
      pending_interrupt: {
        interrupt_id: "int-1",
        kind: "ask_user_question",
        thread_id: BOT_THREAD_1,
        run_id: "run-prev-1",
        questions: [{ id: "q1", question: "Pick one", options: [{ label: "A" }] }],
      },
    });
    vi.mocked(harness.backend.appendThreadMessages).mockImplementationOnce(
      async (_u: string, _t: string, payload: ThreadMessageDispatchPayload) => {
        expect(payload.hitl_response).toBeDefined();
        capturedSurfaceRules.push({
          site: "dispatchHitlResumeTurn",
          rules: payload.surface_rules ?? "",
        });
        return {
          isSse: true,
          status: 200,
          events: makeCompletedTurnSseEvents({
            threadId: BOT_THREAD_1,
            runId: "run-s1",
            content: "resumed",
            turnIndex: 2,
          }),
        };
      },
    );
    await harness.app.orchestrator.handleInboundEvent(dmEvent("om_s1", "A"));
    await waitForActiveInboundTurns(harness);

    // Sites 2 & 3: dispatchCreditPauseResumeWithSupplement (resume + supplement steer)
    vi.mocked(harness.backend.getThreadStatus).mockResolvedValueOnce({
      status: "interrupted",
      run_id: "run-credit-prev",
      latest_turn_index: 2,
    });
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      ...baseMessagesBotResolved,
      pending_interrupt: {
        interrupt_id: "int-credit-1",
        kind: "credit_pause",
        thread_id: BOT_THREAD_1,
        run_id: "run-credit-prev",
      },
    });
    vi.mocked(harness.backend.appendThreadMessages)
      .mockImplementationOnce(
        async (_u: string, _t: string, payload: ThreadMessageDispatchPayload) => {
          expect(payload.hitl_response).toBeDefined();
          capturedSurfaceRules.push({
            site: "creditResume",
            rules: payload.surface_rules ?? "",
          });
          return {
            isSse: true,
            status: 200,
            events: makeSseEvents([
              {
                event: "turn_start",
                data: JSON.stringify({
                  thread_id: BOT_THREAD_1,
                  run_id: "run-s2",
                  turn_index: 3,
                }),
              },
              {
                event: "message_chunk",
                data: JSON.stringify({
                  content: "credit resumed",
                  content_type: "text",
                }),
              },
              {
                event: "run_end",
                data: JSON.stringify({
                  thread_id: BOT_THREAD_1,
                  run_id: "run-s2",
                  outcome: "success",
                  turn_index: 3,
                }),
              },
            ]),
          };
        },
      )
      .mockImplementationOnce(
        async (_u: string, _t: string, payload: ThreadMessageDispatchPayload) => {
          expect(payload.steer_only).toBe(true);
          capturedSurfaceRules.push({
            site: "creditSupplementSteer",
            rules: payload.surface_rules ?? "",
          });
          return {
            isSse: true,
            status: 200,
            events: makeSseEvents([
              {
                event: "steering_accepted",
                data: JSON.stringify({
                  thread_id: BOT_THREAD_1,
                  run_id: "run-s2",
                }),
              },
            ]),
          };
        },
      );
    vi.mocked(harness.backend.reconcileSteer).mockResolvedValueOnce({
      ok: true,
      reconcile_status: "consumed",
      outcome: "delivered",
      run_status: "completed",
      inbound_status: "completed",
      resubmitted_request_key: null,
    });
    await harness.app.orchestrator.handleInboundEvent(
      dmEvent("om_s23", "Continue and also check Q4 margins"),
    );
    await waitForActiveInboundTurns(harness);

    // Site 4: dispatchCancelledRunRetry (`POST /threads/{id}/retry`)
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce({
      ...baseMessagesBotResolved,
      request_key: "rk-s4",
    });
    vi.mocked(harness.backend.appendThreadMessages).mockResolvedValueOnce({
      isSse: false,
      status: 409,
      errorBody: {
        detail: {
          code: "duplicate_request",
          run_status: "error",
          retryable: true,
          same_endpoint: true,
          thread_id: BOT_THREAD_1,
          run_id: "run-failed-4",
        },
      },
    });
    vi.mocked(harness.backend.retryThreadTurn).mockImplementationOnce(
      async (_u: string, _t: string, payload) => {
        capturedSurfaceRules.push({
          site: "dispatchCancelledRunRetry",
          rules: payload.surface_rules ?? "",
        });
        return {
          isSse: true,
          status: 200,
          events: makeCompletedTurnSseEvents({
            threadId: BOT_THREAD_1,
            runId: "run-retried-4",
            content: "retried",
            turnIndex: 4,
          }),
        };
      },
    );
    await harness.app.orchestrator.handleInboundEvent(dmEvent("om_s4", "Retry me"));
    await waitForActiveInboundTurns(harness);

    // Site 6: recoverSingleInboundRow credit steer recovery (`appendThreadMessages`)
    const startupRow = {
      platform: "feishu" as const,
      message_id: "om_s6",
      platform_user_id: FEISHU_USER_ID,
      dalton_user_id: USER_ID,
      chat_type: "dm" as const,
      chat_address: "feishu:@me",
      thread_scope_key: `dm:${FEISHU_USER_ID}`,
      request_key: "rk-s6",
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_reply_style: "messages",
      run_id: "run-credit-6",
      turn_index: 5,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 1,
      status: "dispatched" as const,
      fallback_pending: true,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {
        platform_user_id: FEISHU_USER_ID,
        text: "Continue and check risks",
        bot_reply_style: "messages",
        credit_resume_dispatched: true,
        credit_steer_queued: false,
        credit_steer_run_id: "run-credit-6",
        credit_supplement_text: "check risks",
      },
      pending_interrupt: null,
    };
    vi.mocked(harness.backend.recoverState).mockImplementation(async (params) => {
      if (params.mode === "startup") {
        return {
          mode: "startup",
          inbound_events: [startupRow],
          background_runs: [],
          thread_watches: [],
        };
      }
      return {
        mode: "watch_reconnect",
        background_runs: [],
        thread_watches: [],
      };
    });
    vi.mocked(harness.backend.getThreadStatus).mockResolvedValue({
      status: "completed",
      run_id: "run-credit-6",
      latest_turn_index: 5,
    });
    vi.mocked(harness.backend.appendThreadMessages).mockImplementationOnce(
      async (_u: string, _t: string, payload: ThreadMessageDispatchPayload) => {
        capturedSurfaceRules.push({
          site: "recoverCreditSteer",
          rules: payload.surface_rules ?? "",
        });
        return {
          isSse: true,
          status: 200,
          events: makeSseEvents([
            {
              event: "steering_accepted",
              data: JSON.stringify({
                thread_id: BOT_THREAD_1,
                run_id: "run-credit-6",
              }),
            },
          ]),
        };
      },
    );
    vi.mocked(harness.backend.replayThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeSseEvents([
        {
          event: "user_message",
          data: JSON.stringify({ turn_index: 5, run_id: "run-credit-6" }),
        },
        {
          event: "message_chunk",
          data: JSON.stringify({ content: "Recovered turn text", content_type: "text" }),
        },
        {
          event: "replay_done",
          data: JSON.stringify({}),
        },
      ]),
    });
    vi.mocked(harness.backend.reconcileSteer).mockResolvedValueOnce({
      ok: true,
      reconcile_status: "consumed",
      outcome: "delivered",
      run_status: "completed",
      inbound_status: "completed",
      resubmitted_request_key: null,
    });
    await harness.app.orchestrator.runStartupRecovery();

    expect(capturedSurfaceRules.map((c) => c.site)).toEqual([
      "dispatchConversationTurn",
      "dispatchHitlResumeTurn",
      "creditResume",
      "creditSupplementSteer",
      "dispatchCancelledRunRetry",
      "recoverCreditSteer",
    ]);
    for (const entry of capturedSurfaceRules) {
      expect(entry.rules, `site ${entry.site} must omit send_message restriction`).not.toContain(
        SEND_MSG_RULE,
      );
    }
  });
});

describe("6a handoff mandatory items: Discord context menu bot thread_id & busy-conflict /stop ownership", () => {
  const harnesses: TestHarness[] = [];
  afterEach(async () => {
    while (harnesses.length > 0) {
      await harnesses.pop()!.cleanup();
    }
  });

  it("Discord context menu uses backend-returned bot thread_id via appendThreadMessages instead of creating a new Home thread", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    // Mock live Discord REST message verification on the fake adapter
    const discordAdapter = harness.discordAdapter as unknown as Record<string, unknown>;
    discordAdapter.verifyAndFetchContextMenuSource = vi.fn(async () => ({
      ok: true,
      text: "Please review this earnings release.",
      authorName: "alice",
      attachments: [],
    }));

    const consumeMock = vi.fn(async () => ({
      ok: true,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      user_tier: "internal",
      inbound_message_id: "ctx:bot-ctx-1",
      request_key: "rk-ctx-bot-1",
      workspace_id: HOME_WS_ID,
      home_workspace_id: HOME_WS_ID,
      generation: 3,
      session_generation: 3,
      chat_type: "dm" as const,
      chat_address: "discord:@me",
      thread_scope_key: `dm:${DISCORD_USER_ID}`,
      thread_id: BOT_THREAD_1,
      external_thread_id: null,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "messages",
      delivery_mode: "dm" as const,
      source_chat_type: "dm" as const,
      source_chat_address: "discord:@me",
      source_channel_id: "dm-chan-1",
      target_message_id: "msg_target_99",
      question: "Summarize the risk factors",
      brand_name: "Dalton",
    }));
    (harness.backend as unknown as Record<string, unknown>).consumeDiscordContextMenuDraft =
      consumeMock;

    const appendCalls: Array<{ threadId: string; payload: ThreadMessageDispatchPayload }> = [];
    vi.mocked(harness.backend.appendThreadMessages).mockImplementationOnce(
      async (_userId: string, threadId: string, payload: ThreadMessageDispatchPayload) => {
        appendCalls.push({ threadId, payload });
        return {
          isSse: true,
          status: 200,
          events: makeCompletedTurnSseEvents({
            threadId,
            runId: "run-ctx-bot-1",
            content: "Context menu analysis on bot thread.",
            turnIndex: 1,
          }),
        };
      },
    );

    const { responder } = makeResponder();
    const modalEvent: NativeModalSubmitInteractionEvent = {
      kind: "modal_submit",
      platform: "discord",
      interactionId: "inter-modal-1",
      requestKey: "rk-modal-1",
      applicationId: APP_ID,
      customId: "dlt:ctx:nonce-1",
      draftNonce: "nonce-1",
      question: "Summarize the risk factors",
      deliveryMode: "dm",
      platformUserId: DISCORD_USER_ID,
      chatType: "dm",
      chatAddress: "discord:@me",
      chatId: "@me",
      channelId: "dm-chan-1",
      isThread: false,
      threadScopeKey: `dm:${DISCORD_USER_ID}`,
      rawPayload: { native_interaction: true },
      responder,
    };

    await harness.app.orchestrator.handleNativeInteraction(modalEvent);

    expect(consumeMock).toHaveBeenCalledTimes(1);
    expect(harness.backend.createThreadMessages).not.toHaveBeenCalled();
    expect(appendCalls).toHaveLength(1);
    expect(appendCalls[0]!.threadId).toBe(BOT_THREAD_1);
    expect(appendCalls[0]!.payload.external_thread_id).toBeUndefined();
    expect(appendCalls[0]!.payload.surface_rules).not.toContain(
      "Call `send_message(text=..., files=[...])` only when",
    );
  });

  it("real busy-conflict steering and duplicate-steer responses during a web-running Bot turn never stamp web run_id into inbound_events.run_id, so /stop does not cancel the web run", async () => {
    const harness = createTestHarness();
    harnesses.push(harness);

    const webRunId = "web-run-active-9999";
    const recordedInboundRuns = new Set<string>();
    const progressCalls: I7InboundProgressRequest[] = [];

    vi.mocked(harness.backend.updateInboundProgress).mockImplementation(
      async (req: I7InboundProgressRequest) => {
        progressCalls.push(req);
        if (typeof req.run_id === "string" && req.run_id.length > 0) {
          recordedInboundRuns.add(req.run_id);
        }
        return {
          ok: true,
          run_id: req.run_id ?? null,
          has_in_flight_current_text: false,
          has_unknown_current_text: false,
          has_in_flight_or_unknown_current_text: false,
          sent_to_current_count: 0,
        };
      },
    );

    const botResolved = (requestKey: string) => ({
      existing_status: null,
      linked: true,
      allowed: true,
      dalton_user_id: USER_ID,
      request_key: requestKey,
      retry_request_key: null,
      resubmitted_request_key: null,
      steered_into_run_id: null,
      thread_id: BOT_THREAD_1,
      bot_id: BOT_ID_1,
      bot_handle: "ops",
      bot_name: "Ops Assistant",
      bot_reply_style: "one_answer" as const,
      run_id: null,
      turn_index: null,
      workspace_id: HOME_WS_ID,
      external_thread_id: null,
      generation: 1,
      fallback_pending: false,
      sent_to_current_count: 0,
      uploaded_attachments: [],
      raw_payload: {},
      pending_interrupt: null,
    });

    // 1a. DM message lands while webRunId is running on Web UI:
    // Real streaming `/messages` SSE `event: error` (`error_handling.py:462-478`, `code: "running"`) ->
    // gateway retries with `steer_only: true` -> real `steering_accepted` SSE (`admission_gate.py:420-435`).
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce(
      botResolved("rk-busy-real-1"),
    );
    vi.mocked(harness.backend.appendThreadMessages)
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "error",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              error:
                "The turn is still running. Wait a moment, then retry — or use /reconnect to continue streaming, or /cancel to stop it.",
              type: "workflow_error",
              error_type: "admission_conflict",
              error_class: "HTTPException",
              code: "running",
            }),
          },
        ]),
      })
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "steering_accepted",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              content: [{ type: "text", text: "Also check margin guidance" }],
              position: 1,
            }),
          },
        ]),
      });
    vi.mocked(harness.backend.reconcileSteer).mockResolvedValueOnce({
      ok: true,
      reconcile_status: "consumed",
      outcome: "delivered",
      run_status: "in_progress",
      inbound_status: "steered",
      resubmitted_request_key: null,
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_busy_web_run_1",
      text: "Also check margin guidance",
    });
    await waitForActiveInboundTurns(harness);

    // 1b. Duplicate steer conflict (`error_handling.py:485-526` `DuplicateRequestError(run, steered=True)`)
    // arrives as SSE `event: error` carrying `run_id: webRunId` with `steered: true`;
    // must record ONLY `steered_into_run_id`, never `run_id`.
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce(
      botResolved("rk-busy-real-2"),
    );
    vi.mocked(harness.backend.appendThreadMessages).mockResolvedValueOnce({
      isSse: true,
      status: 200,
      events: makeSseEvents([
        {
          event: "error",
          data: JSON.stringify({
            thread_id: BOT_THREAD_1,
            error:
              "This request was already accepted; reconnect to the existing run instead of resending.",
            type: "workflow_error",
            error_type: "duplicate_request",
            error_class: "DuplicateRequestError",
            code: "duplicate_request",
            run_id: webRunId,
            run_status: "in_progress",
            run_thread_id: BOT_THREAD_1,
            retryable: false,
            steered: true,
          }),
        },
      ]),
    });
    vi.mocked(harness.backend.reconcileSteer).mockResolvedValueOnce({
      ok: true,
      reconcile_status: "consumed",
      outcome: "delivered",
      run_status: "in_progress",
      inbound_status: "steered",
      resubmitted_request_key: null,
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_busy_web_run_2",
      text: "And verify guidance dates",
    });
    await waitForActiveInboundTurns(harness);

    // 1c. Real `/retry` -> `409 resend_required` (`pending_input.py:190-198`, no `run_id` in detail)
    // must not write the failed run's `run_id` into `updateInboundProgress` during resend.
    const failedRunId = "failed-prior-run-777";
    vi.mocked(harness.backend.registerAndResolveInbound).mockResolvedValueOnce(
      botResolved("rk-retry-resend-3"),
    );
    vi.mocked(harness.backend.appendThreadMessages)
      .mockResolvedValueOnce({
        isSse: false,
        status: 409,
        errorBody: {
          detail: {
            code: "duplicate_request",
            thread_id: BOT_THREAD_1,
            run_id: failedRunId,
            run_status: "error",
            retryable: true,
            same_endpoint: true,
          },
        },
      })
      .mockResolvedValueOnce({
        isSse: true,
        status: 200,
        events: makeSseEvents([
          {
            event: "steering_accepted",
            data: JSON.stringify({
              thread_id: BOT_THREAD_1,
              content: [{ type: "text", text: "Resent follow-up" }],
              position: 2,
            }),
          },
        ]),
      });
    vi.mocked(harness.backend.retryThreadTurn).mockResolvedValueOnce({
      isSse: false,
      status: 409,
      errorBody: {
        detail: {
          code: "resend_required",
          message:
            "The failed turn's input was more than its stored message; send it again.",
        },
      },
    });
    vi.mocked(harness.backend.reconcileSteer).mockResolvedValueOnce({
      ok: true,
      reconcile_status: "consumed",
      outcome: "delivered",
      run_status: "in_progress",
      inbound_status: "steered",
      resubmitted_request_key: null,
    });

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_resend_required_3",
      text: "Resent follow-up",
    });
    await waitForActiveInboundTurns(harness);

    // Critical invariant: webRunId MUST NEVER be written as `run_id` in inbound progress;
    // it may ONLY appear in `steered_into_run_id`, and `resend_required` must not stamp `run_id`.
    expect(recordedInboundRuns.has(webRunId)).toBe(false);
    expect(
      progressCalls.some((p) => p.steered_into_run_id === webRunId),
    ).toBe(true);
    expect(progressCalls.some((p) => p.run_id === webRunId)).toBe(false);
    const resendProgressCall = progressCalls.find(
      (p) =>
        p.message_id === "om_resend_required_3" &&
        typeof p.retry_request_key === "string" &&
        p.run_id === undefined,
    );
    expect(resendProgressCall).toBeDefined();

    // 2. User now sends `/stop` in the DM: backend ownership check follows 6a rule
    //    (only runs recorded in `inbound_events.run_id` belong to this channel session).
    vi.mocked(harness.backend.sessionCommand).mockImplementationOnce(
      async (req: I3SessionCommandRequest): Promise<I3SessionCommandResponse> => {
        expect(req.cmd).toBe("stop");
        const ownedRunId = recordedInboundRuns.has(webRunId) ? webRunId : null;
        return {
          ok: true,
          linked: true,
          allowed: true,
          dalton_user_id: USER_ID,
          thread_id: BOT_THREAD_1,
          run_id: ownedRunId,
          command_effect_status: ownedRunId ? "pending_cancel" : "done",
          generation: 1,
        };
      },
    );

    await harness.app.orchestrator.handleInboundEvent({
      platform: "feishu",
      platformUserId: FEISHU_USER_ID,
      chatType: "dm",
      chatAddress: "feishu:@me",
      chatId: "oc_dm_1",
      threadScopeKey: `dm:${FEISHU_USER_ID}`,
      messageId: "om_stop_after_busy",
      text: "/stop",
    });

    expect(harness.backend.cancelThreadTurn).not.toHaveBeenCalled();
    expect(harness.feishuAdapter.sentTexts.at(-1)?.text).toBe(
      "No active run to stop in the current session.",
    );
  });
});
