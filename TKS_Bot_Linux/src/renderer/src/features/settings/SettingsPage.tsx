/**
 * 设置页（FR-SET-1..10、FR-CFG-1..3、FR-NOTI-7、FR-PKG-7、FR-AUTH-7）。
 *
 * 所有可持久化项一律经 `useAppStore.updateSettings(patch)` → 主进程 `settings:update`，
 * 渲染端不直接落盘（FR-ARCH-2）。各功能卡片拆分至同目录子组件。
 */

import { useState } from 'react'
import type { AppSettings } from '@shared/protocol'
import { IconButton, Spinner } from '../../components/primitives'
import { IconChevronLeft } from '../../components/Icons'
import { useAppStore } from '../../store/app-store'
import { describeError, useTranslation } from '../../i18n'
import { ServerAndAppearanceSection } from './ServerAndAppearanceSection'
import { DesktopAndNotificationSection } from './DesktopAndNotificationSection'
import { DataAndAboutSection } from './DataAndAboutSection'
import type { SettingsSection } from './settings-helpers'

export function SettingsPage(): JSX.Element {
  const { t } = useTranslation()

  const settings = useAppStore((s) => s.settings)
  const about = useAppStore((s) => s.about)
  const platform = useAppStore((s) => s.platform)
  const shortcut = useAppStore((s) => s.shortcut)
  const systemDark = useAppStore((s) => s.systemDark)
  const updateSettings = useAppStore((s) => s.updateSettings)
  const pushToast = useAppStore((s) => s.pushToast)

  const [section, setSection] = useState<SettingsSection>('overview')

  if (!settings) {
    return (
      <div className="page settings-page">
        <header className="page-head">
          <h1 className="page-title">{t('settings.title')}</h1>
        </header>
        <div className="page-body">
          <Spinner size={20} />
        </div>
      </div>
    )
  }

  /** 所有设置项统一经 store 持久化（FR-CFG-1）。 */
  async function persist(patch: Partial<AppSettings>): Promise<void> {
    try {
      await updateSettings(patch)
    } catch (err) {
      pushToast({ level: 'error', i18nKey: 'error.unknown', text: describeError(err) })
    }
  }

  const pageTitle =
    section === 'overview'
      ? t('settings.title')
      : section === 'connection'
        ? t('settings.section.connection')
        : section === 'behavior'
          ? t('settings.section.behavior')
          : section === 'notifications'
            ? t('settings.section.notifications')
            : section === 'data'
              ? t('settings.section.data')
              : t('settings.section.about')

  return (
    <div className="page settings-page">
      <header className="page-head">
        {section !== 'overview' ? (
          <IconButton label={t('chat.back')} onClick={() => setSection('overview')}>
            <IconChevronLeft size={20} />
          </IconButton>
        ) : null}
        <h1 className="page-title">{pageTitle}</h1>
      </header>

      <div className="page-body">
        <ServerAndAppearanceSection
          section={section}
          settings={settings}
          systemDark={systemDark}
          onSelectSection={setSection}
          onPersist={persist}
        />
        <DesktopAndNotificationSection
          section={section}
          settings={settings}
          platform={platform}
          shortcut={shortcut}
          onPersist={persist}
        />
        <DataAndAboutSection section={section} about={about} platform={platform} />
      </div>
    </div>
  )
}

export default SettingsPage
