# 安全策略（Security Policy）

## 自托管安全建议

部署 WeCom Notify 到公网环境时，请务必做好以下安全配置：

1. **保护并备份 `WECOM_MASTER_KEY`**：
   - 使用高强度 32 字节随机 hex（`python3 -c 'import os; print(os.urandom(32).hex())'`）。
   - 切勿将其提交到任何代码仓库；更换主密钥时请使用 `WECOM_MASTER_KEYS="2:<新密钥>,1:<旧密钥>"` 进行平滑轮换，避免已保存的企业微信 Secret 无法解密。
2. **强制 HTTPS 与 `COOKIE_SECURE=1`**：
   - 在反向代理（Nginx / Caddy）层配置 TLS 证书，并将环境变量 `COOKIE_SECURE` 设为 `1`。
3. **按需关闭公开注册**：
   - 如果仅限个人或内部团队使用，完成初始账号注册后建议将 `ALLOW_REGISTRATION` 设为 `0` 并重启服务。
4. **数据库不暴露到公网**：
   - 默认 `docker-compose.yml` 仅将 PostgreSQL 绑定到 `127.0.0.1`，请勿将 `5432` 端口直接暴露在公网网卡上，并务必修改默认 `POSTGRES_PASSWORD`。
5. **最小权限的 API Key**：
   - 为不同的 Agent 或脚本创建独立 API Key，按需限制 `allowed_channel_ids`、设置有效期，不再使用时及时吊销。

## 报告安全漏洞

如果你发现了潜在的安全漏洞，请**不要**直接在公开 Issue 中披露利用细节。

请通过 GitHub Security Advisories（仓库页面 → Security → Advisories → Report a vulnerability）私密提交报告，并附上复现步骤与影响范围，我们会尽快核实并发布修复版本。
