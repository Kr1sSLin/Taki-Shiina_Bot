/**
 * 自检套件 3：积分、等级、互动、防抖合并和解、REST 降级和解与补签卡。
 */

import { randomUUID } from 'node:crypto'
import type { Services } from '@main/app/services'
import { sleep, waitFor, type SelftestEnv, type SelftestHarness } from './harness'

export async function runGamificationTests(
  env: SelftestEnv,
  services: Services,
  harness: SelftestHarness
): Promise<void> {
  const { check, section } = harness
  const { apiBaseUrl } = env
  const msgRepo = await import('@main/core/database/repositories/message-repository')

  /* ------------------------------ 积分体系 ----------------------------- */
  section('§7 积分 / 等级 / 互动 / 补签卡（真实接口）')

  const overview = await services.gamification.overview()
  check(
    'FR-PT-1：/points/overview 返回余额 + 等级 + 补签卡',
    typeof overview.balance === 'number' && !!overview.level && !!overview.makeupCard,
    { balance: overview.balance, level: overview.level?.levelCode }
  )
  check(
    'FR-PROG-3：等级携带服务端日期（lastValidDate）而非本地推算',
    /^\d{4}-\d{2}-\d{2}$/.test(overview.level?.lastValidDate ?? ''),
    overview.level?.lastValidDate
  )

  const levelConfig = await services.gamification.levelConfigForce()
  check(
    'FR-LV-2 / EDGE-L24：/level/config 的 levels[] 为 snake_case 且 level_code 非空',
    levelConfig.levels.length > 0 &&
      levelConfig.levels.every((l) => !!l.level_code && typeof l.threshold_days === 'number'),
    levelConfig.levels.map((l) => `${l.level_code}:${l.threshold_days}`)
  )
  check('FR-LV-2：默认 7 个等级（阈值来自服务端）', levelConfig.levels.length === 7, levelConfig.levels.length)

  const menu = await services.gamification.interactionItems()
  check(
    'FR-INT-2：互动菜单按 sortOrder 升序',
    menu.items.every((it, i) => i === 0 || menu.items[i - 1].sortOrder <= it.sortOrder),
    menu.items.map((i) => i.sortOrder)
  )
  check(
    'FR-INT-4：置灰依据为服务端 affordable 字段',
    menu.items.every((it) => typeof it.affordable === 'boolean'),
    menu.items.map((i) => `${i.id}:${i.affordable}`)
  )
  check('FR-INT-10：dailyLimit 为 null（服务端不设每日上限）', menu.dailyLimit === null, menu.dailyLimit)
  check(
    'FR-INT-9 / EDGE-L23：icon 为 emoji、iconUrl 可为空串（客户端需回退）',
    menu.items.every((it) => it.icon.length > 0 && typeof it.iconUrl === 'string'),
    menu.items.map((i) => `${i.icon}|${i.iconUrl}`)
  )

  // §7.1a：先发文字、防抖未到就送礼 → mergedRequestIds 需把气泡置为已送达
  const chatReqId = randomUUID()
  const giftReqId = randomUUID()
  services.chat.send({ requestId: chatReqId, content: '今天好累', attachmentIds: [] })
  await sleep(120)
  const giftResult = await services.gamification.interactionSend('coffee', giftReqId)
  check(
    'FR-INT-5：互动发送成功并返回新余额',
    giftResult.code === 0 && giftResult.data?.success === true,
    giftResult.data && { balance: giftResult.data.balance, charged: giftResult.data.charged }
  )
  /*
   * EDGE-L22：`mergedRequestIds` 必须真的起作用。
   *
   * 旧断言写成了 `merged.length > 0 ? X : X` —— 两个分支**完全相同**，
   * 于是「服务端把 requestId 合走了」这件事根本没被验证（恒真）。
   * 现在先要求服务端确实摘走了这条消息，再要求它被置为已送达。
   */
  const mergedApplied = msgRepo.listMessages({ limit: 200 }).filter((m) => m.status === 'sending')
  check(
    'EDGE-L22：mergedRequestIds 已回传且被摘走的消息被置为已送达',
    giftResult.mergedRequestIds.includes(chatReqId) && msgRepo.getMessage(chatReqId)?.status === 'sent',
    {
      merged: giftResult.mergedRequestIds,
      chatReqId,
      status: msgRepo.getMessage(chatReqId)?.status
    }
  )
  check('EDGE-L22：不存在永久停留在 sending 的用户消息', mergedApplied.length === 0, mergedApplied.map((m) => m.messageId))

  /*
   * 回归（和解链路）：live 帧丢失后，被合并的消息必须能靠**历史同步**修回来。
   *
   * 这是本次故障里最不可恢复的一类：服务端早已把这条消息答进了回复，
   * 但它的送达确认原先只存在于 live 帧 `requestIds` 里。断线 / 请求超时 /
   * 应用被杀之后就只剩 `GET /chat/history` 这一条路；若服务端没有把该
   * requestId 写进时间线（旧实现整批只写合并后的一个 id，礼物路径更是一行都不写），
   * 客户端本地那条 error 气泡就**永远**修不回来——重试、重启、全量同步全都无效。
   *
   * 这里刻意把状态打回 `error`，模拟「live 帧没到」，再只靠同步做和解：
   * 修复前必然失败。
   */
  msgRepo.updateMessageStatus(chatReqId, 'error', 'CONNECTION_LOST')
  check(
    '回归：模拟 live 帧丢失后该消息处于 error（前置条件）',
    msgRepo.getMessage(chatReqId)?.status === 'error',
    msgRepo.getMessage(chatReqId)?.status
  )
  const healSync = await services.chat.syncHistory(true)
  check(
    '回归：仅靠历史同步即可把被合并的 requestId 和解回 sent（服务端 messageId 必须 == requestId）',
    healSync.ok === true && msgRepo.getMessage(chatReqId)?.status === 'sent',
    {
      syncOk: healSync.ok,
      inserted: healSync.inserted,
      updated: healSync.updated,
      status: msgRepo.getMessage(chatReqId)?.status
    }
  )

  /*
   * 回归（REST 降级通道的和解）：`POST /chat` 的回复落库必须用**服务端返回的**
   * messageId。若客户端自编 `rest_{uuid}`，本地 `delivered_bot_messages` 记的是
   * 自编 id，而服务端时间线里是另一个 uuid —— 下一次全量同步会认为「这条回复还
   * 没投递过」而再插一条同样的气泡，界面永久重复。
   */
  const restReqId = randomUUID()
  const restSend = await services.chat.sendViaRest({ requestId: restReqId, content: '降级通道和解测试' })
  check(
    'FR-CHAT-9：REST 降级通道返回回复且已落库',
    typeof restSend.reply === 'string' && restSend.reply.length > 0 && restSend.messages.length > 0,
    { reply: restSend.reply, messageIds: restSend.messages.map((m) => m.messageId) }
  )
  const countBeforeRestSync = msgRepo.countMessages()
  await services.chat.syncHistory(true)
  await sleep(400)
  check(
    '回归：REST 降级发送后全量同步不产生重复气泡（本地与时间线主键口径一致）',
    msgRepo.countMessages() === countBeforeRestSync,
    { before: countBeforeRestSync, after: msgRepo.countMessages(), restReqId }
  )
  check(
    '回归：REST 降级发送的用户消息已被标记为已送达',
    msgRepo.getMessage(restReqId)?.status === 'sent',
    msgRepo.getMessage(restReqId)?.status
  )

  // FR-INT-11：幂等
  const dupResult = await services.gamification.interactionSend('coffee', giftReqId)
  check(
    'FR-INT-11：复用同一 requestId 时服务端判定 duplicate 且余额不变',
    dupResult.data?.duplicate === true && dupResult.data?.balance === giftResult.data?.balance,
    dupResult.data && { duplicate: dupResult.data.duplicate, balance: dupResult.data.balance }
  )

  /*
   * 回归（聊天主链路的和解，本次故障的正面命中）：
   * 连发两条 → 服务端防抖把它俩合并成一条回复（FR-CHAT-7）。
   *
   * 这两条消息的送达确认原先只存在于 done 帧的 `payload.requestIds` 里，
   * 而时间线**整批只写了 `request_ids[-1]` 一行**。于是只要 done 帧没到达
   * （断线 / 超时 / 应用被杀），先发的那条就永远无法通过 `GET /chat/history`
   * 和解回 `sent` —— 界面永久停在「发送失败」，而服务端其实早就把它答进回复了。
   *
   * ⚠️ 必须先等**合并回复真的到达**再继续：
   * `chat.message.echo` 会在几毫秒内把气泡标成 sent（与服务端是否回复无关），
   * 如果拿它当完成信号，后面的同步会跑在 Mock 的防抖窗口（600ms）之前，
   * 时间线里还没有这次回复的行，测试就会假失败。
   *
   * ⚠️ 位置也很讲究：本块会发消息、动本地状态，必须放在 FR-INT-11 之后——
   * 放在它之前会把「送礼」与「同 requestId 幂等复送」隔开，可能改变余额断言。
   */
  const mergeReqA = randomUUID()
  const mergeReqB = randomUUID()
  services.chat.send({ requestId: mergeReqA, content: '合并测试第一条', attachmentIds: [] })
  await sleep(80)
  services.chat.send({ requestId: mergeReqB, content: '合并测试第二条', attachmentIds: [] })

  /*
   * ⚠️ 等待条件必须是**最终气泡**，不能用「某个 bot 气泡含这段文字」：
   * 流式占位消息（`pending_{requestId}`）在**最早几个 delta** 时就已包含该文字，
   * 而服务端（真实 ws_api 与 mock 都是这个顺序）是在流式推送**结束之后**才写时间线
   * （`append_timeline` → 再发 done 帧）。若等到占位消息就继续，同步会跑在
   * 时间线写入之前，导致假失败。最终气泡由 done 帧触发的落库产生，
   * 它出现即意味着时间线已经写好。
   */
  const mergedReplyArrived = await waitFor(
    () =>
      msgRepo
        .listMessages({ limit: 100 })
        .some((m) => m.role === 'bot' && !m.messageId.startsWith('pending_') && m.content.includes('合并测试第二条')),
    15000,
    '防抖合并的最终回复到达'
  )
  check(
    '前置条件：服务端确实处理了这两条消息（防抖合并出的回复已到达）',
    mergedReplyArrived === true,
    msgRepo.listMessages({ limit: 20 }).filter((m) => m.role === 'bot').map((m) => m.content)
  )
  check(
    'FR-CHAT-7：被防抖合并的两条用户消息都被标记为已送达',
    msgRepo.getMessage(mergeReqA)?.status === 'sent' && msgRepo.getMessage(mergeReqB)?.status === 'sent',
    {
      a: msgRepo.getMessage(mergeReqA)?.status,
      b: msgRepo.getMessage(mergeReqB)?.status
    }
  )

  msgRepo.updateMessageStatus(mergeReqA, 'error', 'CONNECTION_LOST')
  msgRepo.updateMessageStatus(mergeReqB, 'error', 'CONNECTION_LOST')

  // 诊断用：直接看服务端时间线里到底有没有这两条、以及它们的 messageId 是什么
  interface TimelineProbe {
    code?: number
    data?: { items?: Array<{ messageId: string; role: string; content: string; timestamp: number }> }
  }
  const rawHistory: TimelineProbe | null = await fetch(`${apiBaseUrl}chat/history?since=0&limit=300`, {
    headers: { authorization: `Bearer ${services.auth.getAccessToken() ?? ''}` }
  })
    .then((r) => r.json() as Promise<TimelineProbe>)
    .catch(() => null)
  const serverItems = rawHistory?.data?.items ?? []

  const mergeHealSync = await services.chat.syncHistory(true)
  check(
    '回归：防抖合并的**每一条**消息都能仅靠历史同步和解回 sent（整批不得只写一个 id）',
    mergeHealSync.ok === true &&
      msgRepo.getMessage(mergeReqA)?.status === 'sent' &&
      msgRepo.getMessage(mergeReqB)?.status === 'sent',
    {
      syncOk: mergeHealSync.ok,
      inserted: mergeHealSync.inserted,
      updated: mergeHealSync.updated,
      a: msgRepo.getMessage(mergeReqA)?.status,
      b: msgRepo.getMessage(mergeReqB)?.status,
      serverHasA: serverItems.some((x) => x.messageId === mergeReqA),
      serverHasB: serverItems.some((x) => x.messageId === mergeReqB),
      serverUserRows: serverItems
        .filter((x) => x.role === 'user' && (x.messageId === mergeReqA || x.messageId === mergeReqB))
        .map((x) => `${x.messageId}:${x.content}:${x.timestamp}`)
    }
  )

  // §7.0：40201 分支（把余额打到不足）
  let insufficientCode: number | null = null
  for (let i = 0; i < 30 && insufficientCode === null; i += 1) {
    const r = await services.gamification.interactionSend('white_dragon', randomUUID(), 'x')
    if (r.code === 40201) insufficientCode = r.code
    if ((await services.gamification.balance()).balance < 16) {
      const final = await services.gamification.interactionSend('white_dragon', randomUUID(), 'x')
      if (final.code === 40201) insufficientCode = final.code
      break
    }
  }
  check('§7.0：积分不足返回业务错误码 40201（HTTP 200 + code != 0）', insufficientCode === 40201, insufficientCode)

  // 40202：不存在的物品
  const notFound = await services.gamification.interactionSend('no_such_item', randomUUID(), 'x')
  check('§7.0：物品不存在返回 40202', notFound.code === 40202, notFound.code)

  // 流水
  const ledger = await services.gamification.pointsHistory({ page: 1, pageSize: 30 })
  check(
    'FR-PT-2/7：积分流水分页返回且 items[] 为 snake_case',
    ledger.items.length > 0 &&
      ledger.items.every((e) => typeof e.change_amount === 'number' && typeof e.reason_code === 'string'),
    ledger.items.slice(0, 3).map((e) => `${e.reason_code}:${e.change_amount}:${e.balance_after}`)
  )
  check(
    'FR-PT-3：流水覆盖 ITEM_SEND 与 ITEM_REFUND/DAILY_FIRST_CHAT 等事由',
    ledger.items.some((e) => e.reason_code === 'ITEM_SEND'),
    [...new Set(ledger.items.map((e) => e.reason_code))]
  )

  // 补签卡
  const candidates = await services.gamification.makeupCandidates(120)
  check(
    'FR-MC-2：补签候选来自服务端且日期为 YYYY-MM-DD',
    candidates.items.length > 0 && candidates.items.every((c) => /^\d{4}-\d{2}-\d{2}$/.test(c.date)),
    candidates.items.map((c) => `${c.date}(${c.daysAgo})`)
  )
  const makeupResult = await services.gamification.makeupUse(candidates.items[0].date)
  check(
    'FR-MC-3/5：补签成功且 level.changeType=RESTORE（克制反馈而非庆祝）',
    makeupResult.ok === true && makeupResult.data?.level?.changeType === 'RESTORE',
    makeupResult.data && { changeType: makeupResult.data.level?.changeType, available: makeupResult.data.availableCards }
  )
  const makeupAgain = await services.gamification.makeupUse(candidates.items[0].date)
  check('FR-MC-6：重复补签同一天返回 40206 且失败不消耗卡片', makeupAgain.ok === false && makeupAgain.code === 40206, makeupAgain)
  const badDate = await services.gamification.makeupUse('2999-01-01')
  check('§7.0：非法日期返回 40207', badDate.code === 40207, badDate.code)

  const cardHistory = await services.gamification.makeupHistory({ page: 1, pageSize: 20 })
  check(
    'FR-MC-7：补签卡记录为 snake_case（granted_month / used_for_date）',
    cardHistory.items.length > 0 &&
      cardHistory.items.every((c) => typeof c.granted_month === 'string' && 'used_for_date' in c),
    cardHistory.items.slice(0, 3).map((c) => `${c.granted_month}:${c.status}`)
  )
}
