/**
 * Emoji 选择面板（FR-UI-5）。
 *
 * ⚠️ 关键点：面板**占据底部空间并把聊天内容推上去**，而不是浮层遮盖
 * （Android `EmojiPickerPanel.kt` 的行为）。因此本组件必须渲染在 `.composer` 内部
 * 的文档流里，不能使用绝对定位。
 *
 * 分类平铺（不做 Tab 切换），emoji 字符本身即按钮文案，
 * 分类标题一律走 i18n（NFR-10）。
 */

import { useState } from 'react'
import { useTranslation } from '../../i18n'

export interface EmojiCategory {
  key: string
  labelKey: string
  emojis: string[]
}

export const EMOJI_CATEGORIES: EmojiCategory[] = [
  {
    key: 'smile',
    labelKey: 'chat.emoji.category.smile',
    emojis: [
      '😀', '😄', '😁', '😆', '😅', '😂', '🙂', '🙃', '😉', '😊', '😌', '😍',
      '🥰', '😘', '😜', '🤪', '🤗', '🤔', '🤨', '😐', '😑', '😴', '🥱', '😪',
      '😢', '😭', '😤', '😠', '🤯', '😱', '🥺', '😳', '🤢', '😷', '🤒', '🥳',
      '😎', '🤓', '😇', '🙄'
    ]
  },
  {
    key: 'gesture',
    labelKey: 'chat.emoji.category.gesture',
    emojis: ['👍', '👎', '👌', '✌️', '🤞', '🤟', '🤘', '🤙', '👏', '🙌', '🙏', '💪', '👋', '🤝', '🖐️', '✋']
  },
  {
    key: 'heart',
    labelKey: 'chat.emoji.category.heart',
    emojis: [
      '❤️', '🧡', '💛', '💚', '💙', '💜', '🖤', '🤍', '💔', '💕', '💞', '💓',
      '💗', '💖', '💘', '💝', '✨', '⭐', '🌟', '💫', '🔥', '🌙'
    ]
  },
  {
    key: 'animal',
    labelKey: 'chat.emoji.category.animal',
    emojis: ['🐼', '🐱', '🐶', '🐰', '🦊', '🐻', '🐨', '🐯', '🦁', '🐮', '🐷', '🐸', '🐵', '🐔', '🐧', '🦄', '🐴', '🐢', '🐳']
  },
  {
    key: 'food',
    labelKey: 'chat.emoji.category.food',
    emojis: ['☕', '🍜', '🍫', '🎮', '🍰', '🍕', '🍔', '🍟', '🍣', '🍙', '🍎', '🍓', '🍇', '🍉', '🍵', '🥤', '🧋']
  },
  {
    key: 'object',
    labelKey: 'chat.emoji.category.object',
    emojis: ['🎁', '🎂', '🎈', '🎉', '🎊', '🌸', '🌷', '🌻', '🌹', '🍀', '☀️', '☁️', '⚡', '🌊', '❄️', '⛄', '🎵', '🎧', '📚', '💤']
  }
]

export interface EmojiPanelProps {
  /** 选中一个 emoji（由输入框插入到光标处）。 */
  onPick: (emoji: string) => void
}

export function EmojiPanel({ onPick }: EmojiPanelProps): JSX.Element {
  const { t } = useTranslation()
  const [active, setActive] = useState(EMOJI_CATEGORIES[0].key)

  return (
    <div className="emoji-panel" role="group" aria-label={t('chat.emoji.panel')}>
      {EMOJI_CATEGORIES.filter((category) => category.key === active).map((category) => (
        <div key={category.key}>
          <div className="emoji-grid" role="group" aria-label={t(category.labelKey)}>
            {category.emojis.map((emoji) => (
              <button
                key={`${category.key}_${emoji}`}
                type="button"
                className="emoji-btn"
                aria-label={emoji}
                title={emoji}
                onClick={() => onPick(emoji)}
              >
                <img
                  src={`./emoji/${Array.from(emoji).filter((char) => char.codePointAt(0) !== 0xfe0f).map((char) => char.codePointAt(0)!.toString(16)).join('-')}.png`}
                  alt=""
                  width={24}
                  height={24}
                  draggable={false}
                />
              </button>
            ))}
          </div>
        </div>
      ))}
      <div className="emoji-tabs" role="tablist">
        {EMOJI_CATEGORIES.map((category) => (
          <button key={category.key} type="button" role="tab" aria-selected={active === category.key}
            className={active === category.key ? 'is-active' : ''} onClick={() => setActive(category.key)}>
            {t(category.labelKey)}
          </button>
        ))}
      </div>
    </div>
  )
}

export default EmojiPanel
