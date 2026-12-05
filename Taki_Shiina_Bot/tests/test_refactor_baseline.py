"""Acceptance tests for Phase 0 deterministic refactor golden baselines.

Covers FR-R0-05, AC-P0-03, and Phase 1/2 compatibility invariants:
- Process topology baseline across ws_api, http_api, main, and unified_api;
- Byte-exact prompt snapshots across 6 chat & ReplyChecker scenarios;
- Frozen encrypted SQLite baseline compatibility (SHA-256, cursor pagination,
  inline image decryption, USER_FACT permission gates, completed interaction,
  and incremental append + pagination);
- LF line endings and privacy_check cleanliness for all baseline files.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import time

import pytest

import support.record_refactor_baseline as baseline


BASELINE_FILES: tuple[Path, ...] = (
    baseline.SCRIPT_PATH,
    Path(__file__).resolve(),
    baseline.TOPOLOGY_BASELINE_PATH,
    baseline.PROMPT_SNAPSHOTS_PATH,
    baseline.ENCRYPTED_STORE_B64_PATH,
    baseline.ENCRYPTED_STORE_SHA256_PATH,
    baseline.ENCRYPTED_STORE_META_PATH,
)


def _load_privacy_check_module():
    script = baseline.REPO_ROOT / "scripts" / "privacy_check.py"
    spec = importlib.util.spec_from_file_location("repo_privacy_check", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_baseline_files_exist_lf_only_and_privacy_clean():
    privacy_check = _load_privacy_check_module()
    for path in BASELINE_FILES:
        assert path.exists(), f"Missing baseline file: {path}"
        raw = path.read_bytes()
        assert b"\r" not in raw, f"CR byte found in {path}"
        rel_posix = path.relative_to(baseline.REPO_ROOT).as_posix()
        assert not privacy_check.private_path(rel_posix), f"private_path blocked: {rel_posix}"
        findings = privacy_check.content_findings(raw)
        assert findings == [], f"privacy_check findings in {rel_posix}: {findings}"


def test_process_topology_baseline_matches_fresh_recording():
    recorded_bytes = baseline.TOPOLOGY_BASELINE_PATH.read_bytes()
    recorded = json.loads(recorded_bytes.decode("utf-8"))
    fresh = baseline.collect_process_topology()
    fresh_bytes = baseline.format_canonical_json(fresh).encode("utf-8")

    assert fresh_bytes == recorded_bytes
    assert fresh == recorded

    assemblies = recorded["assemblies"]
    assert set(assemblies.keys()) == {"ws_api", "http_api", "main", "unified_api"}
    for name, info in assemblies.items():
        assert info["routes"], f"{name} routes must not be empty"
        assert all(route["path"] for route in info["routes"]), f"{name} contains empty route path"

    # ws_api: DurableWorker + PointsJobs, deliver_worker_enabled=True
    ws_rt = assemblies["ws_api"]["runtime_after_startup"]
    assert ws_rt["has_points_jobs_task"] is True
    assert ws_rt["background_task_names"] == ["durable-worker", "durable-worker", "points-jobs"]
    assert ws_rt["reliable_runtime"]["deliver_worker_enabled"] is True
    assert ws_rt["reliable_runtime"]["has_interaction_reconciler"] is True
    assert ws_rt["reliable_runtime"]["worker_count"] == 2
    assert all("deliver" in kinds for kinds in ws_rt["reliable_runtime"]["worker_handler_kinds"])
    assert any(r["path"] == "/ws/chat" and r["kind"] == "websocket" for r in assemblies["ws_api"]["routes"])

    # standalone http_api: deliver_worker_enabled=False, no PointsJobs
    http_rt = assemblies["http_api"]["runtime_after_startup"]
    assert http_rt["has_points_jobs_task"] is False
    assert "points-jobs" not in http_rt["background_task_names"]
    assert http_rt["background_task_names"] == ["durable-worker", "durable-worker"]
    assert http_rt["reliable_runtime"]["deliver_worker_enabled"] is False
    assert http_rt["reliable_runtime"]["has_interaction_reconciler"] is False
    assert http_rt["reliable_runtime"]["worker_count"] == 2
    assert all("deliver" not in kinds for kinds in http_rt["reliable_runtime"]["worker_handler_kinds"])
    assert any(r["path"] == "/api/v1/chat" and "POST" in r["methods"] for r in assemblies["http_api"]["routes"])

    # unified_api: single-process runtime with ws_api delivery + points-jobs + merged routes
    uni_rt = assemblies["unified_api"]["runtime_after_startup"]
    assert uni_rt["has_points_jobs_task"] is True
    assert uni_rt["background_task_names"] == ["durable-worker", "durable-worker", "points-jobs"]
    assert uni_rt["reliable_runtime"]["deliver_worker_enabled"] is True
    assert uni_rt["reliable_runtime"]["has_interaction_reconciler"] is True
    uni_paths = {r["path"] for r in assemblies["unified_api"]["routes"]}
    assert {"/ws/chat", "/api/v1/chat", "/api/v1/auth/login", "/api/v1/points/balance", "/api/v1/interaction/send"} <= uni_paths

    # main: lightweight auth/health app with no reliable runtime or background tasks
    main_rt = assemblies["main"]["runtime_after_startup"]
    assert main_rt["background_task_names"] == []
    assert main_rt["has_points_jobs_task"] is False
    assert main_rt["reliable_runtime"] is None
    main_paths = {r["path"] for r in assemblies["main"]["routes"]}
    assert {"/api/v1/health", "/api/v1/auth/login", "/api/v1/auth/refresh"} <= main_paths


def test_prompt_byte_snapshots_match_fresh_recording():
    import services.chat.public_policy as pp
    from services.chat.reply_check import GROUNDING_RULES, SUMMARY_CHECK_RULE

    recorded_bytes = baseline.PROMPT_SNAPSHOTS_PATH.read_bytes()
    recorded = json.loads(recorded_bytes.decode("utf-8"))
    fresh = baseline.record_prompt_snapshots()
    fresh_bytes = baseline.format_canonical_json(fresh).encode("utf-8")

    assert fresh_bytes == recorded_bytes
    assert fresh == recorded

    assert recorded["clock"] == baseline.FIXED_CLOCK
    assert recorded["public_policy_version"] == pp.PUBLIC_POLICY_VERSION
    assert recorded["public_policy_hash"] == pp.PUBLIC_POLICY_HASH
    assert recorded["persona_version"] == pp.PERSONA_VERSION
    assert recorded["persona_hash"] == pp.PERSONA_HASH
    assert recorded["reply_check_version"] == pp.REPLY_CHECK_VERSION

    scenarios = recorded["scenarios"]
    expected_ids = [
        "lightweight_single_turn",
        "controlled_with_history_memory_daily",
        "vision_single_image",
        "virtual_gift_interaction",
        "reply_checker_initial_grounding_summary",
        "reply_checker_repair_claim_without_source",
    ]
    assert [s["scenario_id"] for s in scenarios] == expected_ids

    by_id = {s["scenario_id"]: s for s in scenarios}
    for sid, entry in by_id.items():
        raw_utf8 = entry["messages_json"].encode("utf-8")
        assert len(raw_utf8) == entry["utf8_bytes"], f"{sid}: utf8_bytes mismatch"
        assert hashlib.sha256(raw_utf8).hexdigest() == entry["sha256"], f"{sid}: sha256 mismatch"
        parsed = json.loads(entry["messages_json"])
        assert isinstance(parsed, list) and parsed[0]["role"] == "system"
        assert isinstance(entry["input_allowance"], int) and entry["input_allowance"] >= 0

    assert by_id["lightweight_single_turn"]["use_llm_checker"] is False
    assert by_id["lightweight_single_turn"]["task"] == "chat"

    assert by_id["controlled_with_history_memory_daily"]["use_llm_checker"] is True
    assert by_id["controlled_with_history_memory_daily"]["input_allowance"] > 0
    assert "用户计划买耳机" in by_id["controlled_with_history_memory_daily"]["messages_json"]
    assert "立希下午在录音棚排练" in by_id["controlled_with_history_memory_daily"]["messages_json"]

    assert "一张蓝色纯色小方块的测试图片" in by_id["vision_single_image"]["messages_json"]
    assert "冰美式" in by_id["virtual_gift_interaction"]["messages_json"]
    assert "排练辛苦了" in by_id["virtual_gift_interaction"]["messages_json"]

    checker5_msgs = json.loads(by_id["reply_checker_initial_grounding_summary"]["messages_json"])
    assert by_id["reply_checker_initial_grounding_summary"]["task"] == "reply_check"
    assert GROUNDING_RULES in checker5_msgs[1]["content"]
    assert SUMMARY_CHECK_RULE in checker5_msgs[1]["content"]

    checker6_msgs = json.loads(by_id["reply_checker_repair_claim_without_source"]["messages_json"])
    assert by_id["reply_checker_repair_claim_without_source"]["task"] == "reply_check"
    assert "上次审核结构无效（claim_without_source）" in checker6_msgs[1]["content"]


def test_frozen_encrypted_store_fixture_read_paginate_image_facts_interaction_and_append(tmp_path):
    from services.contracts import ChatCommand
    from services.chat_store.domain_cipher import DomainCipher
    from services.chat_store.foundation_store import PermissionDenied
    from services.reliable_chat_store import ReliableChatStore

    # Frozen fixture refuses silent overwrite without --force.
    with pytest.raises(FileExistsError):
        baseline.init_encrypted_store_fixture(force=False)

    raw_sqlite, actual_sha, meta = baseline.decode_encrypted_store_fixture()
    assert meta["clock"] == baseline.FIXED_CLOCK
    assert meta["sqlite_sha256"] == actual_sha
    assert meta["total_message_count"] == 6

    db_path = tmp_path / "baseline_encrypted_store.sqlite3"
    db_path.write_bytes(raw_sqlite)
    owner = meta["owner"]

    # Verify compatibility under both fixed clock and live wall clock.
    for clock_fn in (lambda: baseline.FIXED_CLOCK, time.time):
        store = ReliableChatStore(str(db_path), DomainCipher(baseline.TEST_ENC_KEY), clock=clock_fn)

        # Page 1 from start matches frozen dataset generation.
        page1, pending1 = store.history_page(owner, [], cursor="start", limit=2)
        assert page1["datasetGeneration"] == meta["dataset_generation"]
        assert len(page1["items"]) == meta["page1_item_count"] == 2
        assert page1["hasMore"] is True
        assert pending1 == []

        # Frozen page1_next_cursor continues without HistoryCursorReset.
        page2, pending2 = store.history_page(owner, [], cursor=meta["page1_next_cursor"], limit=10)
        assert len(page2["items"]) == meta["page2_item_count"] == 4
        assert page2["hasMore"] is False
        assert pending2 == []

        # Decrypted inline original PNG matches recorded SHA-256.
        img_meta = meta["turns"]["image_turn"]
        img = store.read_image(owner, img_meta["request_id"], img_meta["image_index"])
        assert img is not None
        mime, img_bytes = img
        assert mime == "image/png"
        assert len(img_bytes) == img_meta["image_bytes"]
        assert hashlib.sha256(img_bytes).hexdigest() == img_meta["image_sha256"]

        # Two USER_FACT entries with distinct permission states.
        f_enabled = store.read_fact(owner, "fact-baseline-enabled", for_model=True)
        assert f_enabled["data"]["enabled"] is True
        assert f_enabled["data"]["model_permission"] == "allowed"
        assert f_enabled["data"]["text"] == "用户喜欢喝乌龙茶"

        f_disabled = store.read_fact(owner, "fact-baseline-disabled", for_model=False)
        assert f_disabled["data"]["enabled"] is False
        assert f_disabled["data"]["model_permission"] == "blocked"
        with pytest.raises(PermissionDenied):
            store.read_fact(owner, "fact-baseline-disabled", for_model=True)

        # Confirmed virtual gift interaction is completed.
        gift_req = store.request(owner, meta["turns"]["interaction_turn"]["request_id"])
        assert gift_req is not None
        assert gift_req["operation"]["status"] == "completed"

    # Append a new turn on the live-clock store and paginate forward from frozen page2_next_cursor.
    store = ReliableChatStore(str(db_path), DomainCipher(baseline.TEST_ENC_KEY), clock=time.time)
    store.accept(
        [
            ChatCommand(
                owner,
                "req-append-test-1",
                "msg-append-test-1",
                "dev-baseline",
                "验证历史库兼容追加消息",
                channel="ws",
            )
        ]
    )
    job = store.claim(kinds={"chat"})
    assert job is not None
    snap = store.begin_turn(job)
    store.prepare_memories(snap, "验证历史库兼容追加消息")
    res = store.commit_reply(
        job,
        snap,
        {
            "reply": "追加成功，翻页正常。",
            "model": "deepseek-v4-pro",
            "usage": {"promptTokens": 9, "completionTokens": 5, "totalTokens": 14},
        },
    )
    store.mark_dispatched(owner, res)
    store.mark_delivered(owner, res)

    page3, pending3 = store.history_page(owner, [], cursor=meta["page2_next_cursor"], limit=10)
    assert len(page3["items"]) == 2
    assert page3["hasMore"] is False
    assert pending3 == []
    assert [item["content"] for item in page3["items"]] == [
        "验证历史库兼容追加消息",
        "追加成功，翻页正常。",
    ]


def test_record_refactor_baseline_cli_verify_determinism():
    assert baseline.main(["--verify-determinism"]) == 0
    assert baseline.main(["--init-encrypted-store"]) == 1
