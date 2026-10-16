# hermes/codebuddy-auth（Hermes 模型提供方插件 plugin）

用 CodeBuddy 账号登录 Hermes，直接调用 CodeBuddy 订阅/积分内的模型（DeepSeek、GLM、Kimi、混元、MiniMax 等）。
不需要 API key、不需要本地网关、不需要浏览器扩展——浏览器授权一次，token 到期自动刷新。

模型列表**实时来自账号的 `/v3/config`**，账户里有什么就显示什么。

## 安装

单文件插件，放到 Hermes 的用户插件目录即可（Windows 为 `%LOCALAPPDATA%\hermes`，其他平台为 `~/.hermes`）：

```bash
mkdir -p "$HERMES_HOME/plugins/model-providers/codebuddy"
cp __init__.py plugin.yaml "$HERMES_HOME/plugins/model-providers/codebuddy/"
```

用户插件目录优先于内置同名插件，`hermes plugins` 里显示为 `codebuddy-provider`。

## 使用

```bash
hermes auth add codebuddy           # 浏览器授权登录（可用 CODEBUDDY_SITE_ROOT 指定站点）
hermes auth status codebuddy
hermes auth refresh codebuddy       # 手动轮换（一般不需要，主循环 401 会自动调）
hermes auth logout codebuddy

hermes config set model.provider codebuddy
hermes config set model.default deepseek-v4-flash
```

临时用一次、不污染 config.yaml：

```bash
hermes -z "只回复两个字：收到" --provider codebuddy -m deepseek-v4-pro
```

## 认证流程

参考 `pudy/harness_skills` → `pi/codebuddy-auth` 逆向出的流程，按 Hermes 的 provider-plugin 契约重写：

1. `POST {root}/v2/plugin/auth/state?platform=CLI` → `{state, authUrl}`
2. 用户在浏览器打开 `authUrl` 授权
3. 轮询 `GET {root}/v2/plugin/auth/token?state=…` → accessToken / refreshToken
   （业务码 `11217` = 尚未授权，继续轮询）
4. `GET {root}/v2/plugin/login/account?state=…` → uid / enterpriseId
5. 刷新：`POST {root}/v2/plugin/auth/token/refresh`（带 `X-Refresh-Token`）
6. 模型目录：`GET {root}/v3/config` → 账号驱动的模型列表

## 环境变量（全部可选）

| 环境变量 | 默认 | 作用 |
|---|---|---|
| `CODEBUDDY_SITE_ROOT` | `https://copilot.tencent.com` | 站点根（国际站 `https://www.codebuddy.ai`） |
| `CODEBUDDY_PLATFORM` | `CLI` | 认证 platform（国际站用 `codebuddy`） |
| `CODEBUDDY_ENVELOPE` | 开 | 请求 envelope 总开关；`off` 时发纯 OpenAI body |
| `CODEBUDDY_AGENT_TAG` | `cli` | 逐条 user message 附加的 `agent` 标记 |
| `CODEBUDDY_REASONING_EFFORT` | `max` | 默认 reasoning_effort；`off` 时不注入 |
| `CODEBUDDY_TEMPERATURE` | `1` | 默认 temperature；`off` 时不发 |
| `CODEBUDDY_CLI_HEADERS` | 开 | 额外 CLI 请求头 |

## 与 pi 版扩展的差异

| | `pi/codebuddy-auth` | 本插件 |
|---|---|---|
| 宿主 | pi | Hermes Agent |
| 模型来源 | 纯 `/v3/config` | 纯 `/v3/config`（绑定为 profile 的 `fallback_models`） |
| 思考档位 | `thinkingLevelMap` 自动推导 | `supported_reasoning_efforts` + `clamp_effort` |
| 凭据存储 | 扩展自管 | Hermes credential pool（`auth.json`，主循环自动刷新） |
| 配置方式 | `PI_CODEBUDDY_*` 环境变量 | `CODEBUDDY_*` 环境变量 |

## 三个必须知道的坑

1. **pooled row 的 `base_url` 就是运行时推理 base。** Hermes 对 `oauth_external` 插件凭据会用
   `entry.base_url`（而不是 profile 的 `base_url`）。所以插件写进池子的是 `https://<root>/v2`，
   站点根另存 `extra.site_root`（拿站点根当 base_url 会打到 `openresty/APISIX` 得 302）。
2. **上游只支持流式。** 非流式一律 HTTP 400 `code:11101`。核心已把 `copilot.tencent.com` 列入
   stream-only（`agent/auxiliary_client.py::_provider_requires_stream`），辅助调用（压缩/起标题）自动走流式聚合。
   若登录的是 `www.codebuddy.cn`，核心认不出这个主机名，需自行加一行：
   ```yaml
   auxiliary:
     stream_only_base_urls:
       - codebuddy.cn
   ```
3. **chat 路径要 CLI 请求头。** `x-codebuddy-request: 1`、`X-Product: SaaS`、`X-IDE-Type/Name: CLI`、
   `X-Agent-Intent: craft`、`X-Agent-Purpose: conversation`、`X-Requested-With: XMLHttpRequest`、
   `User-Agent: CLI/2.125.0 CodeBuddy/2.125.0`；user 消息还要带 `agent: "cli"`（`prepare_messages` 负责）。
   账号有 `uid`/`enterpriseId` 时补 `x-user-id`/`x-enterprise-id`/`x-tenant-id`，`x-domain` 取账号返回的
   `domain`（不是站点主机名）。

## 模型列表为什么不是静态的

Hermes 核心的选模型路径对非 `api_key` 类型（含 `oauth_external`）**不会调用 `fetch_models()`**，
而是直接读 profile 的 `fallback_models`（`hermes_cli/models.py::_profile_live_catalog`）。
所以本插件把 `fallback_models` 实现成**动态属性**：读取时去 `/v3/config` 取账号真实目录，
带进程内 5 分钟缓存 + 失败负缓存（60s）。静态元组在这里等于把账号的大部分模型藏起来。

无可用 token 或拉取失败时回退到 `_FALLBACK_MODELS`（冷启动地板），不会给出空列表。

## 验证

- 真机端到端：`hermes -z "只回复两个字：收到" --provider codebuddy -m deepseek-v4-flash` 正常返回
- `/v3/config` 实测返回 34 个模型；选择器显示 32 个（少的是 2 个纯图像生成模型，核心会自动从对话模型里过滤）
- token 刷新：`POST /v2/plugin/auth/token/refresh` 成功，access/refresh 双轮换并写回 `auth.json`

> 与 `pi/codebuddy-auth`、`opencode/codebuddy-auth` 共用同一套 CodeBuddy 账号认证流程，各平台凭据互不影响。
