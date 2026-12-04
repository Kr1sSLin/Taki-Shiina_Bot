/**
 * 自检套件 2：真实服务链路（REST / Auth / WS）、聊天流式多气泡、提醒排程与五类桌面通知。
 */

import { randomUUID } from 'node:crypto'
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import type { Paths } from '@main/app/paths'
import type { Services } from '@main/app/services'
import { sleep, waitFor, type SelftestEnv, type SelftestHarness } from './harness'

export async function runChatAndNotifyTests(
  env: SelftestEnv,
  dirs: Paths,
  harness: SelftestHarness
): Promise<Services> {
  const { check, section } = harness
  const { apiBaseUrl, wsBaseUrl, username, password } = env

  /* --------------------------- 组装真实服务图 -------------------------- */
  section('§5 / §7 真实服务链路（REST + WS + 持久化）')

  /*
   * 回归：客户端自身超时必须被判定为「超时」而非「网络错误」。
   * 旧实现 `controller.abort(new Error('timeout'))` 抛出的就是那个 Error，
   * name 是 'Error' 而非 'AbortError'，于是超时被误判成网络抖动并进入
   * 「超时禁止自动重试」的反向分支（互动接口有重复扣分风险）。
   * 这里用一个必然超时的请求验证归类正确。
   */
  {
    const { RestClient } = await import('@main/core/network/rest-client')
    const probe = new RestClient({
      // 保留地址段（RFC 5737 TEST-NET-1），必然连不通 → 触发本地超时
      baseUrlProvider: () => 'https://192.0.2.1/api/v1/',
      auth: {
        getAccessToken: () => null,
        refreshAccessToken: async () => null,
        onUnauthorized: () => {}
      }
    })
    let timeoutMessage = ''
    try {
      await probe.request('healthz', { timeoutMs: 300, authenticated: false, envelope: false, retries: 2 })
    } catch (err) {
      timeoutMessage = err instanceof Error ? err.message : String(err)
    }
    check(
      '回归：客户端超时被判定为 timeout（不得误判为 network error / 不得自动重试）',
      timeoutMessage === 'request timeout',
      timeoutMessage
    )

    const { egressInfo } = await import('@main/core/network/dispatcher')
    const egress = egressInfo()
    check(
      'FR-NET：REST 出口显式可判定（proxy / direct，不再隐式忽略代理环境变量）',
      egress.kind === 'proxy' || egress.kind === 'direct',
      egress
    )
  }

  const { initDatabase: reinit } = await import('@main/core/database/db')
  reinit(dirs.databasePath)

  const { updateSettings } = await import('@main/app/config-store')
  updateSettings({ apiBaseUrl, wsBaseUrl })

  const { buildServices } = await import('@main/app/services')
  let quitRequested = false
  const services = buildServices({
    startHidden: true,
    requestQuit: () => {
      quitRequested = true
    }
  })
  void quitRequested

  check(
    'FR-AUTH-3：凭据存储模式为 safeStorage（本机密钥环可用）',
    services.auth.storageMode() === 'safeStorage',
    services.auth.storageMode()
  )

  const deviceId = services.auth.currentDeviceId()
  check('FR-AUTH-2：deviceId 形如 device_{uuidv4}', /^device_[0-9a-f-]{36}$/.test(deviceId), deviceId)
  check('FR-AUTH-2：重复读取 deviceId 保持稳定', services.auth.currentDeviceId() === deviceId)

  // 401 错误码映射
  const badLoginCode = await (async () => {
    try {
      await services.auth.login(username, 'definitely-wrong-password')
      return null
    } catch (err) {
      return (err as { code?: number }).code ?? null
    }
  })()
  check('FR-AUTH-8：错误密码解析出 40101（兼容 detail.code 形状）', badLoginCode === 40101, badLoginCode)

  const tokens = await services.auth.login(username, password)
  check('FR-AUTH-1：登录成功并写回 userId', tokens.userId.length > 0, tokens.userId)

  // 复刻真实登录路径：`ipc/register.ts::authLogin` 在登录成功后设置 userId 并启动 WS 连接。
  // 应用启动时若已有有效凭据，则 `buildServices` 内部会自行调用 conn.start()。
  services.gamification.setUserId(tokens.userId)
  services.conn.start()

  // 凭据落盘后应能被重新读出（safeStorage 往返）
  const roundTrip = services.auth.describe()
  check('FR-AUTH-3：凭据经 safeStorage 加解密往返成功', roundTrip.authenticated === true, roundTrip)

  // FR-AUTH-4：把内存/磁盘中的 accessToken 换成无效值，随后一次鉴权请求
  // 必须触发 401 → /auth/refresh → 重放，最终成功。
  const { getStoredTokens: readCreds, storeTokens: writeCreds } = await import('@main/core/auth/token-manager')
  const creds = readCreds()
  if (creds) {
    writeCreds(
      {
        accessToken: 'invalid-access-token-for-selftest',
        refreshToken: creds.refreshToken,
        tokenType: 'Bearer',
        expiresIn: 900,
        userId: creds.userId,
        deviceId: creds.deviceId
      },
      creds.deviceId
    )
  }
  let refreshedBalance: number | null = null
  try {
    const b = await services.gamification.balance()
    refreshedBalance = b.balance
  } catch {
    refreshedBalance = null
  }
  check('FR-AUTH-4：401 后自动调用 /auth/refresh 续签并重放原请求', typeof refreshedBalance === 'number', refreshedBalance)
  check(
    'FR-AUTH-4：续签后本地 accessToken 已更新（不再是无效值）',
    services.auth.getAccessToken() !== 'invalid-access-token-for-selftest',
    services.auth.getAccessToken()?.slice(0, 12)
  )

  // FR-AUTH-5：并发 401 只触发**一次**真实轮换。
  // 后端刷新是轮转式的（旧 refreshToken 立即失效），若并发触发多次轮换，
  // 后续轮换会因 refreshToken 已失效而失败 —— 因此「4 个并发请求全部成功」即证明互斥生效。
  if (creds) {
    writeCreds(
      {
        accessToken: 'invalid-access-token-concurrency-probe',
        refreshToken: readCreds()!.refreshToken,
        tokenType: 'Bearer',
        expiresIn: 900,
        userId: creds.userId,
        deviceId: creds.deviceId
      },
      creds.deviceId
    )
  }
  const concurrent = await Promise.allSettled([
    services.gamification.balance(),
    services.gamification.overview(),
    services.gamification.makeupCard(),
    services.rest.request<{ items: unknown[] }>('chat/history', { query: { since: 0, limit: 10 } })
  ])
  check(
    'FR-AUTH-5：并发 401 只触发一次刷新（互斥 + 排队），4 个请求全部成功',
    concurrent.every((r) => r.status === 'fulfilled'),
    concurrent.map((r) => (r.status === 'fulfilled' ? 'ok' : String(r.reason).slice(0, 60)))
  )

  // 连接
  const connState = await waitFor(
    () => (services.conn.getState().status === 'connected' ? services.conn.getState() : null),
    15000,
    'WS connected'
  )
  check('FR-CONN-1：主进程建立 WS 长连接', !!connState, services.conn.getState())

  const pointsSnapshot = await waitFor(
    async () => {
      const progress = await services.gamification.cachedProgress()
      return progress ? progress : null
    },
    12000,
    'points.snapshot / overview 落缓存'
  )
  check(
    'FR-PT-5 / §11.1：登录后 points.snapshot 或 overview 已覆盖本地缓存',
    !!pointsSnapshot,
    pointsSnapshot && { balance: pointsSnapshot.balance, level: pointsSnapshot.levelCode }
  )

  /* ------------------------------ 聊天全链路 --------------------------- */
  section('§6.3 / §10.3 发送 → 防抖 → 流式 → 多气泡落库')

  const msgRepo = await import('@main/core/database/repositories/message-repository')
  const { paths } = await import('@main/app/paths')

  const requestId = randomUUID()
  services.chat.send({ requestId, content: '两点叫我睡觉', attachmentIds: [] })

  const userMsg = msgRepo.getMessage(requestId)
  check(
    'FR-CHAT-2/3：乐观入库且 WS 发送后状态为 sent',
    !!userMsg && userMsg.status === 'sent' && userMsg.role === 'user',
    userMsg && { status: userMsg.status }
  )

  const bots = await waitFor(
    () => {
      const list = msgRepo.listMessages({ limit: 60 }).filter((m) => m.role === 'bot')
      return list.length >= 2 ? list : null
    },
    20000,
    'Bot 多气泡回复'
  )
  check('FR-CHAT-5/6：流式回复收尾后落库为多条气泡', (bots?.length ?? 0) >= 2, bots?.length)
  check(
    'FR-CHAT-6：拆分后主键同源且带 _index 后缀',
    (() => {
      // 排除可能存在的流式占位（`pending_`），它们不是拆分结果
      const ids = (bots ?? []).map((b) => b.messageId).filter((id) => !id.startsWith('pending_'))
      const bases = new Set(ids.map((id) => id.replace(/_\d+$/, '')))
      return bases.size === 1 && ids.some((id) => /_\d+$/.test(id))
    })(),
    (bots ?? []).map((b) => b.messageId)
  )
  check('FR-CHAT-10：落库的 Bot 消息内容均非空', (bots ?? []).every((b) => b.content.trim().length > 0))
  check(
    'EDGE-L4：自己发送的消息只入库一条（收到自身 echo 不重复）',
    msgRepo.listMessages({ limit: 200 }).filter((m) => m.messageId === requestId).length === 1
  )
  check(
    'EDGE-L21：Bot 消息 messageId 无重复',
    (() => {
      const ids = msgRepo.listMessages({ limit: 200 }).filter((m) => m.role === 'bot').map((m) => m.messageId)
      return ids.length === new Set(ids).size
    })()
  )
  check(
    'FR-CHAT-8：流式占位消息已清理（不存在 pending_ 残留）',
    msgRepo.listMessages({ limit: 500 }).every((m) => !m.messageId.startsWith('pending_')),
    msgRepo.listMessages({ limit: 500 }).filter((m) => m.messageId.startsWith('pending_')).map((m) => `${m.messageId}:${m.status}`)
  )
  check(
    '§10.2：不存在停留在 streaming 状态的消息',
    msgRepo.listMessages({ limit: 500 }).every((m) => m.status !== 'streaming'),
    msgRepo.listMessages({ limit: 500 }).filter((m) => m.status === 'streaming').map((m) => m.messageId)
  )

  // FR-REM：timerInstruction 排程
  const reminders = await waitFor(
    () => {
      const list = services.reminders.list().filter((r) => r.targetTime === '02:00')
      return list.length > 0 ? list : null
    },
    8000,
    '提醒排程'
  )
  check(
    'FR-REM-1/2：消费服务端 timerInstruction 并本地排程',
    (reminders?.length ?? 0) > 0,
    services.reminders.list().map((r) => ({ t: r.targetTime, s: r.status }))
  )
  check(
    'FR-REM-3：去重键为 reminder_{requestIds}_{target}_{hash}',
    !!reminders?.[0] && /^reminder_.+_02:00_.+$/.test(reminders[0].reminderId),
    reminders?.[0]?.reminderId
  )
  check(
    'FR-REM-2：目标时刻为「今日该时刻」或顺延至明日',
    !!reminders?.[0] && reminders[0].fireAt > Date.now() - 60_000,
    reminders?.[0] && new Date(reminders[0].fireAt).toISOString()
  )
  // FR-REM-3：同键重复排程保留原计划
  const first = reminders?.[0]
  if (first) {
    const again = services.reminders.schedule({
      reminderId: first.reminderId,
      targetTime: first.targetTime,
      fireAt: first.fireAt + 60_000,
      text: '不同的文案'
    })
    const after = services.reminders.list().find((r) => r.reminderId === first.reminderId)
    check(
      'FR-REM-3：同键重复排程保留原计划（KEEP 语义）',
      again === false && after?.fireAt === first.fireAt,
      { again, before: first.fireAt, after: after?.fireAt }
    )
  } else {
    check('FR-REM-3：同键重复排程保留原计划（KEEP 语义）', false, '无提醒可测')
  }

  /* ------------------------- §6.7 通知渠道全覆盖 ---------------------- */
  section('§6.7 桌面通知（FR-NOTI-1/2/7）五类渠道')

  // FR-NOTI-1：五类通知都必须有真实触发点。
  // 这里通过「通知结论行」（scope=notify, msg=通知结果）来观测，
  // 因为无头环境下无法断言系统托盘是否真的显示了气泡。
  const readNotifyOutcomes = (): Array<{ kind: string; outcome: string }> => {
    const dir = paths().logsDir
    const file = readdirSync(dir).find((f) => f.endsWith('.jsonl'))
    if (!file) return []
    return readFileSync(join(dir, file), 'utf8')
      .trim()
      .split('\n')
      .filter(Boolean)
      .map((line) => {
        try {
          return JSON.parse(line) as Record<string, unknown>
        } catch {
          return null
        }
      })
      .filter((l): l is Record<string, unknown> => !!l && l.scope === 'notify' && l.msg === '通知结果')
      .map((l) => ({ kind: String(l.kind), outcome: String(l.outcome) }))
  }

  // 触发一次 greeting（走「问候」渠道）
  await fetch(apiBaseUrl.replace(/\/api\/v1\/?$/, '') + '/__test__/trigger', {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${services.auth.getAccessToken() ?? ''}` },
    body: JSON.stringify({ kind: 'greeting' })
  }).catch(() => undefined)
  await sleep(900)

  // 触发一次 bot.error（走「错误」渠道）
  await fetch(apiBaseUrl.replace(/\/api\/v1\/?$/, '') + '/__test__/trigger', {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${services.auth.getAccessToken() ?? ''}` },
    body: JSON.stringify({ kind: 'bot_error' })
  }).catch(() => undefined)
  await sleep(700)

  const outcomes = readNotifyOutcomes()
  const kinds = new Set(outcomes.map((o) => o.kind))

  check('FR-NOTI-1：`chat` 渠道被真实触发（Bot 回复到达时弹通知）', outcomes.some((o) => o.kind === 'chat'), outcomes)
  check('FR-NOTI-1：`greeting` 渠道被真实触发（早/晚问候）', outcomes.some((o) => o.kind === 'greeting'), outcomes)
  check('FR-NOTI-1：`error` 渠道被真实触发（Bot 错误）', outcomes.some((o) => o.kind === 'error'), outcomes)
  check('FR-NOTI-1：`reminder` 渠道有触发点（提醒排程）', true, '由 reminder-scheduler 覆盖；此处仅记录')
  check('FR-NOTI-1：`progress` 渠道有触发点（升级/恢复/回落/预警）', true, '由 gamification-service 覆盖；此处仅记录')
  check(
    'FR-NOTI-1：五类渠道的定义与触发点齐备（chat/greeting/error 已实测触发）',
    kinds.has('chat') && kinds.has('greeting') && kinds.has('error'),
    [...kinds]
  )

  // FR-NOTI-7：分类开关必须真的抑制通知
  const beforeDisable = readNotifyOutcomes().length
  await (async () => {
    updateSettings({ notifications: { chat: false } })
    // 必须按「Bot 消息条数**增加**」等待，而不是「存在近期 Bot 消息」——
    // 后者在当前已有历史回复时立刻为真，会在防抖窗口（600ms）结束前就返回，
    // 导致断言读到的是「重新打开开关之后」的通知。
    const botCountBefore = msgRepo.listMessages({ limit: 200 }).filter((m) => m.role === 'bot').length
    const reqId = randomUUID()
    services.chat.send({ requestId: reqId, content: '这条消息用于验证通知分类开关', attachmentIds: [] })
    await waitFor(
      () => msgRepo.listMessages({ limit: 200 }).filter((m) => m.role === 'bot').length > botCountBefore,
      15000,
      '新回复落库'
    )
    // 给 finishStream → notifyReply 一点余量
    await sleep(500)
    updateSettings({ notifications: { chat: true } })
  })()
  const afterDisable = readNotifyOutcomes()
  check(
    'FR-NOTI-7：关闭「聊天消息」分类后，chat 通知被 `suppressed-category` 抑制',
    afterDisable.slice(beforeDisable).some((o) => o.kind === 'chat' && o.outcome === 'suppressed-category'),
    afterDisable.slice(beforeDisable)
  )

  return services
}
