import type { QuantDemoExecution } from '#/api/quant';

import { createApp, nextTick } from 'vue';

import { expect, it, vi } from 'vitest';

import { getQuantDemoSettings, saveQuantDemoSettings } from '#/api/quant';

import Settings from '../settings.vue';

vi.mock('@vben/icons', () => ({ IconifyIcon: () => null }));
vi.mock('#/api/quant', () => ({
  getQuantDemoSettings: vi.fn(),
  saveQuantDemoSettings: vi.fn(),
}));

async function mountSettings(
  read: boolean,
  submit: boolean,
  execution: QuantDemoExecution = {},
) {
  const saved = {
    account_read_enabled: read,
    configured: true,
    enabled: read,
    execution_blocker: 'demo_execution_not_composed',
    execution_ready: false,
    order_submission_enabled: submit,
    settings_revision: 'first',
    ...execution,
  };
  vi.mocked(getQuantDemoSettings).mockResolvedValue(saved);
  vi.mocked(saveQuantDemoSettings).mockImplementation(async (data) => ({
    ...saved,
    account_read_enabled: data.account_read_enabled,
    enabled: data.enabled,
    order_submission_enabled: data.order_submission_enabled,
    settings_revision: 'second',
  }));
  const root = document.createElement('div');
  document.body.append(root);
  const app = createApp(Settings);
  app.mount(root);
  await vi.waitFor(() => expect(root.querySelector('button')).toBeTruthy());
  const [readSwitch, submitSwitch] = root.querySelectorAll<HTMLInputElement>(
    'input[type=checkbox]',
  );
  const key = root.querySelector<HTMLInputElement>('input[autocomplete=off]');
  const save = root.querySelector<HTMLButtonElement>('.button--primary');
  if (!key || !readSwitch || !save || !submitSwitch) {
    app.unmount();
    root.remove();
    throw new Error('Demo 设置表单缺少控件');
  }
  return {
    key,
    read: readSwitch,
    root,
    save,
    submit: submitSwitch,
    unmount() {
      app.unmount();
      root.remove();
    },
  };
}

it.each([
  ['demo_execution_standby', true, '已接入，自动交易关闭'],
  ['demo_execution_recovery_required', true, '订单状态待核对'],
  ['demo_workflow_store_unavailable', false, '工作流存储不可用'],
  ['demo_credentials_unavailable', false, '账户凭据不可用'],
  ['demo_execution_not_composed', undefined, '执行服务未接入'],
  ['unknown', true, '暂时无法确认执行状态'],
] as const)('shows a safe Demo status for %s', async (blocker, composed, text) => {
  const { root, unmount } = await mountSettings(true, true, {
    execution_blocker: blocker,
    execution_composed: composed,
  });
  try {
    expect(root.textContent).toContain(text);
    expect(root.textContent).not.toContain('执行服务已就绪');
  } finally {
    unmount();
  }
});

it('requires a separate save to grant submission after re-enabling reads', async ({
  onTestFinished,
}) => {
  const { read, save, submit, unmount } = await mountSettings(false, false);
  onTestFinished(unmount);
  read.click();
  await nextTick();
  expect(submit.disabled).toBe(true);
  save.click();
  expect(saveQuantDemoSettings).toHaveBeenLastCalledWith({
    account_read_enabled: true,
    api_key: '',
    api_secret: '',
    enabled: true,
    order_submission_enabled: false,
  });
  await vi.waitFor(() => expect(submit.disabled).toBe(false));
  submit.click();
  save.click();
  expect(saveQuantDemoSettings).toHaveBeenLastCalledWith(
    expect.objectContaining({
      order_submission_enabled: true,
      settings_revision: 'second',
    }),
  );
});

it('clears permission when reads are turned off or credentials edited', async ({
  onTestFinished,
}) => {
  const { key, read, save, submit, unmount } = await mountSettings(true, true);
  onTestFinished(unmount);
  expect(submit.checked).toBe(true);
  read.click();
  await nextTick();
  expect(submit.disabled).toBe(true);
  read.click();
  await nextTick();
  expect(submit.checked).toBe(false);
  submit.click();
  await nextTick();
  expect(submit.checked).toBe(true);
  key.value = 'replacement';
  key.dispatchEvent(new Event('input'));
  await nextTick();
  expect(submit.disabled).toBe(true);
  expect(submit.checked).toBe(false);
  key.value = '';
  key.dispatchEvent(new Event('input'));
  await nextTick();
  expect(submit.checked).toBe(false);
  save.click();
  expect(saveQuantDemoSettings).toHaveBeenLastCalledWith(
    expect.objectContaining({ order_submission_enabled: false }),
  );
});
