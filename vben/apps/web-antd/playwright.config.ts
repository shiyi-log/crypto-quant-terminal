import { defineConfig } from '@playwright/test';

// 使用真实生产产物和隔离的合成接口响应；不启动服务，也不连接网络。
export default defineConfig({
  testDir: './e2e',
  forbidOnly: Boolean(process.env.CI),
  workers: 1,
  outputDir: '../../../output/playwright/refactor-ci',
  reporter: [
    ['list'],
    ['html', { open: 'never', outputFolder: '../../../output/playwright/refactor-ci-report' }],
  ],
  use: {
    baseURL: 'http://quant-e2e.invalid',
    browserName: 'chromium',
    headless: true,
    locale: 'zh-CN',
    timezoneId: 'UTC',
    trace: 'retain-on-failure',
    screenshot: 'only-on-failure',
    serviceWorkers: 'block',
  },
});
