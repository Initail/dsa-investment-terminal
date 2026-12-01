import { expect, test } from '@playwright/test';
import { readFile } from 'node:fs/promises';

test('exports the complete selected reply locally at desktop and mobile widths', async ({ page }, info) => {
  const session = 'local-share-fixture';
  const answer = [
    '## 区间表现', '', '| 项目 | 上周 | 本周 |', '| --- | ---: | ---: |', '| 收盘 | 11 | 12 |',
    '', '```text', 'sample: 12.00', '```', '',
    '![走势图说明](https://images.example.invalid/private.png)', '',
    ...Array.from({ length: 28 }, (_, i) => `第 ${i + 1} 行验证完整回答。` + '\n'), '**已核对全文末行**',
  ].join('\n');
  const messages = [
    { id: 'q', role: 'user', content: '仅本机可见的提问' },
    { id: 'answer', role: 'assistant', content: answer },
  ];
  const writes: string[] = [];
  let remoteImages = 0;
  await page.addInitScript((id) => {
    localStorage.setItem('dsa_chat_session_id', id);
    Object.defineProperty(navigator, 'clipboard', {
      configurable: true, value: { write: async (items: ClipboardItem[]) => {
        const blob = await items[0].getType('image/png');
        document.body.dataset.copiedPngBytes = String(blob.size);
      } },
    });
  }, session);
  await page.route('https://images.example.invalid/**', (route) => { remoteImages++; return route.abort(); });
  await page.route('**/api/v1/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (route.request().method() !== 'GET') writes.push(path);
    let json: unknown = { items: [], total: 0 };
    if (path.endsWith('/auth/status')) json = { authEnabled: false, loggedIn: true };
    if (path.endsWith('/agent/status')) json = { backend: 'litellm', available: true };
    if (path.endsWith('/agent/skills')) json = { skills: [], default_skill_id: null };
    if (path.endsWith('/chat/sessions')) json = { sessions: [{ session_id: session, title: '图片导出', message_count: 2 }] };
    if (path.endsWith('/chat/sessions/' + session)) json = {
      session_id: session, session_generation: 'saved', session_state_version: 1, active_stock_context: null,
      session_state: { selected_skill_ids: [] }, messages,
    };
    await route.fulfill({ json });
  });
  await page.setViewportSize({ width: 1280, height: 800 });
  await page.goto('/chat');
  const button = page.getByRole('button', { name: '下载 PNG' });
  await expect(button).toBeVisible();
  await expect.poll(() => remoteImages).toBe(1);
  const remoteBeforeExport = remoteImages;
  const output = await Promise.all([page.waitForEvent('download'), button.click()]).then(([d]) => d);
  expect(output.suggestedFilename()).toMatch(/^assistant-message-.+\.png$/);
  const file = info.outputPath('answer.png');
  await output.saveAs(file);
  const bytes = await readFile(file);
  expect(bytes.subarray(1, 4).toString()).toBe('PNG');
  expect(bytes.readUInt32BE(16)).toBe(1600);
  expect(bytes.readUInt32BE(20)).toBeGreaterThan(1800);
  expect(bytes.length).toBeGreaterThan(30000);
  expect(remoteImages).toBe(remoteBeforeExport);
  await page.setViewportSize({ width: 390, height: 844 });
  const actions = page.locator('.chat-message-actions');
  const fits = await actions.evaluate((group) => {
    const bubble = group.closest('.chat-bubble-ai')!.getBoundingClientRect();
    return Array.from(group.querySelectorAll('button')).every((b) => {
      const rect = b.getBoundingClientRect();
      return rect.left >= bubble.left && rect.right <= Math.min(bubble.right, window.innerWidth);
    });
  });
  expect(fits).toBe(true);
  await page.getByRole('button', { name: '复制 PNG' }).click();
  await expect(page.getByRole('status').filter({ hasText: '图片已复制' })).toBeVisible();
  expect(await page.locator('body').getAttribute('data-copied-png-bytes')).toBe(String(bytes.length));
  const markdown = await Promise.all([
    page.waitForEvent('download'), page.getByRole('button', { name: '导出此条消息为 Markdown' }).click(),
  ]).then(([d]) => d);
  const markdownFile = info.outputPath('answer.md');
  await markdown.saveAs(markdownFile);
  const content = await readFile(markdownFile, 'utf8');
  expect(content).toContain(answer);
  expect(content).not.toContain(messages[0].content);
  expect(remoteImages).toBe(remoteBeforeExport);
  expect(writes).toEqual([]);
});
