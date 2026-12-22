/**
 * 应用根组件：悬浮液态玻璃导航岛 + 路由 + 独立桌面挂件路由。
 *
 * 路由表见 `docs/RENDERER_CONTRACT.md` §5。
 * FR-ARCH-1：本组件只负责渲染；WS / 数据库 / Token 全在主进程，窗口隐藏不影响连接。
 */

import { useEffect, useMemo, type ReactNode } from 'react'
import { HashRouter, Navigate, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { useAppStore } from './store/app-store'
import { useAuthStore } from './store/auth-store'
import { useChatStore } from './store/chat-store'
import { useTranslation } from './i18n'
import { Celebration, Toaster } from './components/feedback'
import {
  IconBell,
  IconChat,
  IconHistory,
  IconSettings,
  IconSparkle,
  IconWidget
} from './components/Icons'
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
import FloatingTrayWidget from './features/widget/FloatingTrayWidget'
import { Spinner } from './components/primitives'

/** 独立无边框透明挂件窗口在首帧即保持透明，避免闪烁主窗口背景或被全局导航事件误切路由。 */
const INITIAL_IS_WIDGET = typeof window !== 'undefined' && window.location.hash.startsWith('#/window/widget')
if (INITIAL_IS_WIDGET && typeof document !== 'undefined') {
  document.documentElement.classList.add('is-widget-window')
  document.body?.classList.add('is-widget-window')
}

interface NavItem {
  to: string
  labelKey: string
  icon: ReactNode
}

function SideNav(): JSX.Element {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const location = useLocation()
  const unread = useAppStore((s) => s.unreadNotifications)
  const status = useAppStore((s) => s.connection.status)
  const statusLabels = {
    connected: t('chat.subtitle.online'),
    disconnected: t('chat.subtitle.offline'),
    connecting: t('conn.status.connecting'),
    reconnecting: t('conn.status.reconnecting'),
    refreshing: t('conn.status.refreshing'),
    degraded: t('conn.status.degraded'),
    unauthenticated: t('conn.status.unauthenticated')
  }

  const isPending = status === 'connecting' || status === 'reconnecting' || status === 'refreshing'

  const items = useMemo<NavItem[]>(
    () => [
      { to: '/chat', labelKey: 'nav.chat', icon: <IconChat size={18} /> },
      { to: '/profile', labelKey: 'nav.profile', icon: <IconSparkle size={18} /> },
      { to: '/history', labelKey: 'nav.history', icon: <IconHistory size={18} /> },
      { to: '/notifications', labelKey: 'nav.notifications', icon: <IconBell size={18} /> },
      { to: '/settings', labelKey: 'nav.settings', icon: <IconSettings size={18} /> }
    ],
    []
  )

  return (
    <nav className="side-nav glass" aria-label={t('app.name')}>
      <div className="side-nav-brand">
        <div className="side-nav-avatar-wrap">
          <img src={avatar} alt={t('chat.avatar')} draggable={false} />
          <span
            className={[
              'side-nav-avatar-dot',
              status === 'connected' ? 'is-connected' : isPending ? 'is-pending' : 'is-offline'
            ].join(' ')}
            aria-hidden="true"
          />
        </div>
        <div className="side-nav-brand-meta">
          <span className="side-nav-name">{t('app.name')}</span>
          <span
            className={[
              'side-nav-status',
              status === 'connected' ? 'is-connected' : isPending ? 'is-pending' : ''
            ]
              .filter(Boolean)
              .join(' ')}
            role="status"
          >
            {statusLabels[status]}
          </span>
        </div>
      </div>

      <div className="side-nav-list">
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
              <span className="side-nav-icon" aria-hidden="true">
                {item.icon}
              </span>
              <span className="side-nav-label">{t(item.labelKey)}</span>
              {item.to === '/notifications' && unread > 0 ? (
                <span className="side-nav-badge" aria-label={t('history.notifications.unread', { n: unread })}>
                  {unread > 99 ? '99+' : unread}
                </span>
              ) : null}
            </button>
          )
        })}
      </div>

      <div className="side-nav-spacer" />

      <div className="side-nav-foot">
        <button
          type="button"
          className="side-nav-widget-btn"
          aria-label={t('widget.openWidget')}
          title={t('widget.openWidget')}
          onClick={() => void window.tks.desktop.toggleWidget()}
        >
          <IconWidget size={17} />
          <span>{t('widget.openWidget')}</span>
        </button>
      </div>
    </nav>
  )
}

function Shell(): JSX.Element {
  const authenticated = useAuthStore((s) => s.authenticated)
  const location = useLocation()
  const isWidgetRoute = INITIAL_IS_WIDGET || location.pathname === '/window/widget'

  useEffect(() => {
    document.documentElement.classList.toggle('is-widget-window', isWidgetRoute)
    document.body.classList.toggle('is-widget-window', isWidgetRoute)
  }, [isWidgetRoute])

  if (INITIAL_IS_WIDGET && location.pathname !== '/window/widget') {
    return <Navigate to="/window/widget" replace />
  }

  if (location.pathname === '/window/widget') {
    return (
      <Routes>
        <Route path="/window/widget" element={<FloatingTrayWidget />} />
      </Routes>
    )
  }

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
          <Route path="/window/widget" element={<FloatingTrayWidget />} />
          <Route path="*" element={<Navigate to="/chat" replace />} />
        </Routes>
      </main>
    </div>
  )
}

function BootGate({ children }: { children: ReactNode }): JSX.Element {
  const ready = useAppStore((s) => s.ready)
  const authChecked = useAuthStore((s) => s.checked)
  const { t } = useTranslation()

  if (!ready || !authChecked) {
    if (INITIAL_IS_WIDGET) {
      return <div className="widget-boot" />
    }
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
  const authenticated = useAuthStore((s) => s.authenticated)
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
    if (INITIAL_IS_WIDGET || !ready || !authChecked || !authenticated || chatLoaded) return
    void loadHistory()
  }, [ready, authChecked, authenticated, chatLoaded, loadHistory])

  return (
    <HashRouter>
      <BootGate>
        <Shell />
        {!INITIAL_IS_WIDGET ? (
          <>
            <Toaster />
            <Celebration />
          </>
        ) : null}
      </BootGate>
    </HashRouter>
  )
}
