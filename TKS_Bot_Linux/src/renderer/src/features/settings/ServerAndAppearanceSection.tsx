/**
 * 设置页分区：总览外观（FR-SET-1 / FR-UI-4）与连接/城市配置（FR-SET-2/3、FR-CFG-1/2）。
 */

import { useEffect, useRef, useState, type MouseEvent as ReactMouseEvent } from 'react'
import { useNavigate } from 'react-router-dom'
import type { AppSettings } from '@shared/protocol'
import { Button, Input, Modal } from '../../components/primitives'
import { IconMoon, IconRefresh, IconSun } from '../../components/Icons'
import { ThemeReveal, useReducedMotion } from '../../components/visual'
import { useAppStore } from '../../store/app-store'
import { describeError, useTranslation } from '../../i18n'
import {
  cleanCity,
  currentSettingsSnapshot,
  isInsecureRemote,
  THEME_OPTIONS,
  type SettingsSection
} from './settings-helpers'

export interface ServerAndAppearanceSectionProps {
  section: SettingsSection
  settings: AppSettings
  systemDark: boolean
  onSelectSection: (section: SettingsSection) => void
  onPersist: (patch: Partial<AppSettings>) => Promise<void>
}

export function ServerAndAppearanceSection({
  section,
  settings,
  systemDark,
  onSelectSection,
  onPersist
}: ServerAndAppearanceSectionProps): JSX.Element {
  const { t } = useTranslation()
  const navigate = useNavigate()
  const reducedMotion = useReducedMotion()

  const updateSettings = useAppStore((s) => s.updateSettings)
  const pushToast = useAppStore((s) => s.pushToast)

  const [apiUrl, setApiUrl] = useState(settings.apiBaseUrl)
  const [wsUrl, setWsUrl] = useState(settings.wsBaseUrl)
  const [city, setCity] = useState(settings.city)
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<string | null>(null)
  const [savingUrl, setSavingUrl] = useState(false)
  const [insecureConfirm, setInsecureConfirm] = useState(false)
  const [revealOrigin, setRevealOrigin] = useState<{ x: number; y: number } | null>(null)
  const [revealActive, setRevealActive] = useState(false)

  const revealTimerRef = useRef<number | null>(null)

  // 设置项在 store 首次填充后再回填受控输入（不在每次 store 变更时覆盖用户输入）
  useEffect(() => {
    setApiUrl((current) => (current ? current : settings.apiBaseUrl))
    setWsUrl((current) => (current ? current : settings.wsBaseUrl))
    setCity((current) => (current ? current : settings.city))
  }, [settings])

  useEffect(
    () => () => {
      if (revealTimerRef.current !== null) window.clearTimeout(revealTimerRef.current)
    },
    []
  )

  /* --------------------------- FR-SET-1 主题 + 揭示动画 --------------------------- */

  async function chooseTheme(theme: AppSettings['theme'], event: ReactMouseEvent<HTMLButtonElement>): Promise<void> {
    // 键盘触发 click 时 clientX/Y 为 0，回退到按钮中心，保证动画起点合理
    if (event.clientX === 0 && event.clientY === 0 && event.currentTarget) {
      const rect = event.currentTarget.getBoundingClientRect()
      setRevealOrigin({ x: rect.left + rect.width / 2, y: rect.top + rect.height / 2 })
    } else {
      setRevealOrigin({ x: event.clientX, y: event.clientY })
    }

    // NFR-11：系统「减少动画」时直接切换，不播放揭示过渡
    if (!reducedMotion) {
      setRevealActive(true)
      if (revealTimerRef.current !== null) window.clearTimeout(revealTimerRef.current)
      revealTimerRef.current = window.setTimeout(() => setRevealActive(false), 700)
    }

    await onPersist({ theme })
  }

  const revealColor = settings.theme === 'dark' || (settings.theme === 'system' && systemDark) ? '#0d0f14' : '#f6f7fb'

  /* --------------------------- FR-SET-3 / FR-CFG-1/2 服务地址 --------------------------- */

  async function runConnectionTest(): Promise<void> {
    setTesting(true)
    setTestResult(null)
    try {
      const result = await window.tks.settings.testConnection(apiUrl.trim())
      setTestResult(result.ok ? t('settings.test.ok', { ms: result.latencyMs ?? 0 }) : t('settings.test.fail'))
    } catch (err) {
      setTestResult(describeError(err))
    } finally {
      setTesting(false)
    }
  }

  async function applyUrls(): Promise<void> {
    setSavingUrl(true)
    try {
      // FR-CFG-1：主进程会规范化地址并断开重连
      const next = await updateSettings({ apiBaseUrl: apiUrl.trim(), wsBaseUrl: wsUrl.trim() })
      setApiUrl(next.apiBaseUrl)
      setWsUrl(next.wsBaseUrl)
      pushToast({ level: 'success', i18nKey: 'settings.url.applied' })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    } finally {
      setSavingUrl(false)
      setInsecureConfirm(false)
    }
  }

  function requestApplyUrls(): void {
    // FR-CFG-2：http:// / ws:// 且非回环时先二次确认
    if (isInsecureRemote(apiUrl) || isInsecureRemote(wsUrl)) {
      setInsecureConfirm(true)
      return
    }
    void applyUrls()
  }

  /* ------------------------------- FR-SET-2 城市 ------------------------------- */

  async function saveCity(): Promise<void> {
    const cleaned = cleanCity(city)
    setCity(cleaned)
    try {
      const saved = await window.tks.settings.setCity(cleaned)
      useAppStore.getState().setSettings({ ...currentSettingsSnapshot(settings), city: cleanCity(saved) })
      pushToast({ level: 'success', i18nKey: 'settings.city.saved' })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  return (
    <>
      {section === 'overview' ? (
        <>
          <div className="settings-overview">
            <section className="settings-summary-card">
              <h2>{t('settings.overview.appearance')}</h2>
              <div className="settings-theme-options" role="radiogroup" aria-label={t('settings.theme')}>
                {THEME_OPTIONS.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    role="radio"
                    aria-label={t(option.labelKey)}
                    aria-checked={settings.theme === option.value}
                    className={settings.theme === option.value ? 'is-active' : ''}
                    onClick={(event) => void chooseTheme(option.value, event)}
                  >
                    {option.value === 'light' ? (
                      <IconSun size={21} />
                    ) : option.value === 'dark' ? (
                      <IconMoon size={21} />
                    ) : (
                      t(option.labelKey)
                    )}
                  </button>
                ))}
              </div>
            </section>
            <section className="settings-summary-card">
              <h2>{t('settings.overview.notifications')}</h2>
              <button className="settings-summary-row" onClick={() => onSelectSection('notifications')}>
                <span>{t('settings.overview.messageNotifications')}</span>
                <span>{settings.notifications.chat ? t('settings.overview.enabled') : t('settings.overview.disabled')}</span>
              </button>
            </section>
            <section className="settings-summary-card">
              <h2>{t('settings.overview.general')}</h2>
              <button className="settings-summary-row" onClick={() => onSelectSection('connection')}>
                <span>{t('settings.city')}</span>
                <span>{settings.city === 'auto_ip' ? t('settings.city.auto') : settings.city} ›</span>
              </button>
              <button className="settings-summary-row" onClick={() => navigate('/notifications')}>
                <span>{t('nav.notifications')}</span>
                <span>{t('settings.overview.viewNotifications')} ›</span>
              </button>
            </section>
            <section className="settings-summary-card">
              <h2>{t('settings.overview.desktop')}</h2>
              <button className="settings-summary-row" onClick={() => onSelectSection('behavior')}>
                <span>{t('settings.overview.close')}</span>
                <span>
                  {settings.closeBehavior === 'tray' ? t('settings.closeBehavior.tray') : t('settings.closeBehavior.quit')}
                </span>
              </button>
              <button className="settings-summary-row" onClick={() => onSelectSection('behavior')}>
                <span>{t('settings.overview.sendKey')}</span>
                <span>
                  {settings.sendKey === 'enter' ? t('settings.overview.sendEnter') : t('settings.overview.sendCtrlEnter')}
                </span>
              </button>
            </section>
          </div>
          <nav className="settings-detail-links" aria-label={t('settings.title')}>
            <button onClick={() => onSelectSection('connection')}>{t('settings.section.connection')}</button>
            <button onClick={() => onSelectSection('behavior')}>{t('settings.section.behavior')}</button>
            <button onClick={() => onSelectSection('notifications')}>{t('settings.section.notifications')}</button>
            <button onClick={() => onSelectSection('data')}>{t('settings.section.data')}</button>
            <button onClick={() => onSelectSection('about')}>{t('settings.section.about')}</button>
          </nav>
          <Button className="settings-done" onClick={() => navigate(-1)}>
            {t('settings.overview.done')}
          </Button>
        </>
      ) : null}

      {/* ------------------------------ 连接 ------------------------------ */}
      <section className="section" hidden={section !== 'connection'}>
        <h2 className="section-title">{t('settings.section.connection')}</h2>
        <div className="row">
          <div className="row-control">
            <Input
              label={t('settings.apiBaseUrl')}
              type="url"
              inputMode="url"
              spellCheck={false}
              autoComplete="off"
              hint={t('settings.url.hint')}
              value={apiUrl}
              onChange={(e) => setApiUrl(e.target.value)}
            />
            <Input
              label={t('settings.wsBaseUrl')}
              type="url"
              inputMode="url"
              spellCheck={false}
              autoComplete="off"
              value={wsUrl}
              onChange={(e) => setWsUrl(e.target.value)}
            />
          </div>
        </div>
        <div className="row">
          <div className="row-control">
            <Button icon={<IconRefresh size={16} />} loading={testing} onClick={() => void runConnectionTest()}>
              {testing ? t('settings.test.testing') : t('settings.test')}
            </Button>
            <Button variant="primary" loading={savingUrl} onClick={requestApplyUrls}>
              {t('settings.url.apply')}
            </Button>
          </div>
        </div>
        {testResult ? (
          <p className="row-hint" role="status">
            {testResult}
          </p>
        ) : null}

        {/* FR-SET-2：天气城市 */}
        <div className="row">
          <div className="row-control">
            <Input
              label={t('settings.city')}
              type="text"
              placeholder={t('settings.city.placeholder')}
              hint={t('settings.city.hint')}
              value={city}
              onChange={(e) => setCity(e.target.value)}
            />
            <Button onClick={() => void saveCity()}>{t('common.save')}</Button>
          </div>
        </div>
        {city === 'auto_ip' ? <p className="row-hint">{t('settings.city.auto')}</p> : null}
      </section>

      {/* FR-UI-4：主题揭示动画覆盖层 */}
      <ThemeReveal active={revealActive} origin={revealOrigin ?? { x: 0, y: 0 }} color={revealColor} />

      {/* FR-CFG-2：非加密地址二次确认 */}
      <Modal
        open={insecureConfirm}
        role="alertdialog"
        title={t('settings.url.warn.title')}
        onClose={() => setInsecureConfirm(false)}
        footer={
          <>
            <Button onClick={() => setInsecureConfirm(false)}>{t('common.cancel')}</Button>
            <Button variant="danger" loading={savingUrl} onClick={() => void applyUrls()}>
              {t('common.confirm')}
            </Button>
          </>
        }
      >
        <p>{t('settings.url.warn.insecure')}</p>
      </Modal>
    </>
  )
}
