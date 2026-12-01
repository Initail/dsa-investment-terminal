import { expect, test } from '@playwright/test';

test('shows the statistics used by each saved review, including verified zero and unavailable values', async ({ page }, testInfo) => {
  page.on('pageerror', (error) => { throw error; });
  await page.addInitScript(() => localStorage.setItem('dsa.uiLanguage', 'zh'));
  const sample = {
    region: 'cn', root_title: '大盘复盘', generated_at: '2026-11-29T08:20:00',
    sections: [{ title: '盘面总览', markdown: '浏览器测试复盘正文' }],
    indices: [{ code: '000001', name: '上证指数', current: 3606.4868 }],
  };
  await page.route('**/api/v1/**', async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === '/api/v1/auth/status') return route.fulfill({ json: { authEnabled: false, loggedIn: true, setupState: 'no_password' } });
    const task = path.match(/^\/api\/v1\/history\/(partial|legacy|verified)$/)?.[1];
    if (task) {
      const payload = task === 'legacy' ? { ...sample, date: '2026-11-28' } : task === 'verified' ? {
        ...sample, date: '2026-11-27',
        breadth: { trade_date: '2026-11-27', up_count: 5025, down_count: 181, flat_count: 13,
          limit_up_count: 435, limit_down_count: 1, total_amount: 20019.06, turnover_unit: '亿元',
          turnover_change_pct: 51.82, previous_turnover_trade_date: '2026-11-26',
          sources: ['乐咕乐股·沪深A股市场赚钱效应', 'sse_szse_official'],
          field_sources: { up_count: '乐咕乐股·沪深A股市场赚钱效应', total_amount: 'sse_szse_official' } },
      } : {
        ...sample, date: '2026-11-27',
        breadth: { trade_date: '2026-11-27', up_count: 123, down_count: null, flat_count: 0,
          limit_up_count: 0, limit_down_count: null, total_amount: 210.45, turnover_unit: '亿元',
          sources: ['测试交易所', '测试行情源'], field_sources: { total_amount: '测试交易所', limit_up_count: '测试行情源' } },
      };
      return route.fulfill({ json: {
        meta: { id: 1, query_id: task, stock_code: 'MARKET', stock_name: '大盘复盘', report_type: 'market_review', report_language: 'zh' },
        summary: {}, details: { context_snapshot: { market_review_payload: payload } },
      } });
    }
    return route.fulfill({ json: { items: [], accounts: [], tasks: [], skills: [], total: 0, ready: true, checks: [] } });
  });

  await page.goto('/?reportTask=partial');
  await page.getByTestId('home-dashboard-scroll').waitFor({ timeout: 20000 });
  await expect(page.getByText('2026-11-27', { exact: true })).toBeVisible();
  const stats = page.locator('dl').filter({ has: page.getByText('平盘家数', { exact: true }) });
  const value = (label: string) => stats.locator('div').filter({ has: page.getByText(label, { exact: true }) }).locator('dd');
  await expect(value('平盘家数')).toHaveText('0');
  await expect(value('下跌家数')).toHaveText('—');
  await expect(value('涨停/跌停')).toHaveText('0 / —');
  await expect(value('成交额')).toHaveText('210.45 亿元');
  const sources = page.locator('summary').filter({ hasText: '数据来源' });
  await sources.focus();
  await page.keyboard.press('Enter');
  await expect(page.getByText('成交额 · 测试交易所')).toBeVisible();
  for (const width of [1280, 390]) {
    await page.setViewportSize({ width, height: 850 });
    expect(await stats.evaluate(el => el.scrollWidth - el.clientWidth)).toBeLessThanOrEqual(1);
    const image = testInfo.outputPath(`market-review-stats-${width}.png`);
    await stats.locator('..').screenshot({ path: image, animations: 'disabled' });
    await testInfo.attach(`Market breadth at ${width}px`, { path: image, contentType: 'image/png' });
  }

  await page.goto('/?reportTask=legacy');
  await expect(page.getByText('暂无数据', { exact: true })).toBeVisible();
  await expect(page.getByText('上证指数', { exact: true })).toBeVisible();
  await expect(page.getByText('交易日', { exact: true })).toHaveCount(0);
  await expect(page.getByText('210.45 亿元')).toHaveCount(0);

  await page.goto('/?reportTask=verified');
  await expect(page.getByText('较 2026-11-26 +51.82%')).toBeVisible();
  await expect(value('成交额')).toContainText('20019.06 亿元');
  await expect(value('上涨家数')).toHaveText('5025');
  await expect(value('涨停/跌停')).toHaveText('435 / 1');
  await page.setViewportSize({ width: 1440, height: 850 });
  const image = testInfo.outputPath('verified-session-2026-11-27.png');
  await stats.locator('..').screenshot({ path: image, animations: 'disabled' });
  await testInfo.attach('Verified trading session', { path: image, contentType: 'image/png' });
});
