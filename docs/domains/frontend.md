# 前端开发与验收

量化终端使用经过裁剪的官方 Vue Vben Admin v5.7.0 Ant Design 版。上游标签、固定提交和 MIT 许可见[第三方声明](../../THIRD_PARTY_NOTICES.md)。Vben 自带的示例账号、默认演示页、Mock 后端、统计脚本和其他 UI 版本已移除。

| 目录 | 责任 |
| --- | --- |
| `vben/apps/web-antd/src/` | 应用入口、路由、工作台导航、主题 |
| `vben/apps/web-antd/src/session/` | 登录、会话验证、退出、401 处理 |
| `vben/apps/web-antd/src/market/` | 行情接口合同、图表、筛选、数据质量与最近 K 线 |
| `vben/apps/web-antd/e2e/` | 生产构建在真实浏览器中的离线验收 |
| `vben/internal/` 与 `vben/packages/` | 保留的 Vben 工具和基础包；业务代码放在应用内 |

新增业务域在 `src/` 下建立目录，按领域拆分 API 边界、状态和页面。应用壳负责路由与会话，页面不直接访问数据库或交易所。共享模块从实际复用需求提取。接口与依赖边界见[开发接口](../DEVELOPMENT_INTERFACES.md)。

## 构建与启动

Node.js 版本取自 `vben/.node-version`，pnpm 取自 `vben/package.json` 的 `packageManager`。使用对应版本，在仓库根目录执行：

```sh
pnpm --dir vben install --frozen-lockfile
uv run python run.py build
uv run python run.py start auth web
```

`run.py build` 检查类型、生产构建并发布静态文件。`vben/apps/web-antd/dist/` 是构建产物，`web/` 是本机服务目录，`web-dist/` 是发布包内的静态产物。这三个目录均由构建或发布流程生成。实际访问地址和日志由 [run.py 运维入口](../OPERATIONS.md)打印。

## 真实数据与交互

- 同源 `/auth/login`、`/auth/me`、`/auth/logout` 保持原有合同。会话凭据仅保存在当前标签页的会话存储中，刷新时重新核对身份。权限由后端决定。
- `GET /api/locals/klines` 读取 Binance 永续 K 线快照；快照可能包含未收盘 K 线。`GET /api/locals/ohlcv` 读取本地 PostgreSQL 归档。界面标明来源、浏览器收到数据时间和最近 K 线时间。行情只读指页面没有交易写操作；快照服务可能按原有流程入库。
- 空归档、会话到期、禁止访问、服务失败、响应不合约和数据过期各有可见状态。失效或换范围时，旧请求不能覆盖新选择。图表配有最近 K 线表，键盘可操作；窄屏可使用筛选与查看详情。
- 当前交付只覆盖市场行情。账户、订单流、研究和运行状态须逐个接入真实合同后再开放导航。新增金额、费率、数量和风险主张继续遵循[代码规范](../CODE_STANDARDS.md)。

## 合入前验证

```sh
pnpm --dir vben run test:unit
pnpm --dir vben/apps/web-antd typecheck
pnpm --dir vben build:antd
pnpm --dir vben/apps/web-antd exec playwright install chromium
pnpm --dir vben/apps/web-antd run test:e2e
```

浏览器测试加载生产构建并拦截全部请求，离线覆盖会话、读取异常、空归档和移动布局。CI 归档截图及失败记录。真实 Binance、PostgreSQL 和生产账号验收必须另有运行证据。需要回退时，重新构建上一版本或恢复此前保留的静态产物。
