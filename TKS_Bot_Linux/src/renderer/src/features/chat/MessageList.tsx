/**
 * 消息列表（FR-CHAT-13 / FR-CHAT-16 / FR-SYNC-8 / FR-CHAT-17）。
 *
 * - 「虚拟滚动」采用 CSS `content-visibility: auto`（见 `.message-row`），
 *   视口外的行跳过布局与绘制，避免长列表卡顿（FR-CHAT-16）
 * - 新消息到达时自动滚到底部；用户主动向上滚动后不再抢滚动位置
 * - 滚到顶部自动分页加载更早的消息，并保持视口锚点不跳动（FR-CHAT-16）
 * - 日期分隔线；服务端 `──── 新的一天 ────` 分隔标记渲染为分隔线而非气泡（FR-SYNC-8）
 * - 同一分钟内的连续同角色消息合并展示时间（FR-CHAT-13）
 * - `highlightId`（通知点击 / 搜索跳转）滚动定位并高亮（FR-NOTI-4 / FR-CHAT-17）
 */

import { useEffect, useRef } from 'react'
import type { ChatAttachment, ChatMessage } from '@shared/protocol'
import { PROTOCOL } from '@shared/levels'
import { useAppStore } from '../../store/app-store'
import { useChatStore } from '../../store/chat-store'
import { useTranslation } from '../../i18n'
import { Button, EmptyState } from '../../components/primitives'
import { IconChat } from '../../components/Icons'
import { useReducedMotion } from '../../components/visual'
import { formatMonthDay, isSameLocalDay, sameMinute, weekdayShort } from '../../lib/format'
import { MessageBubble } from './MessageBubble'

const AT_BOTTOM_THRESHOLD = 56
const LOAD_OLDER_THRESHOLD = 24

/** `querySelector` 用的属性选择器（messageId 可能含特殊字符）。 */
function selectorFor(messageId: string): string {
  const escaped = typeof CSS !== 'undefined' && typeof CSS.escape === 'function' ? CSS.escape(messageId) : messageId.replace(/"/g, '\\"')
  return `[data-message-id="${escaped}"]`
}

/** 流式占位行的本地镜像（终稿由 `evt:messagesUpdated` 落地，占位只用于展示）。 */
function streamingPlaceholder(requestId: string, content: string): ChatMessage {
  return {
    messageId: `pending_${requestId}`,
    sessionId: '',
    role: 'bot',
    messageType: 'text',
    contentType: 'text',
    modelProvider: null,
    content,
    status: 'streaming',
    timestamp: Date.now(),
    errorCode: null
  }
}

export interface MessageListProps {
  /** 需滚动定位并高亮的消息 ID。 */
  highlightId: string | null
  /** 定位完成后回调（父级据此清空 `scrollTarget`）。 */
  onTargetHandled: () => void
  onRetry: (message: ChatMessage) => void
  onOpenImage: (attachment: ChatAttachment, siblings: ChatAttachment[]) => void
}

export function MessageList({ highlightId, onTargetHandled, onRetry, onOpenImage }: MessageListProps): JSX.Element {
  const { t } = useTranslation()
  const messages = useChatStore((s) => s.messages)
  const streaming = useChatStore((s) => s.streaming)
  const loaded = useChatStore((s) => s.loaded)
  const hasMore = useChatStore((s) => s.hasMore)
  const loadingOlder = useChatStore((s) => s.loadingOlder)
  const loadOlder = useChatStore((s) => s.loadOlder)
  const connected = useAppStore((s) => s.connection.status === 'connected')
  const reducedMotion = useReducedMotion()

  const listRef = useRef<HTMLDivElement | null>(null)
  const atBottomRef = useRef(true)
  /** 向上分页时的视口锚点（scrollHeight + 当时的消息条数）。 */
  const loadAnchorRef = useRef<{ scrollHeight: number; count: number } | null>(null)
  const countRef = useRef(0)
  const lastIdRef = useRef<string | null>(null)
  const scrolledTargetRef = useRef<string | null>(null)

  const streamingText = Object.values(streaming).join('')
  const streamingLength = streamingText.length

  const scrollToBottom = (): void => {
    const el = listRef.current
    if (!el) return
    /*
     * 双 rAF：提交后的同步 `scrollHeight` 可能还是 0（窗口尚未显示 / 布局未完成），
     * 此时赋值是空操作且不会再有补滚机会，视图就永远停在顶部。
     * 推迟两帧等浏览器完成布局，另由 ResizeObserver 兜底保持贴底。
     */
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        el.scrollTop = el.scrollHeight
      })
    })
  }

  // 首屏加载完成后直接落到最新一条
  useEffect(() => {
    if (loaded) {
      const saved = useChatStore.getState().scrollPosition
      atBottomRef.current = saved?.atBottom ?? true
      if (saved && !saved.atBottom) {
        requestAnimationFrame(() => { if (listRef.current) listRef.current.scrollTop = saved.top })
      } else {
        scrollToBottom()
      }
    }
  }, [loaded])

  // 新消息到达：仅在用户本就贴底时跟随（不抢用户向上翻阅的位置）。
  // 「有新消息」看条数**或最后一条 messageId**：二者其一变化才算，避免首屏滚动落空后
  // countRef 已更新、后续同步再无变化时永远不补滚。
  useEffect(() => {
    const lastId = messages.length > 0 ? messages[messages.length - 1].messageId : null
    const changed = messages.length !== countRef.current || lastId !== lastIdRef.current
    countRef.current = messages.length
    lastIdRef.current = lastId
    if (changed && atBottomRef.current) scrollToBottom()
  }, [messages])

  // 流式增量导致最后一行变高时同样保持贴底
  useEffect(() => {
    if (atBottomRef.current) scrollToBottom()
  }, [streamingLength])

  /*
   * 贴底跟随的兜底：行内容高度变化（图片加载完成、字体就绪、新行插入）会把
   * 已滚到底部的视图顶离底部，这里监听行尺寸变化，贴底时重新滚到底。
   * 用户向上翻阅时（atBottom=false）绝不抢滚动位置。
   */
  useEffect(() => {
    const el = listRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(() => {
      if (atBottomRef.current) el.scrollTop = el.scrollHeight
    })
    const observed = new WeakSet<Element>()
    const observeChildren = (): void => {
      for (const child of Array.from(el.children)) {
        if (observed.has(child)) continue
        observed.add(child)
        observer.observe(child)
      }
    }
    observeChildren()
    // 行随 messages / 流式占位增删，childList 变化时把新行纳入观察
    const mutation = new MutationObserver(observeChildren)
    mutation.observe(el, { childList: true })
    return () => {
      observer.disconnect()
      mutation.disconnect()
    }
  }, [])

  /*
   * 视口几何补偿：本列表顶边被推走时必须自己补 `scrollTop`。
   *
   * 上方的状态条（排队 / 打字 / 拖拽提示 / 离线横幅）都是流内元素，出现或消失时会把本列表
   * 整体推下、并压缩掉同样的高度，而 `scrollTop` 不会自动补偿 —— 于是整屏消息跟着上下跳动。
   * 实测：一条状态条 = 37px，发送消息后服务端先后下发 `chat.queued` 与 `chat.typing`，
   * 两条叠加即 74px，回复结束两条同时消失又整体弹回，就是「发送消息后主页面位移」。
   *
   * 浏览器自带的滚动锚定只处理**内容变化**，不处理滚动容器**自身几何变化**，故只能手动补。
   * 补偿量恰好等于顶边位移 `deltaTop`，对贴底与未贴底两种情形同时成立：
   *   - 未贴底：内容随顶边下移多少，就把 scrollTop 补多少，阅读位置原地不动
   *   - 贴底：顶边下移 h 时最大滚动量恰好也增加 h，补完仍停在底部，画面同样不动
   * 不用 `scrollTop = scrollHeight` 贴底：那一项受 `content-visibility` 估算影响会过冲，
   * 而本补偿只依赖顶边位移，与 scrollHeight 无关。
   */
  useEffect(() => {
    const el = listRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    let prevTop = el.getBoundingClientRect().top
    const observer = new ResizeObserver(() => {
      const top = el.getBoundingClientRect().top
      const deltaTop = top - prevTop
      prevTop = top
      if (deltaTop !== 0) el.scrollTop += deltaTop
    })
    observer.observe(el)
    return () => observer.disconnect()
  }, [])

  // 分页加载后恢复视口锚点（避免用户正在看的消息被推走）。
  // ⚠️ 锚点必须在请求**结束后**消费掉：若那一页为空（`hasMore` 耗尽）或请求失败，
  //    messages 不变，锚点若留着会污染后续滚动的计算。
  useEffect(() => {
    const el = listRef.current
    const anchor = loadAnchorRef.current
    if (!el || anchor === null || loadingOlder) return
    loadAnchorRef.current = null
    if (messages.length > anchor.count) el.scrollTop = el.scrollHeight - anchor.scrollHeight
  }, [messages, loadingOlder])

  // FR-NOTI-4 / FR-CHAT-17：定位并高亮；目标消息可能尚未分页加载，故跟随 messages 变化重试
  useEffect(() => {
    if (!highlightId) {
      scrolledTargetRef.current = null
      return
    }
    if (scrolledTargetRef.current === highlightId) return
    const target = listRef.current?.querySelector<HTMLElement>(selectorFor(highlightId))
      ?? listRef.current?.querySelector<HTMLElement>(selectorFor(`${highlightId}_0`))
    if (!target) return
    scrolledTargetRef.current = highlightId
    atBottomRef.current = false
    target.scrollIntoView({ block: 'center', behavior: reducedMotion ? 'auto' : 'smooth' })
    // 高亮动画（CSS `target-pulse`）结束后清除
    const timer = window.setTimeout(() => onTargetHandled(), 3200)
    return () => window.clearTimeout(timer)
  }, [highlightId, messages, reducedMotion, onTargetHandled])

  /** FR-CHAT-16：向上分页（滚动到顶自动触发，也可点「加载更早的消息」）。 */
  const requestOlder = (): void => {
    const el = listRef.current
    if (!el) return
    loadAnchorRef.current = { scrollHeight: el.scrollHeight, count: messages.length }
    void loadOlder()
  }

  const handleScroll = (): void => {
    const el = listRef.current
    if (!el) return
    atBottomRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < AT_BOTTOM_THRESHOLD
    useChatStore.getState().setScrollPosition({ top: el.scrollTop, atBottom: atBottomRef.current })
    if (el.scrollTop <= LOAD_OLDER_THRESHOLD && hasMore && !loadingOlder) requestOlder()
  }

  const dayLabel = (timestamp: number): string => {
    const now = Date.now()
    if (isSameLocalDay(timestamp, now)) return t('common.today')
    if (isSameLocalDay(timestamp, now - 86_400_000)) return t('common.yesterday')
    return `${formatMonthDay(timestamp)} (${weekdayShort(timestamp)})`
  }

  const rows: JSX.Element[] = []
  let lastDayTimestamp: number | null = null
  let lastTimestamp: number | null = null
  let lastRole: ChatMessage['role'] | null = null

  for (const message of messages) {
    const isSeparator = message.role === 'system' || message.content.trim() === PROTOCOL.HISTORY_SEPARATOR
    if (isSeparator) {
      // FR-SYNC-8：服务端分隔标记 → 日期分割线，绝不渲染为普通气泡
      rows.push(
        <div className="day-separator" role="separator" aria-orientation="horizontal" key={`sep_${message.messageId}`}>
          {t('chat.daySeparator')}
        </div>
      )
      lastTimestamp = null
      continue
    }

    if (lastDayTimestamp === null || !isSameLocalDay(lastDayTimestamp, message.timestamp)) {
      rows.push(
        <div className="day-separator" role="separator" aria-orientation="horizontal" key={`day_${message.messageId}`}>
          {dayLabel(message.timestamp)}
        </div>
      )
      lastDayTimestamp = message.timestamp
      lastTimestamp = null
    }

    // FR-CHAT-13：同一分钟内的连续同角色消息只展示一次时间
    const showTime =
      lastTimestamp === null || lastRole !== message.role || !sameMinute(lastTimestamp, message.timestamp)
    lastTimestamp = message.timestamp
    lastRole = message.role

    rows.push(
      <MessageBubble
        key={message.messageId}
        message={message}
        showTime={showTime}
        highlight={message.messageId === highlightId || message.messageId === `${highlightId}_0`}
        onRetry={onRetry}
        onOpenImage={onOpenImage}
      />
    )
  }

  const streamRows = Object.entries(streaming).map(([requestId, content]) => (
    <MessageBubble
      key={`stream_${requestId}`}
      message={streamingPlaceholder(requestId, content)}
      showTime={false}
      highlight={false}
      onRetry={onRetry}
      onOpenImage={onOpenImage}
    />
  ))

  const isEmpty = loaded && messages.length === 0 && streamRows.length === 0

  return (
    <div
      className="message-list"
      ref={listRef}
      onScroll={handleScroll}
      role="log"
      aria-label={t('chat.list.aria')}
      tabIndex={0}
    >
      {hasMore ? (
        <Button className="load-older" size="sm" variant="ghost" loading={loadingOlder} onClick={requestOlder}>
          {t('chat.loadOlder')}
        </Button>
      ) : null}

      {isEmpty ? (
        <EmptyState
          icon={<IconChat size={28} />}
          title={connected ? t('chat.empty') : t('chat.empty.offline')}
          hint={connected ? undefined : t('chat.notConnected')}
        />
      ) : null}

      {rows}
      {streamRows}
    </div>
  )
}

export default MessageList
