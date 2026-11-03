# SERVICE_UNAVAILABLE 误报（先失败后回复）修复记录

日期：2026-11-03，北京时间。范围：后端（`Taki_Shiina_Bot`）误报修复 + Android 客户端防御性对账（客户端部分另见文末）。本次允许在生产只读检查与部署，用户明确授权先备份、可回退。

## 现象

手机 App 发送消息后先显示 `SERVICE_UNAVAILABLE: 服务暂时不可用，请稍后重试`（气泡转失败），但 bot 随后仍正常收到消息并回复。用户可见的“失败”与消息实际未被丢弃不一致。

## 生产只读证据（2026-11-03 13:28，root@47.79.225.116）

- 服务：`taki-auth`(8080)、`taki-http`(8000)、`taki-ws`(8001) 均 active；生产 release 目录 `/root/taki-releases/production-20261101.KtGNE3`；数据 `/root/Taki-Shiina_Bot/Taki_Shiina_Bot/foundation.sqlite3`。
- 线上 `ws_api.py` 归一化 sha256 与 `main@4293579` 完全一致（`d23c7896…`），确认已运行上一轮修复版本。
- 近 3 小时日志：`taki-ws` 33 次、`taki-http` 22 次 `StorageBusy phase=claim sqlite=SQLITE_BUSY`；数据库仅约 6 MB、25 条 requests、低流量。说明锁忙来自 `synchronous=FULL` 下偶发磁盘 fsync 尖峰超过默认 0.5 s `busy_timeout`，不是长事务或数据量过大。
- 数据库 `PRAGMA quick_check=ok`，`journal_mode=delete`，无运行中租约、无积压任务。

## 根因

1. **误报路径**：`ws_api.process_buffered_messages` 在收到消息时已通过 `reliable.accept` 持久化并写入防抖缓冲；防抖窗口结束后 worker 再次 `accept/ready` 并 `ChatRuntime.wait` 等待结果。旧代码把这一段统一放在一个 `except (PermissionDenied, StorageBusy)` 里，任何一次锁忙都会立刻 `send_error(SERVICE_UNAVAILABLE)`。但此时 turn 已持久化、job `available` 也已排好，durable worker 与 outbox 仍会完成生成并投递回复，于是出现“先报失败、后到回复”。
2. **锁忙诱因**：生产默认 `busy_timeout=0.5s`，云盘偶发 fsync 尖峰（`synchronous=FULL` + delete journal）超过该值即抛 `SQLITE_BUSY`；低流量下也会发生。

## 修复内容

### 后端（本次提交）

- `ws_api.py::process_buffered_messages`：拆为“接受/就绪”与“等待结果”两段。
  - 接受/就绪段：`VersionConflict→REQUEST_CONFLICT`、`PermissionDenied→SERVICE_UNAVAILABLE`（恢复权限未核验属真实不可处理）、`StorageBusy`（内部已重试耗尽）→ **仅告警日志，不再发 bot.error**，恢复交由 outbox/历史同步。
  - 等待段：`ChatFailed/TimeoutError→CHAT_RETRY` 保留（仍用 `reliable.request` 区分 failed/processing）；`StorageBusy` 防御性告警返回；其它异常 `INTERNAL_ERROR`。
- `services/chat_runtime.py`：`accept()`/`ready()` 对短时锁忙分别重试 2 s；`wait()` 对 `turn_result` 每次轮询重试最多 1 s，预算耗尽仍锁忙时继续整体轮询（只告警一次），不向上抛 `StorageBusy`；整体超时仍 `TimeoutError`，failed/cancelled 仍 `ChatFailed`。
- `services/foundation_store.py`：`busy_timeout` 支持部署环境变量 `FOUNDATION_BUSY_TIMEOUT`（默认仍 0.5 s；非法或超出 (0,5] 回退 0.5 s 并告警；显式参数优先）。生产由 systemd drop-in 设置 `FOUNDATION_BUSY_TIMEOUT=3`，以吸收 fsync 尖峰；未改 schema / `journal_mode` / `synchronous`。

### Android 客户端（同一工作区，另行构建/安装）

- 新增 `ChatErrorPolicy`：`bot.error(retryable=true 且 recoveryAction=retry_same_request|poll_status)` 视为处理中而非失败。
- `ChatViewModel.handleBotError`：处理中错误不标失败气泡、不弹错误横幅，改为后台轮询 `GET /api/v1/chat/requests/{requestId}` 对账；`completed` 走历史同步并修正气泡，`failed` 才按既有终态展示，HTTP 404 判定为“未接收”可幂等重试，预算耗尽转 `POLL_STATUS` 非失败提示。
- 收到同一 requestId 的 reply/stream 时取消对账并清理陈旧提示；`markUserMessageSent` 同时清除 `errorCode`。

## 本地验证

- 定向（Lead 复跑）：`test_ws_lock_error.py test_chat_runtime_retry.py test_reliable_api.py test_foundation_store.py` → **59 passed, 26 subtests passed**。
- 后端全量：**544 passed, 8 failed, 325 subtests passed**（基线 526 passed / 8 failed / 316 subtests；失败仍仅为 3 个 Windows 本机环境类用例：`test_legacy_migration` 1 项、`test_timeline_store` 进程并发 1 项、`test_unified_api` 子进程入口 6 个 subfail，与本次改动无关）。
- 新增回归覆盖：post-acceptance 锁忙不再产生 bot.error；`PermissionDenied`/`VersionConflict`/`CHAT_RETRY` 语义保留；真实 `ReliableChatStore + ChatRuntime + WS` 链路下一次 `StorageBusy` 后正常完成且 outbox 投递；`FOUNDATION_BUSY_TIMEOUT` 生效/非法回退/显式参数优先。

## 生产部署与验证（已执行）

2026-11-03 13:50:30 CST 部署完成，Git 提交 `1381946a76fd06a5794d6949ff1f98adea78510f`（`main`）。

- 发布目录：`/root/taki-releases/codex-sua-1381946-20261103134921/`（含 `candidate/`、`backup/`、`manifest.json`、`database-before.sqlite3`、`release.py`、`result.json`）。
- 部署方式：复用上一轮 runner — 预演安装/恢复、候选文件 sha256 校验、线上文件与备份一致校验、等待 running 租约清空、stop `taki-http/taki-ws`、原子替换 3 个文件、写入 `96-tks-busy-timeout.conf` drop-in 并 daemon-reload、start、健康检查；`result.json = {"state": "deployed"}`，未触发回滚。
- 部署后验证（服务器本机）：
  - `taki-auth`、`taki-http`、`taki-ws` 均 active；`/healthz` 8000/8001/8080 均 200；
  - 线上 3 文件 sha256 与候选一致：`ws_api.py b881c32f…`、`chat_runtime.py ba6d1c21…`、`foundation_store.py 6a7514c2…`；
  - `taki-http`/`taki-ws` 进程环境均含 `FOUNDATION_BUSY_TIMEOUT=3`；
  - `foundation.sqlite3` `quick_check=ok`，jobs/turns 统计与部署前一致（无数据变化）；
  - WS `ws://127.0.0.1:8001/ws/chat` 握手成功、ping→pong；部署后 4 分钟日志无新增 `Traceback/StorageBusy/worker_failure`。
- 回退：`/root/taki-releases/production-20261101.KtGNE3/.venv/bin/python <release-dir>/release.py --rollback`（恢复 3 个文件与 drop-in 前状态并重启、健康检查）；原始数据库快照在 `<release-dir>/database-before.sqlite3`，未用于覆盖线上数据。
- **真机闭环复测（2026-11-03 14:0x）**：升级正式版 1.2.2(4) 后用户发送消息，确认**不再出现 `SERVICE_UNAVAILABLE`**，bot 正常回复。服务端同窗口证据：requests 25→29、新 turn 22/23 均 `completed`、`StorageBusy` 新增 **0**、无 `ERROR/worker_failure`；仅 1 个 `extract`（记忆提取）任务失败一次，不影响聊天回复轮次（属已知的全量记忆扫描成本问题）。

## 未覆盖与后续

- 未在本机复现生产 `synchronous=FULL` 的 fsync 尖峰；部署后以日志中 `StorageBusy phase=claim` 频率与是否出现 `FOUNDATION_BUSY_TIMEOUT` 判定效果。
- 持续锁忙时 `wait` 会等到 125 s 整体超时才结束，期间不发 bot.error（有意取舍：宁可不误报，由 outbox/历史同步收尾）。
- 每条消息全量记忆扫描的模型成本问题不在本次范围（见上一轮 4293579 记录）。
- `durable_worker` claim 轮询（每进程 2 worker × 50 ms）本身会产生持续写事务与 fsync 压力，可考虑后续做空闲退避/唤醒式调度，进一步降低锁竞争。
- Android 正式版已构建并覆盖安装：版本 **1.2.2（versionCode 4，构建前按发布约定从 1.2.1/3 递增）**，包名 `com.krisslin.androidaiassistant`，签名证书 SHA-256 `99948259…`（与旧版一致，CN=SLin Krix，keystore `C:\Users\Kr1sSLin\Desktop\Key\1` alias key0），端点仅 `takishiinabot.top`；`adb install -r` 覆盖安装成功、应用数据保留，设备上版本已显示 1.2.2/4。
- 产物归档：`C:\Users\Kr1sSLin\Desktop\Release\TKS-Android-1.2.2-4.apk`（sha256 `bebd9964e2b220c97d745696e03fff800c390835d84e2f722b4eeb511368ad36`）；旧版 APK 留档 `tmp/installed-production-current.apk`，回退可用 `adb install -r -d`。
- Android JVM 测试 `:feature:chat` 31 passed、`:core:network` 4 passed。客户端改动仍留在工作区未提交（该目录存在本会话之前的其它未提交修改，避免混入）。
