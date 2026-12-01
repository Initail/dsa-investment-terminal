import { expect, test } from '@playwright/test';

declare global {
  interface Window { csvFixtureUploads: FormData[] }
}

test('previews the selected CSV before an explicit commit to the displayed account', async ({ page }) => {
  const account = { id: 32, name: '合成账户', broker: '财信证券', market: 'cn', base_currency: 'CNY', is_active: true };
  const requests: string[] = [];
  const contents = '成交日期,证券代码,成交数量\n2026-11-27,600000,100';
  await page.addInitScript(() => {
    localStorage.setItem('dsa.uiLanguage', 'zh');
    // Chromium omits file-backed post data in intercepted requests. Observe the native body before transport.
    window.csvFixtureUploads = [];
    const send = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.send = function(body) {
      if (body instanceof FormData && body.has('file')) window.csvFixtureUploads.push(body);
      return send.call(this, body);
    };
  });
  await page.route('**/api/v1/**', async route => {
    const path = new URL(route.request().url()).pathname;
    if (path.includes('/imports/csv/') && route.request().method() === 'POST') {
      const body = await page.evaluate(async () => {
        const form = window.csvFixtureUploads.at(-1)!;
        const file = form.get('file') as File;
        return { name: file.name, text: await file.text(), broker: form.get('broker'), account: form.get('account_id'), dryRun: form.get('dry_run') };
      });
      expect(body.name).toBe('fixture.csv');
      expect(body.text).toBe(contents);
      expect(body.broker).toBe('caixin');
      if (path.endsWith('/parse')) {
        requests.push('parse');
        return route.fulfill({ json: { broker: 'caixin', record_count: 1, skipped_count: 0, error_count: 0, records: [], errors: [] } });
      }
      expect(body.account).toBe('32');
      const dryRun = body.dryRun === 'true';
      requests.push(dryRun ? 'preview' : 'commit');
      return route.fulfill({ json: { account_id: 32, record_count: 1, inserted_count: 1,
        duplicate_count: 0, failed_count: 0, errors: [], dry_run: dryRun } });
    }
    const json = path.endsWith('/auth/status') ? { authEnabled: false, loggedIn: true, setupState: 'no_password' }
      : path.endsWith('/portfolio/accounts') ? { accounts: [account] }
      : path.endsWith('/portfolio/imports/csv/brokers') ? { brokers: [{ broker: 'caixin', aliases: [], display_name: '财信' }] }
      : path.endsWith('/portfolio/snapshot') ? { currency: 'CNY', account_count: 1, accounts: [], total_market_value: 0 }
      : path.endsWith('/portfolio/risk') ? { concentration: { top_positions: [] }, drawdown: {}, stop_loss: { items: [] } }
      : { items: [], tasks: [], brokers: [], accounts: [], checks: [], total: 0 };
    return route.fulfill({ json });
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/portfolio');
  await page.getByRole('link', { name: '导入成交' }).click({ timeout: 20000 });
  await expect(page).toHaveURL(/#portfolio-csv-title$/);
  const card = page.getByRole('region', { name: '券商 CSV 导入' });
  await card.getByLabel('导入账户').selectOption('32');
  await expect(card.getByLabel('券商格式')).toHaveValue('caixin');
  await card.getByLabel('选择 CSV 文件').setInputFiles({ name: 'fixture.csv', mimeType: 'text/csv', buffer: Buffer.from(contents) });
  await expect(card.getByText('fixture.csv')).toBeVisible();
  const confirm = card.getByRole('button', { name: '确认导入' });
  await expect(confirm).toBeDisabled();
  await card.getByRole('button', { name: '预演导入' }).click();
  await expect(card.getByText(/预计新增 1 条/)).toBeVisible();
  expect(requests).toEqual(['parse', 'preview']);
  await confirm.click();
  await expect(card.getByText(/已写入 1 条/)).toBeVisible();
  await expect(confirm).toBeDisabled();
  expect(requests).toEqual(['parse', 'preview', 'commit']);
});

