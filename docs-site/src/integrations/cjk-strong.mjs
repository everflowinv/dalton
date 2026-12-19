/**
 * Build-time CJK emphasis compatibility transform for Astro 7 / Sätteri.
 *
 * CommonMark 0.31.2 left/right-flanking delimiter rules reject `**` when it sits
 * between a CJK (non-whitespace, non-punctuation) character and Unicode
 * punctuation/symbols — e.g. `介绍**独立核心安装（Standalone Core）**的能力` or
 * `点**「忘记密码？」**` — leaving literal `**` or inverted `<strong>` tags.
 *
 * Rewriting only those CommonMark-failing `**...**` pairs to `<strong>...</strong>`
 * before Sätteri compiles `.mdx`/`.md` fixes the entire site without switching away
 * from Sätteri or adding npm dependencies, while keeping source Markdown and
 * generated `.md` siblings untouched.
 */

const WHITESPACE_RE = /\s/;
const PUNCT_OR_SYMBOL_RE = /[\p{P}\p{S}]/u;
const ESM_LINE_RE = /^(?:import|export)\s+/;

function isWs(ch) {
  return !ch || WHITESPACE_RE.test(ch);
}

function isPunct(ch) {
  return Boolean(ch) && PUNCT_OR_SYMBOL_RE.test(ch);
}

function prevChar(str, index) {
  if (index <= 0) return '';
  const code = str.charCodeAt(index - 1);
  if (code >= 0xdc00 && code <= 0xdfff && index >= 2) {
    const hi = str.charCodeAt(index - 2);
    if (hi >= 0xd800 && hi <= 0xdbff) {
      return str.slice(index - 2, index);
    }
  }
  return str[index - 1];
}

function nextChar(str, index) {
  if (index >= str.length) return '';
  const code = str.charCodeAt(index);
  if (code >= 0xd800 && code <= 0xdbff && index + 1 < str.length) {
    const lo = str.charCodeAt(index + 1);
    if (lo >= 0xdc00 && lo <= 0xdfff) {
      return str.slice(index, index + 2);
    }
  }
  return str[index];
}

function skipTag(line, start) {
  let quote = '';
  for (let i = start + 1; i < line.length; i += 1) {
    const ch = line[i];
    if (quote) {
      if (ch === quote && line[i - 1] !== '\\') quote = '';
    } else if (ch === '"' || ch === "'") {
      quote = ch;
    } else if (ch === '>') {
      return i + 1;
    }
  }
  return -1;
}

function rewriteLine(line) {
  if (!line.includes('**')) return line;
  if (ESM_LINE_RE.test(line.trimStart())) return line;

  const delimiters = [];
  let i = 0;
  while (i < line.length) {
    const ch = line[i];

    // Escaped character
    if (ch === '\\' && i + 1 < line.length) {
      i += 2;
      continue;
    }

    // Inline code span (matching exact backtick run length)
    if (ch === '`') {
      let ticks = 1;
      while (i + ticks < line.length && line[i + ticks] === '`') ticks += 1;
      let j = i + ticks;
      let closed = -1;
      while (j < line.length) {
        if (line[j] === '`') {
          let run = 1;
          while (j + run < line.length && line[j + run] === '`') run += 1;
          if (run === ticks) {
            closed = j + run;
            break;
          }
          j += run;
        } else {
          j += 1;
        }
      }
      i = closed > 0 ? closed : i + ticks;
      continue;
    }

    // JSX comment `{/* ... */}`
    if (ch === '{' && line.startsWith('{/*', i)) {
      const end = line.indexOf('*/}', i + 3);
      if (end >= 0) {
        i = end + 3;
        continue;
      }
    }

    // HTML comment `<!-- ... -->`
    if (ch === '<' && line.startsWith('<!--', i)) {
      const end = line.indexOf('-->', i + 4);
      if (end >= 0) {
        i = end + 3;
        continue;
      }
    }

    // HTML / JSX tag `<Tag ...>` or `</Tag>`
    if (ch === '<' && i + 1 < line.length && /[A-Za-z/!]/.test(line[i + 1])) {
      const end = skipTag(line, i);
      if (end > 0) {
        i = end;
        continue;
      }
    }

    // Asterisk delimiter run: only exact `**` (length 2)
    if (ch === '*') {
      let run = 1;
      while (i + run < line.length && line[i + run] === '*') run += 1;
      if (run === 2) {
        const before = prevChar(line, i);
        const after = nextChar(line, i + 2);
        const canOpen = Boolean(after) && !isWs(after);
        const canClose = Boolean(before) && !isWs(before);
        const openFails = canOpen && !isWs(before) && !isPunct(before) && isPunct(after);
        const closeFails = canClose && isPunct(before) && !isWs(after) && !isPunct(after);
        delimiters.push({ pos: i, canOpen, canClose, openFails, closeFails });
      }
      i += run;
      continue;
    }

    i += 1;
  }

  if (delimiters.length < 2) return line;

  const replacements = [];
  let open = null;
  for (const d of delimiters) {
    if (open === null) {
      if (d.canOpen) open = d;
      continue;
    }
    if (d.canClose && d.pos > open.pos + 2) {
      if (open.openFails || d.closeFails) {
        replacements.push({ pos: open.pos, text: '<strong>' });
        replacements.push({ pos: d.pos, text: '</strong>' });
      }
      open = null;
    } else if (d.canOpen) {
      open = d;
    }
  }

  if (replacements.length === 0) return line;

  let out = '';
  let cursor = 0;
  for (const r of replacements) {
    out += line.slice(cursor, r.pos) + r.text;
    cursor = r.pos + 2;
  }
  out += line.slice(cursor);
  return out;
}

export function rewriteCjkStrong(body) {
  if (!body || !body.includes('**')) return body;

  const parts = body.split(/(\r?\n)/);
  let openFence = null;
  let changed = false;

  for (let i = 0; i < parts.length; i += 2) {
    const line = parts[i];
    if (openFence === null) {
      const fenceMatch = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
      if (fenceMatch && (fenceMatch[1][0] === '~' || !fenceMatch[2].includes('`'))) {
        openFence = { char: fenceMatch[1][0], len: fenceMatch[1].length };
        continue;
      }
      const next = rewriteLine(line);
      if (next !== line) {
        parts[i] = next;
        changed = true;
      }
    } else {
      const closeMatch = line.match(/^ {0,3}(`{3,}|~{3,})[ \t]*$/);
      if (
        closeMatch &&
        closeMatch[1][0] === openFence.char &&
        closeMatch[1].length >= openFence.len
      ) {
        openFence = null;
      }
    }
  }

  return changed ? parts.join('') : body;
}
