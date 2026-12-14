# 将现有三个 taki 服务迁移为非 root 运行

适用于本次已确认的服务器，不用于其他部署。公网管理和内部运维接口的 403 已由用户人工确认，不再修改 Nginx。

## 上传脚本，先准备，再选择维护窗口切换

将仓库中的 `scripts/migrate_taki_nonroot.py` 上传至服务器运维目录（如 `/usr/local/sbin/migrate_taki_nonroot.py`，按需通过 `TAKI_MIGRATE_OLD_DIR` / `TAKI_MIGRATE_SOURCE_DIR` 指定旧目录）。脚本只依赖 Python 标准库，迁移前的服务必须仍是本次已确认的部署。

### 第一步：准备，不停服

```bash
sudo systemd-run --unit=taki-nonroot-prepare --collect \
  /usr/bin/python3 /usr/local/sbin/migrate_taki_nonroot.py prepare
sudo journalctl -u taki-nonroot-prepare -n 80 --no-pager
sudo python3 /usr/local/sbin/migrate_taki_nonroot.py status
```

准备是后台 systemd 任务，SSH 断开不会终止它。安装依赖需要时间；`status` 显示 `prepared`、日志出现 `PREPARED` 后才能切换。`status` 可以在后台任务运行时查看；其他修改命令若提示锁被占用，不要重复启动。

准备阶段：

- 创建无登录权限的 `taki` 账号，复制当前发布代码；不从本地工作区发布新代码。
- 从服务器现有 `.venv` 导出所有已安装包的精确版本，在新路径重建虚拟环境。不移动原 `.venv`，不升级依赖。通过包源下载二进制 wheel；无对应 wheel 或依赖不一致时停止，现有服务不变。
- 备份现有 unit、三个 `90-tks-controlled-upgrade.conf` 和依赖快照到 `/var/lib/taki-nonroot-migration/`，该目录仅管理员可访问。
- 将原 `.env` 和刷新令牌文件收紧为 `600`，不更改内容；复制同一份配置为 `/etc/taki/backend.env`，权限为 root:taki `640`。
- 以 `taki` 检查新环境可读取配置、导入框架依赖且不可写发布目录。不导入后端应用，不发送测试模型请求。

Python 虚拟环境不能直接当作可移动目录使用，应在新位置重建：[Python venv 文档](https://docs.python.org/3.12/library/venv.html)。包快照来自实际已安装环境，不是把仓库锁文件当作服务器实际版本：[pip freeze 文档](https://pip.pypa.io/en/stable/cli/pip_freeze/)。

### 第二步：切换，会暂时断开客户端连接

暂停聊天后，在可接受短暂停服的维护窗口执行：

```bash
sudo systemd-run --unit=taki-nonroot-apply --collect \
  /usr/bin/python3 /usr/local/sbin/migrate_taki_nonroot.py apply
sudo journalctl -u taki-nonroot-apply -n 100 --no-pager
sudo python3 /usr/local/sbin/migrate_taki_nonroot.py status
```

切换阶段：

1. 重新检查启动命令、旧配置和 `.env`，若准备后发生变化则拒绝停服。
2. 停止全部三个服务，确认主进程均退出，之后复制数据；保留业务文件、目录、原图、SQLite 数据库和 WAL/SHM 文件。只排除旧 `.env`、`.venv`、`.git`、Python/pytest 缓存。
3. 比对复制前后的文件目录清单及大小，检查普通账号的数据写入权限，不改令牌内容。
4. 将三个 `90-tks-controlled-upgrade.conf` 中的本次发布根路径改到 `/srv`，其他设置不变；新建 `95-taki-data.conf` 固定新数据目录，新建 `99-taki-nonroot.conf` 设置普通账号、私有临时目录、禁止提权、隐藏 `/root`。
5. 保留原入口和端口，启动并检查真实进程 UID 与三个本机 HTTP 健康接口。失败时自动尝试回退。

`systemd` 的用户及目录隔离配置见 [systemd.exec](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html)。

## 切换后，以下路径是权威位置

| 对象 | 位置 |
|---|---|
| 代码和新 `.venv` | `/srv/taki/releases/0f8a000-r1`，root 所有，taki 只读 |
| 数据，包括刷新令牌 | `/var/lib/taki`，taki 所有，其他用户不可读 |
| 配置及密钥 | `/etc/taki/backend.env`，root:taki 640 |
| 原代码 | `/srv/taki-legacy/releases/0f8a000-r1`，保留用于回退 |
| 原数据快照 | `/srv/taki-legacy/Taki-Shiina_Bot/Taki_Shiina_Bot`，保留但不再作为运行数据 |
| 迁移状态、原 unit 和日志 | `/var/lib/taki-nonroot-migration`，仅管理员可访问 |

旧数据目录原本也是源码目录，初次数据复制会保留其中的非缓存文件，不在权限迁移中清理或删除这些文件。它们不进入新服务的 `PYTHONPATH`。发布目录内的 `.env` 和刷新令牌链接分别指向新配置、新数据；旧发布目录的两个链接也更新到同一位置，以供回退。

**迁移后，备份、排障、离线数据校验统一使用 `/var/lib/taki`，不要再把旧源码目录里的数据当作最新数据。**备份时同时保存 `/etc/taki/backend.env`；不要自动轮换 `DATA_ENC_KEY`。

## 验收：健康检查之外，还要检查已有客户端

脚本通过检查会显示 `applied`。进一步确认：

- 三个服务的实际进程均为 `taki`，端口仍只监听 `127.0.0.1` 的 8080/8000/8001。
- 已有客户端的登录状态、刷新、历史、积分和原图仍正常；WebSocket 能重连并同步。无需为了迁移额外发送真实模型测试消息。
- 公网 `/api/v1/admin/gamification-config` 与 `/internal/scene/refresh` 仍为 403。

脚本的本机 HTTP 检查不等于以上客户端验收。恢复服务后，已有业务队列和定时任务继续按原配置运行，可能照常调用模型。

## 回退运行身份和代码，不回退最新数据

遇到问题执行：

```bash
sudo systemd-run --unit=taki-nonroot-rollback --collect \
  /usr/bin/python3 /usr/local/sbin/migrate_taki_nonroot.py rollback
sudo journalctl -u taki-nonroot-rollback -n 100 --no-pager
sudo python3 /usr/local/sbin/migrate_taki_nonroot.py status
```

- 在数据提交前中断：恢复原服务，原数据仍权威；不使用未完成的复制目录。
- 在数据提交后：先停服务，恢复原 `90` 和 root 身份，但保留 `95-taki-data.conf`，继续使用 `/var/lib/taki` 的最新数据以及同一配置、令牌文件。不会用旧快照覆盖新消息、令牌或积分。
- 回退也可能因服务器权限、磁盘或服务本身错误失败；此时保留全部目录和日志，运行 `status`，不要删除目标或反复执行 `prepare`。

不要通过直接删除全部 drop-in、复制旧数据回来或直接更改密钥来回退。自动回退保留了 root 运行风险，修好原因后再安排下一次切换。

## 后续升级必须沿用新布局

迁移不是把原先的 `/root` 发布命令原样继续运行：

- 后续发布根目录改为 `/srv/taki/releases/<版本>`，按该版本的实际已安装依赖建立环境。
- 继续通过 `90-tks-controlled-upgrade.conf` 更新代码路径；服务身份保留在 `99`，数据目录保留在 `95`，不在 `99` 固定代码版本。
- 新发布的后端 `.env` 链接到 `/etc/taki/backend.env`，刷新令牌链接到 `/var/lib/taki/refresh_tokens.json`；目录为 root:taki、组只读可遍历。
- 更新旧部署工具的路径和这两个链接后才能再次运行它；本次没有访问或改写服务器上未知的升级工具。

## 本地验证范围

`Taki_Shiina_Bot/tests/test_ops_scripts.py` 使用合成文件和模拟 systemd 检查包版本约束、复制清单、保留令牌/原图/SQLite 附属文件、拒绝覆盖他人 drop-in、数据提交前恢复、提交后保留新写入的回退。Windows 无创建符号链接权限时，实际符号链接夹具会跳过；真实 Linux 文件权限、依赖安装和服务行为仍由服务器上的 prepare/apply 检查确认。

本地结果：12 项通过，1 项实际符号链接夹具因 Windows 未授予创建符号链接权限而跳过。没有连接服务器或运行 Linux systemd，也没有发送模型测试请求。
