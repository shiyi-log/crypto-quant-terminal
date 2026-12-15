import { createApp, nextTick } from 'vue';

import { expect, it, vi } from 'vitest';

import { getQuantDemoSettings, saveQuantDemoSettings } from '#/api/quant';

import Settings from '../settings.vue';

vi.mock('@vben/icons', () => ({ IconifyIcon: () => null }));
vi.mock('#/api/quant', () => ({
  getQuantDemoSettings: vi.fn(),
  saveQuantDemoSettings: vi.fn(),
}));

async function mountSettings(read: boolean, submit: boolean) {
  const saved = {
    account_read_enabled: read,
    configured: true,
    enabled: read,
    execution_blocker: 'demo_execution_not_composed',
    execution_ready: false,
    order_submission_enabled: submit,
    settings_revision: 'first',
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
  const inputs = root.querySelectorAll<HTMLInputElement>(
    'input[type=checkbox]',
  );
  return {
    key: root.querySelector<HTMLInputElement>('input[autocomplete=off]')!,
    read: inputs[0]!,
    save: root.querySelector<HTMLButtonElement>('.button--primary')!,
    submit: inputs[1]!,
    unmount() {
      app.unmount();
      root.remove();
    },
  };
}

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
