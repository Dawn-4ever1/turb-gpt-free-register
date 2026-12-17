# 购买账号批量加入 sub2api「GPT PLUS号池」

把外购的 GPT Plus 账号（邮箱 + 密码 + 2FA TOTP 密钥）自动加入 sub2api 的「GPT PLUS号池」分组。

不需要新写登录逻辑：直接复用项目现有的 Codex OAuth 登录链（全新 session → 邮箱 → 密码 → TOTP → 手机接码 → workspace → callback → sub2api `create-from-oauth`）。

## 复用了什么

| 环节 | 现有实现 |
| --- | --- |
| 向 sub2api 申请授权链接 | `core/codex_oauth.py` 的 `_request_sub2_authorize_url()`（`POST /api/v1/admin/openai/generate-auth-url`） |
| 提交邮箱 / 密码 / TOTP | `_submit_email` → `_try_password_mfa_login` → `_complete_mfa_if_required` |
| 手机号验证 + 接码 | `_do_phone_verification` → `core/sms_provider.py`（GrizzlySMS / SMSBower / L / H） |
| workspace → callback | `_select_workspace_and_get_callback` |
| 提交 callback 创建账号 | `_submit_sub2_callback`（`POST /api/v1/admin/openai/create-from-oauth`） |
| 浏览器驱动 | `core/roxy_codex_oauth.py::run_roxy_codex_oauth`（同样支持 sub2 与接码） |

原有链路缺三块，已在本仓库补齐：

1. `_submit_sub2_callback` 原来不带 `group_ids`，账号创建后不会进目标分组 —— 新增 `sub2_group_scope()`，在 create_from_oauth 请求体里附加 `group_ids`。
2. `_account_registration_password` / `_account_totp_secret` 原来只从本地 `accounts` 表读 —— 新增 `account_credentials_scope()` 临时覆盖，购买账号不必写入本地账号表。
3. 没有批量入口 —— 新增 `core/plus_pool_import.py` + `tools/plus_pool_import.py`（解析、分类、去重、状态落盘、dry-run）。

## 前置配置（.env）

必须：

```ini
SUB2API_API_BASE="https://你的-sub2api"
SUB2API_API_KEY="<管理员 API Key>"
CODEX_AUTH_URL_SOURCE="sub2"
```

接码（沿用 Codex OAuth 的 SMS 配置）：

```ini
SMS_PROVIDER="grizzly"
SMS_API_KEY="<接码平台 API Key>"
SMS_COUNTRY="151"
SMS_SERVICE="dr"
SMS_MAX_PRICE="0.04"
SMS_MAX_RETRIES="10"
SMS_CODE_WAIT="120"
```

授权驱动：`.env` 里 `CODEX_OAUTH_DRIVER` 为 `same_as_registration` → 走 `REGISTRATION_DRIVER`（当前为 `roxy`，需要 RoxyBrowser 正在运行，`ROXY_API_BASE` 可访问）。Roxy 没开时可用 `--driver protocol` 走纯协议链路。

sub2api 里要有一个 `platform=openai` 的分组（当前实例：`GPT PLUS号池`，id=2）。`--group` 可以传名称或数字 id。

## 输入文件

每行一个账号，空行和 `#` 开头的行会跳过。支持：

```text
email----password----totp_secret
email----password----2FA:totp_secret
email---<email_api>---password---https://2fa.run/----2FA:totp_secret
email<TAB>password<TAB>totp_secret
```

也支持 JSON：`[{"email": "...", "password": "...", "totp_secret": "..."}]` 或 `{"accounts": [...]}`（`totp` 字段也接受）。

- 邮箱大小写不敏感去重，先到先得。
- `totp_secret` 会去掉 `2FA:` 前缀 / 空格 / 短横线并转大写，再用 pyotp 验证能生成验证码。
- 解析失败的行只报行号和原因，不会回显密码。
- 示例见 [`docs/plus-pool-import.example.txt`](plus-pool-import.example.txt)。

## 用法

```bash
# 1) 先看计划：只读 sub2api 列表，不登录、不改动
python tools/plus_pool_import.py --file plus_accounts.txt --dry-run

# 2) 正式执行
python tools/plus_pool_import.py --file plus_accounts.txt --group "GPT PLUS号池"

# 只处理前 5 条、并发 2 个登录
python tools/plus_pool_import.py --file plus_accounts.txt --limit 5 --workers 2

# Roxy 没开时强制走纯协议
python tools/plus_pool_import.py --file plus_accounts.txt --driver protocol

# 指定状态文件
python tools/plus_pool_import.py --file plus_accounts.txt --state-file cache/plus_pool_import/state.json
```

| 参数 | 说明 | 默认 |
| --- | --- | --- |
| `--file` | 账号文件（必填） | — |
| `--group` | 目标分组名称或数字 id | `GPT PLUS号池` |
| `--dry-run` | 只读计划：分类并打印，不登录、不 PUT、不写状态 | False |
| `--limit` | 只处理前 N 条有效账号 | 0（不限） |
| `--workers` | 并发登录数（1–4） | 1 |
| `--state-file` | 状态文件路径 | `cache/plus_pool_import/state.json` |
| `--driver` | 临时覆盖 `CODEX_OAUTH_DRIVER`（protocol/roxy/cloak/browser_use/skyvern） | 用 .env |
| `--verbose` | DEBUG 日志 | False |

退出码：`0` 全部成功 / 已就绪；`1` 有 failed 或 invalid；`2` 参数 / 配置 / 接口错误。

### WebUI 入口

WebUI 左侧有「Plus 导入」入口（页面 `/plus-import`；改完代码后要重启 WebUI 才会加载）：

1. 打开 WebUI → 左侧「Plus 导入」。
2. 把账号整段粘贴到文本框（支持上面所有行格式）。
3. 「分组」默认 `GPT PLUS号池`，「并发」默认 1。
4. 点「预览（dry-run）」：只读，显示 would_create / would_group / skipped 计划。
5. 点「开始导入」：后台跑，页面每 2 秒刷新进度；结果行显示 `[created]`、`[skipped]`、`[failed]` 等。
6. 「刷新状态」可重新读取当前状态（同一时间只允许一个导入任务）。

对应接口：`POST /api/plus-import/preview`、`POST /api/plus-import/run`、`GET /api/plus-import/status`。

## Windows 使用

- 命令用 Windows 路径即可：`python tools\plus_pool_import.py --file accounts.txt --dry-run`。
- 账号文件编码自动识别：UTF-8（带 BOM）、UTF-16（记事本“Unicode”）、GBK 都能读；换行 CRLF 也兼容。
- 拉代码后要**重启 WebUI**，左侧才会出现「Plus 导入」入口（页面 `/plus-import`）。
- 走 Roxy 驱动时先启动 Windows 版 RoxyBrowser，`ROXY_API_BASE` 保持 `.env` 里的值（例如 `http://127.0.0.1:50000`）；不想开 Roxy 就加 `--driver protocol`。
- 没有新增依赖，`requirements.txt` 不用重装。

## 改动文件

| 文件 | 作用 |
| --- | --- |
| `core/plus_pool_import.py` | 输入解析、sub2api 客户端、分类、状态文件、批量流程 |
| `tools/plus_pool_import.py` | 命令行入口 |
| `core/codex_oauth.py` | `account_credentials_scope()`、`sub2_group_scope()`、create-from-oauth 带 `group_ids` |
| `webui/app.py` | `/plus-import` 页面与 `/api/plus-import/*` 三个接口 |
| `webui/templates/plus_import.html` | 「Plus 导入」页面 |
| `webui/templates/index.html` / `index_legacy.html` | 侧边栏入口 |
| `tests/test_plus_pool_import.py` / `tests/test_webui_plus_import.py` | 单元测试 |

## 它做了什么

1. 解析账号文件，校验 2FA 密钥。
2. 调 sub2api `GET /api/v1/admin/groups/all` 解析分组（`platform=openai`）。
3. 拉 `GET /api/v1/admin/accounts?platform=openai&type=oauth` 全部账号，按 `credentials.email` 建索引，把输入账号分成三类：
   - 已在目标分组 → `skipped`；
   - 已存在但不在分组 → `grouped`（`PUT /api/v1/admin/accounts/{id}`，保留原分组并追加目标分组）；
   - 不存在 → `needs_oauth`（走 `run_codex_oauth`）。
4. 对 `needs_oauth`：用 `account_credentials_scope` 注入该账号的密码 / TOTP → `sub2_group_scope([gid])` → `run_codex_oauth(email, force=True, otp_provider=...)`。
   - 若登录过程要求邮箱验证码（不是 TOTP），会直接失败并记录原因（购买账号没有邮箱取码渠道）。
   - 成功后重新拉账号列表，确认账号存在且 `group_ids` 包含目标分组；缺了就补绑。
5. 每处理完一个账号原子写一次状态文件；重复运行会按 sub2api 当前状态重新分类，已成功的不会重复登录。

## 状态文件

`cache/plus_pool_import/state.json`（已加入 `.gitignore`）：

```json
{
  "version": 1,
  "updated_at": "2026-12-17T02:00:00Z",
  "accounts": {
    "alice@example.com": {
      "status": "success",
      "message": "OAuth 成功，已加入目标分组",
      "account_id": 201,
      "updated_at": "2026-12-17T02:00:00Z"
    }
  }
}
```

只存邮箱、状态、消息、账号 id、时间；**不存密码和 TOTP**。

## 失败排查

| 现象 | 原因 / 处理 |
| --- | --- |
| `接码平台暂无可用号码（NO_NUMBERS）` | 换 `SMS_COUNTRY` 或稍后重试 |
| `接码平台余额不足（NO_BALANCE）` | 充值后重试 |
| `该账号登录要求邮箱验证码，但购买账号没有邮箱取码渠道` | 该账号登录走邮箱 OTP 而不是 TOTP，本工具不收邮箱码；手动处理或找卖家换号 |
| `2FA 密钥无法生成验证码` / `2FA 密钥格式无效` | 输入的 TOTP secret 不对（注意是密钥，不是 6 位动态码） |
| `账号已废（account_deactivated）` | 账号被封，换号 |
| Roxy 相关报错（`ROXY_API_BASE` 连接失败） | 启动 RoxyBrowser，或加 `--driver protocol` |
| `找不到 openai 分组 ...` | 检查 `--group`；先跑 `--dry-run` 看候选组 |
| `sub2api ... HTTP 401` | 检查 `SUB2API_API_KEY` / `SUB2API_API_AUTH_HEADER` |

成本提示：每个触发手机验证的账号通常消耗 1 个接码号码（失败会按 `SMS_MAX_RETRIES` 换号重试）；`--dry-run` 不取号、不消耗。
