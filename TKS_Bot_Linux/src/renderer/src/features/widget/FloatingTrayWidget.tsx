/**
 * 独立液态玻璃桌面悬浮挂件（Rev.3 FloatingTrayWidget）。
 *
 * 运行在独立无边框透明置顶窗口（`#/window/widget`）：
 * - 折叠态（默认 256x72）：展示立希头像、在线状态圆点、输入态提示、未读角标与主窗显隐快捷按钮，
 *   支持按住空白区或头像自由拖拽（基于屏幕坐标增量调用 `window.tks.desktop.moveWidgetBy`）。
 * - 展开态（320x184）：收到 `onStreamDone` 新回复时触发紫晶流光脉冲，并展开液态玻璃预览卡，
 *   支持一键唤起主窗口定位 `/chat` 或标记已读收起。
 */

import { useCallback, useEffect, useRef, useState, type PointerEvent as ReactPointerEvent } from 'react'
import avatar from '../../assets/taki-avatar.jpg'
import { IconChat, IconCheck, IconExpand } from '../../components/Icons'
import { useTranslation } from '../../i18n'
import { truncate } from '../../lib/format'
import { useAppStore } from '../../store/app-store'

const COLLAPSED_WIDTH = 256
const COLLAPSED_HEIGHT = 72
const EXPANDED_WIDTH = 320
const EXPANDED_HEIGHT = 184
const HISTORY_PREFIX = /^【\d{2}-\d{2} \d{2}:\d{2}】\s*/

export function FloatingTrayWidget(): JSX.Element {
  const { t } = useTranslation()
  const connectionStatus = useAppStore((s) => s.connection.status)
  const unreadNotifications = useAppStore((s) => s.unreadNotifications)

  const [replying, setReplying] = useState(false)
  const [replyUnread, setReplyUnread] = useState(0)
  const [previewText, setPreviewText] = useState<string | null>(null)
  const [pulsing, setPulsing] = useState(false)

  const pulseTimerRef = useRef<number | null>(null)
  const mainFocusedRef = useRef(false)
  const dragRef = useRef<{ active: boolean; lastScreenX: number; lastScreenY: number }>({
    active: false,
    lastScreenX: 0,
    lastScreenY: 0
  })

  useEffect(() => {
    let cancelled = false
    let focusEventSeen = false
    let notificationEventSeen = false

    const resetReplyState = (): void => {
      if (pulseTimerRef.current !== null) {
        window.clearTimeout(pulseTimerRef.current)
        pulseTimerRef.current = null
      }
      setReplyUnread(0)
      setPreviewText(null)
      setPulsing(false)
      void window.tks.desktop.setWidgetSize(COLLAPSED_WIDTH, COLLAPSED_HEIGHT)
    }

    const applyMainFocus = (focused: boolean): void => {
      mainFocusedRef.current = focused
      if (focused) {
        resetReplyState()
      }
    }

    const offMainFocus = window.tks.desktop.onMainWindowFocus(({ focused }) => {
      focusEventSeen = true
      applyMainFocus(Boolean(focused))
    })

    void window.tks.desktop
      .isMainFocused()
      .then((focused) => {
        if (cancelled || focusEventSeen) return
        applyMainFocus(Boolean(focused))
      })
      .catch(() => undefined)

    const offNotifications = window.tks.history.onNotificationsUpdated(({ unread }) => {
      notificationEventSeen = true
      useAppStore.getState().setUnread(unread, false)
    })

    void window.tks.history
      .unreadCount()
      .then((count) => {
        if (cancelled || notificationEventSeen) return
        useAppStore.getState().setUnread(count, false)
      })
      .catch(() => undefined)

    void window.tks.chat
      .pendingState()
      .then((state) => {
        if (!cancelled) setReplying(Boolean(state.typing))
      })
      .catch(() => undefined)

    const offTyping = window.tks.connection.onTyping((event) => {
      setReplying(Boolean(event.typing))
    })

    const offDone = window.tks.chat.onStreamDone((event) => {
      setReplying(false)
      // 用户正聚焦主窗口时不再弹出挂件红点与预览卡，避免前台免打扰场景下虚增未读
      if (mainFocusedRef.current) return

      const rawText =
        Array.isArray(event.allMessages) && event.allMessages.length > 0
          ? event.allMessages
              .map((item) => (item.content ?? '').replace(HISTORY_PREFIX, '').trim())
              .filter(Boolean)
              .join(' ')
          : (event.message?.content ?? '').replace(HISTORY_PREFIX, '').trim()

      if (!rawText) return

      setReplyUnread((count) => count + 1)
      setPreviewText(truncate(rawText, 84))
      setPulsing(true)
      if (pulseTimerRef.current !== null) {
        window.clearTimeout(pulseTimerRef.current)
      }
      pulseTimerRef.current = window.setTimeout(() => {
        pulseTimerRef.current = null
        setPulsing(false)
      }, 3900)

      void window.tks.desktop.setWidgetSize(EXPANDED_WIDTH, EXPANDED_HEIGHT)
    })

    return () => {
      cancelled = true
      offMainFocus()
      offNotifications()
      offTyping()
      offDone()
      if (pulseTimerRef.current !== null) {
        window.clearTimeout(pulseTimerRef.current)
        pulseTimerRef.current = null
      }
    }
  }, [])

  const handlePointerDown = useCallback((event: ReactPointerEvent<HTMLDivElement>): void => {
    if (event.button !== 0) return
    const target = event.target as HTMLElement | null
    if (target?.closest('button')) return

    try {
      event.currentTarget.setPointerCapture(event.pointerId)
    } catch {
      /* ignore */
    }
    dragRef.current = {
      active: true,
      lastScreenX: event.screenX,
      lastScreenY: event.screenY
    }
  }, [])

  const handlePointerMove = useCallback((event: ReactPointerEvent<HTMLDivElement>): void => {
    if (!dragRef.current.active) return
    const dx = Math.round(event.screenX - dragRef.current.lastScreenX)
    const dy = Math.round(event.screenY - dragRef.current.lastScreenY)
    if (dx === 0 && dy === 0) return

    dragRef.current.lastScreenX += dx
    dragRef.current.lastScreenY += dy
    void window.tks.desktop.moveWidgetBy(dx, dy)
  }, [])

  const stopDrag = useCallback((event: ReactPointerEvent<HTMLDivElement>): void => {
    if (!dragRef.current.active) return
    dragRef.current.active = false
    try {
      event.currentTarget.releasePointerCapture(event.pointerId)
    } catch {
      /* ignore */
    }
  }, [])

  const collapsePreview = useCallback(async (): Promise<void> => {
    if (pulseTimerRef.current !== null) {
      window.clearTimeout(pulseTimerRef.current)
      pulseTimerRef.current = null
    }
    setPreviewText(null)
    setPulsing(false)
    setReplyUnread(0)
    await window.tks.desktop.setWidgetSize(COLLAPSED_WIDTH, COLLAPSED_HEIGHT)
  }, [])

  const handleOpenChat = useCallback(async (): Promise<void> => {
    await collapsePreview()
    await window.tks.desktop.toggleMainWindow('/chat')
  }, [collapsePreview])

  const handleToggleMain = useCallback(async (): Promise<void> => {
    const shown = await window.tks.desktop.toggleMainWindow()
    if (shown) {
      await collapsePreview()
    }
  }, [collapsePreview])

  const isOnline = connectionStatus === 'connected'
  const isPending =
    connectionStatus === 'connecting' || connectionStatus === 'reconnecting' || connectionStatus === 'refreshing'
  const onlineLabel = isOnline ? t('widget.online') : t('widget.offline')
  const subtitle = replying ? t('widget.replying') : onlineLabel
  const totalUnread = replyUnread + unreadNotifications

  return (
    <div className="widget-root">
      {previewText !== null ? (
        <section
          className="widget-preview-card glass"
          aria-label={t('widget.newReply')}
          onPointerDown={handlePointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={stopDrag}
          onPointerCancel={stopDrag}
        >
          <header className="widget-preview-head">
            <span className="widget-preview-title">{t('widget.title')}</span>
            <span className="widget-preview-tag">{t('widget.newReply')}</span>
          </header>
          <p className="widget-preview-body">{previewText}</p>
          <div className="widget-preview-actions">
            <button type="button" className="widget-action-btn is-primary" onClick={() => void handleOpenChat()}>
              <IconChat size={13} />
              <span>{t('widget.openChat')}</span>
            </button>
            <button type="button" className="widget-action-btn" onClick={() => void collapsePreview()}>
              <IconCheck size={13} />
              <span>{t('widget.markRead')}</span>
            </button>
          </div>
        </section>
      ) : null}

      <div
        className={['widget-pod glass', pulsing ? 'is-pulsing' : ''].filter(Boolean).join(' ')}
        onPointerDown={handlePointerDown}
        onPointerMove={handlePointerMove}
        onPointerUp={stopDrag}
        onPointerCancel={stopDrag}
      >
        <div className="widget-avatar-wrap">
          <img src={avatar} alt={t('chat.avatar')} draggable={false} />
          <span
            className={['widget-status-dot', isOnline ? 'is-online' : isPending ? 'is-pending' : 'is-offline'].join(' ')}
            role="status"
            aria-label={onlineLabel}
            title={onlineLabel}
          />
        </div>

        <div className="widget-meta">
          <span className="widget-name">{t('widget.title')}</span>
          <span className={['widget-sub', replying ? 'is-replying' : ''].filter(Boolean).join(' ')}>{subtitle}</span>
        </div>

        {totalUnread > 0 ? (
          <span className="widget-unread" aria-label={t('tray.unread', { n: totalUnread })}>
            {totalUnread > 99 ? '99+' : totalUnread}
          </span>
        ) : null}

        <button
          type="button"
          className="widget-toggle-btn"
          aria-label={t('widget.toggleMain')}
          title={t('widget.toggleMain')}
          onClick={() => void handleToggleMain()}
        >
          <IconExpand size={15} />
        </button>
      </div>
    </div>
  )
}

export default FloatingTrayWidget
