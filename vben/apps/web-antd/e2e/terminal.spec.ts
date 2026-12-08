import type { Page, TestInfo } from '@playwright/test';

import { expect, test as base } from '@playwright/test';

import { account, serveTerminal } from './terminal-fixture';

const test = base.extend<{ terminal: Awaited<ReturnType<typeof serveTerminal>> }>({
  terminal: async ({ page }, use) => {
    const errors: string[] = [];
    page.on('pageerror', (error) => errors.push(error.message));
    const state = await serveTerminal(page);
    await use(state);
    expect(state.unexpected, '所有请求均应由同源静态资源或只读夹具响应').toEqual([]);
    expect(errors, '生产构建页面不应产生未处理异常').toEqual([]);
  },
});

async function signIn(page: Page, password = account.password) {
  await page.getByLabel('用户名').fill(account.username);
  await page.getByLabel('密码', { exact: true }).fill(password);
  await page.getByRole('button', { name: /^登 *录$/ }).click();
}

async function assertNoPageOverflow(page: Page) {
  await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth - innerWidth)).toBeLessThanOrEqual(0);
}

async function capture(page: Page, info: TestInfo, name: string) {
  const path = info.outputPath(name + '.png');
  await page.screenshot({ path, fullPage: true, animations: 'disabled' });
  await info.attach(name, { path, contentType: 'image/png' });
}

test('生产桌面端要求真实会话合同，并显示快照和空归档', async ({ page, terminal }, info) => {
  await page.setViewportSize({ width: 1440, height: 1000 });
  await page.goto('/#/market');
  await expect(page).toHaveURL(/[/]login$/);
  await expect(page.getByRole('heading', { name: '登录工作台' })).toBeVisible();
  await expect(page.getByLabel('用户名')).toHaveValue('');
  await expect(page.getByLabel('密码', { exact: true })).toHaveValue('');
  expect(terminal.requests).toEqual([]);
  await capture(page, info, 'login-desktop');

  await signIn(page, 'synthetic-invalid-password');
  await expect(page.getByRole('alert')).toContainText('用户名或密码错误');
  await expect(page.getByLabel('密码', { exact: true })).toBeFocused();
  await signIn(page);
  await expect(page).toHaveURL(/[/]market$/);
  await expect(page.getByRole('heading', { name: '市场行情' })).toBeVisible();
  await expect(page.getByText('快照已读取', { exact: true })).toBeVisible();
  await expect(page.getByRole('table')).toContainText('91,326.00');
  await expect(page.getByText('最近 K 线起始时间', { exact: true })).toBeVisible();
  await assertNoPageOverflow(page);
  await capture(page, info, 'market-desktop');

  await page.getByLabel('交易对').selectOption('ETH/USDT:USDT');
  await expect(page.getByRole('table')).toContainText('3,326.00');
  await page.getByLabel('数据来源').selectOption('archive');
  await expect(page.getByText('没有归档行情', { exact: true })).toBeVisible();
  await expect(page.getByText('本地 PostgreSQL', { exact: true })).toBeVisible();
  await expect(page.getByRole('table')).toHaveCount(0);
  expect(terminal.requests).toEqual([
    'POST /auth/login', 'POST /auth/login', 'GET /api/locals/klines',
    'GET /api/locals/klines', 'GET /api/locals/ohlcv',
  ]);
});

test('503 保留旧行情，403 隐藏数据，认证失联可重试，401 清除会话', async ({ page, terminal }) => {
  await page.goto('/');
  await expect(page.getByRole('heading', { name: '登录工作台' })).toBeVisible();
  await signIn(page);
  await expect(page.getByText('快照已读取', { exact: true })).toBeVisible();

  terminal.live = 503;
  await page.getByRole('button', { name: '刷新行情' }).click();
  await expect(page.getByText('行情已过期', { exact: true })).toBeVisible();
  await expect(page.getByRole('table')).toContainText('91,326.00');
  await expect(page).toHaveURL(/[/]market$/);

  terminal.live = 403;
  await page.getByRole('button', { name: '刷新行情' }).click();
  await expect(page.getByText('没有行情读取权限', { exact: true })).toBeVisible();
  await expect(page.getByRole('table')).toHaveCount(0);
  await expect(page).toHaveURL(/[/]market$/);

  terminal.identity = 503;
  terminal.live = 200;
  await page.reload();
  await expect(page.getByRole('heading', { name: '暂时无法验证会话' })).toBeVisible();
  await expect(page.getByRole('table')).toHaveCount(0);
  terminal.identity = 200;
  await page.getByRole('button', { name: '重试验证' }).click();
  await expect(page.getByText('快照已读取', { exact: true })).toBeVisible();
  await expect(page.getByText(account.username, { exact: true })).toBeVisible();
  expect(terminal.requests.filter((request) => request === 'GET /auth/me')).toHaveLength(2);

  terminal.live = 401;
  await page.getByRole('button', { name: '刷新行情' }).click();
  await expect(page).toHaveURL(/[/]login$/);
  await expect(page.getByRole('alert')).toContainText('会话已过期');
  await expect(page.getByRole('table')).toHaveCount(0);
  const before = [...terminal.requests];
  await page.reload();
  await expect(page.getByRole('heading', { name: '登录工作台' })).toBeVisible();
  expect(terminal.requests).toEqual(before);
});

test('390 像素的深色视图支持键盘跳转并能退出', async ({ page, terminal }, info) => {
  await page.emulateMedia({ colorScheme: 'dark', reducedMotion: 'reduce' });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto('/');
  await expect(page.getByRole('heading', { name: '登录工作台' })).toBeVisible();
  await assertNoPageOverflow(page);
  await capture(page, info, 'login-mobile-dark');
  await signIn(page);
  await expect(page.getByText('快照已读取', { exact: true })).toBeVisible();
  await assertNoPageOverflow(page);
  await capture(page, info, 'market-mobile-dark');

  await page.reload();
  await expect(page.getByText('快照已读取', { exact: true })).toBeVisible();
  await page.keyboard.press('Tab');
  await expect(page.getByRole('link', { name: '跳到行情内容' })).toBeFocused();
  await page.keyboard.press('Enter');
  await expect(page.getByRole('main')).toBeFocused();

  const logout = page.waitForResponse((response) => new URL(response.url()).pathname === '/auth/logout');
  await page.getByRole('button', { name: '退出登录' }).click();
  expect((await logout).status()).toBe(200);
  await expect(page.getByRole('heading', { name: '登录工作台' })).toBeVisible();
  expect(terminal.requests).toContain('POST /auth/logout');
});
