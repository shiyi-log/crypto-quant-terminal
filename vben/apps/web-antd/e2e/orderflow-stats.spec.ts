import { expect, test } from '@playwright/test';

import { installDemoFixture } from './demo-fixture';

const path = '/api/quant/v1/market/orderflow/surge-stats';
const horizon = {
  actual_fee_rate: null,
  gross_return_mean: 0,
  mae_mean: -0.025,
  mfe_mean: 0.02,
  required_fee_rate: null,
  sample_count: 4,
  win_rate: 0.25,
};
const summary = {
  ...horizon,
  horizons: { '5m': horizon, '30m': horizon, '1h': horizon, '4h': horizon },
  invalid: 1,
  known: 4,
  matured: 4,
  statistics_horizon: '1h',
  total: 8,
  unknown: 3,
};

test('订单流统计深链接需登录，交易对筛选只读取版本化接口', async ({ page }) => {
  const fixture = await installDemoFixture(page);
  await page.addInitScript(() =>
    sessionStorage.setItem('ft_manual_logout', '1'),
  );
  fixture.reads.set(path, {
    ...summary,
    by_pair: [],
    limitations: [],
    market: 'futures',
    method_version: 'orderflow-volume-surge-v1',
    pairs: {},
    summary,
    timeframe: '5m',
    warmup: {},
  });

  await page.goto('/#/market/orderflow-stats');
  await expect(page).toHaveURL(/#\/auth\/login\?/);
  expect(fixture.readRequests).not.toContain(path);

  const form = page.getByRole('form', { name: '用户名密码登录' });
  await form.locator('[autocomplete=username]').fill('synthetic-test-user');
  await form
    .locator('[autocomplete=current-password]')
    .fill('synthetic-test-password');
  await form.getByRole('button', { exact: true, name: '登录' }).click();
  await expect(page).toHaveURL(/#\/market\/orderflow-stats$/);
  await expect(
    page.getByRole('heading', { exact: true, name: '订单流统计' }),
  ).toBeVisible();

  const row = page.getByRole('row', { name: /^5m / });
  await expect(
    row.getByRole('cell', { exact: true, name: '0.00%' }),
  ).toBeVisible();
  await expect(
    row.getByRole('cell', { exact: true, name: '未知' }),
  ).toBeVisible();
  await page.getByLabel('交易对').selectOption('ETH/USDT:USDT');
  await expect
    .poll(() => fixture.readRequests)
    .toContain(path + '?pair=ETH%2FUSDT%3AUSDT');
  expect(fixture.mutations).toEqual([]);
  expect(fixture.pageErrors).toEqual([]);
  expect(fixture.unexpected).toEqual([]);
});

test('原订单流入口仍使用静态演示且不读取统计', async ({ page }) => {
  const fixture = await installDemoFixture(page);

  await page.goto('/#/quant/orderflow');
  await expect(page).toHaveURL(/#\/quant\/demo-preview\?/);
  await expect(
    page.getByRole('status').getByText('本地演示数据', { exact: true }),
  ).toBeVisible();
  expect(fixture.readRequests).toEqual([]);
  expect(fixture.authRequests).toEqual([]);
  expect(fixture.unexpected).toEqual([]);
});
