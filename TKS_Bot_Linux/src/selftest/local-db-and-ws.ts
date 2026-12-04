/**
 * 自检套件 1：本地 SQLite 数据模型、迁移、FR-DB-1、多气泡拆分与 P3 逐连接 WS 心跳隔离。
 */

import { join } from 'node:path'
import type { Paths } from '@main/app/paths'
import { BASE_FACT_ID, waitFor, type SelftestHarness } from './harness'

export async function runLocalDbAndWsTests(harness: SelftestHarness): Promise<Paths> {
  const { check, section } = harness

  /* ------------------------- 目录 / 数据库 / 迁移 ---------------------- */
  section('§9 本地数据模型与迁移（真实 better-sqlite3）')

  const { ensureDirs } = await import('@main/app/paths')
  const dirs = ensureDirs()
  check('FR-DSK-12：XDG 目录已创建', !!dirs.configDir && !!dirs.dataDir && !!dirs.logsDir)

  const { initDatabase, closeDatabase, SCHEMA_VERSION } = await import('@main/core/database/db')
  const { db, integrity } = initDatabase(dirs.databasePath)
  check('EDGE-L14：完整性校验通过', integrity === 'ok', integrity)

  const version = db.pragma('user_version', { simple: true }) as number
  check('FR-DB-3：user_version 迁移到最新版本', version === SCHEMA_VERSION, { version, SCHEMA_VERSION })

  const tables = (
    db.prepare("SELECT name FROM sqlite_master WHERE type IN ('table','view')").all() as Array<{ name: string }>
  ).map((r) => r.name)
  for (const table of [
    'chat_messages',
    'chat_attachments',
    'bot_notifications',
    'user_facts',
    'reminders',
    'user_progress_cache',
    'points_ledger_cache',
    'makeup_cards_cache',
    'makeup_candidates_cache'
  ]) {
    check(`§9：表 ${table} 存在`, tables.includes(table))
  }
  check('FR-CHAT-17：FTS5 全文索引已建', tables.includes('chat_messages_fts'))

  const journalMode = db.pragma('journal_mode', { simple: true }) as string
  check('NFR-13：WAL 模式已启用', journalMode.toLowerCase() === 'wal', journalMode)
  const fk = db.pragma('foreign_keys', { simple: true }) as number
  check('§9.2：外键约束已开启（附件级联删除依赖它）', fk === 1, fk)

  // PRD-06 U-A01: replay and out-of-order revisions must never re-enable a blocked fact.
  const factRepo = await import('@main/core/database/repositories/notification-repository')
  const { getCursor } = await import('@main/core/database/repositories/message-repository')
  const baseFact = {
    factId: BASE_FACT_ID,
    userId: 'selftest-owner',
    timestamp: 1000,
    fact: '合成事实',
    stage: 'candidate' as const,
    truthStatus: 'pending' as const,
    revisionStatus: 'active' as const,
    score: 0,
    revisionId: 'revision-1'
  }
  factRepo.applyFactPage(
    [{ ...baseFact, revision: 1, permissionVersion: 1, modelPermission: 'allowed', eventId: 'selftest-memory-created', sequence: 10 }],
    10
  )
  factRepo.applyFactPage(
    [{ ...baseFact, fact: '', revision: 2, permissionVersion: 2, modelPermission: 'blocked', eventId: 'selftest-memory-disabled', sequence: 11 }],
    11
  )
  factRepo.applyFactPage(
    [{ ...baseFact, revision: 1, permissionVersion: 1, modelPermission: 'allowed', eventId: 'selftest-memory-stale', sequence: 12 }],
    12
  )
  factRepo.applyFactPage(
    [{ ...baseFact, fact: '', revision: 2, permissionVersion: 2, modelPermission: 'blocked', eventId: 'selftest-memory-disabled', sequence: 11 }],
    12
  )
  const blocked = factRepo.listFacts().find((item) => item.factId === baseFact.factId)
  check(
    'PRD-06 U-A01：乱序与重放不恢复已禁用事实，游标推进',
    blocked?.modelPermission === 'blocked' && blocked.revision === 2 && getCursor('memory_events') === 12,
    blocked
  )
  try {
    factRepo.applyFactPage([{ ...baseFact, revision: 3, eventId: '', sequence: 13 }], 13)
    check('PRD-06 U-A01：坏事件不得推进游标', false)
  } catch {
    check('PRD-06 U-A01：坏事件不得推进游标', getCursor('memory_events') === 12)
  }
  // The synthetic page above uses sequence 10-12. Reset its cursor before
  // the mock server integration flow, whose independent sequence starts at 1.
  db.prepare("UPDATE sync_cursors SET value=0 WHERE key='memory_events'").run()

  /* ------------------------- FR-DB-1 / 去重 / 拆分 --------------------- */
  section('§9.2 FR-DB-1 与 §6.3 多气泡拆分（真实落库）')

  const msgRepo = await import('@main/core/database/repositories/message-repository')

  // FR-DB-1：更新消息状态后附件仍须存在
  msgRepo.upsertMessage({
    messageId: 'selftest_msg',
    sessionId: 'default_session',
    role: 'user',
    content: '带图片的消息',
    status: 'sending',
    timestamp: Date.now()
  })
  const att = msgRepo.insertAttachment({
    messageId: 'selftest_msg',
    sessionId: 'default_session',
    mimeType: 'image/png',
    localPath: join(dirs.attachmentsDir, 'selftest.png'),
    fileSize: 1234,
    width: 10,
    height: 10
  })
  msgRepo.updateMessageStatus('selftest_msg', 'sent')
  const stillThere = msgRepo.listAttachmentsByMessage('selftest_msg')
  check(
    'FR-DB-1：更新消息**不丢附件**（用 UPDATE 而非 INSERT OR REPLACE）',
    stillThere.length === 1 && stillThere[0].attachmentId === att.attachmentId,
    { count: stillThere.length }
  )

  // FR-CHAT-6：拆分规则
  const parts = msgRepo.splitBotContent('bot_abc', '第一行\n\n第二行\n第三行', 1000)
  check('FR-CHAT-6：按 \\n 拆分并过滤空行', parts.length === 3, parts)
  check(
    'FR-CHAT-6：主键为 {messageId}_{index}',
    parts[0].messageId === 'bot_abc_0' && parts[1].messageId === 'bot_abc_1',
    parts.map((p) => p.messageId)
  )
  check(
    'FR-CHAT-6：timestamp 递增为 {ts}+{index}',
    parts[0].timestamp === 1000 && parts[2].timestamp === 1002,
    parts.map((p) => p.timestamp)
  )
  const single = msgRepo.splitBotContent('bot_single', '只有一行', 2000)
  check('FR-CHAT-6：单行时保留原 messageId（与其它端保持一致）', single.length === 1 && single[0].messageId === 'bot_single', single)
  const empty = msgRepo.splitBotContent('bot_empty', '\n\n   \n', 3000)
  check('FR-CHAT-10：全空白内容不产生任何气泡', empty.length === 0, empty)

  check(
    'FR-SYNC-9：剥离 【MM-DD HH:MM】 历史前缀',
    msgRepo.stripHistoryTimestampPrefix('【08-22 17:22】你好') === '你好',
    msgRepo.stripHistoryTimestampPrefix('【08-22 17:22】你好')
  )
  check(
    'FR-SYNC-8：识别服务端「新的一天」分隔标记',
    msgRepo.isHistorySeparator('──── 新的一天 ────') === true && msgRepo.isHistorySeparator('普通消息') === false
  )

  /*
   * 回归：upsertMessage 必须区分「就地修复」与「无变化」。
   * 历史同步靠 'updated' 判断要不要刷新 UI；若退回布尔值，
   * 被修复成 sent 的消息会在界面上一直显示「发送失败」。
   */
  const healId = `heal_probe_${Date.now()}`
  const healBase = {
    messageId: healId,
    sessionId: 'default_session',
    role: 'user' as const,
    content: '等待确认的消息',
    timestamp: Date.now()
  }
  const healInsert = msgRepo.upsertMessage({ ...healBase, status: 'error', errorCode: 'SEND_FAILED' })
  const healUpdate = msgRepo.upsertMessage({ ...healBase, status: 'sent' })
  const healNoop = msgRepo.upsertMessage({ ...healBase, status: 'sent' })
  check(
    '回归：upsertMessage 区分 inserted / updated / unchanged（状态修复必须可被感知）',
    healInsert === 'inserted' && healUpdate === 'updated' && healNoop === 'unchanged',
    { healInsert, healUpdate, healNoop }
  )
  check(
    '回归：状态修复后 error_code 被清空且状态为 sent',
    (() => {
      const row = msgRepo.listMessages({ limit: 500 }).find((m) => m.messageId === healId)
      return row?.status === 'sent' && !row?.errorCode
    })()
  )

  // FR-INT-12 / EDGE-L21：Bot 消息去重
  msgRepo.markDelivered(['dup_1', 'dup_1'])
  check('EDGE-L21：delivered_bot_messages 去重表可记录', msgRepo.isDelivered('dup_1'))
  check('EDGE-L21：未投递的 ID 判定为 false', msgRepo.isDelivered('never') === false)

  // EDGE-L7：孤儿 streaming 规整
  msgRepo.upsertMessage({
    messageId: 'pending_orphan_with_content',
    sessionId: 'default_session',
    role: 'bot',
    content: '半截回复',
    status: 'streaming',
    timestamp: Date.now()
  })
  msgRepo.upsertMessage({
    messageId: 'pending_orphan_empty',
    sessionId: 'default_session',
    role: 'bot',
    content: '   ',
    status: 'streaming',
    timestamp: Date.now()
  })
  const normalized = msgRepo.normalizeStreamingMessages()
  check('EDGE-L7：有内容的 streaming 转为 received、空内容被删除', normalized.promoted >= 1 && normalized.deleted >= 1, normalized)
  check(
    'EDGE-L7：规整后无残留 streaming 孤儿',
    msgRepo.listMessages({ limit: 500 }).filter((m) => m.status === 'streaming').length === 0
  )

  // FR-CHAT-12：清空会话推进游标
  const cursorBefore = msgRepo.getCursor('chat_history')
  const cleared = msgRepo.clearConversationSession({ advanceCursor: true })
  check(
    'FR-CHAT-12：清空会话后 cursor 推进到 now（防止历史立刻被补拉回灌）',
    cleared.cursor > cursorBefore && cleared.cursor > Date.now() - 5000,
    { before: cursorBefore, after: cleared.cursor }
  )

  // FR-CHAT-17：FTS5 搜索
  msgRepo.upsertMessage({
    messageId: 'fts_probe',
    sessionId: 'default_session',
    role: 'user',
    content: '今天写了一个很长的递归函数',
    status: 'sent',
    timestamp: Date.now()
  })
  const found = msgRepo.searchMessages('递归函数', 10)
  check('FR-CHAT-17：FTS5 中文全文搜索命中', found.some((m) => m.messageId === 'fts_probe'), found.length)

  closeDatabase()
  process.stdout.write(`  \u001b[90m（数据库层断言完成，重新建库用于后续端到端流程）\u001b[0m\n`)

  section('P3 逐连接心跳与旧连接隔离（真实 loopback WS）')
  {
    const { WebSocketServer } = await import('ws')
    const { WsClient } = await import('@main/core/network/ws-client')
    const { PROTOCOL } = await import('@shared/levels')
    const server = new WebSocketServer({ port: 0, host: '127.0.0.1' })
    await new Promise<void>((resolve) => server.once('listening', resolve))
    const address = server.address() as { port: number }
    const client = new WsClient()
    type Socket = import('ws').default
    let peer: Socket | null = null
    let failed = 0
    let seenFrames = 0
    const ticks: Array<() => void> = []
    const originalInterval = global.setInterval
    const incoming: Array<Record<string, unknown>> = []
    server.on('connection', (socket) => {
      peer = socket
      socket.on('message', (raw) => incoming.push(JSON.parse(String(raw))))
    })
    client.on('heartbeatFailed', () => {
      failed += 1
    })
    client.on('error', () => {})
    client.on('frame', () => {
      seenFrames += 1
    })
    // 只压缩心跳时钟，不替换 WebSocket 或响应处理。
    global.setInterval = ((callback: () => void, interval: number) => {
      if (interval === PROTOCOL.HEARTBEAT_INTERVAL_MS) ticks.push(callback)
      return originalInterval(callback, interval)
    }) as typeof setInterval
    try {
      const connect = async (): Promise<void> => {
        client.connect(`ws://127.0.0.1:${address.port}`, 'synthetic-token')
        if (!(await waitFor(() => client.isOpen() && peer, 2000, 'P3 loopback open'))) throw new Error('P3 loopback open failed')
      }
      await connect()
      const oldSocket = (client as unknown as { socket: Socket }).socket
      const oldMessage = oldSocket.listeners('message')[0]
      const oldOpen = oldSocket.listeners('open')[0]
      const oldClose = oldSocket.listeners('close')[0]
      const tick = (): void => {
        ticks[ticks.length - 1]()
      }
      tick()
      await waitFor(() => incoming.length === 1, 2000, 'P3 ping')
      const timestamp = (incoming[0].payload as { timestamp: number }).timestamp
      peer!.send(JSON.stringify({ type: 'pong', timestamp: Date.now(), pingTimestamp: timestamp }))
      await waitFor(() => seenFrames === 1, 2000, 'P3 matching pong')
      tick()
      tick()
      tick()
      check('P3：匹配回显重置连续超时计数', failed === 0)
      peer!.send(JSON.stringify({ type: 'pong', pingTimestamp: -1 }))
      await waitFor(() => seenFrames === 2, 2000, 'P3 mismatched pong')
      tick()
      check('P3：错误回显不能证明存活，无 pong 触发恢复事件', failed === 1)
      await connect()
      const before = seenFrames
      oldMessage.call(oldSocket, Buffer.from('{"type":"pong"}'), false)
      oldOpen.call(oldSocket)
      oldClose.call(oldSocket, 1006, Buffer.from('stale'))
      check('P3：旧连接回调不能关闭或污染新连接', client.isOpen() && seenFrames === before)
      tick()
      tick()
      tick()
      peer!.send(JSON.stringify({ type: 'pong', timestamp: Date.now() }))
      await waitFor(() => seenFrames === before + 1, 2000, 'P3 legacy pong')
      tick()
      check('P3：重连清除在途心跳并兼容旧 pong', failed === 1)
    } finally {
      global.setInterval = originalInterval
      client.close(true)
      for (const socket of server.clients) socket.terminate()
      await new Promise<void>((resolve) => server.close(() => resolve()))
    }
  }

  return dirs
}
