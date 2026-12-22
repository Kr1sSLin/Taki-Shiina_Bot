/**
 * 聊天页顶栏（FR-UI-1 / FR-UI-2 / FR-CONN-5 / FR-CHAT-12）。
 *
 * - 联系人卡片 + 手绘涂鸦背景（FR-UI-2，`DoodleBackground` 的 8 种图形）
 * - 「重新连接」常驻（需求方确认）：已连接时也可强制重连，走 FR-CONN-6 全量历史同步；
 *   连接处于过渡态时禁用，避免连点反复拆建连接
 * - 清空会话：与设置页共用 `chat.clearConversation` 同一实现，避免清空后被历史立即拉回
 *   （FR-CHAT-12 / FR-SET-4 明确要求两个入口共用实现）
 * - 搜索（FR-CHAT-17）与设置入口
 */

import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import avatar from '../../assets/taki-avatar.jpg'
import { useAppStore } from '../../store/app-store'
import { useChatStore } from '../../store/chat-store'
import { describeError, useTranslation } from '../../i18n'
import { Button, IconButton, Modal } from '../../components/primitives'
import { useProfileStore } from '../../store/profile-store'
import { IconChevronLeft, IconRefresh, IconSearch, IconSettings, IconTrash } from '../../components/Icons'

export interface ChatTopBarProps {
  onOpenSearch: () => void
}

export function ChatTopBar({ onOpenSearch }: ChatTopBarProps): JSX.Element {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const connection = useAppStore((s) => s.connection)
  const pushToast = useAppStore((s) => s.pushToast)
  const [confirmClear, setConfirmClear] = useState(false)
  const [reconnecting, setReconnecting] = useState(false)
  const overview = useProfileStore((s) => s.overview)
  const cached = useProfileStore((s) => s.cached)
  const balance = useProfileStore((s) => s.balance)
  const refreshOverview = useProfileStore((s) => s.refreshOverview)
  useEffect(() => { void refreshOverview() }, [refreshOverview])
  const level = overview?.level ?? cached
  const status = connection.status
  /** 连接已处于过渡态（连接中/重连中/续签中）：此时再点「重新连接」只会把连接拆了重建。 */
  const connBusy = status === 'connecting' || status === 'reconnecting' || status === 'refreshing'

  const handleReconnect = async (): Promise<void> => {
    setReconnecting(true)
    try {
      // FR-CONN-6：手动重连置 `manualReconnectPendingFullSync`，成功后全量同步
      await window.tks.connection.reconnect(true)
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    } finally {
      setReconnecting(false)
    }
  }

  const handleClear = async (): Promise<void> => {
    setConfirmClear(false)
    try {
      await window.tks.chat.clearConversation()
      const chat = useChatStore.getState()
      chat.remove(chat.messages.map((message) => message.messageId))
      pushToast({ level: 'success', i18nKey: 'chat.clear.done' })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  return (
    <header className="chat-topbar">
      <div className="chat-topbar-inner glass">
        <button
          type="button"
          className="chat-topbar-identity"
          onClick={() => void navigate('/profile')}
          title={t('nav.profile')}
        >
          <img className="chat-topbar-avatar" src={avatar} alt={t('chat.avatar')} draggable={false} />
          <span className="chat-topbar-title">{t('chat.title')}</span>
        </button>
        <span className="chat-level-name">{level?.levelName || t('profile.level.none')}</span>
        {level ? <span className="chat-level-summary">{t('chat.levelSummary', {
          days: level.continuousDays,
          points: overview?.balance ?? cached?.balance ?? balance
        })}</span> : null}
        <div className="chat-topbar-actions">
          <IconButton label={t('chat.back')} onClick={() => void navigate(-1)}><IconChevronLeft size={17} /></IconButton>
          <IconButton label={t('conn.reconnect')} disabled={reconnecting || connBusy} onClick={() => void handleReconnect()}>
            <IconRefresh size={17} />
          </IconButton>
          <IconButton label={t('chat.search')} onClick={onOpenSearch}><IconSearch size={17} /></IconButton>
          <IconButton label={t('chat.clear')} onClick={() => setConfirmClear(true)}><IconTrash size={17} /></IconButton>
          <IconButton label={t('nav.settings')} onClick={() => void navigate('/settings')}><IconSettings size={17} /></IconButton>
        </div>
      </div>

      {status === 'reconnecting' && connection.attempt > 0 ? (
        <span className="muted">{t('conn.reconnecting.attempt', { n: connection.attempt })}</span>
      ) : null}

      <Modal
        open={confirmClear}
        title={t('settings.clearLocal')}
        onClose={() => setConfirmClear(false)}
        footer={
          <>
            <Button variant="ghost" onClick={() => setConfirmClear(false)}>
              {t('common.cancel')}
            </Button>
            <Button variant="danger" onClick={() => void handleClear()}>
              {t('settings.clearLocal')}
            </Button>
          </>
        }
      >
        <p className="muted">{t('chat.clear.confirm')}</p>
      </Modal>
    </header>
  )
}

export default ChatTopBar
