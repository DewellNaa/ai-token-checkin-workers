# DoubaoWork（豆包工作）每日自动签到 Worker

> 协议复用自开源项目 `smart-open/TraeWorkAssistant` (`doubao_checkin.rs`) 与 `spdw666/multi-agent-checkin-dsh` (`provider-doubao.mjs`)。

## 工作原理

1. **设备指纹自动读取**：本机脚本自动读取 `%LOCALAPPDATA%\DoubaoWork\User Data\Local State`（或 `Doubao\User Data\Local State`）中的 `aha.device.device_id`。
2. **明文 Cookie 获取**：由于 Doubao 客户端 `Network\Cookies` 在 DPAPI/AES-GCM 之下还存在客户端二次加密，脚本优先通过本地 Chrome CDP (`127.0.0.1:9222`) 提取 `https://www.doubao.com` 的完整明文 Cookie（含 `sessionid` + `ttwid` / `odin_tt` / `msToken` 等设备级 Cookie，避免触发 `710010702` 风控），也支持从本地 `doubao_cookies.json` 读取。
3. **每日签到流程**：
   - `POST /alice/ug/campaign/v3/detail/` (`campaign_group_code: "pc_incentive_task_mvp_v3"`) 查询今日是否已签。
   - 未签时才调用 `POST /alice/ug/campaign/landing/checkin` (`scene: "pc_incentive_task_mvp_v3"`)。
4. **通知机制**：沿用「静默打卡 + 异常红牌告警」，失败时通过飞书交互卡片告警。

## 使用方法

### 方式一：本地计划任务直接签到（不占用 Cloudflare Cron 配额）
```powershell
# 1. 确保 Chrome（9222 端口）已登录过一次 https://www.doubao.com
# 2. 本地测试签到
D:\agent-reach-venv\Scripts\python.exe extract_doubao_token.py --local-checkin

# 3. 注册每天 09:15 自动执行
powershell -ExecutionPolicy Bypass -File install-doubao-token-task.ps1 -LocalCheckin
```

### 方式二：同步到 Cloudflare Worker（使用云端 Cron）
```powershell
# 1. 创建 KV 并部署
wrangler kv namespace create DB
# 填入 wrangler.toml 后部署并配置 ADMIN_KEY / FEISHU_WEBHOOK_URL 等 secrets
wrangler deploy

# 2. 注册定时同步任务
powershell -ExecutionPolicy Bypass -File install-doubao-token-task.ps1 -WorkerUrl "https://doubao-daily-credits.xxx.workers.dev" -AdminKey "YOUR_KEY"
```
