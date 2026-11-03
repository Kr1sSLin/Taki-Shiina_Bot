"""Offline recall of bounded extraction candidates versus the full scan.

No model is called. A synthetic memory bank (core facts + generated
distractors) approximates a production owner with ~27 scan pages.
"""
import argparse
import hashlib
import heapq
import json
from pathlib import Path
import random
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Taki_Shiina_Bot"))
from services.input_budget import CANDIDATE_BYTES, CANDIDATE_COUNT, json_bytes
from services.memory_extraction import candidate_pages
from services.memory_policy import relevance
from services.memory_retrieval import select_candidates, should_skip_extraction

CASES = ROOT / "design" / "memory-retrieval-cases.json"
CITIES = ["成都", "西安", "南京", "苏州", "厦门", "青岛", "大理", "重庆", "长沙", "武汉", "昆明", "三亚", "哈尔滨", "桂林",
          "拉萨", "天津", "广州", "香港", "首尔", "曼谷"]
SPOTS = ["博物馆", "公园", "古镇", "海边", "夜市", "书店", "美术馆", "寺庙", "动物园", "游乐园"]
FOODS = ["火锅", "烧烤", "寿司", "饺子", "披萨", "汉堡", "麻辣烫", "螺蛳粉", "煎饼", "小龙虾", "蛋糕", "冰淇淋"]
ITEMS = ["耳机", "键盘", "相机", "背包", "球鞋", "台灯", "显示器", "手表", "雨伞", "保温杯"]
FILMS = ["星际穿越", "千与千寻", "盗梦空间", "寻梦环游记", "让子弹飞", "海上钢琴师", "流浪地球", "你的名字"]
FRIENDS = ["小王", "小李", "阿杰", "小美", "老张", "小陈"]
HOBBIES = ["拼乐高", "看纪录片", "听播客", "做手账", "拍照", "养多肉", "看漫画", "玩桌游"]


def distractors():
    texts = set()
    for city in CITIES:
        for spot in SPOTS:
            texts.add(f"用户去过{city}的{spot}")
        texts.add(f"用户在{city}住过酒店")
        texts.add(f"用户想去{city}看看")
    for city in CITIES:
        for food in FOODS:
            texts.add(f"用户在{city}吃过{food}")
    for food in FOODS:
        texts.add(f"用户喜欢吃{food}")
    for item in ITEMS:
        for month in range(1, 13):
            texts.add(f"用户{month}月买了新{item}")
    for film in FILMS:
        texts.add(f"用户看过电影《{film}》")
        for friend in FRIENDS:
            texts.add(f"用户和{friend}一起看过《{film}》")
    for friend in FRIENDS:
        for hobby in HOBBIES:
            texts.add(f"用户和{friend}聊过{hobby}")
    for hobby in HOBBIES:
        texts.add(f"用户周末喜欢{hobby}")
        for city in CITIES:
            texts.add(f"用户在{city}{hobby}")
    for friend in FRIENDS:
        for city in CITIES:
            texts.add(f"用户的朋友{friend}去过{city}")
        for food in FOODS:
            texts.add(f"用户请{friend}吃过{food}")
    for month in range(1, 13):
        for spot in SPOTS:
            texts.add(f"用户{month}月逛过{spot}")
    # Same-topic crowding: many past events sharing 居住/工作 vocabulary.
    for city in CITIES:
        for n in range(1, 11):
            texts.add(f"用户住过{city}第{n}家民宿")
        for n in range(1, 6):
            texts.add(f"用户第{n}次去{city}是为了工作出差")
    return sorted(texts)


def temporal_type(text):
    if "计划" in text:
        return "plan"
    if any(marker in text for marker in ("过", "买了", "走丢", "次去")):
        return "past_event"
    return "preference" if any(marker in text for marker in ("喜欢", "爱")) else "current_state"


def fact(text, seed, temporal=None):
    identity = hashlib.sha256(f"{seed}:{text}".encode()).hexdigest()[:32]
    return {"fact_id": identity, "revision": 1, "text": text, "subject": "user", "truth_status": "accepted",
            "temporal_type": temporal or temporal_type(text),
            "temporal_validity": {"from": None, "until": None, "expression": "", "timezone": None, "precision": "unknown"}}


def bank(corpus, size, seed):
    # A fact entry is either a text or {"text", "type"} with an explicit temporal_type.
    core = {key: fact(value, seed) if isinstance(value, str) else fact(value["text"], seed, value["type"])
            for key, value in corpus["facts"].items()}
    pool = distractors()
    random.Random(seed).shuffle(pool)
    extra = [fact(text, seed) for text in pool[: max(0, size - len(core))]]
    return core, list(core.values()) + extra


def baseline(query, facts):
    """Production non-full-scan path: lexical top-64 then 16KB fit."""
    selected = heapq.nsmallest(CANDIDATE_COUNT, facts, key=lambda ref: (-relevance(query, ref["text"]), ref["fact_id"]))
    result, size = [], 2
    for ref in selected:
        cost = json_bytes(ref) + 2
        if size + cost <= CANDIDATE_BYTES:
            result.append(ref)
            size += cost
    return result


def evaluate(corpus, size=1500, seed=7):
    core, facts = bank(corpus, size, seed)
    full_pages = len(candidate_pages(facts))
    rows, totals = [], {"baseline": [0, 0], "new": [0, 0]}
    for case in corpus["cases"]:
        required = {core[key]["fact_id"] for key in case["required"]}
        used = [core[key]["fact_id"] for key in case["used"]]
        picks = {"baseline": baseline(case["input"], facts),
                 "new": select_candidates(case["input"], facts, used_ids=used)}
        row = {"id": case["id"], "kind": case["kind"], "input": case["input"]}
        for name, chosen in picks.items():
            ids = {item["fact_id"] for item in chosen}
            hit = len(required & ids)
            if case["kind"] != "known_gap":
                totals[name][0] += hit
                totals[name][1] += len(required)
            order = [item["fact_id"] for item in chosen]
            row[name] = {"hit": hit, "required": len(required), "candidates": len(chosen),
                         "pages": len(candidate_pages(chosen)),
                         "worst_rank": max((order.index(i) + 1 for i in required & ids), default=None)}
        rows.append(row)
    skip = corpus["skip"]
    skip_errors = ([text for text in skip["should_skip"] if not should_skip_extraction(text)]
                   + [text for text in skip["must_extract"] if should_skip_extraction(text)]
                   + [text for text in skip["confirm_after_memory"] if should_skip_extraction(text, ["x"])])
    return {"facts": len(facts), "full_scan_pages": full_pages, "full_scan_calls": full_pages + 2,
            "recall": {name: {"hit": hit, "required": need, "rate": round(hit / need, 3) if need else 1.0}
                       for name, (hit, need) in totals.items()},
            "skip_errors": skip_errors, "cases": rows}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--facts", type=int, default=1500)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    report = evaluate(json.loads(CASES.read_text(encoding="utf-8")), args.facts, args.seed)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return report
    print(f"记忆条数 {report['facts']}，全量扫描 {report['full_scan_pages']} 页 / {report['full_scan_calls']} 次调用")
    for name, value in report["recall"].items():
        print(f"{name:8s} 召回 {value['hit']}/{value['required']} = {value['rate']:.0%}")
    print(f"跳过规则错误: {report['skip_errors'] or '无'}")
    for row in report["cases"]:
        b, n = row["baseline"], row["new"]
        flag = "" if n["hit"] == n["required"] else "  <-- 漏"
        print(f"{row['id']} {row['kind']:9s} {row['input']:16s} 旧 {b['hit']}/{b['required']}  "
              f"新 {n['hit']}/{n['required']} 候选{n['candidates']:2d}条{n['pages']}页 "
              f"最低排名{n['worst_rank'] or '-'}{flag}")
    return report


if __name__ == "__main__":
    main()
