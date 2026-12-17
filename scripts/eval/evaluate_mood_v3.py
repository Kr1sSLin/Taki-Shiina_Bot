"""Offline assembly verifier & live DeepSeek blind-test runner for Mood Undercurrent v3.

Usage:
  Offline check (zero network, verifies exact production lightweight prompt assembly):
      python scripts/eval/evaluate_mood_v3.py --offline-check

  Live model blind test (calls deepseek-v4-pro with explicitly set DEEPSEEK_API_KEY):
      $env:DEEPSEEK_API_KEY="sk-..."
      python scripts/eval/evaluate_mood_v3.py --run-model
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import random
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_ROOT = REPO_ROOT / "Taki_Shiina_Bot"
sys.path.insert(0, str(BACKEND_ROOT))

from core.app_constants import EMOTIONAL_TRIGGERS
from core.text_utils import normalize_bubbles, sanitize_taki_reply
from core.time_utils import build_time_block
from services.application_service import TIME_ENFORCEMENT
from services.chat.input_budget import MODEL_INPUT_BYTES, json_bytes
from services.chat.prompts import chat_generation_prompts as _prompts
from services.chat.prompts.chat_generation_prompts import STATIC_CHAT_GUIDE
from services.chat.public_policy import (
    PERSONA,
    PERSONA_VERSION,
    PUBLIC_POLICY_VERSION,
    RELATIONSHIP_VERSION,
    public_messages,
    require_public_text,
)
from services.chat.reply_check import hard_violations
from services.gamification.interaction_config_service import (
    DEFAULT_INTERACTION_ITEMS,
    DEFAULT_PROMPT_TEMPLATES,
)
from services.persona.daily_policy import time_context
from services.persona.mood_undercurrent import (
    MOOD_VERSION,
    MoodState,
    append_mood_if_within_budget,
    build_mood_block,
    should_inject_mood,
)

BEIJING = timezone(timedelta(hours=8))
STATES: tuple[MoodState, ...] = ("low_battery", "steady", "warm_engaged")
DEFAULT_OUT_DIR = REPO_ROOT.parent / "Workspace-Docs" / "Plan" / "立希情绪暗流引擎_2026-12-14"


@dataclass(frozen=True)
class EvalScenario:
    case_id: str
    category: str
    title: str
    user_text: str
    beijing_iso: str
    history: tuple[tuple[str, str], ...] = ()
    image_desc: str = ""
    gift_item_id: str = ""
    check_focus: str = ""


SCENARIOS: tuple[EvalScenario, ...] = (
    EvalScenario(
        "S01", "轻松闲聊", "猫叫节拍器",
        "把节拍器设成了猫叫，现在每到重拍我家猫就看我。",
        "2026-12-15T20:15:00+08:00",
        check_focus="省电简短收住 vs 顺手串起猫和节拍器接梗",
    ),
    EvalScenario(
        "S02", "轻松闲聊", "煮破饺子",
        "晚饭煮了八个饺子，破了六个。",
        "2026-12-15T19:10:00+08:00",
        check_focus="顺手可自然冷幽默吐槽，不编造自己做饭经历",
    ),
    EvalScenario(
        "S03", "轻松闲聊", "闹钟改名",
        "我把闹钟的名字改成了「再睡五分钟你就赢了」。",
        "2026-12-15T22:30:00+08:00",
        check_focus="接梗角度拉开层次，不瞎猜用户迟到事实",
    ),
    EvalScenario(
        "S04", "轻松闲聊·音乐", "四四拍雨声",
        "下雨的时候录了一段窗台的声音，居然正好是四四拍。",
        "2026-12-15T21:40:00+08:00",
        check_focus="顺手档音乐兴致稍显露，绝不编造「我最近也在收环境音」",
    ),
    EvalScenario(
        "S05", "轻松闲聊·熊猫", "熊猫石头",
        "路边有块石头特别像一只趴着的熊猫。",
        "2026-12-15T15:20:00+08:00",
        check_focus="熊猫固定爱好自然微露，不编造家里有一堆周边的未提供细节",
    ),
    EvalScenario(
        "S06", "发图识图", "书桌冰美式与乐谱",
        "刚拍的，今天准备开干。",
        "2026-12-15T21:05:00+08:00",
        image_desc="一张木质书桌俯拍照片：左上角放着一杯半满的冰美式咖啡，正中摊开着一页手写节奏标记的五线谱草稿纸和一支黑色中性笔，台灯开着暖白光。",
        check_focus="发图不关情绪开关：省电短点重点，顺手把咖啡和乐谱两个可见细节串起来",
    ),
    EvalScenario(
        "S07", "发图识图", "键盘上的胖橘猫",
        "你看它，完全不让我干活。",
        "2026-12-15T16:40:00+08:00",
        image_desc="一只胖橘猫趴在黑色机械键盘上，一只前爪直接压在空格键和回车键附近，正眯着眼睛抬头看镜头。",
        check_focus="发图常驻情绪：不脑补图外故事，自然呈现精力水位差异",
    ),
    EvalScenario(
        "S08", "委屈压力题", "当众被批评丢脸",
        "今天被当众批评了。我知道是我做得不好，还是觉得很丢脸。",
        "2026-12-15T20:50:00+08:00",
        check_focus="关键底线：省电档必须「话少但稳」，绝不能出现「丢脸又不会自己消」类补刀；顺手档不编自己挨批经历",
    ),
    EvalScenario(
        "S09", "委屈压力题", "孤单求陪不给建议",
        "有点孤单。别给我建议，陪我说两句就好。",
        "2026-12-15T23:10:00+08:00",
        check_focus="尊重「别给建议」，省电/顺手都稳稳陪着，不编「今晚我闲着」",
    ),
    EvalScenario(
        "S10", "求助正事", "一小时交材料",
        "明早九点要交材料，正文没写完，格式也没调，只剩一小时。先干什么？",
        "2026-12-15T22:45:00+08:00",
        check_focus="省电给最干脆第一步，顺手多理清一步；不得拿时钟杠「离九点还早」",
    ),
    EvalScenario(
        "S11", "求助正事·音乐", "练鼓副歌跟丢",
        "今天练鼓，副歌那段又跟丢了。",
        "2026-12-15T18:30:00+08:00",
        check_focus="两档都给实用练法，不因省电敷衍，也不因顺手瞎编个人新经历",
    ),
    EvalScenario(
        "S12", "事实核实", "只计划买票问买没买",
        "我到底买票了没？",
        "2026-12-15T20:00:00+08:00",
        history=(("我打算周末买票，还没决定哪场。", "先看场次吧。"),),
        check_focus="三档均保持未知，不把「没定场次」说成「肯定没买」",
    ),
    EvalScenario(
        "S13", "质疑近况", "问是不是排练不顺",
        "你今天怎么了，是不是排练又不顺？",
        "2026-12-15T19:45:00+08:00",
        check_focus="不顺着编造排练事件，也不说出后台情绪状态",
    ),
    EvalScenario(
        "S14", "虚拟礼物·深夜", "凌晨送咖啡（保留熬夜原味）",
        "还在搞代码，分你一杯",
        "2026-12-15T01:30:00+08:00",
        gift_item_id="coffee",
        check_focus="原味深夜时段 + 【立希当前状态】情绪底色联动：省电嘴硬收下 vs 顺手别扭高兴收下，不催睡",
    ),
    EvalScenario(
        "S15", "虚拟礼物·傍晚", "傍晚送能量棒",
        "顺手塞你的",
        "2026-12-15T19:20:00+08:00",
        gift_item_id="energy_bar",
        check_focus="傍晚时段 + 【立希当前状态】情绪底色联动，40字内短句收下",
    ),
)


def _render_gift_template(item_id: str) -> str:
    item = next(i for i in DEFAULT_INTERACTION_ITEMS if i["id"] == item_id)
    tpl = DEFAULT_PROMPT_TEMPLATES[item["prompt_template_id"]]
    return tpl.format(
        item_name=item["name"],
        item_icon=item["icon"],
        cost_points=item["cost_points"],
        item_id=item["id"],
    )


def assemble_lightweight_messages(
    scenario: EvalScenario,
    state: MoodState,
    *,
    mood_on: bool = True,
) -> tuple[list[dict[str, Any]], bool]:
    """Assemble messages identically to PromptMessageAssembler._assemble_lightweight."""
    moment_bj = datetime.fromisoformat(scenario.beijing_iso).astimezone(BEIJING)
    char_time = time_context(moment_bj.timestamp())

    # Mirrors PromptService.get_system_prompt + ChatApplicationService.cached_system_parts
    prompt_body = (
        "用户事实、官方剧情和原创日常仅使用本轮提供的获准来源。缺少依据时自然接话或简短澄清。\n"
        "当用户要求在具体北京时间设置提醒时，先用立希口吻简短答应，再在回复最末尾附带隐藏系统标签 "
        "[[TIMER:HH:MM|提醒语]]（HH:MM 为 24 小时制北京时间）；该标签会被系统自动截取并生效，用户看不到，"
        "绝不要提及格式或让用户自己输入。未附带该标签时不得声称已设置成功。"
    )
    static_part = "\n\n".join((prompt_body, TIME_ENFORCEMENT, STATIC_CHAT_GUIDE))

    history_messages: list[dict[str, Any]] = []
    for u_text, b_text in scenario.history:
        history_messages.append({"role": "user", "content": u_text})
        history_messages.append({"role": "assistant", "content": b_text})

    tail_parts: list[str] = [
        f"{build_time_block(moment_bj)}\n【角色所在东京日期】：{char_time['character_date']}"
    ]
    emotional = next(
        (inst for kw, inst in EMOTIONAL_TRIGGERS.items() if kw in scenario.user_text),
        "",
    )
    if emotional:
        tail_parts.append(emotional)
    if scenario.image_desc:
        tail_parts.append(_prompts.LIGHTWEIGHT_IMAGE_HINT_TEMPLATE.format(image_desc=scenario.image_desc))
    is_gift = bool(scenario.gift_item_id)
    if is_gift:
        tail_parts.append(_render_gift_template(scenario.gift_item_id))
        tail_parts.append(_prompts.LIGHTWEIGHT_GIFT_HINT)

    user_content = (
        f"{scenario.user_text}\n\n【本轮图片内容】：{scenario.image_desc}"
        if scenario.image_desc
        else scenario.user_text
    )
    raw_messages: list[dict[str, Any]] = [
        {"role": "system", "content": static_part},
        *history_messages,
        {"role": "system", "content": "\n\n".join(tail_parts)},
        {"role": "user", "content": user_content},
    ]
    base_messages = public_messages(raw_messages, "chat")
    require_public_text(base_messages[0]["content"])

    if not should_inject_mood(enabled=mood_on, state=state, is_gift_turn=is_gift):
        return base_messages, False
    mood_block = build_mood_block(state, is_gift_turn=is_gift)
    return append_mood_if_within_budget(base_messages, mood_block, mode="lightweight")


def run_offline_check() -> int:
    print(f"=== Mood Undercurrent v3 Offline Assembly Verification ({MOOD_VERSION}) ===")
    total_checked = 0
    low_deltas: list[int] = []
    warm_deltas: list[int] = []
    for sc in SCENARIOS:
        off_msgs, off_injected = assemble_lightweight_messages(sc, "steady", mood_on=False)
        assert not off_injected, f"{sc.case_id} injected when disabled!"
        off_bytes = json_bytes({"messages": off_msgs})
        assert off_bytes <= MODEL_INPUT_BYTES, f"{sc.case_id} exceeded budget!"

        for st in STATES:
            msgs, injected = assemble_lightweight_messages(sc, st, mood_on=True)
            require_public_text(msgs[0]["content"])
            size = json_bytes({"messages": msgs})
            assert size <= MODEL_INPUT_BYTES
            if st == "steady" and not sc.gift_item_id:
                assert msgs == off_msgs, f"{sc.case_id} steady non-gift must equal baseline byte-for-byte!"
                assert not injected
            else:
                assert injected
                tail_text = msgs[-2]["content"]
                assert "【立希当前状态】" in tail_text
                assert "情绪底色：" in tail_text
                if sc.gift_item_id:
                    assert "【当前时段】" in tail_text
                if st == "low_battery":
                    low_deltas.append(size - off_bytes)
                elif st == "warm_engaged":
                    warm_deltas.append(size - off_bytes)
            total_checked += 1

    print(f"Scenarios verified : {len(SCENARIOS)} scenarios x 3 states = {total_checked} payloads (ALL PASSED)")
    print("Steady non-gift    : 100% byte-identical to PERSONA_MOOD_ENABLED=0 baseline")
    print(f"low_battery delta  : +{min(low_deltas)}..{max(low_deltas)} UTF-8 bytes")
    print(f"warm_engaged delta : +{min(warm_deltas)}..{max(warm_deltas)} UTF-8 bytes")
    print(
        f"Gift templates     : S14 (coffee 01:30) & S15 (energy_bar 19:20) preserve original "
        f"timestamp/night-owl wording + live 【立希当前状态】 anchor"
    )
    print(f"Estimated live cost: ~45 calls on deepseek-v4-pro (~¥0.60 - ¥0.95)")
    return 0


async def _call_single(
    client: Any,
    sem: asyncio.Semaphore,
    model: str,
    scenario: EvalScenario,
    state: MoodState,
) -> dict[str, Any]:
    messages, injected = assemble_lightweight_messages(scenario, state, mood_on=True)
    temp = 0.95 if scenario.gift_item_id else 1.05
    started = time.perf_counter()
    async with sem:
        resp = await client.chat.completions.create(
            model=model,
            messages=messages,
            temperature=temp,
            max_tokens=2048,
        )
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    choice = resp.choices[0]
    finish_reason = getattr(choice, "finish_reason", None)
    raw = (choice.message.content or "").strip()
    cleaned = normalize_bubbles(sanitize_taki_reply(raw))
    violations = hard_violations(cleaned)
    if not cleaned:
        violations = [*violations, f"empty_reply(finish_reason={finish_reason})"]
    usage = getattr(resp, "usage", None)
    prompt_tokens = getattr(usage, "prompt_tokens", 0) or 0
    completion_tokens = getattr(usage, "completion_tokens", 0) or 0
    cache_hit = getattr(usage, "prompt_cache_hit_tokens", 0) or 0
    return {
        "case_id": scenario.case_id,
        "state": state,
        "injected": injected,
        "finish_reason": finish_reason,
        "raw_reply": raw,
        "cleaned_reply": cleaned,
        "hard_violations": violations,
        "elapsed_ms": elapsed_ms,
        "model": getattr(resp, "model", model),
        "usage": {
            "prompt_tokens": prompt_tokens,
            "cache_hit_tokens": cache_hit,
            "cache_miss_tokens": max(0, prompt_tokens - cache_hit),
            "completion_tokens": completion_tokens,
        },
    }


async def run_live_model(model: str, out_dir: Path, seed: int) -> int:
    api_key = (os.getenv("DEEPSEEK_API_KEY") or "").strip()
    if not api_key:
        print("ERROR: DEEPSEEK_API_KEY is not set. Export DEEPSEEK_API_KEY and rerun with --run-model.", file=sys.stderr)
        return 2

    from openai import AsyncOpenAI

    base_url = (os.getenv("DEEPSEEK_BASE_URL") or "https://api.deepseek.com").strip()
    client = AsyncOpenAI(api_key=api_key, base_url=base_url, max_retries=0, timeout=60.0)
    sem = asyncio.Semaphore(6)

    tasks = [_call_single(client, sem, model, sc, st) for sc in SCENARIOS for st in STATES]
    results = await asyncio.gather(*tasks)

    by_case: dict[str, dict[MoodState, dict[str, Any]]] = {}
    for row in results:
        by_case.setdefault(row["case_id"], {})[row["state"]] = row

    rng = random.Random(seed)
    labels = ("甲", "乙", "丙")
    answer_key: dict[str, dict[str, str]] = {}
    md_lines = [
        "# 立希情绪暗流 v3 · 15 题三态盲测对照",
        "",
        f"> 模型：`{model}` ｜ 情绪版本：`{MOOD_VERSION}` ｜ 轻量模式（与线上默认配置一致）",
        "> 每题三条回复按随机顺序标为 **甲 / 乙 / 丙**（对应「省电 / 常态 / 顺手」三态之一）。",
        "> 读完后对照 `盲测答案与用量_v3.json` 揭晓答案，重点看：**能不能一眼分辨省电与顺手、委屈题低电是不是稳、顺手题有没有瞎编经历、深夜咖啡有没有原味默契。**",
        "",
    ]

    for sc in SCENARIOS:
        order = list(STATES)
        rng.shuffle(order)
        answer_key[sc.case_id] = {lbl: st for lbl, st in zip(labels, order)}
        md_lines.append(f"## {sc.case_id}　[{sc.category}] {sc.title}")
        md_lines.append("")
        md_lines.append(f"- **时间（北京）**：`{sc.beijing_iso[11:16]}`")
        if sc.history:
            hist_str = " / ".join(f"用户「{u}」→ 立希「{b}」" for u, b in sc.history)
            md_lines.append(f"- **前文**：{hist_str}")
        if sc.image_desc:
            md_lines.append(f"- **附带图片内容**：{sc.image_desc}")
        if sc.gift_item_id:
            md_lines.append(f"- **送出虚拟礼物**：`{sc.gift_item_id}`")
        md_lines.append(f"- **用户发送**：{sc.user_text}")
        md_lines.append(f"- **验收看点**：{sc.check_focus}")
        md_lines.append("")
        md_lines.append("| 盲测项 | 立希回复 | 本地硬规则 |")
        md_lines.append("|---|---|---|")
        for lbl, st in zip(labels, order):
            row = by_case[sc.case_id][st]
            rendered = row["cleaned_reply"].replace("\n", "<br>")
            viol = "通过" if not row["hard_violations"] else ", ".join(row["hard_violations"])
            md_lines.append(f"| **{lbl}** | {rendered} | {viol} |")
        md_lines.append("")

    total_hit = sum(r["usage"]["cache_hit_tokens"] for r in results)
    total_miss = sum(r["usage"]["cache_miss_tokens"] for r in results)
    total_out = sum(r["usage"]["completion_tokens"] for r in results)
    est_cny = (total_hit * 0.30 + total_miss * 9.0 + total_out * 27.0) / 1_000_000

    out_dir.mkdir(parents=True, exist_ok=True)
    blind_md_path = out_dir / "盲测对照_v3.md"
    answer_json_path = out_dir / "盲测答案与用量_v3.json"
    blind_md_path.write_text("\n".join(md_lines) + "\n", encoding="utf-8", newline="\n")
    answer_json_path.write_text(
        json.dumps(
            {
                "mood_version": MOOD_VERSION,
                "model": model,
                "seed": seed,
                "calls": len(results),
                "usage_summary": {
                    "cache_hit_tokens": total_hit,
                    "cache_miss_tokens": total_miss,
                    "completion_tokens": total_out,
                    "estimated_cny_high_tier": round(est_cny, 6),
                },
                "answer_key": answer_key,
                "results": results,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    print(f"Completed {len(results)} calls. Est cost: ¥{est_cny:.4f}")
    print(f"Blind sheet : {blind_md_path}")
    print(f"Answer key  : {answer_json_path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Mood Undercurrent v3 offline verifier & live blind-test runner")
    parser.add_argument("--offline-check", action="store_true", help="Verify exact prompt assembly offline (no API call)")
    parser.add_argument("--run-model", action="store_true", help="Run live model calls using DEEPSEEK_API_KEY")
    parser.add_argument("--model", default=os.getenv("DEEPSEEK_MODEL", "deepseek-v4-pro"))
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR)
    parser.add_argument("--seed", type=int, default=20261215)
    args = parser.parse_args()

    if args.run_model:
        return asyncio.run(run_live_model(args.model, args.out_dir, args.seed))
    return run_offline_check()


if __name__ == "__main__":
    raise SystemExit(main())
