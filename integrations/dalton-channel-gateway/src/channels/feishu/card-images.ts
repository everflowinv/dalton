/**
 * Feishu outbound card inline image resolution, 64-byte size probe,
 * unconditional ticket stripping, and 200570 / single-image fallback helpers.
 *
 * Scoped strictly to the Feishu channel module (other channels never import it).
 */

import { createHash } from "node:crypto";
import type * as Lark from "@larksuiteoapi/node-sdk";
import type { BackendClient } from "../../backend-client.js";
import { isStaleGatewayEpochError } from "../../gateway-lease.js";
import credentialParams from "../../shared/credential-params.json" with { type: "json" };
import type { SubsystemLogger } from "../../shared/logger.js";
import {
  collectAstCodeRanges,
  extractRawBracketLabel,
  getNodeOffsets,
  rewriteSandboxLinks,
  startsInsideCodeRange,
} from "../../shared/sandbox-links.js";
import { parseChannelMarkdown, type MdastNode } from "../../shared/text.js";
import {
  FEISHU_MAX_IMAGE_UPLOAD_BYTES,
  uploadImageFeishu,
} from "./media.js";

// Synchronized with `FEISHU_CARD_MAX_BYTES` and `_GATEWAY_IMG_KEY_PROBE` in
// `plugins/dalton/skills/dalton-conventions/scripts/render_card.py`.
export const FEISHU_CARD_MAX_BYTES = 30_720;
export const FEISHU_GATEWAY_IMG_KEY_PROBE = "img_v3_" + "x".repeat(57);
export const FEISHU_CARD_IMAGE_FALLBACK_TEXT = "（图片未加载）";
export const FEISHU_CARD_IMAGE_MAX_FALLBACK_BYTES = 64;
export const FEISHU_CARD_MAX_UNIQUE_IMAGES = 20;
export const FEISHU_CARD_IMAGE_MAX_CONCURRENCY = 4;
export const FEISHU_CARD_IMAGE_PHASE_TIMEOUT_MS = 20_000;
const MINIMAL_CARD_IMAGE_FALLBACK = "（图片）";

const ALLOWED_IMAGE_EXTENSIONS = new Set([
  ".png",
  ".jpg",
  ".jpeg",
  ".gif",
  ".webp",
]);

const FEISHU_IMG_KEY_RE = /^img_v\d+_[A-Za-z0-9_-]{8,128}$/;
const RESPONSE_IMAGE_KEY_RE =
  /^private-media\/response-images\/([^/?#]+)\/[0-9a-f]{12,64}\/([^/?#]+)$/i;
const UUID_RE =
  /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

// Quote-aware HTML `<img>` scanner (handles `>` inside quoted attribute values, e.g. `alt="毛利率 > 50%"`).
const HTML_IMG_TAG_RE = /<img\b(?:[^>"']|"[^"]*"|'[^']*')*>/gi;
const HTML_SRC_ATTR_RE =
  /(?<![A-Za-z0-9_-])src\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/i;
const HTML_ALT_ATTR_RE =
  /(?<![A-Za-z0-9_-])alt\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+))/i;

// Loaded from `src/shared/credential-params.json` (kept in lockstep with
// `src/utils/error_text.py` + `src/dalton/log_redaction.py` via unit tests).
const CREDENTIAL_PARAM_NAMES = new Set<string>(credentialParams.credential_names);
const CREDENTIAL_PARAM_PARTS: readonly string[] =
  credentialParams.credential_parts;

// Mirrors `src/utils/error_text.py:21, 26-28` and `src/dalton/log_redaction.py:30, 33`.
const URL_USERINFO_RE =
  /([a-zA-Z][a-zA-Z0-9+.-]{0,63}:\/\/)(?:[^/?#\s]*@|[^@/\s]+@)/g;
const THREAD_MEDIA_TOKEN_URL_RE =
  /(?:https?:\/\/[^\s"'<>()`]+)?\/api\/v1\/threads\/[^/?#\s"'()<>`]+\/media\/[^/?#\s"'()<>`]+(?:\?[^\s"'<>()`]*)?(?:#[^\s"'<>()`]*)?/gi;
const DOWNLOAD_TICKET_URL_RE =
  /(?:https?:\/\/[^\s"'<>()`]+)?\/api\/v1\/dalton\/workspace-files\/download(?:\?[^\s"'<>()`]*)?(?:#[^\s"'<>()`]*)?/gi;
const PUBLIC_SHARED_URL_RE =
  /(?:https?:\/\/[^\s"'<>()`]+)?\/api\/v1\/public\/shared\/[^/?#\s"'()<>`]+(?:\/[^\s"'<>()`]*)?/gi;
const CAPABILITY_PATH_RE =
  /(\/(?:api\/v1\/public\/shared|wsfiles\/g|artifacts\/g|share-links|shared-with-me|drive-pages|pairings|api\/v1\/oauth\/mcp\/consent)\/)[^/?#\s"'()<>`]+/gi;
const QUERY_STRING_RE = /\?([^\s"'<>()`#]+)/g;

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function unescapeHtmlBasic(raw: string): string {
  return raw
    .replace(/&amp;/gi, "&")
    .replace(/&lt;/gi, "<")
    .replace(/&gt;/gi, ">")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;|&apos;/gi, "'");
}

function safeDecodeURIComponent(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

/**
 * Mirrors Python `src/utils/error_text.py:64-67` (`is_credential_param`)
 * including `src/dalton/log_redaction.py:26-28` (`DALTON_EXTRA_CREDENTIAL_PARAM_NAMES`).
 */
export function isCredentialParam(name: string): boolean {
  const plusDecoded = name.replace(/\+/g, " ");
  const decoded = safeDecodeURIComponent(plusDecoded);
  const normalized = decoded.toLowerCase().replace(/-/g, "_");
  if (CREDENTIAL_PARAM_NAMES.has(normalized)) {
    return true;
  }
  return CREDENTIAL_PARAM_PARTS.some((part) => normalized.includes(part));
}

function stripCredentialQueryParams(queryBody: string): string {
  const hadHtmlAmp = /&amp;/i.test(queryBody);
  const kept: string[] = [];
  for (const part of queryBody.split(/&amp;|&/i)) {
    if (!part) continue;
    const eqIdx = part.indexOf("=");
    const rawKey = eqIdx >= 0 ? part.slice(0, eqIdx) : part;
    if (isCredentialParam(rawKey)) {
      continue;
    }
    kept.push(part);
  }
  const sep = hadHtmlAmp ? "&amp;" : "&";
  return kept.length > 0 ? `?${kept.join(sep)}` : "";
}

/**
 * Unconditionally strip all download/share/media tickets, capability URLs,
 * basic-auth userinfo, and credential query parameters across ALL text
 * (including fenced code blocks, indented code blocks, and inline backticks).
 */
export function stripFeishuTicketsFromText(text: string): string {
  if (!text || typeof text !== "string") {
    return text;
  }
  let out = text;
  out = out.replace(URL_USERINFO_RE, "$1");
  out = out.replace(THREAD_MEDIA_TOKEN_URL_RE, "[redacted-media]");
  out = out.replace(DOWNLOAD_TICKET_URL_RE, "[redacted-download]");
  out = out.replace(PUBLIC_SHARED_URL_RE, "[redacted-shared]");
  out = out.replace(CAPABILITY_PATH_RE, "$1[redacted]");
  out = out.replace(QUERY_STRING_RE, (_full, body: string) =>
    stripCredentialQueryParams(body),
  );
  return out;
}

/**
 * Recursively strip tickets from every string field in a Feishu Card 2.0 object.
 */
export function stripFeishuTicketsFromCard<T>(node: T): T {
  if (typeof node === "string") {
    return stripFeishuTicketsFromText(node) as unknown as T;
  }
  if (Array.isArray(node)) {
    return node.map((item) => stripFeishuTicketsFromCard(item)) as unknown as T;
  }
  if (isRecord(node)) {
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(node)) {
      out[k] = stripFeishuTicketsFromCard(v);
    }
    return out as T;
  }
  return node;
}

function getExtensionLower(filePath: string): string {
  const base = filePath.split("/").pop() ?? "";
  const dot = base.lastIndexOf(".");
  if (dot <= 0) return "";
  return base.slice(dot).toLowerCase();
}

function normalizeRelativeWorkspaceImagePath(raw: string): string | null {
  const cleaned = raw.trim().replace(/\\/g, "/");
  if (!cleaned || cleaned.startsWith("/")) return null;
  if (/[\x00-\x1f\x7f]/.test(cleaned)) return null;
  if (cleaned.includes("://")) return null;
  const parts = cleaned.split("/").filter((p) => p !== "" && p !== ".");
  if (parts.length === 0) return null;
  for (const part of parts) {
    if (part === ".." || part.startsWith(".")) return null;
  }
  const joined = parts.join("/");
  const ext = getExtensionLower(joined);
  if (!ALLOWED_IMAGE_EXTENSIONS.has(ext)) return null;
  return joined;
}

function isTicketUrlOrPath(dest: string): boolean {
  const lower = dest.toLowerCase();
  if (
    lower.includes("/api/v1/dalton/workspace-files/download") ||
    lower.includes("/api/v1/public/shared/") ||
    /\/api\/v1\/threads\/[^/?#]+\/media\//i.test(dest) ||
    /\/(?:wsfiles|artifacts)\/g\//i.test(dest)
  ) {
    return true;
  }
  const qIdx = dest.indexOf("?");
  if (qIdx >= 0) {
    const query = dest.slice(qIdx + 1).split("#")[0] ?? "";
    for (const part of query.split("&")) {
      if (!part) continue;
      const eq = part.indexOf("=");
      const k = eq >= 0 ? part.slice(0, eq) : part;
      const norm = safeDecodeURIComponent(k.replace(/\+/g, " "))
        .toLowerCase()
        .replace(/-/g, "_");
      if (
        norm === "dl_token" ||
        norm === "share_token" ||
        norm === "media_token"
      ) {
        return true;
      }
    }
  }
  return false;
}

export type ExtractedCardImageTarget =
  | { kind: "existing_img_key"; imgKey: string }
  | { kind: "fetch"; path: string; safeFallbackUrl?: string };

/**
 * Extract a pure `/internal/card-media` path (or existing `img_key`) from a
 * markdown / HTML image destination. Returns `null` for ticket URLs, external
 * third-party URLs, mismatched workspace/thread deep links, and disallowed
 * extensions so they degrade cleanly without calling the backend.
 */
export function extractCardMediaPathFromImageDest(
  rawDest: string,
  context?: {
    webBaseUrl?: string | null;
    threadId?: string | null;
    workspaceId?: string | null;
  },
): ExtractedCardImageTarget | null {
  let dest = (rawDest ?? "").trim();
  if (dest.startsWith("<") && dest.endsWith(">")) {
    dest = dest.slice(1, -1).trim();
  }
  if (!dest || /[\x00-\x1f\x7f]/.test(dest)) {
    return null;
  }
  if (FEISHU_IMG_KEY_RE.test(dest)) {
    return { kind: "existing_img_key", imgKey: dest };
  }
  if (isTicketUrlOrPath(dest)) {
    return null;
  }

  const withoutHashOrQuery = dest.split("#")[0]!.split("?")[0]!.trim();

  // 1. Session response image: private-media/response-images/{tid}/{sha}/{basename}
  const respMatch = RESPONSE_IMAGE_KEY_RE.exec(withoutHashOrQuery);
  if (respMatch) {
    const segTid = respMatch[1]!;
    const basename = respMatch[2]!;
    if (!ALLOWED_IMAGE_EXTENSIONS.has(getExtensionLower(basename))) {
      return null;
    }
    const boundTid = context?.threadId?.trim();
    if (boundTid && segTid.toLowerCase() !== boundTid.toLowerCase()) {
      return null;
    }
    return { kind: "fetch", path: withoutHashOrQuery };
  }

  // 2. Site deep link: https://<webBase>/chat/t/<tid|handle>?file=<encoded> or /chat/<wsId>?file=<encoded>
  if (/^https?:\/\//i.test(dest) || dest.startsWith("/")) {
    let parsed: URL;
    try {
      parsed = /^https?:\/\//i.test(dest)
        ? new URL(dest)
        : new URL(dest, "https://site.local");
    } catch {
      return null;
    }
    if (/^https?:\/\//i.test(dest) && context?.webBaseUrl) {
      try {
        const expectedOrigin = new URL(context.webBaseUrl).origin;
        if (parsed.origin !== expectedOrigin) {
          return null;
        }
      } catch {
        // Ignore malformed configured webBaseUrl
      }
    }
    const fileParam = parsed.searchParams.get("file");
    if (!fileParam) {
      return null;
    }
    const parts = parsed.pathname.split("/").filter(Boolean);
    if (parts.length === 3 && parts[0] === "chat" && parts[1] === "t") {
      const seg = safeDecodeURIComponent(parts[2]!).trim();
      const boundTid = context?.threadId?.trim();
      if (boundTid && UUID_RE.test(seg) && seg.toLowerCase() !== boundTid.toLowerCase()) {
        return null;
      }
    } else if (parts.length === 2 && parts[0] === "chat" && parts[1] !== "t") {
      const seg = safeDecodeURIComponent(parts[1]!).trim();
      const boundWs = context?.workspaceId?.trim();
      if (!boundWs || seg.toLowerCase() !== boundWs.toLowerCase()) {
        return null;
      }
    } else {
      return null;
    }
    const relPath = normalizeRelativeWorkspaceImagePath(
      safeDecodeURIComponent(fileParam).split("#")[0]!.split("?")[0]!,
    );
    if (!relPath) {
      return null;
    }
    const safeUrl = /^https?:\/\//i.test(dest)
      ? stripFeishuTicketsFromText(dest)
      : undefined;
    return { kind: "fetch", path: relPath, safeFallbackUrl: safeUrl };
  }

  // 3. Direct workspace-relative image path
  if (/^[a-z][a-z0-9+.-]*:/i.test(withoutHashOrQuery)) {
    return null;
  }
  const relPath = normalizeRelativeWorkspaceImagePath(withoutHashOrQuery);
  if (!relPath) {
    return null;
  }
  return { kind: "fetch", path: relPath };
}

/**
 * Format a single-image degraded replacement guaranteed to be <= 64 UTF-8 bytes
 * (so it never exceeds the 64-byte `_GATEWAY_IMG_KEY_PROBE` reservation).
 */
export function formatSingleImageFallbackText(
  alt?: string | null,
  safeFallbackUrl?: string | null,
): string {
  const cleanUrl = safeFallbackUrl
    ? stripFeishuTicketsFromText(safeFallbackUrl).trim()
    : "";
  if (cleanUrl && /^https?:\/\//i.test(cleanUrl)) {
    const cleanAlt = (alt ?? "").replace(/[\[\]()\r\n]/g, "").trim() || "图片";
    const candidate = `[${cleanAlt}](${cleanUrl})`;
    if (
      Buffer.byteLength(candidate, "utf8") <= FEISHU_CARD_IMAGE_MAX_FALLBACK_BYTES
    ) {
      return candidate;
    }
  }
  return FEISHU_CARD_IMAGE_FALLBACK_TEXT;
}

interface ImageOccurrence {
  start: number;
  end: number;
  alt: string;
  dest: string;
  isHtmlImg?: boolean;
}

function collectMarkdownImageOccurrences(text: string): ImageOccurrence[] {
  const initialTree = parseChannelMarkdown(text);
  const { protectedCodeRanges } = collectAstCodeRanges(text, initialTree);

  // Scan quote-aware HTML `<img ...>` outside protected code ranges first, and
  // mask those spans with equal-length spaces before AST image parsing so a
  // line-leading `<img ...>` cannot trigger a CommonMark Type-7 HTML block that
  // swallows subsequent `![alt](...)` lines.
  const htmlOccurrences: ImageOccurrence[] = [];
  const maskedChars = text.split("");
  HTML_IMG_TAG_RE.lastIndex = 0;
  let tagMatch: RegExpExecArray | null;
  while ((tagMatch = HTML_IMG_TAG_RE.exec(text)) !== null) {
    const start = tagMatch.index;
    const end = start + tagMatch[0].length;
    if (startsInsideCodeRange(start, protectedCodeRanges)) {
      continue;
    }
    const srcM = HTML_SRC_ATTR_RE.exec(tagMatch[0]);
    const rawSrc = srcM ? (srcM[1] ?? srcM[2] ?? srcM[3] ?? "") : "";
    const altM = HTML_ALT_ATTR_RE.exec(tagMatch[0]);
    const rawAlt = altM ? (altM[1] ?? altM[2] ?? altM[3] ?? "") : "";
    htmlOccurrences.push({
      start,
      end,
      alt: unescapeHtmlBasic(rawAlt).trim(),
      dest: unescapeHtmlBasic(rawSrc).trim(),
      isHtmlImg: true,
    });
    for (let k = start; k < end; k += 1) {
      if (maskedChars[k] !== "\n" && maskedChars[k] !== "\r") {
        maskedChars[k] = " ";
      }
    }
  }

  const mdSource =
    htmlOccurrences.length > 0 ? maskedChars.join("") : text;
  const tree =
    htmlOccurrences.length > 0 ? parseChannelMarkdown(mdSource) : initialTree;

  const occurrences: ImageOccurrence[] = [...htmlOccurrences];

  const walk = (node: MdastNode): void => {
    if (node.type === "code" || node.type === "inlineCode") {
      return;
    }
    const offsets = getNodeOffsets(node);
    if (offsets && startsInsideCodeRange(offsets.start, protectedCodeRanges)) {
      return;
    }
    if (node.type === "image" && offsets) {
      const extracted = extractRawBracketLabel(
        text,
        offsets.start,
        offsets.end,
        true,
      );
      occurrences.push({
        start: offsets.start,
        end: offsets.end,
        alt: extracted?.label ?? node.alt ?? "",
        dest: typeof node.url === "string" ? node.url : "",
      });
      return;
    }
    if (Array.isArray(node.children)) {
      for (const child of node.children) {
        walk(child);
      }
    }
  };
  walk(tree);

  occurrences.sort((a, b) => a.start - b.start);
  return occurrences;
}

function applyTextEdits(
  text: string,
  edits: Array<{ start: number; end: number; replacement: string }>,
): string {
  if (edits.length === 0) return text;
  const sorted = [...edits].sort((a, b) => a.start - b.start);
  const parts: string[] = [];
  let cursor = 0;
  for (const edit of sorted) {
    const s = Math.max(cursor, edit.start);
    if (s > cursor) {
      parts.push(text.slice(cursor, s));
    }
    parts.push(edit.replacement);
    cursor = Math.max(cursor, edit.end);
  }
  if (cursor < text.length) {
    parts.push(text.slice(cursor));
  }
  return parts.join("");
}

/**
 * Replace markdown & HTML image destinations in `markdown` with the 64-byte
 * `FEISHU_GATEWAY_IMG_KEY_PROBE` for size reservation before sending.
 */
export function applyFeishuCardImageSizeProbeToMarkdown(
  markdown: string,
): string {
  if (!markdown || (!markdown.includes("![") && !/<img\b/i.test(markdown))) {
    return markdown;
  }
  const occurrences = collectMarkdownImageOccurrences(markdown);
  if (occurrences.length === 0) {
    return markdown;
  }
  const edits: Array<{ start: number; end: number; replacement: string }> = [];
  for (const occ of occurrences) {
    const cleanAlt = occ.alt.replace(/\]/g, "");
    edits.push({
      start: occ.start,
      end: occ.end,
      replacement: `![${cleanAlt}](${FEISHU_GATEWAY_IMG_KEY_PROBE})`,
    });
  }
  return applyTextEdits(markdown, edits);
}

function replaceCardImagesWithProbeForSize(node: unknown): unknown {
  if (Array.isArray(node)) {
    return node.map((item) => replaceCardImagesWithProbeForSize(item));
  }
  if (isRecord(node)) {
    if (node.tag === "__img__") {
      return {
        tag: "img",
        img_key: FEISHU_GATEWAY_IMG_KEY_PROBE,
        alt: isRecord(node.alt)
          ? node.alt
          : { tag: "plain_text", content: typeof node.alt === "string" ? node.alt : "" },
        mode: "fit_horizontal",
        preview: true,
      };
    }
    const isMd = node.tag === "markdown";
    const out: Record<string, unknown> = {};
    for (const [k, v] of Object.entries(node)) {
      if (isMd && k === "content" && typeof v === "string") {
        out[k] = applyFeishuCardImageSizeProbeToMarkdown(v);
      } else {
        out[k] = replaceCardImagesWithProbeForSize(v);
      }
    }
    return out;
  }
  return node;
}

/**
 * Measure a Feishu Card 2.0 object's UTF-8 byte length after applying the
 * 64-byte image key probe to `__img__` and markdown/HTML inline images.
 */
export function feishuCardGatewayUtf8Bytes(
  card: Record<string, unknown>,
): number {
  return Buffer.byteLength(
    JSON.stringify(replaceCardImagesWithProbeForSize(card)),
    "utf8",
  );
}

function rewriteFeishuCardMarkdownValue(
  value: unknown,
  webBaseUrl: string,
  threadId: string | null,
  workspaceId: string | null = null,
): { value: unknown; changed: boolean } {
  if (Array.isArray(value)) {
    let changed = false;
    const next = value.map((item) => {
      const res = rewriteFeishuCardMarkdownValue(
        item,
        webBaseUrl,
        threadId,
        workspaceId,
      );
      if (res.changed) changed = true;
      return res.value;
    });
    return { value: changed ? next : value, changed };
  }
  if (!isRecord(value)) {
    return { value, changed: false };
  }
  const tag = typeof value.tag === "string" ? value.tag.toLowerCase() : "";
  let changed = false;
  const out: Record<string, unknown> = { ...value };
  if (
    (tag === "markdown" || tag === "lark_md") &&
    typeof out.content === "string" &&
    out.content.length > 0
  ) {
    const rewritten = rewriteSandboxLinks(
      out.content,
      webBaseUrl,
      threadId,
      workspaceId,
      null,
      { preserveImageSyntax: tag === "markdown" },
    );
    if (rewritten !== out.content) {
      out.content = rewritten;
      changed = true;
    }
  }
  for (const key of ["body", "elements", "columns", "text", "extra", "fields"]) {
    if (key in out) {
      const res = rewriteFeishuCardMarkdownValue(
        out[key],
        webBaseUrl,
        threadId,
        workspaceId,
      );
      if (res.changed) {
        out[key] = res.value;
        changed = true;
      }
    }
  }
  return { value: changed ? out : value, changed };
}

/**
 * Rewrite sandbox links inside a Feishu Card 2.0 payload while preserving inline
 * image syntax on `tag: "markdown"` nodes and staying within `FEISHU_CARD_MAX_BYTES`.
 */
export function rewriteFeishuCardLinksWithinBudget(
  card: Record<string, unknown>,
  webBaseUrl: string,
  threadId: string | null,
  workspaceId: string | null = null,
): Record<string, unknown> {
  const withLinks = rewriteFeishuCardMarkdownValue(
    card,
    webBaseUrl,
    threadId,
    workspaceId,
  );
  if (!withLinks.changed) {
    return card;
  }
  const candidate = withLinks.value as Record<string, unknown>;
  if (feishuCardGatewayUtf8Bytes(candidate) <= FEISHU_CARD_MAX_BYTES) {
    return candidate;
  }
  if (threadId || workspaceId) {
    const degraded = rewriteFeishuCardMarkdownValue(card, webBaseUrl, null, null);
    if (degraded.changed) {
      const fallback = degraded.value as Record<string, unknown>;
      if (feishuCardGatewayUtf8Bytes(fallback) <= FEISHU_CARD_MAX_BYTES) {
        return fallback;
      }
    }
  }
  return card;
}

/**
 * Shared AST + quote-aware `<img>` stripper for minimal fallback cards
 * (reused by `card-normalize.ts`, closing 620-line edge cases ③ & ④) with
 * unconditional ticket stripping.
 */
export function stripFeishuMarkdownImagesForMinimalCard(text: string): string {
  const occurrences = collectMarkdownImageOccurrences(text);
  const edits: Array<{ start: number; end: number; replacement: string }> = [];
  for (const occ of occurrences) {
    const cleanAlt = occ.isHtmlImg ? "" : stripFeishuTicketsFromText(occ.alt).trim();
    edits.push({
      start: occ.start,
      end: occ.end,
      replacement: occ.isHtmlImg ? "" : (cleanAlt || MINIMAL_CARD_IMAGE_FALLBACK),
    });
  }
  // Reference-style images become their alt text; link reference definitions
  // stay so ordinary `[text][id]` / `[id]` links keep working.
  const result = applyTextEdits(text, edits).replace(
    /!\[([^\]]*)\]\[([^\]]*)\]/g,
    (_m, alt: string) => stripFeishuTicketsFromText(alt).trim() || MINIMAL_CARD_IMAGE_FALLBACK,
  );
  return stripFeishuTicketsFromText(result)
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}

/**
 * For Feishu `post` rich-text sends (when `shouldUseFeishuCard` is false):
 * strip all tickets unconditionally and restore preserved image syntax
 * `![alt](url)` back to plain markdown text links `[alt](url)` (or alt text).
 */
export function convertPreservedImagesToLinksForPost(text: string): string {
  const ticketless = stripFeishuTicketsFromText(text);
  if (!ticketless.includes("![") && !/<img\b/i.test(ticketless)) {
    return ticketless;
  }
  const occurrences = collectMarkdownImageOccurrences(ticketless);
  if (occurrences.length === 0) {
    return ticketless;
  }
  const edits: Array<{ start: number; end: number; replacement: string }> = [];
  for (const occ of occurrences) {
    const safeDest = stripFeishuTicketsFromText(occ.dest).trim();
    const label = occ.alt.trim() || "图片";
    const replacement = /^https?:\/\//i.test(safeDest)
      ? `[${label}](${safeDest})`
      : label;
    edits.push({ start: occ.start, end: occ.end, replacement });
  }
  return stripFeishuTicketsFromText(applyTextEdits(ticketless, edits));
}

/**
 * Return true iff the actual outbound card contains any image component:
 * a `tag: "img"` element (including `SendCardOptions.images` expansions) or
 * any inline markdown / HTML image in a `tag: "markdown"` node.
 */
export function feishuCardHasImageComponents(
  card: Record<string, unknown>,
): boolean {
  const walk = (node: unknown): boolean => {
    if (Array.isArray(node)) {
      return node.some((item) => walk(item));
    }
    if (isRecord(node)) {
      if (node.tag === "img") {
        return true;
      }
      if (node.tag === "markdown" && typeof node.content === "string") {
        if (
          node.content.includes("![") ||
          /<img\b/i.test(node.content)
        ) {
          const occurrences = collectMarkdownImageOccurrences(node.content);
          if (occurrences.length > 0) {
            return true;
          }
        }
      }
      return Object.values(node).some((v) => walk(v));
    }
    return false;
  };
  return walk(card);
}

function degradeMarkdownImagesToShortText(text: string): string {
  const occurrences = collectMarkdownImageOccurrences(text);
  if (occurrences.length === 0) {
    return stripFeishuTicketsFromText(text);
  }
  const edits: Array<{ start: number; end: number; replacement: string }> = [];
  for (const occ of occurrences) {
    const safeUrl = /^https?:\/\//i.test(occ.dest)
      ? stripFeishuTicketsFromText(occ.dest)
      : null;
    edits.push({
      start: occ.start,
      end: occ.end,
      replacement: formatSingleImageFallbackText(occ.alt, safeUrl),
    });
  }
  return stripFeishuTicketsFromText(applyTextEdits(text, edits));
}

/**
 * Replace EVERY image component in a card (`tag: "img"`, markdown images,
 * reference images, HTML `<img>`, and `lark_md` images) with <= 64-byte short
 * text while preserving tables, code blocks, headers, and collapsible panels.
 */
export function degradeAllFeishuCardImagesToShortText(
  card: Record<string, unknown>,
): Record<string, unknown> {
  const walk = (node: unknown): unknown => {
    if (Array.isArray(node)) {
      return node.map((item) => walk(item));
    }
    if (isRecord(node)) {
      if (node.tag === "img") {
        return {
          tag: "markdown",
          content: FEISHU_CARD_IMAGE_FALLBACK_TEXT,
        };
      }
      const isMdOrLarkMd =
        node.tag === "markdown" || node.tag === "lark_md";
      const out: Record<string, unknown> = {};
      for (const [k, v] of Object.entries(node)) {
        if (isMdOrLarkMd && k === "content" && typeof v === "string") {
          out[k] = degradeMarkdownImagesToShortText(v);
        } else {
          out[k] = walk(v);
        }
      }
      return out;
    }
    if (typeof node === "string") {
      return stripFeishuTicketsFromText(node);
    }
    return node;
  };
  return stripFeishuTicketsFromCard(walk(card) as Record<string, unknown>);
}

export interface FeishuCardImageResolveContext {
  client: Lark.Client;
  backendClient?: BackendClient;
  appId?: string;
  deliveryKey?: string | null;
  deliveryAttempt?: number;
  webBaseUrl?: string | null;
  threadId?: string | null;
  workspaceId?: string | null;
  logger?: SubsystemLogger;
  /** Optional validated `__img__` placeholder buffers sharing the same per-card budget. */
  placeholderImages?: ReadonlyMap<string, Buffer>;
}

interface CardImagePhaseState {
  usedCacheKeys: Set<string>;
  perCallPathResults: Map<string, Promise<string | null>>;
  processedUniquePaths: Set<string>;
  activeCount: number;
  waitQueue: Array<() => void>;
  timedOut: boolean;
  abortController: AbortController;
  deadlinePromise: Promise<null>;
  leaseError: unknown;
  cleanup: () => void;
}

function createCardImagePhaseState(): CardImagePhaseState {
  const abortController = new AbortController();
  let resolveDeadline!: (value: null) => void;
  const deadlinePromise = new Promise<null>((resolve) => {
    resolveDeadline = resolve;
  });
  const state: CardImagePhaseState = {
    usedCacheKeys: new Set<string>(),
    perCallPathResults: new Map<string, Promise<string | null>>(),
    processedUniquePaths: new Set<string>(),
    activeCount: 0,
    waitQueue: [],
    timedOut: false,
    abortController,
    deadlinePromise,
    leaseError: null,
    cleanup: () => undefined,
  };
  const wakeAllWaiters = (): void => {
    while (state.waitQueue.length > 0) {
      state.waitQueue.shift()?.();
    }
  };
  const timer = setTimeout(() => {
    state.timedOut = true;
    abortController.abort();
    wakeAllWaiters();
    resolveDeadline(null);
  }, FEISHU_CARD_IMAGE_PHASE_TIMEOUT_MS);
  state.cleanup = () => {
    clearTimeout(timer);
    wakeAllWaiters();
  };
  return state;
}

async function acquireImageSlot(state: CardImagePhaseState): Promise<boolean> {
  if (state.timedOut || state.leaseError !== null) {
    return false;
  }
  if (state.activeCount < FEISHU_CARD_IMAGE_MAX_CONCURRENCY) {
    state.activeCount += 1;
    return true;
  }
  return new Promise<boolean>((resolve) => {
    state.waitQueue.push(() => {
      if (state.timedOut || state.leaseError !== null) {
        resolve(false);
        return;
      }
      state.activeCount += 1;
      resolve(true);
    });
  });
}

function releaseImageSlot(state: CardImagePhaseState): void {
  state.activeCount = Math.max(0, state.activeCount - 1);
  if (state.timedOut || state.leaseError !== null) {
    while (state.waitQueue.length > 0) {
      state.waitQueue.shift()?.();
    }
    return;
  }
  const next = state.waitQueue.shift();
  if (next) {
    next();
  }
}

/**
 * Per-adapter in-process `img_key` cache + in-flight upload deduplicator.
 * Cache keys are `${feishuAppId}:${sha256Hex(imageBytes)}`.
 */
export class FeishuCardImageUploader {
  private readonly imgKeyCache = new Map<string, string>();
  private readonly inFlightUploads = new Map<string, Promise<string>>();

  invalidateCacheKeys(keys: Iterable<string>): void {
    for (const key of keys) {
      this.imgKeyCache.delete(key);
    }
  }

  private async downloadAndUploadOne(
    path: string,
    ctx: FeishuCardImageResolveContext,
    state: CardImagePhaseState,
  ): Promise<string | null> {
    if (
      !ctx.backendClient?.downloadCardMedia ||
      !ctx.deliveryKey ||
      typeof ctx.deliveryAttempt !== "number" ||
      !Number.isInteger(ctx.deliveryAttempt) ||
      ctx.deliveryAttempt < 1
    ) {
      return null;
    }
    const acquired = await acquireImageSlot(state);
    if (!acquired) {
      if (state.leaseError !== null) {
        throw state.leaseError;
      }
      return null;
    }
    try {
      const downloaded = await ctx.backendClient.downloadCardMedia({
        deliveryKey: ctx.deliveryKey,
        deliveryAttempt: ctx.deliveryAttempt,
        path,
        maxBytes: FEISHU_MAX_IMAGE_UPLOAD_BYTES,
        signal: state.abortController.signal,
      });
      if (state.timedOut) {
        return null;
      }
      if (
        !downloaded.content ||
        downloaded.content.byteLength === 0 ||
        downloaded.content.byteLength > FEISHU_MAX_IMAGE_UPLOAD_BYTES
      ) {
        return null;
      }
      return await this.uploadImageCached(downloaded.content, ctx, state);
    } catch (err) {
      if (isStaleGatewayEpochError(err)) {
        state.leaseError = err;
        state.abortController.abort();
        while (state.waitQueue.length > 0) {
          state.waitQueue.shift()?.();
        }
        throw err;
      }
      ctx.logger?.warn("feishu_card_inline_image_degraded", {
        path,
        error: err instanceof Error ? err.message : String(err),
      });
      return null;
    } finally {
      releaseImageSlot(state);
    }
  }

  private async resolveMarkdownInlineImagesWithState(
    markdown: string,
    ctx: FeishuCardImageResolveContext,
    state: CardImagePhaseState,
  ): Promise<{ markdown: string; usedCacheKeys: Set<string> }> {
    try {
      const occurrences = collectMarkdownImageOccurrences(markdown);
      if (occurrences.length === 0) {
        return {
          markdown: stripFeishuTicketsFromText(markdown),
          usedCacheKeys: state.usedCacheKeys,
        };
      }
      const canFetch = Boolean(
        ctx.backendClient?.downloadCardMedia &&
          ctx.deliveryKey &&
          typeof ctx.deliveryAttempt === "number" &&
          Number.isInteger(ctx.deliveryAttempt) &&
          ctx.deliveryAttempt >= 1,
      );

      const edits: Array<{ start: number; end: number; replacement: string }> =
        [];
      const resolvedReplacements = await Promise.all(
        occurrences.map(async (occ) => {
          const target = extractCardMediaPathFromImageDest(occ.dest, {
            webBaseUrl: ctx.webBaseUrl,
            threadId: ctx.threadId,
            workspaceId: ctx.workspaceId,
          });
          if (!target) {
            return formatSingleImageFallbackText(occ.alt, null);
          }
          if (target.kind === "existing_img_key") {
            const cleanAlt = occ.alt.replace(/\]/g, "");
            return `![${cleanAlt}](${target.imgKey})`;
          }
          if (!canFetch || state.timedOut) {
            return formatSingleImageFallbackText(
              occ.alt,
              target.safeFallbackUrl ?? null,
            );
          }
          let p = state.perCallPathResults.get(target.path);
          if (!p) {
            if (state.processedUniquePaths.size >= FEISHU_CARD_MAX_UNIQUE_IMAGES) {
              return formatSingleImageFallbackText(
                occ.alt,
                target.safeFallbackUrl ?? null,
              );
            }
            state.processedUniquePaths.add(target.path);
            p = this.downloadAndUploadOne(target.path, ctx, state);
            // Avoid unhandled rejection if deadline wins before another consumer awaits p.
            p.catch(() => undefined);
            state.perCallPathResults.set(target.path, p);
          }
          const imgKey = await Promise.race([p, state.deadlinePromise]);
          if (state.leaseError !== null) {
            throw state.leaseError;
          }
          if (imgKey) {
            const cleanAlt = occ.alt.replace(/\]/g, "");
            return `![${cleanAlt}](${imgKey})`;
          }
          return formatSingleImageFallbackText(
            occ.alt,
            target.safeFallbackUrl ?? null,
          );
        }),
      );

      if (state.leaseError !== null) {
        throw state.leaseError;
      }

      for (let i = 0; i < occurrences.length; i += 1) {
        const occ = occurrences[i]!;
        edits.push({
          start: occ.start,
          end: occ.end,
          replacement: resolvedReplacements[i]!,
        });
      }
      return {
        markdown: stripFeishuTicketsFromText(applyTextEdits(markdown, edits)),
        usedCacheKeys: state.usedCacheKeys,
      };
    } catch (err) {
      if (isStaleGatewayEpochError(err)) {
        throw err;
      }
      ctx.logger?.warn("feishu_card_inline_image_parse_failed", {
        error: err instanceof Error ? err.message : String(err),
      });
      return {
        markdown: stripFeishuTicketsFromText(markdown),
        usedCacheKeys: state.usedCacheKeys,
      };
    }
  }

  async resolveMarkdownInlineImages(
    markdown: string,
    ctx: FeishuCardImageResolveContext,
  ): Promise<{ markdown: string; usedCacheKeys: Set<string> }> {
    const state = createCardImagePhaseState();
    try {
      return await this.resolveMarkdownInlineImagesWithState(
        markdown,
        ctx,
        state,
      );
    } finally {
      state.cleanup();
    }
  }

  /**
   * Upload image bytes once per `${appId}:${sha256}`: reuse a cached `img_key`
   * or join an in-flight upload. Shared by inline images and `__img__` placeholders.
   */
  private uploadImageCached(
    image: Buffer,
    ctx: FeishuCardImageResolveContext,
    state: CardImagePhaseState,
  ): Promise<string> {
    const sha256Hex = createHash("sha256").update(image).digest("hex");
    const appScope = (ctx.appId ?? "").trim() || "default";
    const cacheKey = `${appScope}:${sha256Hex}`;
    state.usedCacheKeys.add(cacheKey);
    const cached = this.imgKeyCache.get(cacheKey);
    if (cached) {
      return Promise.resolve(cached);
    }
    const existing = this.inFlightUploads.get(cacheKey);
    if (existing) {
      return existing;
    }
    const uploadPromise = uploadImageFeishu(ctx.client, {
      image,
      imageType: "message",
    }).then((res) => {
      if (!res.imageKey) {
        throw new Error("Feishu im.image.create returned empty imageKey");
      }
      this.imgKeyCache.set(cacheKey, res.imageKey);
      return res.imageKey;
    });
    this.inFlightUploads.set(cacheKey, uploadPromise);
    uploadPromise
      .finally(() => {
        this.inFlightUploads.delete(cacheKey);
      })
      .catch(() => undefined);
    return uploadPromise;
  }

  private async uploadPlaceholderWithBudget(
    placeholder: string,
    image: Buffer,
    ctx: FeishuCardImageResolveContext,
    state: CardImagePhaseState,
  ): Promise<string | null> {
    const budgetKey = `placeholder:${placeholder}`;
    if (state.timedOut || state.processedUniquePaths.size >= FEISHU_CARD_MAX_UNIQUE_IMAGES) {
      return null;
    }
    state.processedUniquePaths.add(budgetKey);
    const acquired = await acquireImageSlot(state);
    if (!acquired) {
      if (state.leaseError !== null) {
        throw state.leaseError;
      }
      return null;
    }
    try {
      const imageKey = await Promise.race([
        this.uploadImageCached(image, ctx, state),
        state.deadlinePromise,
      ]);
      if (state.timedOut) {
        return null;
      }
      return imageKey;
    } finally {
      releaseImageSlot(state);
    }
  }

  async resolveCardInlineImages(
    card: Record<string, unknown>,
    ctx: FeishuCardImageResolveContext,
  ): Promise<{ card: Record<string, unknown>; usedCacheKeys: Set<string> }> {
    const state = createCardImagePhaseState();
    const uploadedPlaceholderKeys = new Map<string, string>();
    const degradedPlaceholders = new Set<string>();

    try {
      // Upload `__img__` placeholders inside the SAME per-card budget (20 unique
      // images, concurrency 4, 20s deadline) before resolving markdown inline images.
      if (ctx.placeholderImages && ctx.placeholderImages.size > 0) {
        const entries = Array.from(ctx.placeholderImages.entries());
        await Promise.all(
          entries.map(async ([ph, buf]) => {
            const key = await this.uploadPlaceholderWithBudget(ph, buf, ctx, state);
            if (key) {
              uploadedPlaceholderKeys.set(ph, key);
            } else {
              degradedPlaceholders.add(ph);
            }
          }),
        );
      }

      const walk = async (node: unknown): Promise<unknown> => {
        if (Array.isArray(node)) {
          return Promise.all(node.map((item) => walk(item)));
        }
        if (isRecord(node)) {
          if (node.tag === "__img__") {
            const ph = typeof node.path === "string" ? node.path.trim() : "";
            const imageKey = uploadedPlaceholderKeys.get(ph);
            if (imageKey) {
              const rawAlt = node.alt;
              const altObj = isRecord(rawAlt)
                ? structuredClone(rawAlt)
                : {
                    tag: "plain_text",
                    content: typeof rawAlt === "string" ? rawAlt : "",
                  };
              return {
                tag: "img",
                img_key: imageKey,
                alt: altObj,
                mode: "fit_horizontal",
                preview: true,
              };
            }
            if (degradedPlaceholders.has(ph)) {
              return {
                tag: "markdown",
                content: FEISHU_CARD_IMAGE_FALLBACK_TEXT,
              };
            }
          }
          const isMarkdown = node.tag === "markdown";
          const isLarkMd = node.tag === "lark_md";
          const out: Record<string, unknown> = {};
          for (const [k, v] of Object.entries(node)) {
            if (isMarkdown && k === "content" && typeof v === "string") {
              const res = await this.resolveMarkdownInlineImagesWithState(
                v,
                ctx,
                state,
              );
              out[k] = res.markdown;
            } else if (isLarkMd && k === "content" && typeof v === "string") {
              out[k] = degradeMarkdownImagesToShortText(v);
            } else {
              out[k] = await walk(v);
            }
          }
          return out;
        }
        if (typeof node === "string") {
          return stripFeishuTicketsFromText(node);
        }
        return node;
      };

      const walked = (await walk(card)) as Record<string, unknown>;
      if (state.leaseError !== null) {
        throw state.leaseError;
      }
      return {
        card: stripFeishuTicketsFromCard(walked),
        usedCacheKeys: state.usedCacheKeys,
      };
    } catch (err) {
      if (isStaleGatewayEpochError(err) || (ctx.placeholderImages && ctx.placeholderImages.size > 0 && uploadedPlaceholderKeys.size + degradedPlaceholders.size < ctx.placeholderImages.size)) {
        throw err;
      }
      ctx.logger?.warn("feishu_card_inline_image_card_walk_failed", {
        error: err instanceof Error ? err.message : String(err),
      });
      return {
        card: stripFeishuTicketsFromCard(card),
        usedCacheKeys: state.usedCacheKeys,
      };
    } finally {
      state.cleanup();
    }
  }
}
