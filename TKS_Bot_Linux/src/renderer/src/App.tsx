/**
 * 应用根组件：侧边导航 + 路由。
 *
 * 路由表见 `docs/RENDERER_CONTRACT.md` §5。
 * FR-ARCH-1：本组件只负责渲染；WS / 数据库 / Token 全在主进程，窗口隐藏不影响连接。
 */

import { useEffect, useMemo } from 'react'
import { HashRouter, Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { useAppStore } from './store/app-store'
import { useAuthStore } from './store/auth-store'
import { useChatStore } from './store/chat-store'
import { useTranslation } from './i18n'
import { Celebration, Toaster } from './components/feedback'
import avatar from './assets/taki-avatar.jpg'
import LoginPage from './features/auth/LoginPage'
import ChatPage from './features/chat/ChatPage'
import HistoryPage from './features/history/HistoryPage'
import HistoryWindow from './features/history/HistoryWindow'
import ProfilePage from './features/profile/ProfilePage'
import PointsHistoryPage from './features/profile/PointsHistoryPage'
import MakeupCalendarPage from './features/profile/MakeupCalendarPage'
import LevelGuidePage from './features/profile/LevelGuidePage'
import SettingsPage from './features/settings/SettingsPage'
import RemindersPage from './features/settings/RemindersPage'
import { Spinner } from './components/primitives'

interface NavItem {
  to: string
  labelKey: string
}

function SideNav(): JSX.Element {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const location = useLocation()
  const unread = useAppStore((s) => s.unreadNotifications)
  const status = useAppStore((s) => s.connection.status)
  const statusLabels = {
    connected: t('chat.subtitle.online'), disconnected: t('chat.subtitle.offline'),
    connecting: t('conn.status.connecting'), reconnecting: t('conn.status.reconnecting'),
    refreshing: t('conn.status.refreshing'), degraded: t('conn.status.degraded'),
    unauthenticated: t('conn.status.unauthenticated')
  }

  const items = useMemo<NavItem[]>(
    () => [
      { to: '/chat', labelKey: 'nav.chat' },
      { to: '/profile', labelKey: 'nav.profile' },
      { to: '/history', labelKey: 'nav.history' },
      { to: '/notifications', labelKey: 'nav.notifications' },
      { to: '/settings', labelKey: 'nav.settings' }
    ],
    []
  )

  return (
    <nav className="side-nav" aria-label={t('app.name')}>
      <div className="side-nav-brand">
        <img src={avatar} alt={t('chat.avatar')} />
        <span className="side-nav-name">Taki Shiina</span>
        <span className={['side-nav-status', status === 'connected' ? 'is-connected' : ''].join(' ')} role="status">
          {statusLabels[status]}
        </span>
      </div>
      {items.map((item) => {
        // 子路由（如 /profile/ledger）也应高亮父项
        const active = location.pathname === item.to || location.pathname.startsWith(`${item.to}/`)
        return (
          <button
            key={item.to}
            type="button"
            className={['side-nav-item', active ? 'is-active' : ''].filter(Boolean).join(' ')}
            aria-current={active ? 'page' : undefined}
            onClick={() => navigate(item.to)}
          >
            <span className="side-nav-label">{t(item.labelKey)}</span>
            {item.to === '/notifications' && unread > 0 ? (
              <span className="side-nav-badge" aria-label={t('history.notifications.unread', { n: unread })}>
                {unread > 99 ? '99+' : unread}
              </span>
            ) : null}
          </button>
        )
      })}
      <div className="side-nav-spacer" />
    </nav>
  )
}

function Shell(): JSX.Element {
  const authenticated = useAuthStore((s) => s.authenticated)
  const location = useLocation()

  // 未登录时统一跳登录页（EDGE-L2 / EDGE-L3）
  if (!authenticated && location.pathname !== '/login') {
    return <Navigate to="/login" replace />
  }
  if (authenticated && location.pathname === '/login') {
    return <Navigate to="/chat" replace />
  }
  if (location.pathname === '/login') {
    return <LoginPage />
  }

  return (
    <div className="app-shell">
      <SideNav />
      <main className="app-main">
        <Routes>
          <Route path="/chat" element={<ChatPage />} />
          <Route path="/history" element={<HistoryPage />} />
          <Route path="/notifications" element={<HistoryPage notificationsOnly />} />
          <Route path="/profile" element={<ProfilePage />} />
          <Route path="/profile/ledger" element={<PointsHistoryPage />} />
          <Route path="/profile/makeup" element={<MakeupCalendarPage />} />
          <Route path="/profile/levels" element={<LevelGuidePage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="/settings/reminders" element={<RemindersPage />} />
          <Route path="/window/facts" element={<HistoryWindow />} />
          <Route path="*" element={<Navigate to="/chat" replace />} />
        </Routes>
      </main>
    </div>
  )
}

function BootGate({ children }: { children: React.ReactNode }): JSX.Element {
  const ready = useAppStore((s) => s.ready)
  const authChecked = useAuthStore((s) => s.checked)
  const { t } = useTranslation()

  if (!ready || !authChecked) {
    return (
      <div className="boot-screen">
        <Spinner size={18} />
        <span>{t('app.loading')}</span>
      </div>
    )
  }
  return <>{children}</>
}

export default function App(): JSX.Element {
  const bootstrap = useAppStore((s) => s.bootstrap)
  const bootstrapAuth = useAuthStore((s) => s.bootstrap)
  const ready = useAppStore((s) => s.ready)
  const authChecked = useAuthStore((s) => s.checked)
  const chatLoaded = useChatStore((s) => s.loaded)
  const loadHistory = useChatStore((s) => s.load)

  useEffect(() => {
    // 渲染端启动序列：设置/平台信息 → 认证状态
    void (async () => {
      await bootstrap()
      await bootstrapAuth()
    })()
  }, [bootstrap, bootstrapAuth])

  useEffect(() => {
    // FR-SYNC-1：启动即从本地 SQLite 加载历史并上屏，**不阻塞等待网络**
    if (!ready || !authChecked || chatLoaded) return
    void loadHistory()
  }, [ready, authChecked, chatLoaded, loadHistory])

  return (
    <HashRouter>
      <BootGate>
        <Shell />
        <Toaster />
        <Celebration />
      </BootGate>
    </HashRouter>
  )
}
