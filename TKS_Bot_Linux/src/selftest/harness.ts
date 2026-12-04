/**
 * 无界面集成自检共享测试基座：断言计数、等待辅助与测试环境类型。
 */

import { readFileSync } from 'node:fs'

export interface SelftestEnv {
  sandbox: string
  apiBaseUrl: string
  wsBaseUrl: string
  username: string
  password: string
}

export interface SelftestHarness {
  check(name: string, ok: boolean, detail?: unknown): void
  section(title: string): void
  printSummary(): number
}

/** §6.4 的常量（避免与 PROTOCOL 的导入顺序纠缠）。 */
export const PROTOCOL_MAX_IMAGE_BYTES = 20 * 1024 * 1024

/** PRD-06 U-A01 / U02 共用的合成事实 ID，用于排除前置用例留下的本地行。 */
export const BASE_FACT_ID = 'selftest-memory-fact'

/** 1x1 透明 PNG —— 最小合法图片，用于验证接受路径。 */
export const TINY_PNG = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==',
  'base64'
)

export function safe(value: unknown): string {
  try {
    return JSON.stringify(value)?.slice(0, 400) ?? String(value)
  } catch {
    return String(value)
  }
}

export const sleep = (ms: number): Promise<void> => new Promise((r) => setTimeout(r, ms))

export const existsSyncSync = (p: string): boolean => {
  try {
    readFileSync(p)
    return true
  } catch {
    return false
  }
}

export async function waitFor<T>(fn: () => T | Promise<T>, timeoutMs: number, label: string): Promise<T | null> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    const value = await fn()
    if (value) return value
    await sleep(120)
  }
  process.stdout.write(`    \u001b[90m(等待超时：${label})\u001b[0m\n`)
  return null
}

export function createHarness(): SelftestHarness {
  let pass = 0
  let fail = 0
  const failures: string[] = []

  return {
    check(name: string, ok: boolean, detail?: unknown): void {
      if (ok) {
        pass += 1
        process.stdout.write(`  \u001b[32m✓\u001b[0m ${name}\n`)
      } else {
        fail += 1
        failures.push(name)
        process.stdout.write(`  \u001b[31m✗\u001b[0m ${name}${detail !== undefined ? `  →  ${safe(detail)}` : ''}\n`)
      }
    },

    section(title: string): void {
      process.stdout.write(`\n\u001b[1m${title}\u001b[0m\n`)
    },

    printSummary(): number {
      process.stdout.write(`\n${'─'.repeat(70)}\n`)
      if (fail === 0) {
        process.stdout.write(`\u001b[32m\u001b[1m集成自检全部通过：${pass} 项断言\u001b[0m\n\n`)
      } else {
        process.stdout.write(`\u001b[31m\u001b[1m失败 ${fail} 项 / 共 ${pass + fail} 项\u001b[0m\n`)
        for (const name of failures) process.stdout.write(`  \u001b[31m·\u001b[0m ${name}\n`)
        process.stdout.write('\n')
      }
      return fail === 0 ? 0 : 1
    }
  }
}
