import { expect, test } from '@playwright/test';

test('Shanghai Electric offers both listings and keeps the original question after reload', async ({ page }, testInfo) => {
  const question = '重点分析下：上海电气';
  const session = 'shanghai-electric';
  const generation = 'existing-session';
  const messages = [{ id: 'initial', role: 'user', content: '分析600519', created_at: null }];
  const sent: Array<{ message: string; session_generation: string }> = [];
  let active = { stock_code: '600519', canonical_id: 'sh600519', stock_name: '贵州茅台', asset_type: 'stock' };
  const state = () => ({
    active_stock_context: active, session_id: session, session_state_version: sent.length + 1,
    session_generation: generation, session_state: { selected_skill_ids: [] },
  });
  await page.addInitScript((id) => localStorage.setItem('dsa_chat_session_id', id), session);
  await page.route('**/api/v1/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    let json: unknown = { items: [], total: 0 };
    if (path.endsWith('/auth/status')) json = { authEnabled: false, loggedIn: true };
    if (path.endsWith('/agent/status')) json = { backend: 'litellm', available: true };
    if (path.endsWith('/agent/skills')) json = { skills: [], default_skill_id: null };
    if (path.endsWith('/chat/sessions')) json = { sessions: [{
      session_id: session, title: '分析600519', message_count: messages.length, created_at: null, last_active: null,
    }] };
    if (path.endsWith('/chat/sessions/' + session)) json = { ...state(), messages };
    if (path.endsWith('/chat/stream')) {
      const payload = route.request().postDataJSON();
      sent.push(payload);
      active = { stock_code: 'HK02727', canonical_id: 'HK02727', stock_name: '上海电气', asset_type: 'stock' };
      messages.push({ id: 'question', role: 'user', content: payload.message, created_at: null });
      const events = [
        { type: 'accepted', backend: 'litellm', request_id: payload.request_id, ...state() },
        { type: 'done', success: true, content: '已收到指定标的。' },
      ];
      await route.fulfill({ contentType: 'text/event-stream',
        body: events.map((e) => `data: ${JSON.stringify(e)}\n\n`).join('') });
      return;
    }
    await route.fulfill({ json });
  });
  await Promise.all([page.waitForResponse((r) => new URL(r.url()).pathname === '/stocks.index.json'), page.goto('/chat')]);
  await expect(page.getByLabel('当前讨论对象')).toContainText('600519');
  await page.getByRole('textbox').fill(question);
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await expect(page.getByRole('button', { name: /A股.*601727\.SH/ })).toBeVisible();
  const hk = page.getByRole('button', { name: /港股.*02727\.HK/ });
  await expect(hk).toBeVisible();
  expect(sent).toHaveLength(0);
  await page.screenshot({ path: testInfo.outputPath('shanghai-electric-listings.png'), animations: 'disabled' });
  await hk.click();
  await expect(page.getByLabel('当前讨论对象')).toContainText('HK02727');
  expect(sent).toHaveLength(1);
  expect(sent[0]).toMatchObject({ message: expect.stringContaining('切换到 02727.HK'), session_generation: generation });
  await expect(page.locator('.chat-bubble-user').getByText(question, { exact: true })).toBeVisible();
  await page.reload();
  await expect(page.getByLabel('当前讨论对象')).toContainText('HK02727');
  await expect(page.locator('.chat-bubble-user').getByText(question, { exact: true })).toBeVisible();
  expect(sent).toHaveLength(1);
});
