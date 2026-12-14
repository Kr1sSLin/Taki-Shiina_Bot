# 生产运行配置快照（2026-11-26）

本文件记录现网实际运行的代码版本、发布目录、systemd 覆盖与回滚点，用于让仓库中的版本
与线上保持一致。**代码本身与 git HEAD 无差异**（逐文件校验见第 3 节），本文件只补充
"线上如何运行"。

## 1. 运行版本

| 服务 | 发布目录 | 入口 |
|---|---|---|
| taki-ws | `/srv/taki-legacy/taki-releases/rewrite4-20261125/Taki_Shiina_Bot` | `ws_api.py` |
| taki-http | `/srv/taki-legacy/taki-releases/rewrite4-20261125/Taki_Shiina_Bot` | `http_api.py` |
| taki-auth | `/srv/taki-legacy/taki-releases/chat-retry-fix-20261118` | `python -m uvicorn Taki_Shiina_Bot.main:app` |

- 发布目录的 `.venv` 是指向 `chat-retry-fix-20261118/.venv` 的软链，解释器/依赖沿用该版本。
- 现网生效的 systemd drop-in（按文件名排序，后者覆盖前者）：
  - `taki-ws/http.service.d/90-tks-controlled-upgrade.conf`：历史基线（`BOT_DATA_DIR`、端口等）
  - `taki-ws/http.service.d/zzz-tks-rewrite4.conf`：2026-11-25 聊天修复，指向新发布目录并注入
    `TURN_DRAFT_BUDGET=5`、`TURN_MAX_REWRITES=4`
  - `taki-auth.service.d/zzz-tks-auth-ttl.conf`：`AUTH_ACCESS_TTL_MINUTES=1440`（24h，
    降低长时间闲置后集中刷新/重连的概率）
  - 其余 `95/96/97/98/99/zz-*` 为历史覆盖（内存、忙等、README 等），未改动。

## 2. 部署方式（2026-11-25）

1. 新建 `/srv/taki-legacy/taki-releases/rewrite4-20261125`：复制上一版
   `vision-budget-fix-20261118`，仅覆盖 4 个文件，不整目录覆盖；
2. 覆盖文件与 md5：
   - `ws_api.py` → `8c9226d0d6d81fd8b65edc555ce2c03f`
   - `services/reliable_chat_store.py` → `dda328b207cae0bfa6053b664d389705`
   - `services/chat_runtime.py` → `74aaa38ee350b63b265c1c788dd2967e`
   - `services/text_generation.py` → `063ba41e1497fae35d42055eeaf41554`
3. 新增 `zzz-` 前缀 drop-in 覆盖旧 `zz-*` 的 ExecStart；旧的 drop-in 原封不动，
   删除 `zzz` 即可回滚。

## 3. 一致性校验（2026-11-26）

- 部署目录 `Taki_Shiina_Bot` 下 94 个文件（排除 `tests/`、`__pycache__`）去除 CRLF 后的
  sha256 与 git HEAD 的 blob 逐个比对：**差异 0**。
- 唯一"仓库更新、线上较旧"的文件是 `Taki_Shiina_Bot/.env.example`（本地已包含
  `TURN_DRAFT_BUDGET` / `TURN_MAX_REWRITES` 文档），不需要从服务器回灌。
- 部署目录根部的 `deploy_vision_fix.py`、`fix.patch`、`manifest.json`、
  `deployment-status.json` 等是历史发布工具产物，不属于运行代码，未纳入仓库。

## 4. 数据与备份

- `BOT_DATA_DIR=/srv/taki-legacy/Taki-Shiina_Bot/Taki_Shiina_Bot`（`foundation.sqlite3`、`.env`、时间线等）
- 2026-11-25 部署前备份：`/var/backups/taki-upgrade/20261125-pre-rewrite/`
  （`foundation.sqlite3` + sha256 + 旧 drop-in 副本）
- 2026-11-25 auth TTL 变更备份：`/var/backups/taki-upgrade/20261125-auth-ttl/`

## 5. 回滚

```bash
# 回滚聊天修复：回到 vision-budget-fix-20261118
sudo rm -f /etc/systemd/system/taki-ws.service.d/zzz-tks-rewrite4.conf \
           /etc/systemd/system/taki-http.service.d/zzz-tks-rewrite4.conf
sudo systemctl daemon-reload && sudo systemctl restart taki-ws taki-http

# 回滚 access token TTL：回到代码默认 15 分钟
sudo rm -f /etc/systemd/system/taki-auth.service.d/zzz-tks-auth-ttl.conf
sudo systemctl daemon-reload && sudo systemctl restart taki-auth
```

## 6. 备注

- `/srv/taki-legacy/Taki-Shiina_Bot` 里的 git checkout 是历史数据目录副本（旧 HEAD），**不参与运行**，
  不要用它的代码覆盖发布目录。
- 更早的 release 目录（`0f8a000-r1`、`chat-retry-fix-20261118`、`vision-budget-fix-20261118` 等）
  保留用于对比与回滚，不要整目录覆盖。
- Android 客户端修复（仓库提交 `feeaa67`）已产出正式签名 APK 并覆盖安装；服务端无需随客户端发布变更。
