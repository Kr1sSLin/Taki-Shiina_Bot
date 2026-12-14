/**
 * 自检套件 4：历史同步、多页恢复、启动分页、记忆事实纠错、未知帧与断线清理。
 */

import { randomUUID } from 'node:crypto'
import type { WsEchoFrame, WsReplyStreamFrame } from '@shared/protocol'
import type { Services } from '@main/app/services'
import { BASE_FACT_ID, TINY_PNG, sleep, waitFor, type SelftestEnv, type SelftestHarness } from './harness'

export async function runSyncAndRobustnessTests(
  env: SelftestEnv,
  services: Services,
  harness: SelftestHarness
): Promise<void> {
  const { check, section } = harness
  const { apiBaseUrl } = env
  const msgRepo = await import('@main/core/database/repositories/message-repository')
  const factRepo = await import('@main/core/database/repositories/notification-repository')

  /* ------------------------- NFR-12 / 同步 / 鲁棒性 -------------------- */
  section('§6.5 同步与 NFR-12 鲁棒性')

  const fullSync = await services.chat.syncHistory(true)
  check('FR-SYNC-4：全量同步（since=0）成功', fullSync.ok === true && fullSync.mode === 'full', fullSync)

  const countAfterFirstFull = msgRepo.countMessages()
  await services.chat.syncHistory(true)
  check(
    'FR-SYNC-5：重复全量同步幂等（不产生重复行）',
    msgRepo.countMessages() === countAfterFirstFull,
    { before: countAfterFirstFull, after: msgRepo.countMessages() }
  )

  // FR-CHAT-12 / FR-SYNC-3：清空会话后，增量同步**不得**把历史补拉回来。
  // 关键点：增量 since 必须取 max(本地最大时间戳, 游标)，只取前者会在清空后变成 0。
  const beforeClear = msgRepo.countMessages()
  const clearResult = services.chat.clearConversation()
  const afterClearCount = msgRepo.countMessages()
  const afterClearSync = await services.chat.syncHistory(false)
  await sleep(800)
  const afterResyncCount = msgRepo.countMessages()
  check('FR-CHAT-12：清空本地会话生效', beforeClear > 0 && afterClearCount === 0, {
    before: beforeClear,
    after: afterClearCount
  })
  check(
    'FR-CHAT-12 / FR-SYNC-3：清空后增量同步**不会**把历史回灌（游标已推进到 now）',
    afterClearSync.ok === true && afterResyncCount === 0,
    { syncOk: afterClearSync.ok, afterResync: afterResyncCount, cursor: clearResult.cursor }
  )

  /*
   * 回归（问题 1）：同步落库的新消息必须**带消息本体**推送 evt:messagesUpdated。
   * 曾回归为 emit 空数组：渲染端对空事件不做任何处理，断线重连/休眠唤醒后同步到的
   * 消息只进 SQLite、界面永远看不到，必须重启程序才出现。
   * selftest 不创建窗口，这里临时替换 bus.send 捕获广播载荷再还原。
   */
  const seedCount = 3350
  await fetch(apiBaseUrl.replace(/\/api\/v1\/?$/, '') + '/__test__/trigger', {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${services.auth.getAccessToken() ?? ''}` },
    body: JSON.stringify({ kind: 'seed_history', count: seedCount })
  }).catch(() => undefined)

  const { bus } = await import('@main/app/bus')
  const { IPC } = await import('@shared/ipc')
  const originalBusSend = bus.send.bind(bus)
  const capturedMessagesUpdated: Array<{ messages: Array<{ messageId: string; content: string }> }> = []
  const interceptingBus = bus as unknown as { send: (channel: string, payload?: unknown) => void }
  interceptingBus.send = (channel, payload) => {
    if (channel === IPC.evtMessagesUpdated && payload && typeof payload === 'object') {
      capturedMessagesUpdated.push(payload as { messages: Array<{ messageId: string; content: string }> })
    }
    originalBusSend(channel, payload)
  }
  const seededSync = await services.chat.syncHistory(true)
  interceptingBus.send = originalBusSend

  const pushedBodies = capturedMessagesUpdated.flatMap((event) => event.messages)
  check(
    'P2：多页恢复 10050 条拆分后消息，唯一 ID 与内容齐全',
    Array.from({ length: seedCount }, (_, index) => index + 1).every(
      (index) =>
        msgRepo.getMessage(`seed_u_${index}`)?.content === `历史用户消息 ${index}` &&
        msgRepo.getMessage(`seed_b_${index}_0`)?.content === `历史回复 ${index} 第一行` &&
        msgRepo.getMessage(`seed_b_${index}_1`)?.content === `历史回复 ${index} 第二行`
    )
  )
  check(
    'FR-SYNC：同步落库的新消息必须带本体推送 evt:messagesUpdated（而非空事件）',
    seededSync.ok === true &&
      pushedBodies.length >= seedCount * 3 &&
      pushedBodies.every((m) => !!m.messageId && m.content.length > 0),
    { sync: seededSync, events: capturedMessagesUpdated.length, pushed: pushedBodies.length }
  )

  const requestBeforeStartupSync = services.rest.request
  let latestPushedBeforePaging = false
  let pagePushedBeforeFailure = false
  const startupPushed = new Set<string>()
  interceptingBus.send = (channel, payload) => {
    if (channel === IPC.evtMessagesUpdated) {
      for (const message of (payload as { messages: Array<{ messageId: string }> }).messages) {
        startupPushed.add(message.messageId)
      }
    }
    originalBusSend(channel, payload)
  }
  try {
    services.rest.request = async <T>(path: string, options = {}) => {
      if (path !== 'chat/history') return requestBeforeStartupSync.call(services.rest, path, options) as Promise<T>
      const query = (options as { query?: { cursor?: string; since?: number } }).query
      if (query?.since === 0) {
        return { items: [{ messageId: 'startup-latest', role: 'user', content: '最新对话', timestamp: 2000000000000 }] } as T
      }
      if (query?.cursor === 'start') {
        latestPushedBeforePaging = startupPushed.has('startup-latest')
        return {
          historySyncVersion: 1,
          datasetGeneration: 'startup-g',
          nextCursor: 'startup-page',
          hasMore: true,
          items: [{ messageId: 'startup-older', role: 'user', content: '较早对话', timestamp: 100 }]
        } as T
      }
      pagePushedBeforeFailure = startupPushed.has('startup-older')
      throw new Error('合成的后页断线')
    }
    const startupSync = await services.chat.syncHistory(true)
    check(
      '启动先推最新页，分页中途失败仍展示已同步消息',
      !startupSync.ok &&
        latestPushedBeforePaging &&
        pagePushedBeforeFailure &&
        msgRepo.getMessage('startup-latest')?.content === '最新对话'
    )
  } finally {
    services.rest.request = requestBeforeStartupSync
    interceptingBus.send = originalBusSend
  }

  // 本地删除墓碑防复活（用户消息 + 拆分后的 Bot 单段）+ 历史 role=assistant 映射 + 单图补拉容错
  services.chat.deleteMessage('seed_u_1')
  services.chat.deleteMessage('seed_b_1_0')
  const resyncAfterDelete = await services.chat.syncHistory(true)
  services.chat.handleEcho({
    type: 'chat.message.echo',
    requestId: 'seed_u_1',
    payload: {
      clientMessageId: 'seed_u_1',
      content: '历史用户消息 1',
      imageCount: 0,
      timestamp: Date.now(),
      originDeviceId: 'other-device'
    }
  } satisfies WsEchoFrame)
  services.chat.handleReplyStream({
    type: 'chat.reply.stream',
    requestId: 'seed_u_1',
    payload: {
      delta: '',
      done: true,
      messageId: 'seed_b_1',
      finalContent: '历史回复 1 第一行\n历史回复 1 第二行',
      timestamp: Date.now(),
      contentType: 'text',
      modelProvider: 'deepseek',
      requestIds: ['seed_u_1']
    }
  } satisfies WsReplyStreamFrame)
  services.chat.deleteMessage('tombstone-stream-bot_0')
  services.chat.handleReplyStream({
    type: 'chat.reply.stream',
    requestId: 'tombstone-stream-req',
    payload: {
      delta: '',
      done: true,
      messageId: 'tombstone-stream-bot',
      finalContent: '已删首段\n保留次段',
      timestamp: Date.now(),
      contentType: 'text',
      modelProvider: 'deepseek',
      requestIds: ['tombstone-stream-req']
    }
  } satisfies WsReplyStreamFrame)
  check(
    '本地删除墓碑：全量同步与实时流/回声均不复活已删用户消息与 Bot 单段，未删兄弟段保持完好',
    resyncAfterDelete.ok === true &&
      msgRepo.getMessage('seed_u_1') === null &&
      msgRepo.getMessage('seed_b_1_0') === null &&
      msgRepo.getMessage('seed_b_1_1')?.content === '历史回复 1 第二行' &&
      msgRepo.getMessage('tombstone-stream-bot_0') === null &&
      msgRepo.getMessage('tombstone-stream-bot_1')?.content === '保留次段',
    {
      syncOk: resyncAfterDelete.ok,
      seedU1: msgRepo.getMessage('seed_u_1'),
      seedB1_0: msgRepo.getMessage('seed_b_1_0'),
      seedB1_1: msgRepo.getMessage('seed_b_1_1')?.content,
      stream0: msgRepo.getMessage('tombstone-stream-bot_0'),
      stream1: msgRepo.getMessage('tombstone-stream-bot_1')?.content
    }
  )

  services.chat.deleteMessage('deleted-failed-op-user')
  const requestBeforeCompat = services.rest.request
  const downloadBeforeCompat = services.rest.downloadImage
  try {
    const compatPage = {
      historySyncVersion: 1,
      datasetGeneration: 'compat-g',
      nextCursor: 'compat-end',
      hasMore: false,
      items: [
        {
          messageId: 'assistant-compat-1',
          userId: services.auth.status().userId ?? 'u',
          role: 'assistant',
          content: '兼容首段\n兼容次段',
          timestamp: 1700000001000,
          historySource: 'sql'
        },
        {
          messageId: 'broken-img-msg',
          requestId: 'broken-img-req',
          userId: services.auth.status().userId ?? 'u',
          role: 'user',
          content: '[图片]',
          imageCount: 2,
          timestamp: 1700000002000,
          historySource: 'sql'
        }
      ],
      operations: [
        {
          status: 'failed',
          requestIds: ['deleted-failed-op-user'],
          sources: [
            {
              messageId: 'deleted-failed-op-user',
              requestId: 'deleted-failed-op-user',
              userId: services.auth.status().userId ?? 'u',
              role: 'user',
              content: '已删除的失败消息',
              timestamp: 1700000003000,
              imageCount: 0
            }
          ]
        }
      ]
    }
    services.rest.request = async <T>(path: string, options = {}) =>
      path === 'chat/history'
        ? (compatPage as unknown as T)
        : (requestBeforeCompat.call(services.rest, path, options) as Promise<T>)
    services.rest.downloadImage = async (_requestId: string, index: number) => {
      if (index === 0) throw new Error('HTTP 404')
      return { mimeType: 'image/png', bytes: TINY_PNG }
    }
    const compatSync = await services.chat.syncHistory(true)
    const compatScope = JSON.stringify([services.rest.baseUrl, services.auth.status().userId])
    check(
      '历史兼容 role=assistant 正确落为 bot 且拆分多段',
      compatSync.ok === true &&
        msgRepo.getMessage('assistant-compat-1_0')?.role === 'bot' &&
        msgRepo.getMessage('assistant-compat-1_0')?.content === '兼容首段' &&
        msgRepo.getMessage('assistant-compat-1_1')?.role === 'bot' &&
        msgRepo.getMessage('assistant-compat-1_1')?.content === '兼容次段',
      {
        ok: compatSync.ok,
        p0: msgRepo.getMessage('assistant-compat-1_0'),
        p1: msgRepo.getMessage('assistant-compat-1_1')
      }
    )
    check(
      '原图补拉单图 404 非致命容错并清理任务键，且失败 operations 不复活已删消息',
      compatSync.ok === true &&
        msgRepo.getMessage('broken-img-msg')?.attachments?.length === 1 &&
        msgRepo.getHistoryState(`${compatScope}:image:broken-img-msg`) === null &&
        msgRepo.getMessage('deleted-failed-op-user') === null,
      {
        attachments: msgRepo.getMessage('broken-img-msg')?.attachments?.length,
        pendingJob: msgRepo.getHistoryState(`${compatScope}:image:broken-img-msg`),
        deletedOpMsg: msgRepo.getMessage('deleted-failed-op-user')
      }
    )
  } finally {
    services.rest.request = requestBeforeCompat
    services.rest.downloadImage = downloadBeforeCompat
  }

  const factsInserted = await services.chat.pullFacts()
  check('FR-SYNC-7：用户事实独立游标补拉可用', typeof factsInserted === 'number', factsInserted)
  if (process.env.TKS_SELFTEST_USE_MOCK === '1') {
    const ownedFact = factRepo
      .listFacts()
      .find((item) => item.userId === services.auth.status().userId && item.factId !== BASE_FACT_ID)
    check('PRD-06 U02：模拟服务产生可纠正的用户事实', !!ownedFact)
    if (ownedFact) {
      const before = await services.memory.detail(ownedFact.factId)
      const correctedContent = '用户明确纠正后的合成事实'
      await services.memory.correctFact(ownedFact.factId, correctedContent, before.revision)
      const after = await services.memory.detail(ownedFact.factId)
      check(
        'PRD-06 U02：纠错保留 factId 并产生 0.6 正式新修订',
        after.factId === before.factId &&
          after.revision === before.revision + 1 &&
          after.content === correctedContent &&
          after.score === 0.6 &&
          after.stage === 'formal'
      )
      let staleRejected = false
      try {
        await services.memory.correctFact(ownedFact.factId, '过期请求', before.revision)
      } catch {
        staleRejected = true
      }
      check('PRD-06 U02：旧修订纠错被拒绝', staleRejected)
      await services.chat.pullFacts()
      const projected = factRepo.listFacts().find((item) => item.factId === ownedFact.factId)
      check(
        'PRD-06 U02：新修订进入本地事实投影',
        projected?.revision === after.revision &&
          projected.fact === (projected.modelPermission === 'allowed' ? correctedContent : ''),
        { projected, after }
      )
    }
  }

  // NFR-12：注入未知帧后连接仍存活
  await fetch(apiBaseUrl.replace(/\/api\/v1\/?$/, '') + '/__test__/trigger', {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${services.auth.getAccessToken() ?? ''}` },
    body: JSON.stringify({ kind: 'unknown_frame' })
  }).catch(() => undefined)
  await sleep(700)
  check(
    'NFR-12：未知 type 的帧不导致连接断开',
    services.conn.getState().status === 'connected' && services.conn.isConnected(),
    services.conn.getState()
  )

  // FR-CONN-8 / §10.2：断线时在途请求必须被标记为 CONNECTION_LOST 而非静默丢弃。
  //
  // 注意场景选择：§10.2 的消息状态机把「用户消息已 sent」视为**终态**，
  // 只有**正在流式接收**（streaming）的消息才在断线时转 error(CONNECTION_LOST)。
  // 因此这里必须等到占位消息真正出现（首批 delta 到达）后再断开，
  // 否则测的是「已送达但没有回复」这种不该被标错的场景。
  const disconnectReqId = randomUUID()
  services.chat.send({ requestId: disconnectReqId, content: '这条消息用于验证断线清理', attachmentIds: [] })

  const streamingAppeared = await waitFor(
    () => msgRepo.getMessage(msgRepo.pendingMessageId(disconnectReqId)),
    10000,
    '流式占位消息出现'
  )
  check('FR-CHAT-5：首批 delta 到达后出现 streaming 占位消息', !!streamingAppeared, streamingAppeared?.status)

  services.chat.handleConnectionLost()

  check(
    'FR-CONN-8：断线时清空打字态与排队态',
    services.chat.pendingState().typing === false && services.chat.pendingState().queuedRequestIds.length === 0,
    services.chat.pendingState()
  )
  check(
    'FR-CONN-8 / FR-NET-2：断线后丢弃流式占位（避免与全量同步拉回的正式回复重复）',
    msgRepo.getMessage(msgRepo.pendingMessageId(disconnectReqId)) === null,
    msgRepo.getMessage(msgRepo.pendingMessageId(disconnectReqId))
  )
  check(
    'FR-CONN-8 / §10.2：在途用户消息被标记为 CONNECTION_LOST（而非静默丢弃）',
    msgRepo.getMessage(disconnectReqId)?.status === 'error' &&
      msgRepo.getMessage(disconnectReqId)?.errorCode === 'CONNECTION_LOST',
    msgRepo.getMessage(disconnectReqId) && {
      status: msgRepo.getMessage(disconnectReqId)?.status,
      errorCode: msgRepo.getMessage(disconnectReqId)?.errorCode
    }
  )
  check(
    '§10.2：断线清理后不存在残留 streaming 消息',
    msgRepo.listMessages({ limit: 600 }).every((m) => m.status !== 'streaming'),
    msgRepo.listMessages({ limit: 600 }).filter((m) => m.status === 'streaming').map((m) => m.messageId)
  )

  check(
    'FR-CHAT-4：未连接时禁止发送（不做离线队列）',
    await (async () => {
      services.conn.stop()
      await sleep(200)
      try {
        services.chat.send({ requestId: randomUUID(), content: 'x', attachmentIds: [] })
        return false
      } catch (err) {
        return (err as Error).message === 'NOT_CONNECTED'
      }
    })()
  )

  /* ------------------- IPC 错误载荷与设置边界（回归守护） ------------------ */
  section('§5.2 / §6.8 / §7.0 IPC 错误载荷与设置边界')

  // 跨 contextBridge 的错误码传递：Electron 传递 Error 时只保留 message/stack/name，
  // 自定义属性会丢，因此载荷必须编码进 message 才能被渲染端还原。
  const { encodeIpcErrorPayload, readIpcErrorPayload, toIpcFailure, TksApiError } = await import('@shared/errors')
  const { getSettings } = await import('@main/app/config-store')
  const roundTripErr = new Error(
    encodeIpcErrorPayload({ code: 40204, i18nKey: 'error.api.40204', appErrorCode: null, message: 'AI 调用失败' })
  )
  const decoded = readIpcErrorPayload(roundTripErr)
  check(
    '§5.2：错误码/i18n key 可经 message 编码穿过 contextBridge 被还原（40204 分支依赖它）',
    decoded?.code === 40204 && decoded?.i18nKey === 'error.api.40204',
    decoded
  )
  const plainErr = new Error('普通错误')
  check('§5.2：非 IPC 异常不会被误判为带错误码', readIpcErrorPayload(plainErr) === null, readIpcErrorPayload(plainErr))
  const e2eFail = toIpcFailure(new TksApiError('积分不足', { code: 40201, httpStatus: 200 }))
  check(
    '§7.0：TksApiError 转信封后仍带 code=40201 与对应 i18n key',
    e2eFail.code === 40201 && e2eFail.i18nKey === 'error.api.40201',
    e2eFail
  )

  // FR-SET-7：非法快捷键必须报错，不得静默替换成默认值
  const shortcutBefore = getSettings().globalShortcut
  const invalidShortcut = services.shortcuts.update('Control+Alt+ThisIsNotAKey', true)
  check(
    'FR-SET-7：非法快捷键被拒绝并给出 i18n 提示（不静默回落默认值）',
    invalidShortcut.ok === false && invalidShortcut.errorI18nKey === 'settings.shortcut.invalid',
    invalidShortcut
  )
  check(
    'FR-SET-7：被拒绝时不改动已保存的快捷键',
    getSettings().globalShortcut === shortcutBefore,
    { before: shortcutBefore, after: getSettings().globalShortcut }
  )
  const validShortcut = services.shortcuts.update('Control+Alt+K', true)
  check(
    'FR-SET-7：合法快捷键可正常保存并注册',
    validShortcut.ok === true && getSettings().globalShortcut === 'Control+Alt+K',
    validShortcut
  )
  services.shortcuts.update(shortcutBefore, true)
}
