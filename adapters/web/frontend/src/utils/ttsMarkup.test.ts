import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

import { parseTtsSegments, type TtsSegment } from './ttsMarkup';

interface MarkupCase {
  name: string;
  input: string;
  display: string;
  segments: TtsSegment[];
}

// Shared with tests/test_speech_markup.py (clonoth_sdk/speech.py).
const CASES = JSON.parse(
  readFileSync(fileURLToPath(new URL('../../../../../tests/data/tts_markup_cases.json', import.meta.url)), 'utf8'),
) as MarkupCase[];

describe('parseTtsSegments', () => {
  it.each(CASES.map((c) => [c.name, c] as const))('%s', (_name, c) => {
    const out = parseTtsSegments(c.input);
    expect(out.display).toBe(c.display);
    expect(out.segments).toEqual(c.segments);
  });
});
