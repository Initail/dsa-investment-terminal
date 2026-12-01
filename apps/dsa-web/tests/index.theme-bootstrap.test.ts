// @vitest-environment node

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { runInNewContext } from 'node:vm';
import { describe, expect, it } from 'vitest';

describe('index.html theme bootstrap', () => {
  it.each([
    [null, true, 'light'], ['light', true, 'light'], ['dark', false, 'dark'],
    ['system', true, 'dark'], ['system', false, 'light'],
  ])('applies %s with OS dark=%s before React mounts', (stored, osDark, expected) => {
    const indexHtml = readFileSync(resolve(__dirname, '..', 'index.html'), 'utf8');
    const script = indexHtml.match(/<script>([\s\S]+?)<\/script>/)![1];
    const classes = new Set<string>();
    const root = { style: { colorScheme: '' }, classList: {
      remove: (...names: string[]) => names.forEach((name) => classes.delete(name)),
      add: (name: string) => classes.add(name),
    } };
    runInNewContext(script, {
      document: { documentElement: root }, localStorage: { getItem: () => stored },
      matchMedia: () => ({ matches: osDark }),
    });
    expect([...classes]).toEqual([expected]);
    expect(root.style.colorScheme).toBe(expected);
  });
});
