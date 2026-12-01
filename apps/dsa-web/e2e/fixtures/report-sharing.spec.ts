import { expect, test } from '@playwright/test';

test('report sharing stays visible and keyboard accessible in the reader and rejects an older poster response', async ({ page }) => {
  const id = 311;
  const query = 'offline-share-fixture';
  const body = '# An offline report\n\nThe complete saved report.';
  const meta = { id, query_id: query, stock_code: 'TEST', stock_name: 'Example', report_type: 'detailed',
    created_at: '2026-11-27T18:00:00Z', report_language: 'en' };
  let reportRequests = 0;
  await page.addInitScript(() => { localStorage.setItem('dsa.uiLanguage', 'en'); });
  await page.route('**/api/v1/**', async route => {
    const url = new URL(route.request().url());
    switch (url.pathname) {
      case '/api/v1/auth/status':
        return route.fulfill({ json: { authEnabled: false, loggedIn: true, setupState: 'no_password' } });
      case '/api/v1/system/config/setup/status':
        return route.fulfill({ json: { ready: true, checks: [] } });
      case `/api/v1/history/${query}`:
        return route.fulfill({ json: { meta, summary: { sentiment_score: 55, analysis_summary: 'Offline report' } } });
      case `/api/v1/history/${id}/markdown`:
        return route.fulfill({ json: { content: body } });
      case `/api/v1/history/${id}/share-image`: {
        expect(url.searchParams.get('layout')).toBe('report');
        reportRequests++;
        return route.fulfill({ contentType: 'image/png', headers: { 'X-DSA-Share-Layout': reportRequests === 1 ? 'poster' : 'report' },
          body: Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aLmkAAAAASUVORK5CYII=', 'base64') });
      }
      default: return route.fulfill({ json: { items: [], accounts: [], tasks: [], skills: [], total: 0 } });
    }
  });

  await page.goto('/?reportTask=' + query);
  await page.getByTestId('home-dashboard-scroll').waitFor({ timeout: 20000 });
  await page.getByRole('button', { name: /full analysis report/i }).click();
  const drawer = page.getByRole('dialog');
  const trigger = drawer.getByRole('button', { name: 'Share', exact: true });
  const menu = drawer.getByRole('menu', { name: 'Share report' });
  for (const width of [1440, 390]) {
    await page.setViewportSize({ width, height: 740 });
    await trigger.focus();
    await page.keyboard.press('ArrowDown');
    await expect(menu.getByRole('menuitem', { name: 'Copy Plain Text' })).toBeFocused();
    await page.keyboard.press('End');
    await expect(menu.getByRole('menuitem', { name: 'Full report screenshot (PNG)' })).toBeFocused();
    const box = await menu.boundingBox();
    expect(box).not.toBeNull();
    expect(box!.x).toBeGreaterThanOrEqual(0);
    expect(box!.x + box!.width).toBeLessThanOrEqual(width + 1);
    expect(box!.y + box!.height).toBeLessThanOrEqual(741);
    await page.keyboard.press('Escape');
    await expect(menu).toHaveCount(0);
    await expect(trigger).toBeFocused();
  }
  await trigger.click();
  const full = menu.getByRole('menuitem', { name: 'Full report screenshot (PNG)' });
  await full.click();
  await expect(menu.getByRole('alert')).toContainText('Update the server');
  await expect(menu.getByRole('menuitem', { name: 'Download Markdown (.md)' })).toBeEnabled();
  await full.click();
  const result = page.waitForEvent('download');
  await menu.getByRole('menuitem', { name: 'Download PNG' }).click();
  expect((await result).suggestedFilename()).toBe('Example-TEST-311-report.png');
  await expect(menu).toBeVisible();
  await drawer.getByRole('heading', { name: 'Full Analysis Report', exact: true }).first().click();
  await expect(menu).toHaveCount(0);
  expect(reportRequests).toBe(2);
});
