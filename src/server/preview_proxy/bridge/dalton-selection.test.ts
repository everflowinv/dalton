// @vitest-environment node
// DALTON-HOOK(selection-bounds): the block a selection sits in bounds its
// highlight in Safari, only while there is one.
import { readFileSync } from 'node:fs';
import { createRequire } from 'node:module';
import { resolve } from 'node:path';
import { expect, it } from 'vitest';

const PART = readFileSync(resolve(__dirname, 'dalton-selection.js'), 'utf8');
const { JSDOM } = createRequire(resolve(__dirname, '../../../../web/package.json'))('jsdom') as {
  JSDOM: new (html: string, options: object) => { window: Window & typeof globalThis };
};

function page(safari: boolean) {
  const { window: w } = new JSDOM(
    '<!doctype html><body><main><p id="a">first line</p><p id="b">second line</p></main><p id="c">after</p></body>',
    { runScripts: 'outside-only', pretendToBeVisual: true },
  );
  Object.defineProperty(w, 'CSS', { value: { supports: () => safari } });
  w.eval(PART);
  const main = w.document.querySelector('main')!;
  const text = (id: string) => w.document.getElementById(id)!.firstChild!;
  const select = async (from: string, to: string) => {
    w.getSelection()!.setBaseAndExtent(text(from), 1, text(to), 3);
    await new Promise((done) => setTimeout(done, 5));
    return main.style.position;
  };
  return { w, main, select };
}

it('bounds a selection by the column that holds it, and lets go after', async () => {
  const { w, main, select } = page(true);
  expect(await select('a', 'b')).toBe('relative');
  expect(await select('a', 'c')).toBe('');
  expect(await select('a', 'b')).toBe('relative');
  w.getSelection()!.removeAllRanges();
  await new Promise((done) => setTimeout(done, 5));
  expect(main.style.position).toBe('');
});

it('leaves a page alone in other browsers', async () => {
  expect(await page(false).select('a', 'b')).toBe('');
});
