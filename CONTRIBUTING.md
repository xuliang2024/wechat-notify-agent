# 参与贡献（Contributing）

感谢你关注 **WeCom Notify**！无论是提交 Bug 报告、改进文档、补充测试还是贡献新功能，都非常欢迎。

## 开发原则

- **保持简洁（KISS）**：尽量少引入额外依赖与基础设施组件，保持单机一键自托管的轻量体验。
- **错误说人话**：新增接口错误请统一使用 `ApiError`，给出清晰的 `code`、`message` 和可执行的 `fix`。
- **不静默吞错**：任何影响送达的状态变化都必须在数据库与响应中可见、可追溯。

## 本地开发流程

1. Fork 本仓库并创建特性分支（如 `feat/webhook-callback` 或 `fix/token-refresh`）。
2. 启动测试用 PostgreSQL 并安装开发依赖：
   ```bash
   docker compose up -d db
   python3 -m pip install -r backend/requirements.txt -r backend/requirements-dev.txt
   ```
3. 运行全量测试，确保修改前后全部通过：
   ```bash
   TEST_DATABASE_URL=postgresql://postgres:postgres@127.0.0.1:5432/postgres python3 -m pytest backend
   ```
4. 如修改了前端页面，可启动内置模拟服务进行人工走查（不触碰真实企业微信）：
   ```bash
   cd backend && python3 -m tests.support.demo_server 8765
   ```
5. 提交 Pull Request，并在描述中说明变更动机、测试方式及兼容性影响。

## 安全提醒

提交代码前请务必确认：
- 没有提交 `.env`、`.env.local` 或任何真实的 `corpid` / `secret` / `wk_live_` API Key；
- 测试与示例中使用通用占位符（如 `alice`、`bob`），不要包含真实企业或个人隐私信息。
