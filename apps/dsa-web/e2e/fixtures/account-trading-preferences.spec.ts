import { expect, test } from '@playwright/test';

test('edits a single account profile and sends only the selected account ID to chat', async ({ page }) => {
  const accounts = [ { id: 12, name: '测试甲' }, { id: 23, name: '测试乙' } ].map(item =>
    ({ ...item, market: 'cn', base_currency: 'CNY', is_active: true }));
  const blank = { focus: '', approach: '', risk_notes: '', holding_period: null, single_position_limit_pct: null, stop_loss_pct: null };
  let profile = { ...blank };
  const putBodies: unknown[] = [];
  const chats: unknown[] = [];
  await page.addInitScript(() => localStorage.setItem('dsa.uiLanguage', 'zh'));
  await page.route('**/api/v1/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.endsWith('/accounts/23/trading-preferences')) {
      if (route.request().method() === 'PUT') {
        profile = route.request().postDataJSON();
        putBodies.push(profile);
      }
      return route.fulfill({ json: { account_id: 23, account_name: '测试乙', ...profile } });
    }
    if (path.endsWith('/agent/chat/stream')) {
      const payload = route.request().postDataJSON();
      chats.push(payload.context);
      const owner = { session_id: payload.session_id, request_id: payload.request_id, backend: 'litellm' };
      const events = [{ ...owner, type: 'accepted' }, { ...owner, type: 'done', success: true, content: '离线回答' }];
      return route.fulfill({ contentType: 'text/event-stream', body: events.map(e => 'data: ' + JSON.stringify(e) + '\n\n').join('') });
    }
    const json = path.endsWith('/auth/status') ? { authEnabled: false, loggedIn: true, setupState: 'no_password' }
      : path.endsWith('/portfolio/accounts') ? { accounts }
      : path.endsWith('/portfolio/snapshot') ? { currency: 'CNY', account_count: 2, accounts: [], total_market_value: 0 }
      : path.endsWith('/portfolio/risk') ? { concentration: { top_positions: [] }, drawdown: {}, stop_loss: { items: [] } }
      : path.endsWith('/agent/status') ? { backend: 'litellm', available: true }
      : { items: [], tasks: [], brokers: [], sessions: [], skills: [], checks: [], total: 0 };
    return route.fulfill({ json });
  });

  await page.goto('/portfolio');
  await page.getByRole('link', { name: '管理账户' }).click({ timeout: 20000 });
  await page.getByRole('button', { name: '交易偏好', exact: true }).click();
  await page.getByLabel('偏好所属账户').selectOption('23');
  await page.getByLabel('关注重点').fill('示例行业');
  await page.getByLabel('交易方法').fill('示例计划');
  await page.getByLabel('风险说明').fill('示例限制');
  await page.getByLabel('单只持仓上限（%）').fill('7.5');
  await page.setViewportSize({ width: 390, height: 844 });
  await page.getByRole('button', { name: '保存交易偏好' }).click();
  await expect(page.getByText('交易偏好已保存')).toBeVisible();
  expect(putBodies).toEqual([{ ...blank, focus: '示例行业', approach: '示例计划', risk_notes: '示例限制', single_position_limit_pct: 7.5 }]);

  await page.goto('/chat');
  const account = page.getByRole('combobox', { name: '问股账户' });
  await expect(account).toHaveValue('');
  await account.selectOption('23');
  expect(chats).toHaveLength(0);
  await page.locator('textarea').fill('示例问题');
  await page.getByRole('button', { name: '发送', exact: true }).click();
  await expect(page.getByText('离线回答')).toBeVisible();
  expect(chats).toEqual([{ portfolio_account_id: 23 }]);
  expect(putBodies).toHaveLength(1);
});
