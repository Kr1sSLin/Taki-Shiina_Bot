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

## 部署与回退（待执行）

- 复用上一轮发布方式：新建 `/root/taki-releases/codex-sua-<commit>-<ts>/`，内含 `candidate/ backup/ manifest.json database-before.sqlite3 release.py`；runner 预检健康、等待 running 租约清空、stop `taki-http/taki-ws`、原子替换文件、写入 `96-tks-busy-timeout.conf` drop-in、start、健康检查；失败自动回滚（文件、drop-in、服务）。
- 回退：`python3 <release-dir>/release.py --rollback`（或按 manifest 手工恢复 3 个文件并删除 drop-in 后重启）。
- 部署后验证：3 服务 active；本机 `/healthz` 200；文件 sha256 与候选一致；进程环境含 `FOUNDATION_BUSY_TIMEOUT=3`；`quick_check=ok`；WS 握手 + ping/pong 正常；近期日志无新增 `Traceback/StorageBusy` 异常；真机发送不再出现早到 `SERVICE_UNAVAILABLE`。

## 未覆盖与后续

- 未在本机复现生产 `synchronous=FULL` 的 fsync 尖峰；部署后以日志中 `StorageBusy phase=claim` 频率与是否出现 `FOUNDATION_BUSY_TIMEOUT` 判定效果。
- 持续锁忙时 `wait` 会等到 125 s 整体超时才结束，期间不发 bot.error（有意取舍：宁可不误报，由 outbox/历史同步收尾）。
- 每条消息全量记忆扫描的模型成本问题不在本次范围（见上一轮 4293579 记录）。
- `durable_worker` claim 轮询（每进程 2 worker × 50 ms）本身会产生持续写事务与 fsync 压力，可考虑后续做空闲退避/唤醒式调度，进一步降低锁竞争。
