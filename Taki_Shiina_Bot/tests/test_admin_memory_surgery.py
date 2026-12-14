"""Taki 记忆手术台后端服务、本机环回管理 API 与离线维护 CLI 完整测试。"""

from __future__ import annotations

import base64
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.v1 import deps
from api.v1.admin_memory import router as admin_memory_router
from api.v1.deps import AuthRuntime, configure_auth, register_reliable_runtime
from services.chat_store.domain_cipher import DomainCipher
from services.chat_store.file_lock import acquire_file_lock, release_file_lock
from services.contracts import ChatCommand, Domain
from services.memory import memory_admin_service, memory_policy
from services.reliable_chat_store import ReliableChatStore
from services.security.privacy import REMOVED_LOCATION

TEST_USER = "surgery-user"
TEST_TOKEN = "test-access-token"
ADMIN_TOKEN = "test-admin-token"
USER_HEADER = {"Authorization": f"Bearer {TEST_TOKEN}"}
ADMIN_HEADER = {**USER_HEADER, "X-Admin-Token": ADMIN_TOKEN}
SYNTHETIC_KEY = b"7" * 32
SYNTHETIC_KEY_B64 = base64.urlsafe_b64encode(SYNTHETIC_KEY).decode("ascii")
SURGEON_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "memory_surgeon.py"


class AdminMemorySurgeryTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._env_patch = patch.dict(
            os.environ,
            {
                "ADMIN_API_TOKEN": ADMIN_TOKEN,
                "MEMORY_COLLECTION_ENABLED": "1",
                "MEMORY_REINFORCEMENT_ENABLED": "1",
            },
        )
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)

        self._tmp = tempfile.TemporaryDirectory(prefix="tks-mem-surgery-")
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        self.db_path = self.data_dir / "foundation.sqlite3"
        self.now = 1_700_000_000.0
        self.seq = 0
        self.cipher = DomainCipher(SYNTHETIC_KEY, "primary-v1")
        self.store = ReliableChatStore(str(self.db_path), self.cipher, clock=lambda: self.now)

        prev_auth = deps._runtime
        prev_reliable = deps._reliable_runtime
        self.addCleanup(lambda: configure_auth(prev_auth) if prev_auth is not None else setattr(deps, "_runtime", None))
        self.addCleanup(lambda: register_reliable_runtime(prev_reliable))

        configure_auth(
            AuthRuntime(
                jwt_secret="",
                legacy_token_map=None,
                fallback_tokens=[TEST_TOKEN],
                default_user_id=TEST_USER,
            )
        )
        register_reliable_runtime(SimpleNamespace(store=self.store))

        self.app = FastAPI()
        self.app.include_router(admin_memory_router, prefix="/api/v1")
        self.client = TestClient(self.app)

    def _iso(self, offset_seconds: float) -> str:
        return datetime.fromtimestamp(self.now + offset_seconds, timezone.utc).isoformat()

    def _next_command(self, text: str, owner: str = TEST_USER) -> ChatCommand:
        self.seq += 1
        return ChatCommand(owner, f"req-{self.seq}", f"cli-{self.seq}", "dev-1", text)

    def _extract_fact(
        self,
        source_text: str,
        fact_text: str,
        *,
        temporal_type: str = "preference",
        temporal_validity: dict | None = None,
        owner: str = TEST_USER,
    ) -> list[str]:
        self.now += 1.0
        self.store.accept([self._next_command(source_text, owner=owner)])
        job = self.store.claim(kinds={"extract"})
        self.assertIsNotNone(job)
        evidence_item: dict = {
            "text": fact_text,
            "evidence": source_text,
            "subject": "user",
            "assertion": "explicit",
            "temporal_type": temporal_type,
        }
        if temporal_validity is not None:
            evidence_item["temporal_validity"] = temporal_validity
        return self.store.commit_extraction(job, [evidence_item])

    def _implant_via_api(self, **overrides) -> dict:
        body = {
            "domain": "user_fact",
            "subject": "user",
            "text": "用户喜欢手冲咖啡",
            "weight": 7,
            "stage": "formal",
            "truthStatus": "accepted",
            "temporalType": "preference",
            "temporalValidity": {
                "from": None,
                "until": None,
                "expression": "",
                "timezone": "Asia/Shanghai",
                "precision": "unknown",
            },
            "identityAliases": ["手冲咖啡"],
            "enabled": True,
            "operationId": f"op-implant-{self.seq + 1}",
        }
        self.seq += 1
        body.update(overrides)
        resp = self.client.post("/api/v1/admin/memory/facts", headers=ADMIN_HEADER, json=body)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers.get("cache-control"), "no-store")
        payload = resp.json()
        self.assertEqual(payload["code"], 0)
        return payload["data"]

    # ---------- 1 & 2. 本机环回、反代头与管理员令牌门禁 ----------
    def test_non_loopback_and_proxy_headers_rejected_with_403(self) -> None:
        remote_client = TestClient(self.app, client=("203.0.113.9", 50000))
        remote_resp = remote_client.get("/api/v1/admin/memory/facts", headers=ADMIN_HEADER)
        self.assertEqual(remote_resp.status_code, 403)
        self.assertEqual(remote_resp.json()["detail"]["code"], 40301)

        for header_name, header_val in (
            ("X-Forwarded-For", "127.0.0.1"),
            ("X-Real-IP", "127.0.0.1"),
            ("Forwarded", "for=127.0.0.1"),
        ):
            resp = self.client.get(
                "/api/v1/admin/memory/facts",
                headers={**ADMIN_HEADER, header_name: header_val},
            )
            self.assertEqual(resp.status_code, 403, header_name)
            self.assertEqual(resp.json()["detail"]["code"], 40301, header_name)

    def test_missing_or_wrong_admin_token_rejected_with_403(self) -> None:
        missing_admin = self.client.get("/api/v1/admin/memory/facts", headers=USER_HEADER)
        self.assertEqual(missing_admin.status_code, 403)
        self.assertEqual(missing_admin.json()["detail"]["code"], 40301)

        wrong_admin = self.client.get(
            "/api/v1/admin/memory/facts",
            headers={**USER_HEADER, "X-Admin-Token": "wrong-token"},
        )
        self.assertEqual(wrong_admin.status_code, 403)
        self.assertEqual(wrong_admin.json()["detail"]["code"], 40301)

        missing_bearer = self.client.get(
            "/api/v1/admin/memory/facts",
            headers={"X-Admin-Token": ADMIN_TOKEN},
        )
        self.assertEqual(missing_bearer.status_code, 401)
        self.assertEqual(missing_bearer.json()["detail"]["code"], 40101)

    # ---------- 3. 经纬度脱敏与无界瞬时/计划拦截 ----------
    def test_implant_scrubs_coordinates_and_rejects_unbounded_plan(self) -> None:
        created = self._implant_via_api(
            text="用户周末常去 39.9042, 116.4074 附近的独立咖啡馆",
            identityAliases=["39.9042, 116.4074 咖啡馆"],
            operationId="op-scrub-1",
        )
        self.assertIn(REMOVED_LOCATION, created["text"])
        self.assertNotIn("39.9042", created["text"])
        self.assertNotIn("116.4074", created["text"])
        self.assertTrue(created["eligibility"]["eligible"])
        self.assertEqual(created["eligibility"]["code"], "ELIGIBLE")

        detail = self.client.get(
            f"/api/v1/admin/memory/facts/{created['factId']}",
            headers=ADMIN_HEADER,
        ).json()["data"]
        self.assertEqual(len(detail["evidence"]), 1)
        self.assertEqual(detail["evidence"][0]["operation"], "implant")
        self.assertNotIn("39.9042", detail["evidence"][0]["fragment"])

        # 无界 plan（缺 until，即使 precision="ongoing" 也必须拒收）
        unbounded_plan = self.client.post(
            "/api/v1/admin/memory/facts",
            headers=ADMIN_HEADER,
            json={
                "domain": "user_fact",
                "subject": "user",
                "text": "用户计划去京都旅行",
                "weight": 7,
                "stage": "formal",
                "truthStatus": "accepted",
                "temporalType": "plan",
                "temporalValidity": {"from": None, "until": None, "precision": "ongoing"},
                "identityAliases": [],
                "enabled": True,
                "operationId": "op-plan-unbounded",
            },
        )
        self.assertEqual(unbounded_plan.status_code, 400)
        self.assertEqual(unbounded_plan.json()["code"], 40001)

        # 无界 current_state 且非 ongoing -> 400
        unbounded_state = self.client.post(
            "/api/v1/admin/memory/facts",
            headers=ADMIN_HEADER,
            json={
                "domain": "user_fact",
                "subject": "user",
                "text": "用户正在图书馆",
                "weight": 7,
                "stage": "formal",
                "truthStatus": "accepted",
                "temporalType": "current_state",
                "temporalValidity": {"from": None, "until": None, "precision": "unknown"},
                "identityAliases": [],
                "enabled": True,
                "operationId": "op-state-unbounded",
            },
        )
        self.assertEqual(unbounded_state.status_code, 400)
        self.assertEqual(unbounded_state.json()["code"], 40001)

        # ongoing current_state 合法
        ongoing_state = self._implant_via_api(
            text="用户目前居住在上海",
            temporalType="current_state",
            temporalValidity={"from": None, "until": None, "precision": "ongoing"},
            operationId="op-state-ongoing",
        )
        self.assertTrue(ongoing_state["eligibility"]["eligible"])

        # until <= from -> 400
        bad_range = self.client.post(
            "/api/v1/admin/memory/facts",
            headers=ADMIN_HEADER,
            json={
                "domain": "user_fact",
                "subject": "user",
                "text": "用户计划周五看演出",
                "weight": 7,
                "stage": "formal",
                "truthStatus": "accepted",
                "temporalType": "plan",
                "temporalValidity": {"from": self._iso(7200), "until": self._iso(3600), "precision": "hour"},
                "identityAliases": [],
                "enabled": True,
                "operationId": "op-plan-badrange",
            },
        )
        self.assertEqual(bad_range.status_code, 400)
        self.assertEqual(bad_range.json()["code"], 40001)

    # ---------- 4. 外科编辑权限隔离铁律 ----------
    def test_surgical_update_preserves_blocked_permission(self) -> None:
        created = self._implant_via_api(text="用户喜欢拿铁", weight=7, operationId="op-blk-1")
        fact_id = created["factId"]

        perm_resp = self.client.patch(
            f"/api/v1/admin/memory/facts/{fact_id}/permission",
            headers=ADMIN_HEADER,
            json={"enabled": False, "expectedRevision": 1, "operationId": "op-perm-block"},
        )
        self.assertEqual(perm_resp.status_code, 200)
        self.assertEqual(perm_resp.json()["data"]["revision"], 2)
        self.assertEqual(perm_resp.json()["data"]["modelPermission"], "blocked")

        edit_resp = self.client.put(
            f"/api/v1/admin/memory/facts/{fact_id}",
            headers=ADMIN_HEADER,
            json={
                "text": "用户非常喜欢燕麦拿铁",
                "weight": 10,
                "stage": "formal",
                "truthStatus": "accepted",
                "temporalType": "preference",
                "temporalValidity": {"from": None, "until": None, "expression": "", "precision": "unknown"},
                "identityAliases": ["燕麦拿铁"],
                "expectedRevision": 2,
                "operationId": "op-edit-blocked",
            },
        )
        self.assertEqual(edit_resp.status_code, 200)
        updated = edit_resp.json()["data"]
        self.assertEqual(updated["revision"], 3)
        self.assertEqual(updated["text"], "用户非常喜欢燕麦拿铁")
        self.assertEqual(updated["weight"], 10)
        self.assertFalse(updated["enabled"])
        self.assertEqual(updated["modelPermission"], "blocked")
        self.assertEqual(updated["permissionVersion"], 2)
        self.assertFalse(updated["eligibility"]["eligible"])
        self.assertEqual(updated["eligibility"]["code"], "BLOCKED")
        self.assertEqual(self.store.select_memories(TEST_USER, "拿铁"), [])

        # 直接服务调用试图夹带 enabled=True 也必须被忽略并保持 blocked
        direct = memory_admin_service.update_fact_surgical(
            self.store,
            TEST_USER,
            fact_id,
            {
                "text": "用户偶尔喝抹茶拿铁",
                "weight": 9,
                "stage": "formal",
                "truthStatus": "accepted",
                "temporalType": "preference",
                "temporalValidity": {"from": None, "until": None, "expression": "", "precision": "unknown"},
                "identityAliases": ["抹茶拿铁"],
                "enabled": True,
                "modelPermission": "allowed",
                "expectedRevision": 3,
                "operationId": "op-edit-sneak",
            },
        )
        self.assertFalse(direct["enabled"])
        self.assertEqual(direct["modelPermission"], "blocked")
        self.assertEqual(direct["permissionVersion"], 2)

    # ---------- 5. 乐观锁冲突 (409 / 40901) 与 404 ----------
    def test_stale_expected_revision_returns_409_and_missing_returns_404(self) -> None:
        created = self._implant_via_api(text="用户喜欢摇滚乐", operationId="op-ver-1")
        fact_id = created["factId"]
        self.client.put(
            f"/api/v1/admin/memory/facts/{fact_id}",
            headers=ADMIN_HEADER,
            json={
                "text": "用户喜欢后摇与数学摇滚",
                "weight": 8,
                "stage": "formal",
                "truthStatus": "accepted",
                "temporalType": "preference",
                "temporalValidity": {},
                "identityAliases": [],
                "expectedRevision": 1,
                "operationId": "op-ver-2",
            },
        )

        stale_put = self.client.put(
            f"/api/v1/admin/memory/facts/{fact_id}",
            headers=ADMIN_HEADER,
            json={
                "text": "旧版本并发写入",
                "weight": 8,
                "stage": "formal",
                "truthStatus": "accepted",
                "temporalType": "preference",
                "temporalValidity": {},
                "identityAliases": [],
                "expectedRevision": 1,
                "operationId": "op-ver-stale",
            },
        )
        self.assertEqual(stale_put.status_code, 409)
        self.assertEqual(stale_put.json()["code"], 40901)

        stale_perm = self.client.patch(
            f"/api/v1/admin/memory/facts/{fact_id}/permission",
            headers=ADMIN_HEADER,
            json={"enabled": False, "expectedRevision": 1},
        )
        self.assertEqual(stale_perm.status_code, 409)
        self.assertEqual(stale_perm.json()["code"], 40901)

        stale_rollback = self.client.post(
            f"/api/v1/admin/memory/facts/{fact_id}/rollback",
            headers=ADMIN_HEADER,
            json={"targetRevision": 1, "expectedRevision": 1, "operationId": "op-rb-stale"},
        )
        self.assertEqual(stale_rollback.status_code, 409)
        self.assertEqual(stale_rollback.json()["code"], 40901)

        stale_retract = self.client.post(
            f"/api/v1/admin/memory/facts/{fact_id}/retract",
            headers=ADMIN_HEADER,
            json={"expectedRevision": 1, "operationId": "op-rt-stale"},
        )
        self.assertEqual(stale_retract.status_code, 409)
        self.assertEqual(stale_retract.json()["code"], 40901)

        stale_purge = self.client.delete(
            f"/api/v1/admin/memory/facts/{fact_id}?expectedRevision=1&confirmSuffix={fact_id[-4:]}",
            headers=ADMIN_HEADER,
        )
        self.assertEqual(stale_purge.status_code, 409)
        self.assertEqual(stale_purge.json()["code"], 40901)

        missing_detail = self.client.get("/api/v1/admin/memory/facts/nonexistent-id", headers=ADMIN_HEADER)
        self.assertEqual(missing_detail.status_code, 404)
        self.assertEqual(missing_detail.json()["code"], 40401)

        missing_perm = self.client.patch(
            "/api/v1/admin/memory/facts/nonexistent-id/permission",
            headers=ADMIN_HEADER,
            json={"enabled": False, "expectedRevision": 1},
        )
        self.assertEqual(missing_perm.status_code, 404)
        self.assertEqual(missing_perm.json()["code"], 40401)

    # ---------- 6. 版本回滚生成新 revision 且保留当前权限头 ----------
    def test_rollback_creates_new_revision_and_preserves_current_permission_head(self) -> None:
        created = self._implant_via_api(
            text="用户喜欢原声吉他",
            weight=7,
            identityAliases=["原声吉他"],
            operationId="op-rb-1",
        )
        fact_id = created["factId"]

        self.client.put(
            f"/api/v1/admin/memory/facts/{fact_id}",
            headers=ADMIN_HEADER,
            json={
                "text": "用户改练贝斯",
                "weight": 9,
                "stage": "formal",
                "truthStatus": "accepted",
                "temporalType": "preference",
                "temporalValidity": {},
                "identityAliases": ["贝斯"],
                "expectedRevision": 1,
                "operationId": "op-rb-2",
            },
        )
        self.client.patch(
            f"/api/v1/admin/memory/facts/{fact_id}/permission",
            headers=ADMIN_HEADER,
            json={"enabled": False, "expectedRevision": 2, "operationId": "op-rb-block"},
        )

        rb_resp = self.client.post(
            f"/api/v1/admin/memory/facts/{fact_id}/rollback",
            headers=ADMIN_HEADER,
            json={"targetRevision": 1, "expectedRevision": 3, "operationId": "op-rb-exec"},
        )
        self.assertEqual(rb_resp.status_code, 200)
        restored = rb_resp.json()["data"]
        self.assertEqual(restored["revision"], 4)
        self.assertEqual(restored["text"], "用户喜欢原声吉他")
        self.assertEqual(restored["weight"], 7)
        self.assertEqual(restored["identityAliases"], ["原声吉他"])
        self.assertEqual(restored["revisionStatus"], "active")
        # 严格保留 rev 3 的 blocked 权限头！
        self.assertFalse(restored["enabled"])
        self.assertEqual(restored["modelPermission"], "blocked")
        self.assertEqual(restored["permissionVersion"], 2)

        detail = self.client.get(f"/api/v1/admin/memory/facts/{fact_id}", headers=ADMIN_HEADER).json()["data"]
        self.assertEqual([r["revision"] for r in detail["revisions"]], [1, 2, 3, 4])
        self.assertEqual(detail["revisions"][-1]["revisionStatus"], "active")
        self.assertEqual(detail["revisions"][0]["revisionStatus"], "superseded")
        self.assertIn("rollback:1", [ev["operation"] for ev in detail["evidence"]])

        missing_rev = self.client.post(
            f"/api/v1/admin/memory/facts/{fact_id}/rollback",
            headers=ADMIN_HEADER,
            json={"targetRevision": 99, "expectedRevision": 4, "operationId": "op-rb-missing"},
        )
        self.assertEqual(missing_rev.status_code, 404)
        self.assertEqual(missing_rev.json()["code"], 40401)

    # ---------- 7. 软撤回保留墓碑防止相同文本提取幽灵复活 ----------
    def test_retract_preserves_alias_tombstone_and_blocks_ghost_resurrection(self) -> None:
        # 场景 A：通过聊天提取生成的记忆 -> 软撤回 -> 同文本再次提取
        extracted_ids = self._extract_fact("我喜欢爵士鼓", "用户喜欢爵士鼓")
        self.assertEqual(len(extracted_ids), 1)
        extracted_id = extracted_ids[0]

        retract_resp = self.client.post(
            f"/api/v1/admin/memory/facts/{extracted_id}/retract",
            headers=ADMIN_HEADER,
            json={"expectedRevision": 1, "operationId": "op-retract-1"},
        )
        self.assertEqual(retract_resp.status_code, 200)
        retracted = retract_resp.json()["data"]
        self.assertEqual(retracted["revision"], 2)
        self.assertEqual(retracted["revisionStatus"], "retracted")
        self.assertEqual(retracted["truthStatus"], "rejected")
        self.assertFalse(retracted["enabled"])
        self.assertEqual(retracted["modelPermission"], "blocked")
        self.assertEqual(retracted["permissionVersion"], 2)
        self.assertEqual(retracted["eligibility"]["code"], "RETRACTED")

        # 确认 memory_aliases 墓碑保留
        owner_key = self.cipher.index("owner", TEST_USER)
        with closing(sqlite3.connect(self.db_path)) as conn:
            alias_count = conn.execute(
                "SELECT COUNT(*) FROM memory_aliases WHERE owner=? AND fact_id=?",
                (owner_key, extracted_id),
            ).fetchone()[0]
        self.assertGreaterEqual(alias_count, 1)

        # 用完全相同的文本再走一次提取管道 -> 绝不能幽灵复活！
        retry_ids = self._extract_fact("我喜欢爵士鼓", "用户喜欢爵士鼓")
        self.assertEqual(retry_ids, [])
        self.assertEqual(self.store.select_memories(TEST_USER, "爵士鼓"), [])
        listed = self.client.get("/api/v1/admin/memory/facts", headers=ADMIN_HEADER).json()["data"]["items"]
        self.assertEqual([item["factId"] for item in listed], [extracted_id])
        self.assertEqual(listed[0]["revisionStatus"], "retracted")

        # 场景 B：通过手术台直接植入的记忆 -> 软撤回 -> 同文本提取也不得复活
        implanted = self._implant_via_api(text="用户讨厌香菜", operationId="op-imp-retract")
        implanted_id = implanted["factId"]
        r2 = self.client.post(
            f"/api/v1/admin/memory/facts/{implanted_id}/retract",
            headers=ADMIN_HEADER,
            json={"expectedRevision": 1, "operationId": "op-retract-2"},
        )
        self.assertEqual(r2.status_code, 200)
        retry_implanted = self._extract_fact("我讨厌香菜", "用户讨厌香菜")
        self.assertEqual(retry_implanted, [])
        self.assertEqual(self.store.select_memories(TEST_USER, "香菜"), [])

    # ---------- 8. 物理抹除校验 4 位后缀与 7 张表零残留 ----------
    def test_purge_validates_suffix_and_clears_all_seven_tables(self) -> None:
        # 构造一条覆盖全部 7 张表的记忆
        ids = self._extract_fact("我喜欢拉面", "用户喜欢拉面")
        fact_id = ids[0]
        # 触发 memory_correction_requests (rev -> 2)
        rev2 = self.store.correct_fact(
            TEST_USER,
            fact_id,
            content="用户喜欢豚骨拉面",
            expected_revision=1,
            operation_id="op-corr-purge",
        )
        self.assertEqual(rev2, 2)
        # 触发 memory_permission_requests (rev -> 3)
        perm_resp = self.client.patch(
            f"/api/v1/admin/memory/facts/{fact_id}/permission",
            headers=ADMIN_HEADER,
            json={"enabled": False, "expectedRevision": 2, "operationId": "op-perm-purge"},
        )
        self.assertEqual(perm_resp.status_code, 200)
        self.assertEqual(perm_resp.json()["data"]["revision"], 3)

        owner_key = self.cipher.index("owner", TEST_USER)
        tables = (
            ("facts", "id"),
            ("memory_revisions", "fact_id"),
            ("memory_evidence", "fact_id"),
            ("memory_aliases", "fact_id"),
            ("memory_ledger", "fact_id"),
            ("memory_permission_requests", "fact_id"),
            ("memory_correction_requests", "fact_id"),
        )
        with closing(sqlite3.connect(self.db_path)) as conn:
            for table, col in tables:
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE owner=? AND {col}=?",
                    (owner_key, fact_id),
                ).fetchone()[0]
                self.assertGreaterEqual(count, 1, f"{table} should have rows before purge")

        # 后缀过短或错误 -> 400
        short_suffix = self.client.delete(
            f"/api/v1/admin/memory/facts/{fact_id}?expectedRevision=3&confirmSuffix={fact_id[-3:]}",
            headers=ADMIN_HEADER,
        )
        self.assertEqual(short_suffix.status_code, 400)
        self.assertEqual(short_suffix.json()["code"], 40001)

        wrong_suffix = self.client.delete(
            f"/api/v1/admin/memory/facts/{fact_id}?expectedRevision=3&confirmSuffix=zzzz",
            headers=ADMIN_HEADER,
        )
        self.assertEqual(wrong_suffix.status_code, 400)
        self.assertEqual(wrong_suffix.json()["code"], 40001)

        # 正确 4 位后缀（大写验证大小写不敏感）-> 200 且 7 表清零
        purge_resp = self.client.delete(
            f"/api/v1/admin/memory/facts/{fact_id}?expectedRevision=3&confirmSuffix={fact_id[-4:].upper()}",
            headers=ADMIN_HEADER,
        )
        self.assertEqual(purge_resp.status_code, 200)
        self.assertEqual(purge_resp.json()["data"], {"purged": True, "factId": fact_id})

        with closing(sqlite3.connect(self.db_path)) as conn:
            for table, col in tables:
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE owner=? AND {col}=?",
                    (owner_key, fact_id),
                ).fetchone()[0]
                self.assertEqual(count, 0, f"{table} must have zero rows after purge")

    # ---------- 9. memory_pending 隔离队列列表与三类裁决 ----------
    def test_pending_quarantine_list_and_resolve_actions(self) -> None:
        # 先存在一条 blocked 记忆，使后续陌生身份提取进入 memory_pending
        blocked = self._implant_via_api(text="用户不喝可乐", enabled=False, operationId="op-q-seed")
        self.assertFalse(blocked["enabled"])

        for statement, fact_text in (
            ("我喜欢宇治抹茶", "用户喜欢宇治抹茶"),
            ("我偶尔吃辣条", "用户偶尔吃辣条"),
            ("我不想再聊加班", "用户不想再聊加班"),
        ):
            ids = self._extract_fact(statement, fact_text)
            self.assertEqual(ids, [])

        pending_resp = self.client.get("/api/v1/admin/memory/pending", headers=ADMIN_HEADER)
        self.assertEqual(pending_resp.status_code, 200)
        pending_items = pending_resp.json()["data"]["items"]
        self.assertEqual(len(pending_items), 3)
        by_text = {item["text"]: item for item in pending_items}
        self.assertIn("我喜欢宇治抹茶", by_text)
        self.assertIn("我偶尔吃辣条", by_text)
        self.assertIn("我不想再聊加班", by_text)
        self.assertTrue(all(item["reason"] == "permission_identity_unresolved" for item in pending_items))

        # 1) approve -> 转正入库 facts
        approve_target = by_text["我喜欢宇治抹茶"]
        approve_resp = self.client.post(
            "/api/v1/admin/memory/pending/resolve",
            headers=ADMIN_HEADER,
            json={
                "sourceId": approve_target["sourceId"],
                "identity": approve_target["identity"],
                "action": "approve",
                "weight": 8,
                "stage": "formal",
                "temporalType": "preference",
                "temporalValidity": {},
                "operationId": "op-q-approve",
            },
        )
        self.assertEqual(approve_resp.status_code, 200)
        approve_data = approve_resp.json()["data"]
        self.assertEqual(approve_data["action"], "approve")
        self.assertIsNotNone(approve_data["fact"])
        self.assertTrue(approve_data["fact"]["enabled"])
        self.assertEqual(approve_data["fact"]["weight"], 8)
        self.assertTrue(approve_data["fact"]["eligibility"]["eligible"])

        # 2) drop -> 直接丢弃
        drop_target = by_text["我偶尔吃辣条"]
        drop_resp = self.client.post(
            "/api/v1/admin/memory/pending/resolve",
            headers=ADMIN_HEADER,
            json={
                "sourceId": drop_target["sourceId"],
                "identity": drop_target["identity"],
                "action": "drop",
                "operationId": "op-q-drop",
            },
        )
        self.assertEqual(drop_resp.status_code, 200)
        self.assertEqual(drop_resp.json()["data"], {"action": "drop", "fact": None})

        # 3) block_alias -> 写入 retracted + blocked 墓碑
        block_target = by_text["我不想再聊加班"]
        block_resp = self.client.post(
            "/api/v1/admin/memory/pending/resolve",
            headers=ADMIN_HEADER,
            json={
                "sourceId": block_target["sourceId"],
                "identity": block_target["identity"],
                "action": "block_alias",
                "operationId": "op-q-block",
            },
        )
        self.assertEqual(block_resp.status_code, 200)
        block_data = block_resp.json()["data"]
        self.assertEqual(block_data["action"], "block_alias")
        self.assertEqual(block_data["fact"]["revisionStatus"], "retracted")
        self.assertEqual(block_data["fact"]["modelPermission"], "blocked")
        self.assertFalse(block_data["fact"]["enabled"])

        # 队列现已清空；重复裁决返回 404
        after_pending = self.client.get("/api/v1/admin/memory/pending", headers=ADMIN_HEADER).json()["data"]["items"]
        self.assertEqual(after_pending, [])
        dup_resolve = self.client.post(
            "/api/v1/admin/memory/pending/resolve",
            headers=ADMIN_HEADER,
            json={
                "sourceId": drop_target["sourceId"],
                "identity": drop_target["identity"],
                "action": "drop",
                "operationId": "op-q-dup",
            },
        )
        self.assertEqual(dup_resolve.status_code, 404)
        self.assertEqual(dup_resolve.json()["code"], 40401)

    # ---------- 10. 诊断码对齐与筛选排序 ----------
    def test_eligibility_diagnosis_codes_and_filters(self) -> None:
        # ELIGIBLE
        f_ok = self._implant_via_api(text="用户喜欢绘画", weight=8, identityAliases=["画画偏好"], operationId="op-d-1")
        # CANDIDATE
        f_cand = self._implant_via_api(text="用户可能在学日语", weight=6, stage="candidate", operationId="op-d-2")
        # LOW_WGT
        f_low = self._implant_via_api(text="用户提过一次桌游", weight=4, stage="formal", operationId="op-d-3")
        # UNACCEPTED
        f_unacc = self._implant_via_api(text="用户可能养猫", weight=7, truthStatus="disputed", operationId="op-d-4")
        # NOT_YET
        f_future = self._implant_via_api(
            text="用户下周计划去海边",
            weight=7,
            temporalType="plan",
            temporalValidity={"from": self._iso(3600), "until": self._iso(7200), "precision": "day"},
            operationId="op-d-5",
        )
        # EXPIRED
        f_exp = self._implant_via_api(
            text="用户昨天计划买演出票",
            weight=7,
            temporalType="plan",
            temporalValidity={"from": self._iso(-7200), "until": self._iso(-3600), "precision": "day"},
            operationId="op-d-6",
        )
        # BLOCKED
        f_blk = self._implant_via_api(text="用户过敏花生", weight=9, enabled=False, operationId="op-d-7")
        # LORE_UNVERIFIED
        f_lore = self._implant_via_api(
            domain="official_lore",
            subject="taki",
            text="椎名立希在 RiNG 咖啡馆打工",
            weight=10,
            operationId="op-d-8",
        )
        # UNBOUNDED (直接构造历史脏数据验证诊断码)
        owner_key = self.cipher.index("owner", TEST_USER)
        with self.store._transaction() as conn:
            self.store._write_fact(
                conn,
                owner_key,
                "legacy-unbounded",
                Domain.USER_FACT,
                1,
                {
                    "text": "用户在咖啡厅",
                    "subject": "user",
                    "weight": 7,
                    "stage": "formal",
                    "truth_status": "accepted",
                    "revision_status": "active",
                    "enabled": True,
                    "model_permission": "allowed",
                    "permission_version": 1,
                    "temporal_type": "current_state",
                    "temporal_validity": {"from": None, "until": None, "expression": "", "timezone": None, "precision": "unknown"},
                },
                identity_checked=True,
            )

        all_items = self.client.get("/api/v1/admin/memory/facts", headers=ADMIN_HEADER).json()["data"]["items"]
        by_id = {item["factId"]: item for item in all_items}
        self.assertEqual(by_id[f_ok["factId"]]["eligibility"]["code"], "ELIGIBLE")
        self.assertEqual(by_id[f_cand["factId"]]["eligibility"]["code"], "CANDIDATE")
        self.assertEqual(by_id[f_low["factId"]]["eligibility"]["code"], "LOW_WGT")
        self.assertEqual(by_id[f_unacc["factId"]]["eligibility"]["code"], "UNACCEPTED")
        self.assertEqual(by_id[f_future["factId"]]["eligibility"]["code"], "NOT_YET")
        self.assertEqual(by_id[f_exp["factId"]]["eligibility"]["code"], "EXPIRED")
        self.assertEqual(by_id[f_blk["factId"]]["eligibility"]["code"], "BLOCKED")
        self.assertEqual(by_id[f_lore["factId"]]["eligibility"]["code"], "LORE_UNVERIFIED")
        self.assertEqual(by_id["legacy-unbounded"]["eligibility"]["code"], "UNBOUNDED")

        # 逐条核对与 memory_policy.eligible 完全一致
        lore_head = None
        with self.store._transaction(write=False) as conn:
            lore_head = self.store._lore_head(conn, owner_key)
            for item in all_items:
                row, raw = self.store._fact(conn, owner_key, item["factId"])
                expected_ok = memory_policy.eligible(raw, self.now, domain=row["domain"], lore_version=lore_head)
                self.assertEqual(item["eligibility"]["eligible"], expected_ok, item["factId"])

        # 状态筛选 & 相关性检索（含“画画”->“绘画”同义词与别名匹配）
        eligible_only = self.client.get(
            "/api/v1/admin/memory/facts?statusFilter=eligible", headers=ADMIN_HEADER
        ).json()["data"]["items"]
        self.assertEqual([i["factId"] for i in eligible_only], [f_ok["factId"]])

        lore_only = self.client.get(
            "/api/v1/admin/memory/facts?statusFilter=lore", headers=ADMIN_HEADER
        ).json()["data"]["items"]
        self.assertEqual([i["factId"] for i in lore_only], [f_lore["factId"]])

        queried = self.client.get(
            "/api/v1/admin/memory/facts?query=画画", headers=ADMIN_HEADER
        ).json()["data"]["items"]
        self.assertEqual(len(queried), 1)
        self.assertEqual(queried[0]["factId"], f_ok["factId"])
        self.assertGreater(queried[0]["relevanceScore"], 0)

    # ---------- 11. scripts/memory_surgeon.py 子进程离线 CLI 测试 ----------
    def _run_cli(
        self,
        data_dir: Path,
        op: str,
        payload: dict | None = None,
        *,
        use_stdin: bool = True,
        extra_args: list[str] | None = None,
        env_override: dict[str, str | None] | None = None,
    ) -> tuple[int, dict]:
        cmd = [
            sys.executable,
            str(SURGEON_SCRIPT),
            "--data-dir",
            str(data_dir),
            "--owner",
            TEST_USER,
            "--op",
            op,
        ]
        stdin_text = None
        if payload is not None:
            encoded = json.dumps(payload, ensure_ascii=False)
            if use_stdin:
                cmd.append("--payload-stdin")
                stdin_text = encoded
            else:
                cmd.extend(["--payload-json", encoded])
        if extra_args:
            cmd.extend(extra_args)

        env = dict(os.environ)
        env["DATA_ENC_KEY"] = SYNTHETIC_KEY_B64
        env["FOUNDATION_KEY_ID"] = "primary-v1"
        env["PYTHONIOENCODING"] = "utf-8"
        if env_override:
            for k, v in env_override.items():
                if v is None:
                    env.pop(k, None)
                else:
                    env[k] = v

        proc = subprocess.run(
            cmd,
            input=stdin_text,
            text=True,
            encoding="utf-8",
            capture_output=True,
            env=env,
            timeout=30,
            check=False,
        )
        self.assertTrue(proc.stdout.strip(), f"empty stdout; stderr={proc.stderr!r}")
        return proc.returncode, json.loads(proc.stdout)

    def test_offline_cli_full_surgery_lifecycle_and_lock_and_dotenv(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tks-cli-surgeon-") as cli_dir_str:
            cli_dir = Path(cli_dir_str)
            # 1. implant (--payload-stdin)
            rc, imp = self._run_cli(
                cli_dir,
                "implant",
                {
                    "text": "用户常去 39.9042, 116.4074 书店",
                    "weight": 7,
                    "stage": "formal",
                    "truthStatus": "accepted",
                    "temporalType": "preference",
                    "identityAliases": ["独立书店"],
                    "enabled": True,
                    "operationId": "cli-op-1",
                },
                use_stdin=True,
            )
            self.assertEqual(rc, 0, imp)
            self.assertEqual(imp["code"], 0)
            fact_id = imp["data"]["factId"]
            self.assertIn(REMOVED_LOCATION, imp["data"]["text"])
            self.assertTrue((cli_dir / "memory_surgeon.lock").exists())

            # 2. list (--payload-json) + .env 自动加载测试
            (cli_dir / ".env").write_text(
                f"DATA_ENC_KEY={SYNTHETIC_KEY_B64}\nFOUNDATION_KEY_ID=primary-v1\n",
                encoding="utf-8",
            )
            rc, listed = self._run_cli(
                cli_dir,
                "list",
                {"query": "书店", "statusFilter": "eligible", "limit": 50},
                use_stdin=False,
                env_override={"DATA_ENC_KEY": None, "FOUNDATION_KEY_ID": None},
            )
            self.assertEqual(rc, 0, listed)
            self.assertEqual(len(listed["data"]["items"]), 1)
            self.assertEqual(listed["data"]["items"][0]["factId"], fact_id)

            # 3. detail
            rc, detail = self._run_cli(cli_dir, "detail", {"factId": fact_id})
            self.assertEqual(rc, 0, detail)
            self.assertEqual(detail["data"]["fact"]["factId"], fact_id)
            self.assertEqual(len(detail["data"]["revisions"]), 1)

            # 4. permission -> block
            rc, perm = self._run_cli(
                cli_dir,
                "permission",
                {"factId": fact_id, "enabled": False, "expectedRevision": 1, "operationId": "cli-perm-1"},
            )
            self.assertEqual(rc, 0, perm)
            self.assertEqual(
                perm["data"],
                {"factId": fact_id, "revision": 2, "modelPermission": "blocked"},
            )

            # 5. update while blocked -> stays blocked
            rc, upd = self._run_cli(
                cli_dir,
                "update",
                {
                    "factId": fact_id,
                    "text": "用户喜欢去独立书店买原版漫画",
                    "weight": 9,
                    "stage": "formal",
                    "truthStatus": "accepted",
                    "temporalType": "preference",
                    "temporalValidity": {},
                    "identityAliases": ["独立书店", "原版漫画"],
                    "expectedRevision": 2,
                    "operationId": "cli-upd-1",
                },
            )
            self.assertEqual(rc, 0, upd)
            self.assertEqual(upd["data"]["revision"], 3)
            self.assertFalse(upd["data"]["enabled"])
            self.assertEqual(upd["data"]["modelPermission"], "blocked")

            # 6. stale expectedRevision -> exit != 0, code 40901
            rc, stale = self._run_cli(
                cli_dir,
                "rollback",
                {"factId": fact_id, "targetRevision": 1, "expectedRevision": 2, "operationId": "cli-rb-stale"},
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(stale["code"], 40901)

            # 7. rollback -> rev 4, keeps blocked
            rc, rb = self._run_cli(
                cli_dir,
                "rollback",
                {"factId": fact_id, "targetRevision": 1, "expectedRevision": 3, "operationId": "cli-rb-1"},
            )
            self.assertEqual(rc, 0, rb)
            self.assertEqual(rb["data"]["revision"], 4)
            self.assertIn("书店", rb["data"]["text"])
            self.assertEqual(rb["data"]["modelPermission"], "blocked")

            # 8. retract -> rev 5
            rc, rt = self._run_cli(
                cli_dir,
                "retract",
                {"factId": fact_id, "expectedRevision": 4, "operationId": "cli-rt-1"},
            )
            self.assertEqual(rc, 0, rt)
            self.assertEqual(rt["data"]["revision"], 5)
            self.assertEqual(rt["data"]["revisionStatus"], "retracted")

            # 9. pending-list & pending-resolve (seeded via encrypted pending row)
            owner_key = self.cipher.index("owner", TEST_USER)
            pending_store = ReliableChatStore(str(cli_dir / "foundation.sqlite3"), self.cipher)
            with pending_store._transaction() as conn:
                pending_body = pending_store.cipher.encrypt(
                    Domain.EVIDENCE,
                    owner_key,
                    "src-cli-1:id-cli-1",
                    {
                        "source_id": "src-cli-1",
                        "text": "用户喜欢乌龙茶",
                        "temporal_type": "preference",
                        "reason": "permission_identity_unresolved",
                    },
                )
                conn.execute(
                    "INSERT INTO memory_pending VALUES (?,?,?,?)",
                    (owner_key, "src-cli-1", "id-cli-1", pending_body),
                )
            rc, pend = self._run_cli(cli_dir, "pending-list", {})
            self.assertEqual(rc, 0, pend)
            self.assertEqual(len(pend["data"]["items"]), 1)
            self.assertEqual(pend["data"]["items"][0]["text"], "用户喜欢乌龙茶")

            rc, resolved = self._run_cli(
                cli_dir,
                "pending-resolve",
                {
                    "sourceId": "src-cli-1",
                    "identity": "id-cli-1",
                    "action": "approve",
                    "weight": 7,
                    "stage": "formal",
                    "temporalType": "preference",
                    "operationId": "cli-q-approve",
                },
            )
            self.assertEqual(rc, 0, resolved)
            self.assertEqual(resolved["data"]["action"], "approve")
            self.assertEqual(resolved["data"]["fact"]["text"], "用户喜欢乌龙茶")

            # 10. purge -> rev 5 cleared
            rc, purged = self._run_cli(
                cli_dir,
                "purge",
                {"factId": fact_id, "expectedRevision": 5, "confirmSuffix": fact_id[-4:]},
            )
            self.assertEqual(rc, 0, purged)
            self.assertEqual(purged["data"], {"purged": True, "factId": fact_id})

            # 11. detail missing -> 40401
            rc, missing = self._run_cli(cli_dir, "detail", {"factId": fact_id})
            self.assertNotEqual(rc, 0)
            self.assertEqual(missing["code"], 40401)

            # 12. 排他文件锁竞争 -> 50301
            lock_path = cli_dir / "memory_surgeon.lock"
            with open(lock_path, "a+b") as fh:
                acquire_file_lock(fh.fileno(), exclusive=True, timeout=1.0)
                try:
                    rc, busy = self._run_cli(
                        cli_dir,
                        "list",
                        {},
                        extra_args=["--lock-timeout", "0.1"],
                    )
                    self.assertNotEqual(rc, 0)
                    self.assertEqual(busy["code"], 50301)
                finally:
                    release_file_lock(fh.fileno())


if __name__ == "__main__":
    unittest.main()
