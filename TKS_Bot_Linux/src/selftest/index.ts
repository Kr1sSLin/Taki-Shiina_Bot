/**
 * 无界面集成自检（诊断 / 验收用，`npm run selftest`）。
 *
 * 以**真实 Electron 主进程**运行，但不创建窗口、不加载渲染进程，因此可在
 * 无显示器、无 GPU、甚至连 Chromium 渲染子进程都无法启动的受限环境中使用
 * （例如 CI 容器或 bwrap 沙箱）。
 *
 * 覆盖的是客户端风险最高、也最值得实测的那一层：
 *   safeStorage 凭据 → REST（401 自动续签）→ WS 长连接 → 防抖流式回复 →
 *   多气泡拆分落库 → 重复投递去重 → 提醒排程 → 积分/等级/互动/补签卡 → 数据迁移
 *
 * 用法：
 *   node mock-server/server.mjs &            # 先起 Mock
 *   npm run selftest                         # 再跑自检
 *   TKS_SELFTEST_API=http://127.0.0.1:8787/api/v1/ \
 *   TKS_SELFTEST_WS=ws://127.0.0.1:8787 npm run selftest
 *
 * 也可以指向真实后端（会占用一个设备位并产生真实积分流水）：
 *   TKS_SELFTEST_API=https://takishiinabot.top/api/v1/ \
 *   TKS_SELFTEST_WS=wss://takishiinabot.top \
 *   TKS_SELFTEST_USER=你的用户名 TKS_SELFTEST_PASS=你的密码 npm run selftest
 */

import { app } from 'electron'
import { mkdtempSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { createHarness, type SelftestEnv } from './harness'
import { runLocalDbAndWsTests } from './local-db-and-ws'
import { runChatAndNotifyTests } from './chat-and-notify'
import { runGamificationTests } from './gamification-and-sync'
import { runSyncAndRobustnessTests } from './sync-and-robustness'
import { runMediaAndSecurityTests } from './media-and-security'

async function run(): Promise<number> {
  // 隔离的运行目录，避免污染真实用户数据
  const sandbox = mkdtempSync(join(tmpdir(), 'tks-selftest-'))
  process.env.TKS_CONFIG_DIR = join(sandbox, 'config')
  process.env.TKS_DATA_DIR = join(sandbox, 'data')
  process.env.TKS_STATE_DIR = join(sandbox, 'state')
  // 用 info 而非 warn：自检需要观测 info 级的生命周期事件（如通知结论行、迁移进度）
  const logLevel = process.env.TKS_SELFTEST_VERBOSE === '1' ? 'debug' : 'info'
  process.env.TKS_LOG_LEVEL = logLevel
  const { setLogLevel } = await import('@main/app/logger')
  setLogLevel(logLevel)

  const env: SelftestEnv = {
    sandbox,
    apiBaseUrl: process.env.TKS_SELFTEST_API ?? 'http://127.0.0.1:8787/api/v1/',
    wsBaseUrl: process.env.TKS_SELFTEST_WS ?? 'http://127.0.0.1:8787'.replace('http', 'ws'),
    username: process.env.TKS_SELFTEST_USER ?? 'kris',
    password: process.env.TKS_SELFTEST_PASS ?? 'taki'
  }

  process.stdout.write(
    `\n\u001b[1mTKS Desktop 无界面集成自检\u001b[0m  REST=${env.apiBaseUrl}  WS=${env.wsBaseUrl}\n${'─'.repeat(70)}\n`
  )
  process.stdout.write(`临时目录：${sandbox}\n`)

  const harness = createHarness()

  const dirs = await runLocalDbAndWsTests(harness)
  const services = await runChatAndNotifyTests(env, dirs, harness)
  await runGamificationTests(env, services, harness)
  await runSyncAndRobustnessTests(env, services, harness)
  await runMediaAndSecurityTests(env, services, harness)

  /* -------------------------------- 收尾 ------------------------------ */
  services.dispose()
  return harness.printSummary()
}

/* -------------------------------------------------------------------------- */

app.disableHardwareAcceleration()
app.commandLine.appendSwitch('disable-gpu')

// 自检不需要任何窗口：在 ready 后直接跑逻辑，跑完退出
void app.whenReady().then(async () => {
  let code = 1
  try {
    code = await run()
  } catch (err) {
    process.stdout.write(`\n\u001b[31m集成自检异常终止：\u001b[0m ${(err as Error).message}\n`)
    if (process.env.TKS_SELFTEST_VERBOSE === '1') process.stdout.write(`${(err as Error).stack}\n`)
    code = 1
  }
  app.exit(code)
})
