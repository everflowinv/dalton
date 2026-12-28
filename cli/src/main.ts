import { bind, type Command, parseFor, select, synopsis } from "./commands/command.js";
// DALTON-HOOK(drive-kill-switch): filter CLI commands using availableCommands(env).
import { availableCommands } from "./commands/index.js";
import { resolveCredential } from "./credentials.js";
import { CliError, Exit } from "./errors.js";
import { commandHelp, unmatchedHelp } from "./help.js";
import { Api, VERSION } from "./http.js";
import { printable } from "./output.js";
import { CLI_NAME } from "./name.js";
import { preferPostQuantumTls } from "./tls.js";
// DALTON-HOOK(cli-update): silent 24h update check on interactive terminals
import { maybeAutoUpdate } from "./dalton/update.js";

/** No command matched: help when asked or when a group's commands are wanted. */
// DALTON-HOOK(drive-kill-switch): pass filtered availableCommands to unmatchedHelp.
function unmatched(commands: readonly Command[], words: readonly string[], asked: boolean): number {
  const { stream, text, code } = unmatchedHelp(words, asked, commands);
  process[stream].write(text);
  return code;
}

export async function main(argv: string[], env: NodeJS.ProcessEnv = process.env): Promise<number> {
  preferPostQuantumTls();
  let json = argv.includes("--json");
  let command: Command | undefined;
  try {
    const commands = availableCommands(env); // DALTON-HOOK(drive-kill-switch)
    const selection = select(commands, argv);
    command = selection.command;
    const parsed = parseFor(command, selection.rest);
    const { values } = parsed;
    json = values.has("json");
    if (values.has("version")) {
      process.stdout.write(`${VERSION}\n`);
      return Exit.ok;
    }
    if (!command) return unmatched(commands, selection.words, values.has("help"));
    if (values.has("help")) {
      process.stdout.write(commandHelp(command));
      return Exit.ok;
    }
    const args = bind(command, parsed);
    if (process.env.LANGALPHA_SANDBOX_CLI && ["login", "logout", "connect"].includes(command.words[0]!)) {
      throw new CliError("Manage personal sign-ins and add computers outside the computer job.", Exit.auth);
    }
    const api = new Api(resolveCredential({ server: args.str("server"), token: args.str("token") }));
    const code = (await command.run({ api, args, json, argv: selection.passed })) ?? Exit.ok;
    // DALTON-HOOK(cli-update): check for updates after command completes at a terminal
    if (command.words[0] !== "update") await maybeAutoUpdate({ json, env });
    return code;
  } catch (e) {
    const err = e instanceof CliError ? e : new CliError(e instanceof Error ? e.message : String(e));
    if (json) {
      process.stderr.write(`${JSON.stringify({ error: err.message, status: err.status, detail: err.detail })}\n`);
    } else {
      // A usage error of our own, not a server's 400 or 422, shows how the command goes.
      const how = command && err.code === Exit.usage && err.status === undefined ? `\nUsage: ${CLI_NAME} ${synopsis(command)}` : "";
      process.stderr.write(`${CLI_NAME}: ${printable(err.message)}${how}\n`);
    }
    return err.code;
  }
}

main(process.argv.slice(2)).then(
  (code) => {
    process.exitCode = code;
  },
  (e) => {
    process.stderr.write(`${CLI_NAME}: ${printable(e instanceof Error ? e.message : String(e))}\n`);
    process.exitCode = Exit.error;
  },
);
