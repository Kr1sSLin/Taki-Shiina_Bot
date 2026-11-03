"""Bounded extraction candidates without a per-message full memory scan.

Enabled by MEMORY_BOUNDED_RETRIEVAL=1 (chat_runtime._extract). Candidates =
facts the previous reply actually used ∪ same-topic ongoing state ∪ lexical
hits, capped to one scan page. Topics come from the extraction model when
available, otherwise from a small lexicon; both use the same fixed keys.
"""
import math
import os
import re

from services.input_budget import CANDIDATE_BYTES, CANDIDATE_COUNT, json_bytes
from services.memory_policy import normalized

# Only content-free messages skip extraction. Anything else is extracted.
FILLERS = {"哈哈", "哈哈哈", "哈哈哈哈", "嘿嘿", "嘻嘻", "呵呵", "嗯", "嗯嗯", "哦", "哦哦", "噢", "啊", "好", "好的",
           "好滴", "行", "可以", "ok", "okay", "收到", "知道了", "晚安", "早安", "早", "午安", "拜拜", "再见",
           "谢谢", "谢啦", "多谢", "[图片]", "[表情]", "[贴纸]"}
# Short confirmations still matter when the previous reply cited a memory.
CONFIRMATIONS = {"嗯", "嗯嗯", "对", "对的", "是", "是的", "没错", "好", "好的", "行", "可以"}
CHANGE_MARKERS = ("不", "没", "别", "已经", "早就", "现在", "以前", "之前", "其实", "后来", "改", "换", "搬", "戒",
                  "辞", "分手", "取消", "记错", "说错", "口误")
RESERVED_TOPIC_SLOTS = 24
STOP_CHARS = set("我你他她它们的了是在有和就都也还很太要想会能说这那个些吗呢吧啊呀哦嗯么用户已再又才把被让给对"
                 "从到跟与及或其最近今天明天昨天前后时候点下上里中多少好得着过地一")
TOPICS = {
    "居住": ("住", "搬", "家在", "老家", "租房", "房子", "定居"),
    "工作": ("工作", "上班", "职业", "程序员", "辞职", "跳槽", "公司", "同事", "老板", "入职", "实习"),
    "学业": ("学生", "毕业", "大学", "大一", "大二", "大三", "大四", "研究生", "考研", "专业", "上学"),
    "饮品": ("茶", "咖啡", "酒", "喝", "奶茶", "饮料", "果汁"),
    "饮食": ("吃", "辣", "甜食", "口味", "菜", "饭", "店", "餐厅", "外卖", "拉面"),
    "宠物": ("猫", "狗", "宠物", "养"),
    "运动": ("跑步", "游泳", "健身", "锻炼", "球", "运动", "瑜伽"),
    "音乐": ("吉他", "钢琴", "乐器", "唱歌", "乐队", "弹"),
    "游戏": ("游戏", "手游", "原神", "开黑", "打游戏"),
    "出行": ("旅行", "旅游", "出差", "出国", "机票", "行程"),
    "感情": ("女朋友", "男朋友", "对象", "分手", "恋爱", "结婚", "单身"),
    "健康": ("过敏", "生病", "感冒", "发烧", "医院"),
    "生日": ("生日",),
    "作息": ("熬夜", "晚睡", "早睡", "早起", "睡", "起床", "失眠", "作息"),
}


def should_skip_extraction(text, previous_used_ids=()):
    """True only for content-free messages; ambiguity always means extract."""
    value = normalized(text or "")
    if not value:
        return True
    if previous_used_ids and value in CONFIRMATIONS:
        return False
    if any(marker in value for marker in CHANGE_MARKERS):
        return False
    core = re.sub(r"[\W_]+", "", value)
    if not core or not re.search(r"[㐀-鿿a-z0-9]", core):
        return True  # Punctuation / emoji only.
    return value in FILLERS or core in FILLERS


def terms(text):
    """Unigrams and bigrams over CJK runs plus latin/digit words."""
    value = normalized(text or "").replace("用户", "")
    result = set(re.findall(r"[a-z0-9_]{2,}", value))
    for run in re.findall(r"[㐀-鿿]+", value):
        result.update(char for char in run if char not in STOP_CHARS)
        result.update(run[i:i + 2] for i in range(len(run) - 1)
                      if not (run[i] in STOP_CHARS and run[i + 1] in STOP_CHARS))
    return result


def topics(text):
    value = normalized(text or "")
    return {name for name, words in TOPICS.items() if any(word in value for word in words)}


# Single-valued slots (user-approved 2026-11-03): at most one ongoing value at a time.
SLOTS = ("居住地", "工作城市", "职业", "学业阶段", "感情状态")


def bounded_enabled():
    return os.getenv("MEMORY_BOUNDED_RETRIEVAL", "0") == "1"


def slot_check_enabled():
    """Nightly single-valued slot check; separate from bounded retrieval.

    Off by default: slot membership alone cannot tell "在上大学" from "是学生"
    (same value), so it must not run until slot values are compared.
    """
    return os.getenv("MEMORY_SLOT_CHECK_ENABLED", "0") == "1"


def clean_topics(value):
    """Keep only known topic keys; anything else from a model is dropped."""
    if not isinstance(value, (list, tuple, set)):
        return []
    return sorted({item for item in value if isinstance(item, str) and item in TOPICS})


def clean_slot(value):
    return value if isinstance(value, str) and value in SLOTS else None


def select_candidates(query, facts, *, used_ids=(), query_topics=None, fact_topics=None, limit=CANDIDATE_COUNT, byte_limit=CANDIDATE_BYTES):
    """Return at most one scan page: used facts, reserved same-topic ongoing state, then IDF-weighted hits.

    query_topics (e.g. from the extraction model) and fact_topics (stored tags,
    fact_id -> list) are unioned with the lexicon, never replace it.
    """
    used = set(used_ids)
    query_terms = terms(query)
    query_topics = topics(query) | set(clean_topics(query_topics or []))
    fact_topics = fact_topics or {}
    indexed = [(fact, terms(fact["text"]), topics(fact["text"]) | set(clean_topics(fact_topics.get(fact["fact_id"], []))))
               for fact in facts]
    frequency = {}
    for _, fact_terms, _ in indexed:
        for term in fact_terms & query_terms:
            frequency[term] = frequency.get(term, 0) + 1
    total = max(1, len(indexed))

    def score(fact, fact_terms, tags):
        lexical = sum(math.log(1 + total / frequency[term]) * (2 if len(term) > 1 else 1)
                      for term in fact_terms & query_terms)
        topical = 0.0
        if query_topics & tags:
            # change/correct/dispute almost always target ongoing state; a past
            # event being corrected usually also has a lexical hit (place, object).
            topical = 0.5 if fact.get("temporal_type") == "past_event" else 3.0
        return lexical + topical

    first, reserved, rest = [], [], []
    for fact, fact_terms, tags in indexed:
        if fact["fact_id"] in used:
            first.append((0.0, fact))
            continue
        value = score(fact, fact_terms, tags)
        if value <= 0:
            continue
        # Ongoing state in the same topic is the usual change/dispute target;
        # reserve slots so a rare lexical term (e.g. a city) cannot crowd it out.
        if fact.get("temporal_type") != "past_event" and query_topics & tags:
            reserved.append((value, fact))
        else:
            rest.append((value, fact))
    order = lambda item: (-item[0], item[1]["fact_id"])
    reserved.sort(key=order)
    overflow = reserved[RESERVED_TOPIC_SLOTS:]
    ranked = first + reserved[:RESERVED_TOPIC_SLOTS] + sorted(rest + overflow, key=order)
    result, size = [], 2
    for _, fact in ranked:
        cost = json_bytes(fact) + 2
        if len(result) >= limit:
            break
        if size + cost <= byte_limit:
            result.append(fact)
            size += cost
    return result
