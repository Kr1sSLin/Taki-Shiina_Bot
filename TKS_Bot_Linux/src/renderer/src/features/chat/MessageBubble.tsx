/**
 * 单条消息气泡（含互动礼物标记与右键菜单）。
 *
 * FR-CHAT-3  发送状态：sending（时钟）/ sent（单勾）/ received（双勾）/ error（气泡外左侧纯图标重试按钮）
 * FR-CHAT-5  流式占位：`status === 'streaming'` 时由 CSS 追加光标
 * FR-CHAT-11 右键菜单：复制 / 删除（仅本地）/ 重试（仅用户消息，回填输入框）
 * FR-CHAT-13 时间合并由父级（MessageList）通过 `showTime` 决定
 * FR-INT-6   互动回复复用本组件，用 `interactionItemIcon` / `interactionItemName` / `messageKind`
 *            加轻量礼物标记（messageKind === 'interaction_failed' 时明确标注失败）
 * FR-SYNC-9  剥离历史内容里可能残留的 `【MM-DD HH:MM】` 前缀
 * FR-IMG-9   附件以缩略图呈现，点击打开大图查看器
 *
 * NFR-11：气泡可 Tab 聚焦；键盘 ContextMenu / Shift+F10 也能唤出菜单。
 */

import { useEffect, useRef, useState, type MouseEvent as ReactMouseEvent } from 'react'
import type { ChatAttachment, ChatMessage, MessageStatus } from '@shared/protocol'
import { useAppStore } from '../../store/app-store'
import { useChatStore } from '../../store/chat-store'
import { describeError, useTranslation } from '../../i18n'
import { Spinner } from '../../components/primitives'
import { IconCheck, IconClock, IconCopy, IconRecall, IconRefresh, IconTrash } from '../../components/Icons'
import { formatDateTime, formatTime } from '../../lib/format'
import { giftIconsByEmoji } from '../../lib/gift-icons'
import { attachmentSrc } from './ImageViewer'

/** FR-SYNC-9：仅用于喂给模型的历史前缀，理论上不入库，渲染时兜底剥离。 */
const HISTORY_PREFIX = /^【\d{2}-\d{2} \d{2}:\d{2}】\s*/

const MENU_WIDTH = 184
const MENU_HEIGHT_PER_ITEM = 32
const MENU_HEIGHT_BASE = 12
const DELETE_PILL_WIDTH = 96
const DELETE_PILL_HEIGHT = 48
const DELETE_PILL_GAP = 6
const VIEWPORT_PADDING = 8

/** 复制到剪贴板（`navigator.clipboard` 不可用时回退到临时 textarea）。 */
async function copyText(text: string): Promise<void> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return
    }
  } catch {
    /* 回退到 execCommand */
  }
  const area = document.createElement('textarea')
  area.value = text
  area.setAttribute('readonly', 'readonly')
  area.style.position = 'fixed'
  area.style.top = '-1000px'
  area.style.opacity = '0'
  document.body.appendChild(area)
  area.select()
  document.execCommand('copy')
  document.body.removeChild(area)
}

export interface MessageBubbleProps {
  message: ChatMessage
  /** FR-CHAT-13：同一分钟内的连续消息只显示一次时间。 */
  showTime: boolean
  /** FR-NOTI-4 / FR-CHAT-17：命中搜索或通知定位时高亮。 */
  highlight: boolean
  onRetry: (message: ChatMessage) => void
  onOpenImage: (attachment: ChatAttachment, siblings: ChatAttachment[]) => void
}

export function MessageBubble({ message, showTime, highlight, onRetry, onOpenImage }: MessageBubbleProps): JSX.Element {
  const { t } = useTranslation()
  const pushToast = useAppStore((s) => s.pushToast)
  const [menu, setMenu] = useState<{ x: number; y: number } | null>(null)
  const [deletePill, setDeletePill] = useState<{ x: number; y: number } | null>(null)
  const bubbleRef = useRef<HTMLDivElement | null>(null)
  const menuRef = useRef<HTMLDivElement | null>(null)
  const pillRef = useRef<HTMLButtonElement | null>(null)

  const isUser = message.role === 'user'
  const attachments = message.attachments ?? []
  const rawContent = message.content.replace(HISTORY_PREFIX, '')
  const content = attachments.length > 0 && rawContent.trim() === '[图片]' ? '' : rawContent

  const hasGift =
    message.messageKind === 'interaction' ||
    message.messageKind === 'interaction_failed' ||
    Boolean(message.interactionItemName) ||
    Boolean(message.interactionItemIcon)
  const giftFailed = message.messageKind === 'interaction_failed'
  const giftName = message.interactionItemName || t('chat.gift.unknown')

  // 菜单与紧凑删除胶囊：点击任意外部区域 / 滚动 / 缩放 / Esc 关闭（NFR-11）
  useEffect(() => {
    if (!menu && !deletePill) return
    const close = (): void => {
      setMenu(null)
      setDeletePill(null)
    }
    const onPointerDown = (event: MouseEvent): void => {
      const target = event.target as Node | null
      if (target && (menuRef.current?.contains(target) || pillRef.current?.contains(target))) return
      if (
        deletePill &&
        event.button === 0 &&
        target &&
        bubbleRef.current?.contains(target) &&
        !(target instanceof Element && target.closest('button, a, input, textarea, [role="button"]'))
      ) {
        return
      }
      close()
    }
    const onKey = (event: KeyboardEvent): void => {
      if (event.key === 'Escape') close()
    }
    window.addEventListener('mousedown', onPointerDown, true)
    window.addEventListener('blur', close)
    window.addEventListener('resize', close)
    window.addEventListener('scroll', close, true)
    window.addEventListener('keydown', onKey)
    return () => {
      window.removeEventListener('mousedown', onPointerDown, true)
      window.removeEventListener('blur', close)
      window.removeEventListener('resize', close)
      window.removeEventListener('scroll', close, true)
      window.removeEventListener('keydown', onKey)
    }
  }, [menu, deletePill])

  const openMenuAt = (x: number, y: number): void => {
    const itemCount = isUser ? 4 : 2
    const height = MENU_HEIGHT_BASE + MENU_HEIGHT_PER_ITEM * itemCount
    setDeletePill(null)
    setMenu({
      x: Math.max(VIEWPORT_PADDING, Math.min(x, window.innerWidth - MENU_WIDTH - VIEWPORT_PADDING)),
      y: Math.max(VIEWPORT_PADDING, Math.min(y, window.innerHeight - height - VIEWPORT_PADDING))
    })
  }

  const openDeletePill = (bubbleEl: HTMLDivElement): void => {
    const rect = bubbleEl.getBoundingClientRect()
    const rawX = isUser ? rect.right - DELETE_PILL_WIDTH : rect.left
    const x = Math.max(VIEWPORT_PADDING, Math.min(rawX, window.innerWidth - DELETE_PILL_WIDTH - VIEWPORT_PADDING))
    const aboveY = rect.top - DELETE_PILL_HEIGHT - DELETE_PILL_GAP
    const y =
      aboveY >= VIEWPORT_PADDING
        ? aboveY
        : Math.max(
            VIEWPORT_PADDING,
            Math.min(rect.bottom + DELETE_PILL_GAP, window.innerHeight - DELETE_PILL_HEIGHT - VIEWPORT_PADDING)
          )
    setMenu(null)
    setDeletePill({ x, y })
  }

  const handleBubbleClick = (event: ReactMouseEvent<HTMLDivElement>): void => {
    const target = event.target as HTMLElement | null
    if (target?.closest('button, a, input, textarea, [role="button"]')) {
      if (deletePill) setDeletePill(null)
      return
    }
    const selection = window.getSelection()
    if (selection && !selection.isCollapsed && selection.toString().trim().length > 0) {
      if (deletePill) setDeletePill(null)
      return
    }
    if (deletePill) {
      setDeletePill(null)
      return
    }
    openDeletePill(event.currentTarget)
  }

  const statusGlyph = (status: MessageStatus): JSX.Element | null => {
    switch (status) {
      case 'sending':
        return (
          <span className="message-status" role="img" aria-label={t('chat.status.sending')} title={t('chat.status.sending')}>
            <IconClock size={12} />
          </span>
        )
      case 'sent':
        return (
          <span className="message-status" role="img" aria-label={t('chat.status.sent')} title={t('chat.status.sent')}>
            <IconCheck size={12} />
          </span>
        )
      case 'received':
        // 双勾（FR-CHAT-7：可能对应被防抖合并的多条用户消息）
        return (
          <span className="message-status" role="img" aria-label={t('chat.status.received')} title={t('chat.status.received')}>
            <IconCheck size={12} />
            <IconCheck size={12} style={{ marginLeft: -5 }} />
          </span>
        )
      case 'streaming':
        return (
          <span className="message-status" role="img" aria-label={t('chat.status.streaming')}>
            <Spinner size={11} />
          </span>
        )
      case 'error':
        return null
      default:
        return null
    }
  }

  const handleCopy = async (): Promise<void> => {
    setMenu(null)
    setDeletePill(null)
    await copyText(content)
    pushToast({ level: 'success', i18nKey: 'common.copied' })
  }

  const handleRecall = (): void => {
    setMenu(null)
    setDeletePill(null)
    pushToast({ level: 'info', i18nKey: 'chat.recall.reservedHint', text: t('chat.recall.reservedHint') })
  }

  const handleDelete = async (): Promise<void> => {
    setMenu(null)
    setDeletePill(null)
    try {
      // 仅删除本地记录（FR-CHAT-11），服务端数据不动
      await window.tks.chat.deleteMessage(message.messageId)
      const chatStore = useChatStore.getState()
      chatStore.remove([message.messageId])
      if (message.messageId.startsWith('pending_')) {
        chatStore.clearStreaming(message.messageId.slice('pending_'.length))
      }
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  const handleRetry = (): void => {
    setMenu(null)
    setDeletePill(null)
    onRetry(message)
  }

  const rowClass = [
    'message-row',
    isUser ? 'is-user' : 'is-bot',
    message.status === 'error' ? 'is-error' : '',
    message.status === 'streaming' ? 'is-streaming' : '',
    highlight ? 'is-target' : ''
  ]
    .filter(Boolean)
    .join(' ')

  const quickActions = (
    <div className="message-quick-actions glass" role="toolbar" aria-label={t('chat.menu.aria')}>
      <button
        type="button"
        className="message-quick-btn"
        aria-label={t('chat.menu.copy')}
        title={t('chat.menu.copy')}
        onClick={(event) => {
          event.stopPropagation()
          void handleCopy()
        }}
      >
        <IconCopy size={13} />
      </button>
      {isUser ? (
        <button
          type="button"
          className="message-quick-btn"
          aria-label={t('chat.menu.recall')}
          title={t('chat.menu.recall')}
          onClick={(event) => {
            event.stopPropagation()
            handleRecall()
          }}
        >
          <IconRecall size={13} />
        </button>
      ) : null}
      <button
        type="button"
        className="message-quick-btn is-danger"
        aria-label={t('chat.menu.delete')}
        title={t('chat.menu.delete')}
        onClick={(event) => {
          event.stopPropagation()
          void handleDelete()
        }}
      >
        <IconTrash size={13} />
      </button>
    </div>
  )

  return (
    <>
      <div className={rowClass} data-message-id={message.messageId}>
      {isUser ? quickActions : null}
      {isUser && message.status === 'error' ? (
        <button
          type="button"
          className="message-retry-btn"
          aria-label={t('chat.menu.retry')}
          title={t('chat.menu.retry')}
          onClick={(event) => {
            event.stopPropagation()
            handleRetry()
          }}
        >
          <IconRefresh size={14} />
        </button>
      ) : null}
      <div
        ref={bubbleRef}
        className="message-bubble"
        role="article"
        tabIndex={0}
        aria-label={`${isUser ? t('chat.role.user') : t('chat.role.bot')} ${formatTime(message.timestamp)}`}
        onClick={handleBubbleClick}
        onContextMenu={(event) => {
          event.preventDefault()
          openMenuAt(event.clientX, event.clientY)
        }}
        onKeyDown={(event) => {
          if (event.key === 'ContextMenu' || (event.shiftKey && event.key === 'F10')) {
            event.preventDefault()
            const rect = event.currentTarget.getBoundingClientRect()
            openMenuAt(rect.left + 24, rect.top + 24)
          }
        }}
      >
        {hasGift ? (
          <span className="gift-tag" role="note">
            {message.interactionItemIcon && giftIconsByEmoji[message.interactionItemIcon] ? <img src={giftIconsByEmoji[message.interactionItemIcon]} alt="" /> : <span aria-hidden="true">{message.interactionItemIcon || '🎁'}</span>}
            {giftFailed ? t('chat.gift.failed') : giftName}
          </span>
        ) : null}

        {attachments.length > 0 ? (
          <div className="message-attachments">
            {attachments.map((attachment) => (
              <button
                key={attachment.attachmentId}
                type="button"
                className="attachment-thumb"
                aria-label={t('chat.image.viewLarge')}
                title={t('chat.image.viewLarge')}
                onClick={() => onOpenImage(attachment, attachments)}
              >
                <img src={attachmentSrc(attachment.localPath)} alt="" loading="lazy" draggable={false} />
              </button>
            ))}
          </div>
        ) : null}

        {content ? <span>{content}</span> : null}

        {showTime ? (
          <div className="message-meta">
            <time dateTime={new Date(message.timestamp).toISOString()} title={formatDateTime(message.timestamp)}>
              {formatTime(message.timestamp)}
            </time>
            {isUser ? statusGlyph(message.status) : null}
          </div>
        ) : null}
        </div>
      {!isUser ? quickActions : null}
      </div>

      {/*
        ⚠️ 紧凑删除胶囊与右键菜单必须渲染在 `.message-row` **之外**：
        该行有 `content-visibility: auto`（FR-CHAT-16），会带来 layout/paint containment，
        行内的 `position: fixed` 元素会被裁剪并相对该行定位。
      */}
      {deletePill ? (
        <button
          ref={pillRef}
          type="button"
          className="message-delete-pill"
          style={{ left: deletePill.x, top: deletePill.y }}
          aria-label={t('common.delete')}
          onClick={(event) => {
            event.stopPropagation()
            void handleDelete()
          }}
        >
          <span className="message-delete-pill-icon">
            <IconTrash size={18} />
          </span>
          <span>{t('common.delete')}</span>
        </button>
      ) : null}

      {menu ? (
        <div
          ref={menuRef}
          className="context-menu glass"
          role="menu"
          aria-label={t('chat.menu.aria')}
          style={{ left: menu.x, top: menu.y }}
        >
          <button type="button" role="menuitem" className="context-menu-item" onClick={() => void handleCopy()}>
            <IconCopy size={15} />
            {t('chat.menu.copy')}
          </button>
          {isUser ? (
            <button type="button" role="menuitem" className="context-menu-item" onClick={handleRecall}>
              <IconRecall size={15} />
              {t('chat.menu.recall')}
            </button>
          ) : null}
          <button
            type="button"
            role="menuitem"
            className="context-menu-item is-danger"
            onClick={() => void handleDelete()}
          >
            <IconTrash size={15} />
            {t('chat.menu.delete')}
          </button>
          {isUser ? (
            <button type="button" role="menuitem" className="context-menu-item" onClick={handleRetry}>
              <IconRefresh size={15} />
              {t('chat.menu.retry')}
            </button>
          ) : null}
        </div>
      ) : null}
    </>
  )
}

export default MessageBubble
