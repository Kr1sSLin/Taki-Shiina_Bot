/**
 * 设置页分区：数据管理（FR-SET-4/10、EDGE-L15）与关于/退出登录（FR-SET-9、FR-PKG-7、FR-AUTH-7）。
 */

import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import type { AboutInfo, AttachmentUsage, PlatformInfo } from '@shared/ipc'
import { Button, IconButton, Modal, Switch } from '../../components/primitives'
import { IconCopy, IconDownload, IconFolder, IconLogout, IconRefresh, IconTrash } from '../../components/Icons'
import { useAppStore } from '../../store/app-store'
import { useAuthStore } from '../../store/auth-store'
import { describeError, useTranslation } from '../../i18n'
import { formatBytes } from '../../lib/format'
import type { SettingsSection } from './settings-helpers'

export interface DataAndAboutSectionProps {
  section: SettingsSection
  about: AboutInfo | null
  platform: PlatformInfo | null
}

export function DataAndAboutSection({ section, about, platform }: DataAndAboutSectionProps): JSX.Element {
  const { t } = useTranslation()
  const navigate = useNavigate()

  const pushToast = useAppStore((s) => s.pushToast)
  const deviceId = useAuthStore((s) => s.deviceId)
  const storageMode = useAuthStore((s) => s.storageMode)

  const [clearConfirm, setClearConfirm] = useState(false)
  const [logoutConfirm, setLogoutConfirm] = useState(false)
  const [logoutClearData, setLogoutClearData] = useState(false)
  const [usage, setUsage] = useState<AttachmentUsage | null>(null)
  const [busyKey, setBusyKey] = useState<string | null>(null)

  // FR-SET-10 / EDGE-L15：附件占用统计（进入设置页即拉一次）
  useEffect(() => {
    let alive = true
    void window.tks.images
      .usage()
      .then((value) => {
        if (alive) setUsage(value)
      })
      .catch(() => {
        if (alive) setUsage(null)
      })
    return () => {
      alive = false
    }
  }, [])

  /* ------------------------------- FR-SET-4 数据 ------------------------------- */

  async function clearLocalConversation(): Promise<void> {
    setClearConfirm(false)
    try {
      // FR-CHAT-12：与聊天页的「清空会话」共用同一实现（会一并推进同步游标）
      const { deleted } = await window.tks.chat.clearConversation()
      pushToast({ level: 'success', i18nKey: 'settings.clearLocal.done', params: { n: deleted } })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  async function exportHistory(format: 'json' | 'text'): Promise<void> {
    setBusyKey(`export.${format}`)
    try {
      const result = await window.tks.settings.export(format)
      if (result.saved) {
        pushToast({ level: 'success', i18nKey: 'settings.export.done', params: { n: result.count } })
      } else {
        pushToast({ level: 'info', i18nKey: 'settings.export.cancelled' })
      }
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    } finally {
      setBusyKey(null)
    }
  }

  async function refreshUsage(): Promise<void> {
    try {
      setUsage(await window.tks.images.usage())
    } catch {
      setUsage(null)
    }
  }

  async function cleanupAttachments(): Promise<void> {
    setBusyKey('cleanup')
    try {
      // EDGE-L15：清理 7 天前未被任何消息引用的草稿附件
      const result = await window.tks.images.cleanup(7 * 24 * 3600 * 1000)
      await refreshUsage()
      pushToast({ level: 'success', i18nKey: 'settings.cleanupAttachments.done', params: { n: result.removed } })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    } finally {
      setBusyKey(null)
    }
  }

  async function openLogsDir(): Promise<void> {
    try {
      await window.tks.settings.openLogs()
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  async function openDataDirectory(): Promise<void> {
    try {
      await window.tks.settings.openDataDir()
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  /* ------------------------------- FR-SET-9 关于 ------------------------------- */

  async function copyDeviceId(): Promise<void> {
    const value = deviceId || about?.deviceId || ''
    if (!value || !navigator.clipboard?.writeText) return
    try {
      await navigator.clipboard.writeText(value)
      pushToast({ level: 'success', i18nKey: 'common.copied' })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  /* ------------------------------ FR-AUTH-7 退出登录 ------------------------------ */

  async function doLogout(): Promise<void> {
    setLogoutConfirm(false)
    try {
      await useAuthStore.getState().logout(logoutClearData)
      pushToast({ level: 'success', i18nKey: 'auth.logout.done' })
      navigate('/login', { replace: true })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  const sessionType = platform?.sessionType ?? 'unknown'
  const sessionLabel =
    sessionType === 'wayland'
      ? t('settings.about.sessionType.wayland')
      : sessionType === 'x11'
        ? t('settings.about.sessionType.x11')
        : t('settings.about.sessionType.unknown')
  const credentialLabel =
    (about?.credentialStorage ?? storageMode) === 'safeStorage'
      ? t('auth.storage.safeStorage')
      : (about?.credentialStorage ?? storageMode) === 'plaintext-0600'
        ? t('auth.storage.plaintext')
        : t('auth.storage.none')

  const aboutRows: Array<{ label: string; value: string }> = about
    ? [
        { label: t('settings.about.version'), value: about.version },
        { label: t('settings.about.electron'), value: about.electronVersion },
        { label: t('settings.about.chrome'), value: about.chromeVersion },
        { label: t('settings.about.node'), value: about.nodeVersion },
        { label: t('settings.about.apiBaseUrl'), value: about.apiBaseUrl },
        { label: t('settings.about.wsBaseUrl'), value: about.wsBaseUrl },
        { label: t('settings.about.sessionType'), value: sessionLabel },
        { label: t('settings.about.storage'), value: credentialLabel },
        { label: t('settings.about.logsDir'), value: about.logsDir },
        { label: t('settings.about.dataDir'), value: about.dataDir },
        { label: t('settings.about.configDir'), value: about.configDir },
        { label: t('settings.about.dbPath'), value: about.databasePath },
        {
          label: t('settings.about.tray'),
          value: platform
            ? platform.trayAvailable
              ? t('settings.about.trayAvailable')
              : t('settings.about.trayUnavailable')
            : t('common.unknown')
        }
      ]
    : []

  return (
    <>
      {/* ------------------------------ 数据 ------------------------------ */}
      <section className="section" hidden={section !== 'data'}>
        <h2 className="section-title">{t('settings.section.data')}</h2>

        {/* FR-SET-4 / FR-CHAT-12 */}
        <div className="row">
          <div className="row-control">
            <Button variant="danger" icon={<IconTrash size={16} />} onClick={() => setClearConfirm(true)}>
              {t('settings.clearLocal')}
            </Button>
          </div>
        </div>
        <p className="row-hint">{t('settings.clearLocal.hint')}</p>
        <p className="row-hint">{t('settings.clearLocal.sharedHint')}</p>

        {/* FR-SET-10：导出 */}
        <div className="row">
          <span className="row-label">{t('settings.export')}</span>
          <div className="row-control">
            <Button
              icon={<IconDownload size={16} />}
              loading={busyKey === 'export.json'}
              onClick={() => void exportHistory('json')}
            >
              {t('settings.export.json')}
            </Button>
            <Button
              icon={<IconDownload size={16} />}
              loading={busyKey === 'export.text'}
              onClick={() => void exportHistory('text')}
            >
              {t('settings.export.text')}
            </Button>
          </div>
        </div>

        {/* EDGE-L15：附件占用与清理 */}
        <div className="row">
          <span className="row-label">{t('settings.attachmentUsage')}</span>
          <div className="row-control">
            <span className="muted">
              {usage
                ? t('settings.attachmentUsage.value', {
                    count: usage.count,
                    size: formatBytes(usage.bytes)
                  })
                : t('common.loading')}
            </span>
            <Button loading={busyKey === 'cleanup'} onClick={() => void cleanupAttachments()}>
              {t('settings.cleanupAttachments')}
            </Button>
          </div>
        </div>

        <div className="row">
          <div className="row-control">
            <Button icon={<IconFolder size={16} />} onClick={() => void openLogsDir()}>
              {t('settings.openLogs')}
            </Button>
            <Button icon={<IconFolder size={16} />} onClick={() => void openDataDirectory()}>
              {t('settings.openDataDir')}
            </Button>
          </div>
        </div>
      </section>

      {/* ------------------------------ 关于 ------------------------------ */}
      <section className="section" hidden={section !== 'about'}>
        <h2 className="section-title">{t('settings.section.about')}</h2>

        <div className="list">
          {/* FR-SET-9：版本号一律来自 about.version，不得硬编码 */}
          {aboutRows.map((row) => (
            <div className="list-row" key={row.label}>
              <div className="list-main">
                <span className="list-title">{row.label}</span>
                <span className="list-sub">{row.value}</span>
              </div>
            </div>
          ))}

          <div className="list-row">
            <div className="list-main">
              <span className="list-title">{t('settings.about.deviceId')}</span>
              <span className="list-sub">{deviceId || about?.deviceId || ''}</span>
            </div>
            <div className="list-actions">
              <IconButton label={t('common.copy')} onClick={() => void copyDeviceId()}>
                <IconCopy size={16} />
              </IconButton>
            </div>
          </div>
        </div>

        {/* FR-PKG-7 / OQ-6：仅提示，不自动下载安装 */}
        <div className="row">
          <div className="row-control">
            <Button
              icon={<IconRefresh size={16} />}
              onClick={() => pushToast({ level: 'info', i18nKey: 'settings.about.updateHint' })}
            >
              {t('settings.about.updateCheck')}
            </Button>
          </div>
        </div>
        <p className="row-hint">{t('settings.about.updateHint')}</p>

        {/* FR-AUTH-7：退出登录（本地聊天记录默认保留） */}
        <div className="row">
          <div className="row-control">
            <Button variant="danger" icon={<IconLogout size={16} />} onClick={() => setLogoutConfirm(true)}>
              {t('auth.logout')}
            </Button>
          </div>
        </div>
      </section>

      {/* FR-SET-4：二次确认 */}
      <Modal
        open={clearConfirm}
        role="alertdialog"
        title={t('settings.clearLocal')}
        onClose={() => setClearConfirm(false)}
        footer={
          <>
            <Button onClick={() => setClearConfirm(false)}>{t('common.cancel')}</Button>
            <Button variant="danger" onClick={() => void clearLocalConversation()}>
              {t('settings.clearLocal')}
            </Button>
          </>
        }
      >
        <p>{t('chat.clear.confirm')}</p>
      </Modal>

      {/* FR-AUTH-7：退出登录二次确认 */}
      <Modal
        open={logoutConfirm}
        role="alertdialog"
        title={t('auth.logout')}
        onClose={() => setLogoutConfirm(false)}
        footer={
          <>
            <Button onClick={() => setLogoutConfirm(false)}>{t('common.cancel')}</Button>
            <Button variant="danger" onClick={() => void doLogout()}>
              {t('auth.logout')}
            </Button>
          </>
        }
      >
        <p>{t('auth.logout.confirm')}</p>
        <Switch checked={logoutClearData} onChange={setLogoutClearData} label={t('auth.logout.clearData')} />
      </Modal>
    </>
  )
}
