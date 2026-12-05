# P1 默认识图模型升级（`gemini-3.5-flash-lite`）离线评估与错峰发布核验档案

- **对应需求与验收**：`FR-R1-05`、`AC-P1-05`、`INV-02`、`INV-09`、PRD §10.1 第 5 步
- **涉及代码与配置变更**：
  - `Taki_Shiina_Bot/services/vision_generation.py`：新增模块常量 `DEFAULT_VISION_MODEL = "gemini-3.5-flash-lite"`，实现 `GEMINI_MODEL` 空串/空白默认回落及 `ThinkingConfig` 双代际分派
  - `Taki_Shiina_Bot/core/config.py`：已冻结 `DEFAULT_VISION_MODEL = "gemini-3.5-flash-lite"`
  - `Taki_Shiina_Bot/.env.example`：`GEMINI_MODEL` 默认模板值更新为 `gemini-3.5-flash-lite`
- **评估边界声明**：本次离线核验**严禁访问真实外部付费 API**，全部验证均基于本地 `.venv` 真实 `google-genai` SDK 类型系统、内存中 Pillow 合成 PNG/JPEG 样本（含模拟 EXIF 坐标）与本地 Stub 桩执行，确保零外部网络请求、零费用消耗与 100% 可复现。

---

## 一、SDK 版本门槛实测证据

### 1.1 依赖锁与本地 `.venv` 实测版本

| 项目 | 文件 / 路径 | 版本 / 声明 | 结论 |
|---|---|---|---|
| 本地测试环境解释器 | `Taki_Shiina_Bot/.venv` | Python `3.14.6` | 通过 |
| 本地 `.venv` SDK | `Taki_Shiina_Bot/.venv` | `google-genai==2.24.0` | 通过 |
| 本地 `.venv` 图像处理 | `Taki_Shiina_Bot/.venv` | `pillow==12.3.0` | 通过 |
| Windows 锁定文件 | `Taki_Shiina_Bot/requirements-lock.txt` | `google-genai==2.24.0` | 与本地 `.venv` 一致 |
| Linux 生产锁定文件 | `Taki_Shiina_Bot/requirements-linux-py312.lock` | `google-genai==2.29.0` | 更高次版本，兼容 `ThinkingLevel` |
| 顶层依赖清单 | `Taki_Shiina_Bot/requirements.txt` | `google-genai` | 已纳入 |

### 1.2 `ThinkingLevel.MINIMAL` 与 `ThinkingConfig` 字段实测结果

在本地 `Taki_Shiina_Bot/.venv` 执行以下 SDK 类型探测与依赖一致性检查：

```bash
# SDK 能力核验
Taki_Shiina_Bot/.venv/Scripts/python.exe -c "
import importlib.metadata as md
from google.genai import types
print('google-genai:', md.version('google-genai'))
print('ThinkingLevel:', [m.name for m in types.ThinkingLevel])
print('MINIMAL:', repr(types.ThinkingLevel.MINIMAL))
print('ThinkingConfig fields:', list(types.ThinkingConfig.model_fields.keys()))
cfg3 = types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)
cfg25 = types.ThinkingConfig(thinking_budget=0)
print('cfg3:', cfg3.model_dump(exclude_none=True))
print('cfg25:', cfg25.model_dump(exclude_none=True))
"

# 依赖冲突核验
Taki_Shiina_Bot/.venv/Scripts/python.exe -m pip check
```

实测输出存档：

```text
google-genai: 2.24.0
ThinkingLevel: ['THINKING_LEVEL_UNSPECIFIED', 'MINIMAL', 'LOW', 'MEDIUM', 'HIGH']
MINIMAL: <ThinkingLevel.MINIMAL: 'MINIMAL'>
ThinkingConfig fields: ['include_thoughts', 'thinking_budget', 'thinking_level']
cfg3: {'thinking_level': <ThinkingLevel.MINIMAL: 'MINIMAL'>}
cfg25: {'thinking_budget': 0}

No broken requirements found.
```

核验结论：
1. `google-genai==2.24.0`（Windows 锁）及 `2.29.0`（Linux 锁）均满足 Gemini 3.x `ThinkingConfig` 门槛，完整支持 `types.ThinkingLevel.MINIMAL` 以及 `types.ThinkingConfig.model_fields` 中的 `include_thoughts`、`thinking_budget`、`thinking_level` 字段；
2. 构造 `types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)` 时，`thinking_budget` 保持 `None` 且在 `exclude_none=True` 序列化中不会输出，严格杜绝向 Gemini 3.x 发送已废弃的 `thinking_budget` 字段；
3. 构造 `types.ThinkingConfig(thinking_budget=0)` 时，`thinking_level` 保持 `None` 且仅输出 `thinking_budget: 0`，与 Gemini 2.5 Flash 系列保持完全向后兼容；
4. `.venv` 执行 `pip check` 返回 `No broken requirements found.`，零依赖冲突。

---

## 二、双代际参数与安全预算离线评估矩阵

### 2.1 分派规则与对外契约冻结

- **对外契约零变更**：`services/vision_generation.py` 继续导出 `VISION_DESCRIPTION_PROMPT` 与 `async def describe_images(images: list[dict[str, Any]], caption: str) -> str`，新增只读常量 `DEFAULT_VISION_MODEL = "gemini-3.5-flash-lite"`（与 `core/config.py` 冻结常量保持一致）。
- **模型名解析**：`model = (os.getenv("GEMINI_MODEL") or "").strip() or DEFAULT_VISION_MODEL`（未设置、空串或纯空白均默认回落至 `"gemini-3.5-flash-lite"`）。
- **双代际 `ThinkingConfig` 分派（按 `normalized = model.removeprefix("models/")`）**：
  - `normalized.startswith(("gemini-3-", "gemini-3."))` -> `types.ThinkingConfig(thinking_level=types.ThinkingLevel.MINIMAL)`（严禁设置 `thinking_budget`）；
  - `normalized in ("gemini-2.5-flash", "gemini-2.5-flash-lite")` -> `types.ThinkingConfig(thinking_budget=0)`（严禁设置 `thinking_level`）；
  - 其余模型（如 `"gemini-2.5-pro"`）-> 保持 `config.thinking_config = None` 不设置。

### 2.2 本地离线合成样本规格

全部样本通过 Pillow 在内存中实时构造，不包含任何个人相册照片或真实地理位置：

| 样本编号 | 格式 / MIME | 分辨率 | 字节数 | SHA-256 前 16 位 | 合成特征 |
|---|---|---|---|---|---|
| `S-JPG-EXIF` | JPEG (`image/jpeg`) | `64x64` RGB | `751` B | `1dc25b450e5559bb` | 写入合法 EXIF 段，Tag `270` (`ImageDescription`) = `"GPS:31.2304,121.4737"` |
| `S-PNG-RGBA` | PNG (`image/png`) | `128x128` RGBA | `395` B | `0ad6f8c934164de4` | 纯合成红色透明通道色块，验证多图混合 MIME 透传 |

### 2.3 双代际请求构造矩阵（离线 Stub 实测）

使用 `[S-JPG-EXIF, S-PNG-RGBA]` 双图合成负载与中文留言 `"合成双图样本测试"`，在本地拦截 `genai.models.AsyncModels.generate_content` 并包装 `genai.Client` 进行逐项断言：

| 用例 | `GEMINI_MODEL` 输入 | 解析后 `model` | `thinking_config` 序列化负载 | `max_output_tokens` | `HttpOptions` 超时 / 重试 | 原始字节与 MIME 透传 | 结果 |
|---|---|---|---|---|---|---|---|
| 默认未设置 | `<unset>` | `gemini-3.5-flash-lite` | `{"thinking_level": "MINIMAL"}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| 默认空串 | `""` | `gemini-3.5-flash-lite` | `{"thinking_level": "MINIMAL"}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| 默认纯空白 | `"   \t "` | `gemini-3.5-flash-lite` | `{"thinking_level": "MINIMAL"}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| 显式 3.5 | `"gemini-3.5-flash-lite"` | `gemini-3.5-flash-lite` | `{"thinking_level": "MINIMAL"}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| `models/` 前缀 3.5 | `"models/gemini-3.5-flash-lite"` | `models/gemini-3.5-flash-lite` | `{"thinking_level": "MINIMAL"}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| 3.x 连字符族 | `"gemini-3-flash"` | `gemini-3-flash` | `{"thinking_level": "MINIMAL"}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| 现网回滚 2.5 | `"gemini-2.5-flash"` | `gemini-2.5-flash` | `{"thinking_budget": 0}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| `models/` 前缀 2.5 | `"models/gemini-2.5-flash"` | `models/gemini-2.5-flash` | `{"thinking_budget": 0}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| 兼容 2.5 Lite | `"gemini-2.5-flash-lite"` | `gemini-2.5-flash-lite` | `{"thinking_budget": 0}` | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |
| 其他模型 | `"gemini-2.5-pro"` | `gemini-2.5-pro` | `None`（未设置） | `1024` | `20000 ms` / `attempts=1` | JPEG+PNG 逐字节一致 | PASS |

### 2.4 安全策略、EXIF 透传脱敏与预算契约对比矩阵（`INV-02`）

| 契约检查项 | 阈值 / 规范 | `gemini-3.5-flash-lite` 实测 | `gemini-2.5-flash` 实测 | 一致性 |
|---|---|---|---|---|
| 公共政策前缀 | `public_text("image_description")`（`public_policy_version=08-v0.3`, `task=image_description`）+ `require_public_text(prompt)` | 完整注入并通过校验 | 完整注入并通过校验 | 100% 一致 |
| 文本输入预算 | `MODEL_INPUT_BYTES = 98,304` B | 超限时调用前抛出 `ModelBudgetExceeded("识图文本输入超过预算")`，未触发 SDK | 同左 | 100% 一致 |
| 原图与 Inline 总量预算 | `MAX_INLINE_IMAGE_BYTES = 14,000,000` B 且 inline 总负载 `< 20,000,000` B | 超限时调用前抛出 `ValueError("images exceed Gemini inline request budget")`，未触发 SDK | 同左 | 100% 一致 |
| EXIF 原图透传与下游坐标脱敏 | 原始 JPEG/EXIF 原样送 Gemini；`TextGenerator` 脱敏返回文本中的经纬度后再送聊天模型 | 识图侧收到完整 `GPS:31.2304,121.4737` EXIF；聊天模型 prompt 保留主体 `"灰猫"`、剔除 `31.2304`/`121.4737`；4 次租约栅栏校验全部通过 | 既有 `test_reliable_image_vision.py` 同路径通过 | 100% 一致 |
| `MAX_TOKENS` 截断拦截 | 任一 candidate `finish_reason == FinishReason.MAX_TOKENS` | 抛出 `ModelBudgetExceeded("识图输出未完整结束")` | 同左 | 100% 一致 |
| 识图输出字节上限 | `VISION_OUTPUT_BYTES = 4,096` B | 超限时抛出 `ModelBudgetExceeded("模型返回超过大小预算")` | 同左 | 100% 一致 |
| 空白描述拒绝 | `raw.strip() == ""` | 抛出 `ValueError("vision model returned no description")` | 同左 | 100% 一致 |
| 超时与单次重试约束 | `HttpOptions(timeout=20_000, retry_options=HttpRetryOptions(attempts=1))` + `asyncio.wait_for(..., timeout=20)` | 实测 `timeout=20000`, `attempts=1`, `wait_for=20s` | 同左 | 100% 一致 |

### 2.5 上线前预发 / 算力节点真实 Key P50/P95 复测标准命令

> [!IMPORTANT]
> 本节命令**仅在预发或独立算力节点**执行，需由运维人员临时注入预发 `GEMINI_API_KEY`（严禁将真实 Key 写入仓库或文档）。通过对比同一批脱敏测试图的响应耗时（P50 / P95）、`MAX_TOKENS` 触发率与客观事实描述质量，作为切流前最终放行依据。

```bash
# 在预发 / 算力节点的发布目录内执行（默认使用项目 .venv）
# 运行前临时导出预发 Key：export GEMINI_API_KEY="<staging-key>"
cd /root/taki-releases/<staging-release>/Taki_Shiina_Bot

../.venv/bin/python - <<'PY'
import asyncio, io, os, statistics, time
from PIL import Image, ImageDraw
from services.vision_generation import describe_images

assert os.getenv("GEMINI_API_KEY"), "请先在当前 shell 导出预发 GEMINI_API_KEY"

def build_samples():
    samples = []
    # 样本 1：合成含清晰文字的 PNG
    im1 = Image.new("RGB", (320, 160), (245, 245, 245))
    draw = ImageDraw.Draw(im1)
    draw.rectangle([20, 20, 120, 140], fill=(40, 110, 220))
    draw.text((140, 68), "LIVE 19:30", fill=(20, 20, 20))
    b1 = io.BytesIO()
    im1.save(b1, format="PNG")
    samples.append(("png-text", "image/png", b1.getvalue(), "图片里写了什么时间？"))

    # 样本 2：合成含 EXIF 坐标的 JPEG
    im2 = Image.new("RGB", (256, 256), (30, 150, 90))
    exif = Image.Exif()
    exif[270] = "GPS:31.2304,121.4737"
    b2 = io.BytesIO()
    im2.save(b2, format="JPEG", exif=exif)
    samples.append(("jpeg-exif", "image/jpeg", b2.getvalue(), "描述一下画面颜色。"))
    return samples

async def benchmark(model_name: str, rounds: int = 5):
    os.environ["GEMINI_MODEL"] = model_name
    samples = build_samples()
    latencies_ms = []
    failures = 0
    truncations = 0
    for r in range(rounds):
        for tag, mime, raw, caption in samples:
            t0 = time.perf_counter()
            try:
                desc = await describe_images([{"raw": raw, "mimeType": mime}], caption)
                dt = (time.perf_counter() - t0) * 1000.0
                latencies_ms.append(dt)
                print(f"[{model_name} r={r+1} {tag}] {dt:.0f}ms | {desc[:60]}")
            except Exception as exc:
                failures += 1
                if "未完整结束" in str(exc):
                    truncations += 1
                print(f"[{model_name} r={r+1} {tag}] ERR: {type(exc).__name__}: {exc}")
    latencies_ms.sort()
    p50 = statistics.median(latencies_ms) if latencies_ms else -1
    p95_idx = max(0, int(len(latencies_ms) * 0.95) - 1) if latencies_ms else 0
    p95 = latencies_ms[p95_idx] if latencies_ms else -1
    print(f"SUMMARY model={model_name} ok={len(latencies_ms)} fail={failures} max_tokens={truncations} P50={p50:.0f}ms P95={p95:.0f}ms")

async def main():
    for m in ("gemini-2.5-flash", "gemini-3.5-flash-lite"):
        await benchmark(m, rounds=5)

asyncio.run(main())
PY
```

建议放行门槛：
- `gemini-3.5-flash-lite` 复测 `fail == 0` 且 `max_tokens == 0`；
- `gemini-3.5-flash-lite` P95 耗时明显低于 20s 单次超时红线（建议 `P95 <= 8000 ms` 且不劣于 `gemini-2.5-flash` 基线超过 20%）；
- 客观描述满足无角色代入、无幻觉、文字识别准确。

---

## 三、现网独立错峰切换与秒级回退 SOP（对齐 PRD §10.1 第 5 步）

现网服务结构参考 `design/production-runtime-20261126.md`：
- 涉及识图调用的两个独立服务：`taki-ws` 与 `taki-http`（均可通过可靠运行时执行 `describe_images`）；
- 运行数据与旧 `.env` 目录：`BOT_DATA_DIR=/root/Taki-Shiina_Bot/Taki_Shiina_Bot`；
- 发布目录：`/root/taki-releases/<release-name>/Taki_Shiina_Bot`（共用或独立的 `.venv`）。

### 3.1 错峰隔离铁律（与 P1 代码重构解耦）

1. **严禁耦合切流**：部署 P1 架构重构所用的 systemd drop-in（`/etc/systemd/system/taki-ws.service.d/zzzz-tks-refactor-p1.conf` 与 `/etc/systemd/system/taki-http.service.d/zzzz-tks-refactor-p1.conf`）内**严禁**写入 `GEMINI_MODEL`；
2. P1 代码上线期间，现网进程继续读取 `BOT_DATA_DIR/.env` 中原有配置（`GEMINI_MODEL=gemini-2.5-flash`），代码中的双代际分支自动走 `thinking_budget=0`，实现“先验证重构稳定性，再独立切换识图模型”的风险隔离。

### 3.2 切换前置门槛（全部满足方可切流）

1. **P1 重构观察窗口 `>= 48 小时`**：`taki-ws`、`taki-http`、`taki-auth` 连续稳定运行满 48 小时，无结构性报错或性能回归；
2. **现网 `.venv` SDK 能力就地核验通过**：在目标发布目录的现网 `.venv` 中执行以下单行命令并确认退出码为 `0` 且输出包含 `'thinking_level'`：

```bash
cd /root/taki-releases/<active-p1-release>
.venv/bin/python -c "from google.genai import types; types.ThinkingLevel.MINIMAL; print(types.ThinkingConfig.model_fields.keys())"
```

> [!WARNING]
> 若现网软链的 `.venv`（历史沿用 `chat-retry-fix-20261118/.venv`）报 `AttributeError: ThinkingLevel` 或缺少 `thinking_level`，**严禁**切流；须先按 `Taki_Shiina_Bot/requirements-linux-py312.lock`（`google-genai==2.29.0`）重建或升级发布目录 `.venv` 并复跑上述探针与 `pip check`。

3. **预发 / 算力节点真实 Key P50/P95 复测通过**（见第 2.5 节）。

### 3.3 独立切流步骤（单独 drop-in 覆盖 `.env`）

因 `dotenv.load_dotenv(..., override=False)` 不会覆盖进程已注入的环境变量，且文件名 `zzzz-tks-vision-model.conf` 按字典序排在 `zzzz-tks-refactor-p1.conf` 之后，为 `taki-ws` 与 `taki-http` 分别写入独立 drop-in 即可精准覆盖 `BOT_DATA_DIR/.env` 中的旧 `GEMINI_MODEL`（不修改 `.env` 文件本身）：

```bash
# 1. 为 taki-ws 与 taki-http 写入独立识图模型 drop-in
sudo tee /etc/systemd/system/taki-ws.service.d/zzzz-tks-vision-model.conf > /dev/null <<'EOF'
[Service]
Environment="GEMINI_MODEL=gemini-3.5-flash-lite"
EOF

sudo tee /etc/systemd/system/taki-http.service.d/zzzz-tks-vision-model.conf > /dev/null <<'EOF'
[Service]
Environment="GEMINI_MODEL=gemini-3.5-flash-lite"
EOF

# 2. 重载配置并滚动重启两个服务
sudo systemctl daemon-reload && sudo systemctl restart taki-ws taki-http

# 3. 核验生效环境变量与服务状态
systemctl show taki-ws taki-http -p ActiveState -p Environment | grep -E "ActiveState|GEMINI_MODEL"
sudo journalctl -u taki-ws -u taki-http --since "2 minutes ago" --no-pager -n 50
```

### 3.4 秒级回退 SOP（零代码改动、零重构回滚）

当切流后任意观察指标触发阈值或发现描述质量异常时，仅删除上述两份独立 drop-in 并重启服务，即可在数秒内回退至 `BOT_DATA_DIR/.env` 中的 `GEMINI_MODEL=gemini-2.5-flash`（自动恢复 `thinking_budget=0`），**完全不影响 P1 重构 drop-in 与代码版本**：

```bash
sudo rm -f /etc/systemd/system/taki-ws.service.d/zzzz-tks-vision-model.conf \
           /etc/systemd/system/taki-http.service.d/zzzz-tks-vision-model.conf
sudo systemctl daemon-reload && sudo systemctl restart taki-ws taki-http

# 确认回退后 Environment 中已不再包含覆盖项且服务恢复 active
systemctl show taki-ws taki-http -p ActiveState -p Environment | grep -E "ActiveState|GEMINI_MODEL"
```

### 3.5 切流后 24 小时重点观察指标与回退红线

| 观察指标 | 统计口径 / 排查入口 | 正常基线目标 | 触发即时回退阈值 |
|---|---|---|---|
| **识图失败率** | `taki-ws` / `taki-http` 日志与可靠存储中含图轮次识图异常占比（含超时、空描述、SDK 参数错误） | `< 1%`（且无参数校验 `400` 错误） | 连续 15 分钟 `>= 5%` 或出现任意 SDK 参数不兼容 `400` |
| **`MAX_TOKENS` 截断次数** | `ModelBudgetExceeded("识图输出未完整结束")` 日志命中次数 | `0` 次 / 24h | 24h 内 `>= 3` 次或连续 2 轮含图请求触发截断 |
| **识图 P95 耗时** | `describe_images` 单次调用端到端耗时 P95（硬超时上限 `20,000 ms`） | `<= 8,000 ms` 且不显著高于 `2.5-flash` 基线 | P95 `> 12,000 ms` 或出现超时激增 |
| **含图轮次 `50302` 比例** | 含图请求因上游识图失败 / 预算拦截进入 `50302`（fail-closed）的比例 | `< 1%` | 连续 30 分钟 `>= 5%` 或连续 3 笔含图轮次返回 `50302` |
