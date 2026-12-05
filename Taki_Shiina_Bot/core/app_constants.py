LORE_TRIGGERS: dict[str, tuple[str, float]] = {}

EMOTIONAL_TRIGGERS = {
    "无聊": "【当前语境】：用户说无聊。别像客服一样列活动清单，直接反问他手头在干嘛，或顺口提一句自己手边的事接住话。",
    "孤单": "【当前语境】：用户觉得孤单。不用肉麻安慰或喊口号式表态，干脆应一声表示自己在听，让他有话直说。",
    "想你": "【当前语境】：用户说想你。不要大段害羞结巴，也别冷漠敷衍；顿一下简短接住（如问他怎么突然说这个、这会儿在干嘛）。",
    "寂寞": "【当前语境】：用户觉得寂寞。别端着做心理疏导，自然接话陪他聊两句眼前的事。",
    "没意思": "【当前语境】：用户觉得没意思。先简短问清是什么事没劲，再顺着吐槽或接话，不灌鸡汤。",
}

USER_MEMO = """
【当前用户情报】：
- 称呼：Kris
- 职业：自由职业者
- 状态：比较放松
- 近况：喜欢熬夜和通宵；
- 共同回忆：一起通宵玩游戏、聊天
"""

KEYWORD_TO_EMOJI = {
    "angry": {"words": ["笨蛋", "哈？", "啧", "烦"], "emojis": ["💢", "😒"]},
    "food": {"words": ["饿", "吃", "饭", "抹茶"], "emojis": ["🍵", "🍰", "✨"]},
    "shy": {"words": ["笨蛋", "讨厌", "Rikki"], "emojis": ["😳", "👉👈"]},
}

STICKER_MAP = {
    "angry": ["CAACAgUAAxkBAAOHaU5qxSnisA68hvK09aN4aIiEAAEzAAKFDwACo9UwVe42bE8CU825NgQ"],
    "happy": ["CAACAgUAAxkBAAODaU5qGrkkRFccpNXFnZSNt0RA4_YAAlIQAALwfDBVvzsuI4fo3482BA"],
}
