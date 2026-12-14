# TKS (Taki Shiina)

TKS 项目仓库，包含 Python AI 后端与三个客户端（Android / Linux / Windows 桌面）：客户端通过 REST / WebSocket 接入后端，获取智能对话、记忆与实时推送能力。

> 🪟 **在 Windows 上开发请先看 [Windows 开发指南](design/windows-development.md)** —— 依赖版本要求、已知坑与一键脚本都在那里。

## 项目结构

```
Taki-Shiina_Bot/
├── TKS_Bot_Android/         # Android AI 对话助手（Kotlin / Compose，多模块）
├── TKS_Bot_Linux/           # Linux 桌面客户端（Electron / TypeScript）
├── TKS_Bot_Windows/         # Windows 桌面客户端（WPF / .NET）
└── Taki_Shiina_Bot/         # Python 后端（FastAPI / WebSocket AI 服务）
```

## 架构概览

```
Android / Linux / Windows
          │ REST / WebSocket
          ▼
unified_api.py (:8000，推荐) ──▶ DeepSeek / Gemini / QWeather
          └─ 可靠聊天 / 记忆 / 互动 / 定时任务
兼容模式：认证 :8002 / HTTP :8000 / WS 与养成 :8001
```

---

## 📱 TKS_Bot_Android

Android AI 对话助手客户端，多模块架构。

### 技术栈
- **语言 / UI**: Kotlin, Jetpack Compose
- **依赖注入**: Hilt
- **本地存储**: Room（聊天、附件、通知、用户事实、积分及同步状态）
- **网络**: Retrofit/OkHttp（REST + Token 自动刷新）、OkHttp WebSocket 长连接
- **后台任务**: WorkManager（提醒调度）、系统通知

### 模块结构
| 模块 | 职责 |
|---|---|
| `app` | 主应用入口、`MainActivity`、`WebSocketService` 长连接服务 |
| `core:common` | 公共组件（协程调度器封装等） |
| `core:network` | REST API（Auth/Chat/**Gamification**）、`TokenManager`/`TokenAuthenticator` 自动续签、WebSocket 客户端 |
| `core:database` | Room 数据库：Entity / DAO / Repository（新增 `user_progress` 积分等级缓存表） |
| `core:push` | 本地通知（含升级庆祝 / 断签提醒）、`ReminderWorker` 提醒调度 |
| `core:ui` | 主题与通用 UI 组件 |
| `feature:auth` | 登录认证 |
| `feature:chat` | 聊天界面（ViewModel + Compose 路由，含互动入口与升级弹窗） |
| `feature:interaction` | 互动菜单（右下角“+”悬浮按钮 + 平铺物品浮层） |
| `feature:profile` | 积分/等级主页、积分流水、补签卡 |
| `feature:history` | 历史记录 |
| `feature:settings` | 设置（含主题偏好存储） |

### 当前状态
核心链路已实现：认证登录、REST 对话、WebSocket 实时消息、Room 本地持久化、提醒与通知、主题设置、
以及「互动礼物 → 积分 → 等级」陪伴养成闭环（互动菜单、积分流水、熊猫等级、补签卡）。

### 网络地址配置
位于 `core:network/build.gradle.kts`：
- `API_BASE_URL` — REST API 地址
- `WS_BASE_URL` — WebSocket 地址

`debug` 默认连接测试域名 `staging.takishiinabot.top`，`release` 默认连接正式域名 `takishiinabot.top`；运行前请确认对应后端可用。

### 构建
```bash
cd TKS_Bot_Android
.\gradlew.bat assembleDebug      # Windows；Linux 用 ./gradlew assembleDebug
```

---

## 🤖 Taki_Shiina_Bot

Python AI 后端服务，为 Android 客户端提供 REST / WebSocket 对话、认证与实时推送 API。

### 技术栈
- **语言**: Python 3
- **Web 框架**: FastAPI + Uvicorn（REST / WebSocket）
- **AI 服务**: DeepSeek（OpenAI 兼容接口）、Google Gemini
- **存储安全**: cryptography 加密存储（聊天记录 / 记忆数据落盘加密）

### 主要功能
- 🗣️ **智能对话**: DeepSeek / Gemini 双模型支持，情感化回复与表情注入
- 💭 **记忆管理**: 用户记忆存储、检索与查询命令
- 📸 **图片处理**: 图片识别与分析
- 🌤️ **天气服务**: 和风天气 QWeather 实时天气，支持城市设置
- ⏰ **定时任务**: 定时场景更新与提醒调度
- 🎁 **互动礼物 · 积分 · 等级**（见 [当前协议与启动指南](design/backend-entrypoints.md)、[规格来源与分期对应](design/phase-index.md)）:
  咖啡/泡面/白龙/手柄/能量棒五种互动物品 → 扣积分并生成拟人回复；
  每日首次 +1、连续 3 天 +3（循环）、纪念日 +100；熊猫成长等级（初生熊猫 → 传奇熊猫）；
  断签清零与补签卡保护
- 🔐 **设备认证**: JWT 登录/刷新、设备白名单（最多 4 台）、密码 PBKDF2-SHA256 哈希
- 🚨 **飞书告警**: `alert_sender.py` 在服务异常时向飞书群发送告警（60 秒限流）
- 📡 **实时推送**: WebSocket 防抖合并、断线继续处理、在线实时推送

### 入口文件
| 入口 | 说明 |
|---|---|
| `python entrypoints/unified_api.py` | 推荐：单进程提供认证、HTTP、WS、养成与恢复任务，默认 `127.0.0.1:8000` |
| `uvicorn Taki_Shiina_Bot.entrypoints.main:app --host 127.0.0.1 --port 8002`（仓库根） | 兼容：认证服务（`/api/v1` 下 health / auth 路由） |
| `python entrypoints/http_api.py` | HTTP 对话 API（默认 `127.0.0.1:8000`，需 JWT 鉴权配置） |
| `python entrypoints/ws_api.py` | WebSocket 对话 API（默认 `127.0.0.1:8001`，需 JWT 鉴权配置） |

生产环境建议反向代理终止 TLS，服务仅绑定 `127.0.0.1`，并透传 `Authorization` 与 `Sec-WebSocket-Protocol` 头。

### 目录结构
| 路径 | 职责 |
|---|---|
| `entrypoints/` | 进程启动入口（`unified_api.py`、`http_api.py`、`ws_api.py`、`main.py`） |
| `api/v1/`、`api/ws/` | FastAPI 版本化 REST 路由与 WebSocket 路由/连接管理 |
| `core/` | 全局配置、DI 容器、统一响应、加密存储（`secure_storage.py`）、飞书告警（`alert_sender.py`，详见 `docs/README_alert_sender.md`）及通用工具 |
| `services/` | 按领域划分的业务服务层：`chat/`（对话运行态与生成审核）、`chat_store/`（可靠存储协作者与持久化）、`memory/`（长期记忆）、`gamification/`（互动发送、积分、等级、补签卡与定时任务）、`persona/`（日常、主动消息与天气）、`security/`（鉴权、权限护栏与隐私脱敏） |
| `requirements/` | 运行依赖、开发测试依赖与跨平台版本锁（`requirements*.txt` / `.lock`） |
| `config/` | 后台可配置项（`gamification_config.json`，仅全新部署初始化；已有配置损坏时恢复历史修订，否则暂停新送礼） |
| `docs/` | 接口契约、部署与告警说明 |
| `scripts/` | 后端开发体检、密钥校验、Nginx 补丁、空消息清洗与记忆迁移脚本 |
| `tests/` | 单元测试与 API 集成测试（辅助夹具位于 `tests/support/`） |

### 互动积分 · 等级体系（新增）

数据模型与规则见 PRD 第五节；运行时数据落在以下加密文件中（与聊天记录同等保护级别）：

| 文件 | 内容 |
|---|---|
| `points_account.json` | 积分余额 + 积分流水（`points_account` / `points_ledger`） |
| `progress_data.json` | 等级与连续天数 + 每日有效对话流水 + 补签卡库存 |
| `config/gamification_config.json` | 互动物品、Prompt 模板、等级阈值、积分规则（**明文配置，通过管理接口发布修订**） |

> 推荐统一入口直接提供全部路由；以下按路径分流仅适用于保留的三进程拓扑。兼容模式的养成 REST 由 `ws_api.py` 提供，同一进程持有连接与对话状态。
> 定时任务（断签扫描/补签卡发放/纪念日）也在 `ws_api.py` 启动时拉起。
> 反向代理需按路径分流，完整 nginx 配置与自检命令见
> **[统一与兼容入口、代理边界](design/backend-entrypoints.md)**，最少需要新增：

```nginx
# 注意：proxy_pass 后面不要带路径，否则会剥掉 /api/v1/ 前缀导致 404
location /api/v1/interaction/ { proxy_pass http://127.0.0.1:8001; proxy_read_timeout 150s; }
location /api/v1/points/      { proxy_pass http://127.0.0.1:8001; proxy_read_timeout 60s; }
location /api/v1/level/       { proxy_pass http://127.0.0.1:8001; proxy_read_timeout 60s; }
location = /api/v1/admin    { return 403; }
location ^~ /api/v1/admin/   { return 403; } # 管理面仅本机直连
location = /internal        { return 403; }
location ^~ /internal/       { return 403; }
```

### 环境配置
复制 `Taki_Shiina_Bot/.env.example` 为同目录 `.env` 并自行填写。关键变量：

```env
# AI 服务
DEEPSEEK_API_KEY=your_deepseek_api_key
GEMINI_API_KEY=your_gemini_api_key

# 天气
QWEATHER_API_KEY=your_qweather_api_key
MY_LAT=0.0
MY_LON=0.0

# HTTP / WebSocket 兼容 token（可选；下方 JWT 配置必填）
BOT_HTTP_TOKEN=your_http_api_token
BOT_HTTP_HOST=127.0.0.1
BOT_HTTP_PORT=8000
BOT_WS_TOKEN=your_ws_api_token
BOT_WS_HOST=127.0.0.1
BOT_WS_PORT=8001

# 认证（JWT，密码推荐 PBKDF2-SHA256 哈希）
AUTH_USERNAME=your_admin_username
AUTH_PASSWORD_HASH=your_password_hash
AUTH_PASSWORD_SALT=your_password_salt
AUTH_JWT_SECRET=your_jwt_secret

# 数据加密（32 字节 key，base64 或 hex）
DATA_ENC_KEY=your_base64_or_hex_key

# 互动积分/等级：自然日判定时区（PRD FR-10，默认 8 即北京时间 UTC+8）
BIZ_TZ_OFFSET_HOURS=8
```

完整变量（含飞书告警、设备白名单、数据迁移开关等）请见 `Taki_Shiina_Bot/.env.example`。当前超时、图片与历史游标合同见 [协议指南](design/backend-entrypoints.md)。

### 依赖安装

Linux 服务器支持一键配置依赖、`.env` 和 systemd 开机启动（统一后端入口）：

```bash
git pull
bash scripts/setup-backend.sh
```

首次按提示填写账号、密码和 DeepSeek API Key；以后拉取更新后重跑即可。已有配置和数据密钥会保留。
系统要求、无交互更新、HTTPS 反代及运维命令见 **[Linux 后端部署说明](scripts/README_backend_linux.md)**。

手动安装依赖：

```bash
cd Taki_Shiina_Bot
pip install -r requirements/requirements-lock.txt
```

主要依赖：`fastapi`、`uvicorn[standard]`、`websockets`、`openai`、`google-genai`、`httpx`、`cryptography`、`Pillow`、`reportlab`。

### 测试
```bash
cd Taki_Shiina_Bot
python -m pytest tests/
```
锁定依赖包含运行与测试环境，阶段 A 在 Python 3.14 / Windows x64 验收。M0 另提供 Linux x86_64 / Python 3.12 的版本锁。文本测试已更新为当前文字接口，无须排除测试。阶段 A 设计和验收证据见[实施记录](design/archive/foundation-stage-a.md)。

### 阶段 A 可靠文字链路

在独立的 `BOT_DATA_DIR` 中设置 `FOUNDATION_ENABLED=1`，并配置 `DATA_ENC_KEY` 与固定的 `FOUNDATION_KEY_ID`；推荐使用统一 HTTP/WS 入口。HTTP、WS 和互动共用可靠请求、回复及恢复任务仓储。源消息与提取任务、最终回复与投递记录分别原子提交。客户端重试须保留 `requestId` 和 `clientMessageId` 配对，未提供后者时沿用 `requestId`。

目录内已有 `foundation.sqlite3` 时始终使用可靠链路；关闭开关不能绕过权限记录，回退须保留数据库及对应密钥。旧 JSON 只作兼容读取，不自动迁移进 SQL。阶段 A 的 WS 图片请求会将原图字节（包括 EXIF）加密保存在源消息中，并原样发送给 Gemini 识别；须配置 `GEMINI_API_KEY`。用户已明确允许图片中的坐标，因此这部分与原 PRD FND-10 的禁止坐标规则形成例外；文字输入与识图后生成的文字描述仍执行坐标清理。历史中的图片可通过认证的 `GET /api/v1/chat/images/{request_id}/{index}` 取回原图，三端在跨设备补拉时恢复附件；无权或缺图返回 404，未核验恢复权限时返回 503。Gemini inline 请求使每轮原图有效上限为 14,000,000 字节。内置 Python 启动入口会按图片限制设置 WS 帧大小；独立 Uvicorn 命令或上游代理须另行配置对应上限。礼物退款后整轮明确失败并由用户重新发送。已有可靠数据库的目录不能启动旧 Telegram 写入入口。部署与恢复限制、合成验收记录详见实施记录。
M0 的文本用例覆盖清洗、去重和时间戳行为。测试使用临时数据、合成凭据并阻止外部网络连接，不调用真实付费模型。

M0 的 Linux x86_64 / Python 3.12 版本锁仍保留。完整门禁须先补回下方索引所列缺件，以下不是当前完整可复现验收：

```bash
python3 -m venv .venv-m0
.venv-m0/bin/python -m pip install -r Taki_Shiina_Bot/requirements/requirements-linux-py312.lock
.venv-m0/bin/python scripts/eval/verify_m0.py
```

`verify_m0.py` 检查保留的 Python/Shell/Node 脚本语法、依赖一致性、默认后端测试和部署配置测试。
平台完整验收分别使用 Linux `npm run typecheck` / `npm run verify`、Android Gradle、Windows `scripts/verify.ps1`。
只读数据盘点可运行 `python3 scripts/eval/inventory_m0.py --backend-dir <后端目录> --data-dir <BOT_DATA_DIR>`。

M0 原 `docs/m0/README.md`、数据字典与决策台账在当前检出中缺失，不能据旧链接宣称完整 M0 验收。现存脚本、阶段记录与缺失规格见 [分期和规格索引](design/phase-index.md)；P0–P6 不等同于 M0 或旧 PRD 的全量交付。

---

## 📦 发布打包

一键发布脚本 `scripts/release.sh` 负责两端构建、版本号递增与产物归档。

```bash
scripts/release.sh            # deb + apk 全量发布
scripts/release.sh deb        # 只发 deb
scripts/release.sh apk        # 只发 apk
scripts/release.sh --no-bump  # 按当前版本号重新构建，不递增
```

### 产物输出路径

统一输出到 **`~/Desktop/Release/`**（可用 `TKS_RELEASE_DIR` 覆盖）：

| 产物 | 文件名 |
|---|---|
| Linux 安装包 | `TKS-Desktop-<version>-linux-amd64.deb` |
| Android 安装包 | `TKS-Android-<versionName>-<versionCode>.apk` |

- Linux 侧路径由 `TKS_Bot_Linux/electron-builder.yml` 的 `directories.output` 指定；
  `TKS_Bot_Linux/scripts/checksums.mjs`（`npm run release:checksums`）跟随同一目录。
- electron-builder 的 `linux-unpacked/` 与 `builder-*.yml` 中间文件由发布脚本自动清理，
  目录内只留可分发产物。

### 版本号规则

**每次发布前自动递增**，两端独立计数（补丁位 +1）：

| 端 | 版本来源 | 本次 |
|---|---|---|
| Linux | `TKS_Bot_Linux/package.json` → `version` | 1.0.0 → **1.0.1** |
| Android | `TKS_Bot_Android/app/build.gradle.kts` → `versionName` + `versionCode` | 1.2.0(2) → **1.2.1(3)** |

### Android 签名

release 变体的签名密钥**不进仓库**，由环境变量注入
（`TKS_Bot_Android/app/build.gradle.kts` 顶部的 `signingConfigs`）：

```bash
TKS_ANDROID_KEYSTORE=/path/to/release.jks   # 密钥库路径（也可写入未进 Git 的 TKS_Bot_Android/keystore.properties）
TKS_ANDROID_KEYSTORE_PASS=...               # storePassword 与 keyPassword
TKS_ANDROID_KEY_ALIAS=release               # 密钥别名
```

未设置签名变量且无本地 `keystore.properties` 时不创建 signingConfig，
release 产物退化为 `app-release-unsigned.apk`，构建依然可跑通。
**沿用同一密钥才能覆盖安装已装的旧版本。**

### 构建环境

| 依赖 | 位置 |
|---|---|
| Android SDK | `$HOME/Android/Sdk`（Windows 默认 `%LOCALAPPDATA%\Android\Sdk`，含 `platforms;android-34` + `build-tools;34.0.0`），可用 `ANDROID_HOME` 覆盖 |
| JDK | 可用 `JAVA_HOME` 指定 JDK 17/21（如 Android Studio 自带 JBR 21）；发布脚本默认 `.jdk-home/jdk-17.0.20.1+1` |
| Gradle 目录 | 发布脚本默认仓库内 `.gradle-home` / `.android-home` / `.xdg-home`；M0复用了本机 `~/.gradle` 的 Gradle8.13 缓存 |

> 首次在缺少 SDK 的机器上构建，需先装 SDK：
> `sdkmanager "platform-tools" "platforms;android-34" "build-tools;34.0.0"`

## 🚀 快速开始

### 前置要求
- **后端**: Python 3.11+（M0 锁定验收 Linux/Python 3.12；阶段 A 锁定验收 Windows/Python 3.14），pip；配置好 `.env`
- **Android 端**: Android Studio + **JDK 17 或 21**（⚠️ 不要用 JDK 26，Gradle 8.13 不支持）
- **桌面端**: Node.js ≥ 20

### 启动顺序
1. 配置 `.env`：从 `.env.example` 复制，至少填 `DATA_ENC_KEY`、`AUTH_JWT_SECRET`、`AUTH_USERNAME`、`AUTH_PASSWORD`
2. 在 `Taki_Shiina_Bot/` 运行 `python entrypoints/unified_api.py`（推荐单进程）；保留的三进程启动方式见 [启动指南](design/backend-entrypoints.md)
3. 修改客户端 `API_BASE_URL` / `WS_BASE_URL` 指向后端
4. 构建客户端（见上文各子项目说明）

### Windows 快捷方式

仓库为 Windows 新增了两个 PowerShell 脚本，**与原有 Linux 脚本并存**：

| 用途 | Windows | Linux |
|---|---|---|
| 后端环境体检 | `.\Taki_Shiina_Bot\scripts\run_dev.ps1 check` | — |
| 启动后端 | `.\Taki_Shiina_Bot\scripts\run_dev.ps1 unified`（推荐）或 `auth\|http\|ws\|all` | `python http_api.py` 等 |
| 构建发布 | `.\scripts\release.ps1` | `scripts/release.sh` |

> 完整步骤、依赖版本与踩坑记录见 **[Windows 开发指南](design/windows-development.md)**。

---

## 📝 开发规范

- 遵循各子项目的代码风格规范
- 提交前进行代码检查和测试
- 使用有意义的 commit message
- 重要变更需更新相应文档

## 📄 许可证与版权分层声明

- **源代码许可证**：本仓库源代码采用 [Apache License 2.0](LICENSE) 开源许可。
- **第三方表情资源**：桌面端内置的 Twemoji 14.0.2 图像资源遵循 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 许可（详见 `TKS_Bot_Linux/src/renderer/public/emoji/LICENSE.txt` 与 `TKS_Bot_Windows/TKSDesktop/Resources/Assets/Emoji/LICENSE.txt`）。
- **角色与原作设定免责声明**：Apache-2.0 开源许可**仅适用于本仓库的软件源代码**。「椎名立希（Taki Shiina）」及 *BanG Dream! It's MyGO!!!!!* 相关角色姓名、世界观与原作设定知识产权均归 Bushiroad Inc. 及原版权方所有；本项目为非商业技术架构与 AI 对话工程研究展示，与官方无任何隶属或授权关系。

---

**协议与入口核对**: 2026-10-23（P6）
