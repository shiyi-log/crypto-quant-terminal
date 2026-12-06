# 前端开发与验收

量化页面只有一套源码：`vben/apps/web-antd/` 使用 Vue 3、TypeScript 和 Ant Design Vue。`vben/apps/backend-mock/` 仅用于开发；公共组件、表单和偏好放在 Vben 共享包，页面业务保留在量化应用内。后端路由及跨层依赖见[开发接口](../DEVELOPMENT_INTERFACES.md)。

## 依赖、运行和部署

Node.js 版本由 `vben/.node-version` 指定，pnpm 版本由 `vben/package.json` 的 `packageManager` 指定。从仓库根目录安装锁定依赖并构建：

```sh
pnpm --dir vben install --frozen-lockfile
uv run python run.py build
```

`run.py build` 先检查类型，再生产构建并发布静态文件。源码构建输出为 `vben/apps/web-antd/dist/`，本机服务使用生成的 `web/`，发布归档使用 `web-dist/`。生成目录不提交。浏览器优先经同源代理访问后端，避免固定后端端口。站点启动、实际端口和日志使用[运维入口](../OPERATIONS.md)。

仅在需要 Vite 热更新时运行开发服务器。先用 `uv run python run.py status auth` 确认本工作区认证代理的实际端口，再将该端口传给 `QUANT_DEV_AUTH_PORT`；Vite 只接受 `8888–9000` 内的值，开发代理映射 `/ftapi`。开发服务器独立于托管前端，认证代理端口改变后重启 Vite。测试和 CI 使用公开的 `vben/apps/web-antd/.env.example` 默认值，不读取私有配置。

## 交互与数据契约

- 环境、数据采样时间、数据来源、风险状态先于收益。演示值必须明示为样例；缺失、过期、部分加载和未知值不得用零或“成功”代替。
- 受理、成交、原生保护和对账是不同状态；不能把请求响应当作成交或批准。演示页面不发送交易请求，操作资格遵循后端风险边界。
- 刷新期间保留上次已知且明确标注的事实；会话或任务切换时丢弃迟到的旧响应。订单与验收查询以发起请求时的会话为准。
- Decimal 权益、价格及数量保留接口字符串精度，不用 JS 浮点把长金额截短。金额右对齐，状态以文字配合颜色或图标表达。
- 桌面工作区保留导航、核心图表/表格和常驻风险证据；窄屏采用可访问的导航与视图切换，表格自身可横向滚动。保持键盘焦点可见、Escape 返回焦点及减少动态效果偏好；不为加载、失败或权限状态添加假的认证或修复入口。

## 合入前验证

```sh
pnpm --dir vben run test:unit
pnpm --dir vben/apps/web-antd typecheck
pnpm --dir vben build:antd
pnpm --dir vben/apps/web-antd exec playwright install chromium
pnpm --dir vben/apps/web-antd run test:e2e
```

CI 在隔离 runner 安装锁定的 Chromium 及系统依赖。Playwright 从真实生产 `dist` 读取内容，覆盖桌面 1920/1440、平板 768 和手机 390 的布局，以及认证、读取失败、迟到响应、精度和工作区导航。夹具拦截外部及未预期请求，只使用本地合成数据；不启动托管服务，也不证明真实交易或资金验收。浏览器截图、HTML 报告和失败 trace 放在 `output/playwright/` 下，由 CI 归档。

设计原型和历史页面验收见[重构前的文档快照](https://github.com/shiyi-log/crypto-quant-terminal/tree/9f590794c091cfb47ddda5af35130c5c2d2c8d85/docs)。当前发布门禁以[发布流程](../RELEASE_PROCESS.md)和 CI 为准。
