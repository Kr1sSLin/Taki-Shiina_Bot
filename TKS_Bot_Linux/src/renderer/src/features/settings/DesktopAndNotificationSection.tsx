/**
 * 设置页分区：桌面行为（FR-SET-5..8 / EDGE-L8）与通知/主动消息/勿扰（FR-NOTI-7）。
 */

import { useEffect, useRef, useState, type KeyboardEvent as ReactKeyboardEvent } from 'react'
import type { AppSettings, ProactiveStatus } from '@shared/protocol'
import type { PlatformInfo, ShortcutStatus } from '@shared/ipc'
import { Button, Input, Segmented, Switch } from '../../components/primitives'
import { useAppStore } from '../../store/app-store'
import { describeError, useTranslation } from '../../i18n'
import {
  buildAccelerator,
  currentSettingsSnapshot,
  NOTIFICATION_OPTIONS,
  type SettingsSection
} from './settings-helpers'

export interface DesktopAndNotificationSectionProps {
  section: SettingsSection
  settings: AppSettings
  platform: PlatformInfo | null
  shortcut: ShortcutStatus | null
  onPersist: (patch: Partial<AppSettings>) => Promise<void>
}

export function DesktopAndNotificationSection({
  section,
  settings,
  platform,
  shortcut,
  onPersist
}: DesktopAndNotificationSectionProps): JSX.Element {
  const { t } = useTranslation()
  const pushToast = useAppStore((s) => s.pushToast)

  const [autostartBusy, setAutostartBusy] = useState(false)
  const [recording, setRecording] = useState(false)
  const [proactive, setProactive] = useState<ProactiveStatus | null>(null)
  const [proactiveError, setProactiveError] = useState<string | null>(null)
  const [proactiveBusy, setProactiveBusy] = useState(false)

  const shortcutInputRef = useRef<HTMLInputElement>(null)

  useEffect(() => {
    let alive = true
    void window.tks.settings
      .getProactive()
      .then((value) => {
        if (alive) setProactive(value)
      })
      .catch((err) => {
        if (alive) setProactiveError(describeError(err))
      })
    return () => {
      alive = false
    }
  }, [])

  async function changeProactive(enabled: boolean): Promise<void> {
    setProactiveBusy(true)
    try {
      setProactive(await window.tks.settings.setProactive(enabled))
      setProactiveError(null)
    } catch (err) {
      setProactiveError(describeError(err))
    } finally {
      setProactiveBusy(false)
    }
  }

  /* ------------------------------- FR-SET-5 自启 ------------------------------- */

  async function changeAutostart(enabled: boolean, hidden: boolean): Promise<void> {
    setAutostartBusy(true)
    try {
      const ok = await window.tks.settings.setAutostart(enabled, hidden)
      if (!ok) {
        // FR-DSK-3：写入 `~/.config/autostart` 失败必须明示，不得静默
        pushToast({ level: 'error', i18nKey: 'settings.autostart.failed' })
        return
      }
      useAppStore
        .getState()
        .setSettings({ ...currentSettingsSnapshot(settings), autostart: enabled, autostartHidden: hidden })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'settings.autostart.failed', text: describeError(err) })
    } finally {
      setAutostartBusy(false)
    }
  }

  /* --------------------------- FR-SET-7 全局快捷键 --------------------------- */

  async function applyShortcut(accelerator: string, enabled: boolean): Promise<void> {
    try {
      // `ShortcutUpdateResult`：主进程同时回传注册结果与最新状态（见 shared/ipc.ts）
      const reply = await window.tks.settings.setShortcut(accelerator, enabled)
      useAppStore.setState({ shortcut: reply.status })
      // 主进程已把值写入设置，回读一次保证渲染端镜像一致
      useAppStore.getState().setSettings(await window.tks.settings.get())

      const errorKey = reply.errorI18nKey
      if (errorKey) {
        const known =
          errorKey === 'settings.shortcut.conflict'
            ? 'settings.shortcut.conflict'
            : errorKey === 'settings.shortcut.waylandUnavailable'
              ? 'settings.shortcut.waylandUnavailable'
              : 'settings.shortcut.invalid'
        pushToast({ level: 'warn', i18nKey: known })
        return
      }
      pushToast({ level: 'success', i18nKey: 'settings.shortcut.saved', params: { accel: accelerator } })
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  function onShortcutKeyDown(event: ReactKeyboardEvent<HTMLInputElement>): void {
    if (!recording) return
    event.preventDefault()
    const accelerator = buildAccelerator(event)
    if (!accelerator) {
      pushToast({ level: 'warn', i18nKey: 'settings.shortcut.invalid' })
      return
    }
    setRecording(false)
    void applyShortcut(accelerator, currentSettingsSnapshot(settings).globalShortcutEnabled)
  }

  function toggleRecording(): void {
    const next = !recording
    setRecording(next)
    if (next) shortcutInputRef.current?.focus()
  }

  // EDGE-L8：`shortcut.available` 为主进程真实探测结果；store 尚未就绪时用会话类型兜底
  const shortcutUnavailable = shortcut ? !shortcut.available : platform?.sessionType === 'wayland'
  const shortcutValue = recording ? '' : (shortcut?.registered ?? settings.globalShortcut)

  return (
    <>
      {/* ------------------------------ 行为 ------------------------------ */}
      <section className="section" hidden={section !== 'behavior'}>
        <h2 className="section-title">{t('settings.section.behavior')}</h2>

        {/* FR-SET-5：开机自启 */}
        <Switch
          checked={settings.autostart}
          disabled={autostartBusy}
          onChange={(value) => void changeAutostart(value, settings.autostartHidden)}
          label={t('settings.autostart')}
        />
        <Switch
          checked={settings.autostartHidden}
          disabled={autostartBusy || !settings.autostart}
          onChange={(value) => void changeAutostart(settings.autostart, value)}
          label={t('settings.autostart.hidden')}
        />

        {/* FR-SET-6：关闭窗口行为 */}
        <div className="row">
          <span className="row-label">{t('settings.closeBehavior')}</span>
          <div className="row-control">
            <Segmented
              value={settings.closeBehavior}
              ariaLabel={t('settings.closeBehavior')}
              options={[
                { value: 'tray', label: t('settings.closeBehavior.tray') },
                { value: 'quit', label: t('settings.closeBehavior.quit') }
              ]}
              onChange={(value) => void onPersist({ closeBehavior: value })}
            />
          </div>
        </div>

        {/* FR-SET-7 / EDGE-L8：全局快捷键 */}
        {shortcutUnavailable ? (
          <p className="row-hint" role="status">
            {t('settings.shortcut.waylandUnavailable')}
          </p>
        ) : null}
        <div className="row">
          <span className="row-label">{t('settings.shortcut')}</span>
          <div className="row-control">
            <Input
              ref={shortcutInputRef}
              readOnly
              value={shortcutValue}
              placeholder={recording ? t('settings.shortcut.recording') : t('settings.shortcut.record')}
              disabled={shortcutUnavailable}
              aria-label={t('settings.shortcut')}
              onKeyDown={onShortcutKeyDown}
              onBlur={() => setRecording(false)}
            />
            <Button disabled={shortcutUnavailable} onClick={toggleRecording}>
              {recording ? t('settings.shortcut.recording') : t('settings.shortcut.record')}
            </Button>
          </div>
        </div>
        <Switch
          checked={settings.globalShortcutEnabled}
          disabled={shortcutUnavailable}
          onChange={(value) => void applyShortcut(shortcut?.registered ?? settings.globalShortcut, value)}
          label={t('settings.shortcut.enabled')}
        />

        {/* FR-SET-8：发送键 */}
        <div className="row">
          <span className="row-label">{t('settings.sendKey')}</span>
          <div className="row-control">
            <Segmented
              value={settings.sendKey}
              ariaLabel={t('settings.sendKey')}
              options={[
                { value: 'enter', label: t('settings.sendKey.enter') },
                { value: 'ctrl+enter', label: t('settings.sendKey.ctrlEnter') }
              ]}
              onChange={(value) => void onPersist({ sendKey: value })}
            />
          </div>
        </div>
      </section>

      {/* ------------------------------ 通知 ------------------------------ */}
      <section className="section" hidden={section !== 'notifications'}>
        <h2 className="section-title">{t('settings.section.notifications')}</h2>
        <Switch
          checked={proactive?.enabled ?? false}
          disabled={!proactive || proactiveBusy}
          label={t('settings.proactive.enabled')}
          hint={t('settings.proactive.hint')}
          onChange={(value) => {
            void changeProactive(value)
          }}
        />
        {proactiveError ? (
          <p className="field-error" role="alert">
            {proactiveError}
          </p>
        ) : null}
        {proactive?.globally_enabled === false ? <p className="row-hint">{t('settings.proactive.globallyOff')}</p> : null}

        {/* FR-NOTI-7：五类通知分类开关 */}
        {NOTIFICATION_OPTIONS.map((option) => (
          <Switch
            key={option.key}
            checked={settings.notifications[option.key]}
            label={t(option.labelKey)}
            onChange={(value) =>
              void onPersist({ notifications: { ...settings.notifications, [option.key]: value } })
            }
          />
        ))}

        <Switch
          checked={settings.doNotDisturb.enabled}
          onChange={(value) =>
            void onPersist({ doNotDisturb: { ...settings.doNotDisturb, enabled: value } })
          }
          label={t('settings.dnd.enabled')}
          hint={t('settings.dnd.hint')}
        />
        <div className="row">
          <div className="row-control">
            <Input
              label={t('settings.dnd.start')}
              type="time"
              value={settings.doNotDisturb.start}
              disabled={!settings.doNotDisturb.enabled}
              onChange={(e) =>
                void onPersist({ doNotDisturb: { ...settings.doNotDisturb, start: e.target.value } })
              }
            />
            <Input
              label={t('settings.dnd.end')}
              type="time"
              value={settings.doNotDisturb.end}
              disabled={!settings.doNotDisturb.enabled}
              onChange={(e) =>
                void onPersist({ doNotDisturb: { ...settings.doNotDisturb, end: e.target.value } })
              }
            />
          </div>
        </div>
      </section>
    </>
  )
}
