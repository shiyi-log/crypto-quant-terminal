import { defineConfig } from '@vben/vite-config';

export default defineConfig(async () => ({
  application: {
    archiver: false,
    devtools: false,
    i18n: false,
    injectAppLoading: false,
    injectGlobalScss: false,
    nitroMock: false,
    print: false,
    pwa: false,
    vxeTableLazyImport: false,
  },
}));
