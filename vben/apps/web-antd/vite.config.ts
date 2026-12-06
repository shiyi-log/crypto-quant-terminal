import { defineConfig } from '@vben/vite-config';
import { readFile } from 'node:fs/promises';

async function readQuantProjectVersion() {
  const projectToml = await readFile(
    new URL('../../../pyproject.toml', import.meta.url),
    'utf8',
  );
  let inProjectSection = false;
  let version: string | undefined;

  for (const line of projectToml.split(/\r?\n/)) {
    if (line.startsWith('[')) {
      inProjectSection = line.trim() === '[project]';
      continue;
    }
    if (!inProjectSection) continue;
    const match = line.match(/^\s*version\s*=\s*"([^"]+)"\s*$/);
    if (match) {
      version = match[1];
      break;
    }
  }

  if (!version) {
    throw new Error('无法从 pyproject.toml 的 [project] 段读取项目版本');
  }

  return version;
}

export default defineConfig(async (config) => {
  const quantVersion = await readQuantProjectVersion();
  // 手动启动 Vite 时，从 manage.py status auth 确认端口后显式传入。
  const authPort =
    config?.command === 'serve' ? process.env.QUANT_DEV_AUTH_PORT : undefined;
  if (
    authPort !== undefined &&
    (!/^\d{4}$/.test(authPort) || +authPort < 8888 || +authPort > 9000)
  ) {
    throw new Error('QUANT_DEV_AUTH_PORT 必须是 8888–9000 内的认证服务端口');
  }

  return {
    application: {},
    vite: {
      // 演示页显示与后端发布同步的版本，不使用 Vben 管理模板自身版本。
      define: {
        'import.meta.env.VITE_QUANT_VERSION': JSON.stringify(quantVersion),
      },
      server: {
        host: '127.0.0.1',
        proxy: authPort
          ? {
              '/ftapi': {
                changeOrigin: true,
                rewrite: (path) => path.replace(/^\/ftapi/, ''),
                target: 'http://127.0.0.1:' + authPort,
                ws: true,
              },
            }
          : undefined,
      },
    },
  };
});
