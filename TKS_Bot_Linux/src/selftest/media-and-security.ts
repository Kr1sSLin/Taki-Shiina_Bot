/**
 * 自检套件 5：图片托管与协议恢复样例、日志/凭据安全、代理出口与主动消息去重。
 */

import { clipboard } from 'electron'
import { randomUUID } from 'node:crypto'
import { mkdirSync, readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { chatInputTooLong, chatRecoveryCode } from '@shared/errors'
import type { WsReplyStreamFrame } from '@shared/protocol'
import type { Services } from '@main/app/services'
import { existsSyncSync, PROTOCOL_MAX_IMAGE_BYTES, TINY_PNG, type SelftestEnv, type SelftestHarness } from './harness'

export async function runMediaAndSecurityTests(
  env: SelftestEnv,
  services: Services,
  harness: SelftestHarness
): Promise<void> {
  const { check, section } = harness
  const { sandbox, apiBaseUrl, password } = env
  const { paths } = await import('@main/app/paths')
  const msgRepo = await import('@main/core/database/repositories/message-repository')

  /* ------------------ §6.4 图片（FR-IMG）确定性验收 -------------------- */
  section('§6.4 图片：客户端侧拦截与私有目录托管（FR-IMG-2/5/8）')

  // FR-IMG-8：剪贴板为空时必须抛出**可本地化**的错误，而不是静默失败。
  // 这条在主进程里可以确定性构造（e2e 无法保证剪贴板状态，故只在 e2e 里断言不变量）。
  clipboard.clear()
  let clipboardOutcome: string
  try {
    services.images.readClipboard()
    clipboardOutcome = 'NO_ERROR'
  } catch (err) {
    clipboardOutcome = (err as { i18nKey?: string }).i18nKey ?? `unexpected:${String(err)}`
  }
  check('FR-IMG-8：剪贴板为空时抛出可本地化错误（不静默失败）', clipboardOutcome === 'image.error.clipboardEmpty', clipboardOutcome)

  // FR-IMG-2：格式与体积必须在客户端拦截，且**给出原因**
  const probeDir = join(sandbox, 'img-probe')
  mkdirSync(probeDir, { recursive: true })
  const txtFile = join(probeDir, 'note.txt')
  writeFileSync(txtFile, 'not an image')
  const oversizeFile = join(probeDir, 'huge.png')
  writeFileSync(oversizeFile, Buffer.alloc(PROTOCOL_MAX_IMAGE_BYTES + 1024))

  const txtResult = services.images.addPaths([txtFile])
  check(
    'FR-IMG-2：非 JPG/PNG 被客户端拦截并给出 image.error.mime',
    txtResult.added.length === 0 && txtResult.rejected[0]?.i18nKey === 'image.error.mime',
    txtResult.rejected
  )
  const bigResult = services.images.addPaths([oversizeFile])
  check(
    'FR-IMG-2：超过 20MB 被客户端拦截并给出 image.error.tooLarge',
    bigResult.added.length === 0 && bigResult.rejected[0]?.i18nKey === 'image.error.tooLarge',
    bigResult.rejected
  )

  // FR-IMG-5：合法图片应被**复制到应用私有目录**（原文件之后可被移动/删除而不影响历史）
  const pngFile = join(probeDir, 'ok.png')
  writeFileSync(pngFile, TINY_PNG)
  const okResult = services.images.addPaths([pngFile])
  const adopted = okResult.added[0]
  check(
    'FR-IMG-2/5：合法 PNG 被接受，且已复制到应用私有附件目录',
    okResult.added.length === 1 &&
      !!adopted &&
      adopted.localPath.startsWith(paths().attachmentsDir) &&
      adopted.localPath !== pngFile &&
      existsSyncSync(adopted.localPath),
    adopted && { localPath: adopted.localPath, mime: adopted.mimeType, size: adopted.fileSize }
  )
  check(
    'FR-IMG-6：附件元数据（mimeType / fileSize）已入库',
    adopted?.mimeType === 'image/png' && (adopted?.fileSize ?? 0) > 0,
    adopted && { mime: adopted.mimeType, size: adopted.fileSize }
  )

  // FR-IMG-1：单次最多 3 张（草稿已有 1 张，再加 3 张应只进 2 张）
  const extraPaths = [join(probeDir, 'a.png'), join(probeDir, 'b.png'), join(probeDir, 'c.png')]
  for (const f of extraPaths) writeFileSync(f, TINY_PNG)
  const limitResult = services.images.addPaths(extraPaths)
  const draftCount = services.images.listDraft().length
  check(
    'FR-IMG-1：单次最多 3 张，超出部分被拒绝并提示 image.error.countLimit',
    draftCount <= 3 &&
      (limitResult.rejected.some((r) => r.i18nKey === 'image.error.countLimit') || draftCount === 3),
    { draft: draftCount, rejected: limitResult.rejected.map((r) => r.i18nKey) }
  )

  // 清理草稿，避免影响后续断言
  services.images.clearDraft(true)
  check('§9.2：清除草稿后附件目录中的草稿文件被回收', services.images.listDraft().length === 0, services.images.listDraft().length)

  // 跨设备历史只携带 requestId/imageCount；原图必须另取、原样落在私有附件目录。
  const historyImageMessageId = randomUUID()
  msgRepo.upsertMessage({
    messageId: historyImageMessageId,
    sessionId: 'default_session',
    role: 'user',
    content: '[图片]',
    status: 'sent',
    timestamp: Date.now(),
    messageType: 'image',
    contentType: 'image'
  })
  const { restoreHistoryImages } = await import('@main/core/chat/image-service')
  let imageDownloads = 0
  const imageRest = {
    downloadImage: async () => {
      imageDownloads += 1
      return { mimeType: 'image/png', bytes: TINY_PNG }
    }
  } as Parameters<typeof restoreHistoryImages>[0]
  const imageRestored = await restoreHistoryImages(imageRest, historyImageMessageId, 'remote-source-id', 1)
  const historyAttachment = msgRepo.listAttachmentsByMessage(historyImageMessageId)[0]
  const { toAttachmentUrl } = await import('@main/desktop/protocol')
  const { fileURLToPath } = await import('node:url')
  const encodedAttachment = new URL(toAttachmentUrl(historyAttachment.localPath + '#?.png'))
  check(
    '附件协议保留本机绝对路径与文件名特殊字符',
    fileURLToPath(new URL(encodedAttachment.pathname, 'file://')) === historyAttachment.localPath + '#?.png' &&
      !encodedAttachment.hash &&
      !encodedAttachment.search
  )
  const imageRestoredAgain = await restoreHistoryImages(imageRest, historyImageMessageId, 'remote-source-id', 1)
  check(
    '历史原图补拉保留原始字节、可通过现有附件记录展示且全量重拉幂等',
    imageRestored &&
      !imageRestoredAgain &&
      imageDownloads === 1 &&
      !!historyAttachment &&
      readFileSync(historyAttachment.localPath).equals(TINY_PNG) &&
      msgRepo.getMessage(historyImageMessageId)?.attachments?.length === 1
  )

  /* ----------------------- 共享协议恢复样例与错误帧 --------------------- */
  const protocolSamples = JSON.parse(readFileSync(join(process.cwd(), '../design/foundation-protocol-samples.json'), 'utf8'))
  const recoverySamples = protocolSamples.recovery
  const requestBeforeSample = services.rest.request
  const downloadBeforeSample = services.rest.downloadImage
  try {
    services.rest.request = async <T>(path: string, options = {}) =>
      path === 'chat/history'
        ? ({ ...protocolSamples.historySync.pageData, hasMore: false } as T)
        : (requestBeforeSample.call(services.rest, path, options) as Promise<T>)
    services.rest.downloadImage = async () => ({ mimeType: 'image/png', bytes: TINY_PNG })
    const synced = await services.chat.syncHistory(true)
    const image = msgRepo.getMessage('client-message')
    check(
      'P6：共享分页样例经真实同步器落库、恢复图片并保留终态批次',
      synced.ok &&
        image?.attachments?.length === 2 &&
        recoverySamples.terminalError.payload.requestIds.every((id: string) => msgRepo.getMessage(id)?.status === 'error')
    )
  } finally {
    services.rest.request = requestBeforeSample
    services.rest.downloadImage = downloadBeforeSample
  }
  await services.chat.syncHistory(true)
  const failedOperation = recoverySamples.historyData.operations[0]
  for (const source of failedOperation.sources) {
    msgRepo.upsertMessage({
      messageId: source.messageId,
      sessionId: 'default_session',
      role: 'user',
      content: source.content,
      timestamp: source.timestamp,
      status: 'sent',
      messageType: 'text',
      contentType: 'text'
    })
  }
  check(
    'P4：中文 Emoji 与组合字符使用 Unicode code point 上限',
    !chatInputTooLong('中'.repeat(8000)) &&
      chatInputTooLong('中'.repeat(8001)) &&
      !chatInputTooLong('😀'.repeat(8000)) &&
      chatInputTooLong('😀'.repeat(8001)) &&
      !chatInputTooLong('e\u0301'.repeat(4000)) &&
      chatInputTooLong('e\u0301'.repeat(4001))
  )
  msgRepo.upsertMessage({
    messageId: 'sample-too-long',
    sessionId: 'default_session',
    role: 'user',
    content: '保留待编辑原文',
    timestamp: Date.now(),
    status: 'sent',
    messageType: 'text',
    contentType: 'text'
  })
  services.chat.handleBotError(recoverySamples.inputTooLong)
  check(
    'P4：输入超限落库为编辑动作，查询动作不转换成新请求',
    msgRepo.getMessage('sample-too-long')?.errorCode === 'EDIT_INPUT' &&
      msgRepo.getMessage('sample-too-long')?.content === '保留待编辑原文' &&
      chatRecoveryCode('poll_status', 'CHAT_RETRY') === 'POLL_STATUS'
  )
  const originalSend = services.conn.send
  const originalConnected = services.conn.isConnected
  let retriedRequestId = ''
  try {
    services.conn.isConnected = () => true
    services.conn.send = (frame) => {
      retriedRequestId = (frame as { requestId?: string }).requestId ?? ''
      return true
    }
    services.chat.handleBotError({
      ...recoverySamples.inputTooLong,
      payload: { ...recoverySamples.inputTooLong.payload, recoveryAction: 'retry_same_request', errorCode: 'CHAT_RETRY' }
    })
    await services.chat.retrySameRequest('sample-too-long')
    check(
      'P4：临时失败重试保留原请求 ID 与已落库原文',
      retriedRequestId === 'sample-too-long' && msgRepo.getMessage('sample-too-long')?.content === '保留待编辑原文'
    )
  } finally {
    services.conn.send = originalSend
    services.conn.isConnected = originalConnected
  }
  services.chat.handleBotError(recoverySamples.legacyError)
  services.chat.handleBotError(recoverySamples.terminalError)
  check(
    'P0/P1：共享新旧错误帧可消费，终态批量标记失败且保留正文',
    failedOperation.requestIds.every((id: string) => msgRepo.getMessage(id)?.status === 'error') &&
      msgRepo.getMessage('sample-text')?.content === '保留的文字'
  )
  for (const id of failedOperation.requestIds) msgRepo.updateMessageStatus(id, 'sent')
  await fetch(apiBaseUrl.replace(/\/api\/v1\/?$/, '') + '/__test__/trigger', {
    method: 'POST',
    headers: { 'content-type': 'application/json', authorization: `Bearer ${services.auth.getAccessToken() ?? ''}` },
    body: JSON.stringify({ kind: 'operation_failure', operation: failedOperation, offline: true })
  })
  await services.chat.syncHistory(true)
  check(
    'P1：丢失实时帧后历史同步恢复全部失败气泡',
    failedOperation.requestIds.every((id: string) => msgRepo.getMessage(id)?.errorCode === 'RESEND_NEW_REQUEST')
  )
  check(
    'P1：失败恢复不会删除原图附件',
    readFileSync(historyAttachment.localPath).equals(TINY_PNG) &&
      msgRepo.getMessage(historyImageMessageId)?.attachments?.length === 1
  )

  section('§8 / NFR-6 / NFR-7 日志与凭据安全')
  const logDir = paths().logsDir
  const logFiles = readdirSync(logDir).filter((f) => /^tks-\d{8}\.jsonl$/.test(f))
  check('FR-DSK-11：日志文件按日期命名', logFiles.length > 0, logFiles)
  const logText = logFiles.length ? readFileSync(join(logDir, logFiles[0]), 'utf8') : ''
  const parsed = logText
    .trim()
    .split('\n')
    .filter(Boolean)
    .map((l) => {
      try {
        return JSON.parse(l) as Record<string, unknown>
      } catch {
        return null
      }
    })
    .filter(Boolean) as Array<Record<string, unknown>>
  check('NFR-7：日志为 JSON 行且含 ts/level/scope/msg', parsed.length > 0 && parsed.every((l) => l.ts && l.level && l.scope && l.msg), parsed.length)
  const rawLog = JSON.stringify(parsed)
  check(
    'NFR-6：日志中不含明文 accessToken / refreshToken / 密码',
    !/"(accessToken|refreshToken|password)":"(?!\[redacted)/.test(rawLog) && !rawLog.includes(password),
    'ok'
  )
  check('NFR-6：日志中不含图片 base64', !/dataBase64":"[A-Za-z0-9+/]{40}/.test(rawLog), 'ok')

  const credFile = paths().credentialsPath
  const encryptedExists = readdirSync(paths().configDir).some((f) => f === 'credentials.enc')
  check(
    'FR-AUTH-3：凭据以 safeStorage 密文落盘（credentials.enc），非明文 json',
    encryptedExists && !readdirSync(paths().configDir).includes('credentials.json'),
    { credFile, files: readdirSync(paths().configDir) }
  )

  /* ---------------------- 问题 1 实测：REST 出口必须走代理 ---------------- */
  /*
   * 为什么必须**实测**而不是只读 `egressInfo()`：
   * 旧断言是 `egress.kind === 'proxy' || egress.kind === 'direct'` —— 恒真，
   * 一行代码都没验证到。而本故障排第一的成因恰恰是「WS 长连接能复用、REST
   * 每个请求新建 TLS 却绕过了代理」，只判断「有没有 dispatcher 模块」证明不了
   * 请求真的走了代理。
   *
   * 这里起一个真实的 CONNECT/绝对 URL 代理，断言：
   *   ① 配了 TKS_PROXY 时 REST 请求确实穿过代理（代理侧看到 CONNECT）；
   *   ② TKS_PROXY=direct 时请求直连、代理侧什么都看不到。
   * 若把 `rest-client.ts` 里的 `dispatcher: dispatcherFor(url)` 去掉（退回全局
   * fetch），断言 ① 立刻失败 —— 这正是「没有修复就失败」的回归锁。
   */
  {
    const httpMod = await import('node:http')
    const netMod = await import('node:net')
    const { RestClient } = await import('@main/core/network/rest-client')
    const { resetDispatcher, egressInfo } = await import('@main/core/network/dispatcher')

    const seen: string[] = []
    const proxyServer = httpMod.createServer((req, res) => {
      // 明文 HTTP 的绝对 URL 形式（部分实现走这条，而非 CONNECT）
      seen.push(`plain:${req.url ?? ''}`)
      try {
        const target = new URL(req.url ?? '')
        const upstream = httpMod.request(
          {
            host: target.hostname,
            port: target.port || 80,
            path: `${target.pathname}${target.search}`,
            method: req.method,
            headers: req.headers
          },
          (upRes) => {
            res.writeHead(upRes.statusCode ?? 502, upRes.headers)
            upRes.pipe(res)
          }
        )
        upstream.on('error', () => {
          res.writeHead(502)
          res.end()
        })
        req.pipe(upstream)
      } catch {
        res.writeHead(400)
        res.end()
      }
    })
    proxyServer.on('connect', (req, clientSocket, head) => {
      seen.push(`connect:${req.url ?? ''}`)
      const [host, port] = (req.url ?? '').split(':')
      const upstream = netMod.connect(Number(port) || 80, host, () => {
        clientSocket.write('HTTP/1.1 200 Connection Established\r\n\r\n')
        if (head?.length) upstream.write(head)
        upstream.pipe(clientSocket)
        clientSocket.pipe(upstream)
      })
      upstream.on('error', () => clientSocket.destroy())
      clientSocket.on('error', () => upstream.destroy())
    })
    await new Promise<void>((resolve) => proxyServer.listen(0, '127.0.0.1', () => resolve()))
    const boundAddress = proxyServer.address()
    const proxyPort = typeof boundAddress === 'object' && boundAddress !== null ? boundAddress.port : 0

    const savedEnv: Record<string, string | undefined> = {}
    for (const key of ['TKS_PROXY', 'NO_PROXY', 'no_proxy', 'HTTP_PROXY', 'http_proxy', 'HTTPS_PROXY', 'https_proxy', 'ALL_PROXY', 'all_proxy']) {
      savedEnv[key] = process.env[key]
      delete process.env[key]
    }

    try {
      const probe = new RestClient({
        baseUrlProvider: () => apiBaseUrl,
        auth: { getAccessToken: () => null, refreshAccessToken: async () => null, onUnauthorized: () => {} }
      })

      // ① 配置显式代理 → 请求必须穿过代理
      process.env.TKS_PROXY = `http://127.0.0.1:${proxyPort}`
      resetDispatcher()
      const viaProxy = egressInfo()
      seen.length = 0
      const proxyProbe = await probe.healthz()
      check('回归：配置 TKS_PROXY 后出口判定为 proxy', viaProxy.kind === 'proxy', viaProxy)
      check(
        '回归（问题 1）：REST 请求**确实**穿过代理（代理侧观测到 CONNECT/绝对 URL）',
        proxyProbe.ok === true && seen.length > 0,
        { healthz: proxyProbe, proxySeen: seen }
      )

      // ② 强制直连 → 代理侧不应看到任何请求
      process.env.TKS_PROXY = 'direct'
      resetDispatcher()
      const viaDirect = egressInfo()
      seen.length = 0
      const directProbe = await probe.healthz()
      check('回归：TKS_PROXY=direct 时出口判定为 direct', viaDirect.kind === 'direct', viaDirect)
      check(
        '回归（问题 1）：强制直连时请求不经代理（代理侧零观测）',
        directProbe.ok === true && seen.length === 0,
        { healthz: directProbe, proxySeen: seen }
      )
    } finally {
      for (const [key, value] of Object.entries(savedEnv)) {
        if (value === undefined) delete process.env[key]
        else process.env[key] = value
      }
      resetDispatcher()
      await new Promise<void>((resolve) => proxyServer.close(() => resolve()))
    }
  }

  const proactiveId = randomUUID()
  const proactiveFrame = {
    type: 'chat.reply.stream',
    payload: {
      done: true,
      delta: '',
      messageId: proactiveId,
      messageKind: 'proactive',
      finalContent: '早。',
      requestIds: [],
      contentType: 'text',
      modelProvider: 'deepseek',
      timestamp: Date.now()
    }
  } as unknown as WsReplyStreamFrame
  const pendingBeforeProactive = services.chat.pendingState()
  services.chat.handleReplyStream(proactiveFrame)
  services.chat.handleReplyStream(proactiveFrame)
  check(
    '主动消息无需 requestId，重复投递不关联待发送请求',
    msgRepo.getMessage(proactiveId)?.content === '早。' &&
      JSON.stringify(services.chat.pendingState()) === JSON.stringify(pendingBeforeProactive)
  )
}
