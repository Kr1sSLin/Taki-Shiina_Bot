/**
 * 设置页公共常量、类型与纯辅助函数（FR-SET-2/7、FR-CFG-2、FR-NOTI-7）。
 */

import type { KeyboardEvent as ReactKeyboardEvent } from 'react'
import type { AppSettings } from '@shared/protocol'
import { useAppStore } from '../../store/app-store'

export type SettingsSection = 'overview' | 'connection' | 'behavior' | 'notifications' | 'data' | 'about'

export const THEME_OPTIONS: Array<{ value: AppSettings['theme']; labelKey: string }> = [
  { value: 'system', labelKey: 'settings.theme.system' },
  { value: 'light', labelKey: 'settings.theme.light' },
  { value: 'dark', labelKey: 'settings.theme.dark' }
]

export const NOTIFICATION_OPTIONS: Array<{ key: keyof AppSettings['notifications']; labelKey: string }> = [
  { key: 'chat', labelKey: 'settings.notifications.chat' },
  { key: 'greeting', labelKey: 'settings.notifications.greeting' },
  { key: 'reminder', labelKey: 'settings.notifications.reminder' },
  { key: 'error', labelKey: 'settings.notifications.error' },
  { key: 'progress', labelKey: 'settings.notifications.progress' }
]

/** FR-CFG-2：仅回环地址可免二次确认。 */
const LOOPBACK_HOSTS = ['localhost', '127.0.0.1', '::1']

function parseTarget(raw: string): { protocol: string; host: string } | null {
  try {
    const url = new URL(raw.trim())
    return { protocol: url.protocol, host: url.hostname.replace(/^\[|\]$/g, '') }
  } catch {
    return null
  }
}

/** FR-CFG-2：非回环的 `http://` / `ws://` 需二次确认。 */
export function isInsecureRemote(raw: string): boolean {
  const parsed = parseTarget(raw)
  if (!parsed) return false
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'ws:') return false
  return !LOOPBACK_HOSTS.includes(parsed.host.toLowerCase())
}

/** FR-SET-2：截断 `#` 之后的内容（对齐 Android `substringBefore('#')`）。 */
export function cleanCity(value: string): string {
  return (value ?? '').split('#')[0].trim()
}

/** FR-SET-7：把键盘事件组装为 Electron accelerator（至少一个修饰键，主进程会再规范化）。 */
export function buildAccelerator(event: ReactKeyboardEvent<HTMLInputElement>): string | null {
  const ignored = ['Control', 'Alt', 'Shift', 'Meta', 'CapsLock', 'Dead', 'Unidentified']
  if (ignored.includes(event.key)) return null

  const parts: string[] = []
  if (event.ctrlKey) parts.push('CommandOrControl')
  if (event.altKey) parts.push('Alt')
  if (event.shiftKey) parts.push('Shift')
  if (event.metaKey) parts.push('Super')
  // 单键全局快捷键容易误触，主进程同样拒绝（normalizeAccelerator）
  if (parts.length === 0) return null

  const arrow = /^Arrow(Up|Down|Left|Right)$/.exec(event.key)
  if (arrow) {
    parts.push(arrow[1])
  } else if (event.key === ' ') {
    parts.push('Space')
  } else if (event.key.length === 1) {
    parts.push(event.key.toUpperCase())
  } else {
    parts.push(event.key)
  }
  return parts.join('+')
}

/** 设置项快照：优先读 store 当前值，避免闭包持有过期的 `settings`。 */
export function currentSettingsSnapshot(fallback: AppSettings): AppSettings {
  return useAppStore.getState().settings ?? fallback
}
