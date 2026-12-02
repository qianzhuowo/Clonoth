// <tts voice="" instruction="" backend="">text</tts> parser for the Web chat.
// Same rules as clonoth_sdk/speech.py; both are checked against
// tests/data/tts_markup_cases.json so the two parsers cannot drift.
export interface TtsSegment {
  text: string;
  voice: string;
  instruction: string;
  backend: string;
}

const INLINE_CODE_RE = /(`+)(?!`)([^\n]*?)(?<!`)\1(?!`)/g;
const FENCE_OPEN_RE = /^ {0,3}(`{3,}|~{3,})(.*)$/;
const TAG_RE = /<tts\b([^>]*)>|<\/tts\s*>/gi;
const ATTR_RE = /([A-Za-z_][\w-]*)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'>]+))/g;
const ATTRS = new Set(['voice', 'instruction', 'backend']);
const ENTITIES: Array<[string, string]> = [['&quot;', '"'], ['&#39;', "'"], ['&apos;', "'"], ['&lt;', '<'], ['&gt;', '>'], ['&amp;', '&']];

type Token = { kind: 'text'; value: string } | { kind: 'open'; value: string } | { kind: 'close' };

function unescape(value: string): string {
  return ENTITIES.reduce((out, [entity, char]) => out.split(entity).join(char), value);
}

function attributes(raw: string): Partial<TtsSegment> {
  const out: Record<string, string> = {};
  for (const m of raw.matchAll(ATTR_RE)) {
    const name = m[1].toLowerCase();
    if (ATTRS.has(name)) out[name] = unescape(m[2] ?? m[3] ?? m[4] ?? '').trim();
  }
  if (out.backend) out.backend = out.backend.toLowerCase();
  return out;
}

function tagTokens(chunk: string, out: Token[]) {
  let pos = 0;
  for (const m of chunk.matchAll(TAG_RE)) {
    const start = m.index ?? 0;
    if (start > pos) out.push({ kind: 'text', value: chunk.slice(pos, start) });
    out.push(m[0][1] === '/' ? { kind: 'close' } : { kind: 'open', value: m[1] || '' });
    pos = start + m[0].length;
  }
  if (pos < chunk.length) out.push({ kind: 'text', value: chunk.slice(pos) });
}

/** Fenced code blocks, same rules as clonoth_sdk/markdown_code.py: [piece, isCode] covering the text. */
function splitFences(text: string): Array<[string, boolean]> {
  const pieces: Array<[string, boolean]> = [];
  let pos = 0;
  let last = 0;
  let open: { start: number; marker: string } | null = null;
  while (pos < text.length) {
    const newline = text.indexOf('\n', pos);
    const lineEnd = newline < 0 ? text.length : newline;
    const line = text.slice(pos, lineEnd).replace(/\r$/, '');
    if (!open) {
      const m = FENCE_OPEN_RE.exec(line);
      if (m && !(m[1][0] === '`' && m[2].includes('`'))) open = { start: pos, marker: m[1] };
    } else {
      const stripped = line.replace(/[ \t]+$/, '');
      const body = stripped.replace(/^ +/, '');
      if (stripped.length - body.length <= 3 && body.length >= open.marker.length && body === open.marker[0].repeat(body.length)) {
        if (open.start > last) pieces.push([text.slice(last, open.start), false]);
        pieces.push([text.slice(open.start, lineEnd), true]);
        last = lineEnd;
        open = null;
      }
    }
    pos = lineEnd + 1;
  }
  if (open) {
    if (open.start > last) pieces.push([text.slice(last, open.start), false]);
    pieces.push([text.slice(open.start), true]);
  } else if (last < text.length) {
    pieces.push([text.slice(last), false]);
  }
  return pieces;
}

function tokens(text: string): Token[] {
  const out: Token[] = [];
  for (const [piece, isCode] of splitFences(text)) {
    if (isCode) {
      out.push({ kind: 'text', value: piece });
      continue;
    }
    let pos = 0;
    for (const m of piece.matchAll(INLINE_CODE_RE)) {
      const start = m.index ?? 0;
      tagTokens(piece.slice(pos, start), out);
      out.push({ kind: 'text', value: m[0] });
      pos = start + m[0].length;
    }
    tagTokens(piece.slice(pos), out);
  }
  return out;
}

/** Display text without markers, plus the segments to speak in order. */
export function parseTtsSegments(text: string): { display: string; segments: TtsSegment[] } {
  const display: string[] = [];
  const segments: TtsSegment[] = [];
  let depth = 0;
  let attrs: Partial<TtsSegment> = {};
  let buf: string[] = [];
  for (const token of tokens(text || '')) {
    if (token.kind === 'text') {
      display.push(token.value);
      if (depth) buf.push(token.value);
    } else if (token.kind === 'open') {
      if (depth === 0) {
        attrs = attributes(token.value);
        buf = [];
      }
      depth += 1;
    } else if (depth) {
      depth -= 1;
      if (depth === 0) {
        const spoken = buf.join('').trim();
        if (spoken) segments.push({ text: spoken, voice: '', instruction: '', backend: '', ...attrs });
      }
    }
  }
  return { display: display.join('').trim(), segments };
}
