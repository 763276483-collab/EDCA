"""Deterministic event-synchronized regression tests for EDCA 2D R1:
Async memory enrichment authorization, scoped permission epochs, task identity,
and dual-connection SQLite atomicity.

Strictly uses synthetic data, temporary databases under sandbox/, and mock models.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
RELEASE_ROOT = ROOT.parent
for _p in (ROOT, RELEASE_ROOT / "edca_v08_m1_3", RELEASE_ROOT / "edca_v08_m1_2", RELEASE_ROOT / "edca_v08"):
    if _p.exists() and str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from core.db import DesktopDB
from core.retrieval_service import (
    AsyncEnrichmentWorker,
    RetrievalAndMemoryService,
    SharedBGEHolder,
    SharedUIEHolder,
)
from edca_m12.models_adapter import MockBGEAdapter


class _BarrierBGEAdapter(MockBGEAdapter):
    """Mock BGE model that pauses each matching encode call on explicit threading.Events."""

    def __init__(self, dim: int = 64) -> None:
        super().__init__(dim=dim)
        self._lock = threading.Lock()
        self._gates: Dict[str, Tuple[threading.Event, threading.Event]] = {}
        self._default_gate: Optional[Tuple[threading.Event, threading.Event]] = None
        self.encode_calls: List[str] = []

    def add_gate(self, token: str) -> Tuple[threading.Event, threading.Event]:
        started, release = threading.Event(), threading.Event()
        with self._lock:
            self._gates[token] = (started, release)
        return started, release

    def set_default_gate(self) -> Tuple[threading.Event, threading.Event]:
        started, release = threading.Event(), threading.Event()
        with self._lock:
            self._default_gate = (started, release)
        return started, release

    def release_all(self) -> None:
        with self._lock:
            for _, rel in self._gates.values():
                rel.set()
            if self._default_gate is not None:
                self._default_gate[1].set()

    def encode_memories(self, texts: List[str]):
        joined = " ".join(texts)
        gate: Optional[Tuple[threading.Event, threading.Event]] = None
        with self._lock:
            self.encode_calls.append(joined)
            for tok, pair in self._gates.items():
                if tok in joined:
                    gate = pair
                    break
            if gate is None:
                gate = self._default_gate
        if gate is not None:
            started, release = gate
            started.set()
            if not release.wait(5.0):
                raise TimeoutError(f"BarrierBGEAdapter timed out waiting for release: {joined[:40]}")
        return super().encode_memories(texts)


class _DeterministicUIEHolder(SharedUIEHolder):
    """Offline synthetic UIE holder returning deterministic entities for tag/entity assertions."""

    def __init__(self, entity_map: Optional[Dict[str, List[Dict[str, Any]]]] = None) -> None:
        super().__init__()
        self.status = "ready"
        self.model_dir = "synthetic_mock_uie"
        self._entity_map = dict(entity_map or {})

    def extract_write_entities(self, text: str) -> List[Dict[str, Any]]:
        self.write_calls += 1
        for tok, ents in self._entity_map.items():
            if tok in text:
                return list(ents)
        return [{"type": "地点", "text": "星海观测台", "start": 0, "end": 5}]


def _sandbox_root() -> Path:
    env_dir = os.environ.get("EDCA_DATA_DIR")
    if env_dir:
        p = Path(env_dir)
    else:
        p = ROOT / "sandbox"
    p.mkdir(parents=True, exist_ok=True)
    return p


class TestP2DR1AsyncEnrichmentAuth(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp(prefix="p2d_r1_auth_", dir=str(_sandbox_root()))
        self.db_path = Path(self._tmp) / "test.sqlite3"
        self.db = DesktopDB(self.db_path)
        self.bge_model = _BarrierBGEAdapter(dim=64)
        self.bge = SharedBGEHolder()
        self.bge.adapter = self.bge_model
        self.bge.status = "ready"
        self.bge.model_dir = "dryrun_mock_bge"
        self.uie = _DeterministicUIEHolder({
            "星海观测台": [{"type": "地点", "text": "星海观测台"}],
            "极光实验室": [{"type": "地点", "text": "极光实验室"}],
            "北极星引擎": [{"type": "地点", "text": "北极星引擎"}],
            "苍穹镜像站": [{"type": "地点", "text": "苍穹镜像站"}],
        })
        self.worker = AsyncEnrichmentWorker(self.bge, self.uie)
        self.svc = RetrievalAndMemoryService(
            self.db,
            bge_holder=self.bge,
            uie_holder=self.uie,
            enrichment_worker=self.worker,
        )
        self.db.create_space("合成空间2", space_id="lab2")

    def tearDown(self) -> None:
        self.bge_model.release_all()
        self.worker.stop(timeout=2.0)
        self.db.close()
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _wait_completed(self, expected_count: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while self.worker.completed < expected_count and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(
            self.worker.completed,
            expected_count,
            f"worker.completed={self.worker.completed} < expected={expected_count}",
        )

    def _snapshot_memory(self, memory_id: str) -> Dict[str, Any]:
        m = self.db.get_memory(memory_id, include_vectors=True)
        self.assertIsNotNone(m, f"memory {memory_id} unexpectedly missing")
        return {
            "has_vector": bool(m["has_vector"]),
            "vector_len": len(m["_vector"]) if m.get("_vector") else 0,
            "vector_model": m.get("vector_model"),
            "keywords": list(m.get("keywords") or []),
            "entities": list(m.get("entities") or []),
            "curation_status": m.get("curation_status"),
            "status": m.get("status"),
            "summary": m.get("summary"),
            "verbatim_quote": m.get("verbatim_quote"),
        }

    def _get_message_row(self, message_id: str) -> Optional[Dict[str, Any]]:
        row = self.db.conn.execute(
            "SELECT message_id, text, deleted_at, tombstoned_no_regen, space_id, connection_id, session_id, role "
            "FROM messages WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return dict(row) if row else None

    def _assert_not_enriched(self, memory_id: str, before: Dict[str, Any], message_id: str, expected_text: str) -> None:
        after = self._snapshot_memory(memory_id)
        self.assertFalse(after["has_vector"], f"vector must not be written: {after}")
        self.assertEqual(after["vector_len"], 0)
        self.assertIsNone(after["vector_model"])
        self.assertEqual(after["keywords"], before["keywords"], "keywords must remain untouched")
        self.assertEqual(after["entities"], before["entities"], "entities must remain untouched")
        self.assertEqual(after["curation_status"], before["curation_status"], "curation_status must remain untouched")
        msg = self._get_message_row(message_id)
        self.assertIsNotNone(msg)
        self.assertIsNone(msg["deleted_at"])
        self.assertEqual(msg["text"], expected_text)

    def _assert_enriched(self, memory_id: str, expected_entity: str, message_id: str, expected_text: str) -> None:
        after = self._snapshot_memory(memory_id)
        self.assertTrue(after["has_vector"], f"vector must be written: {after}")
        self.assertEqual(after["vector_len"], 64)
        self.assertIn(expected_entity, after["keywords"])
        self.assertIn(expected_entity, after["entities"])
        self.assertEqual(after["curation_status"], "local_auto")
        msg = self._get_message_row(message_id)
        self.assertIsNotNone(msg)
        self.assertIsNone(msg["deleted_at"])
        self.assertEqual(msg["text"], expected_text)

    def test_01_control_normal_async_enrichment(self) -> None:
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        started, release = self.bge_model.add_gate("星海观测台")
        txt = "我们决定把主项目命名为星海观测台，核心目标是零延迟记忆同步。"
        res = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t1", "user", txt, defer_enrichment=True)
        mid, msg_id = res["memory_created"], res["message_id"]
        self.assertTrue(mid and started.wait(3.0), res)

        before = self._snapshot_memory(mid)
        self.assertFalse(before["has_vector"])
        self.assertEqual(before["curation_status"], "pending_semantic")

        release.set()
        self._wait_completed(1)
        self._assert_enriched(mid, "星海观测台", msg_id, txt)

    def test_02_revoke_space_blocks_revoked_and_preserves_other_space(self) -> None:
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        st_p, rel_p = self.bge_model.add_gate("星海观测台")
        st_l, rel_l = self.bge_model.add_gate("极光实验室")

        txt_p = "我们决定把个人项目命名为星海观测台，采用异步向量补全。"
        txt_l = "我们决定把实验项目命名为极光实验室，保留独立空间同步。"
        res_p = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_p", "user", txt_p, defer_enrichment=True)
        res_l = self.svc.ingest_turn_event("c1", "claude_code", "s2", "lab2", "t_l", "user", txt_l, defer_enrichment=True)
        mid_p, msg_p = res_p["memory_created"], res_p["message_id"]
        mid_l, msg_l = res_l["memory_created"], res_l["message_id"]
        self.assertTrue(mid_p and mid_l and st_p.wait(3.0))

        before_p = self._snapshot_memory(mid_p)
        before_l = self._snapshot_memory(mid_l)
        self.assertFalse(before_p["has_vector"])
        self.assertFalse(before_l["has_vector"])

        # Revoke only personal; lab2 remains authorized
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["lab2"])
        rel_p.set()
        self.assertTrue(st_l.wait(3.0))
        rel_l.set()
        self._wait_completed(2)

        self._assert_not_enriched(mid_p, before_p, msg_p, txt_p)
        self._assert_enriched(mid_l, "极光实验室", msg_l, txt_l)

    def test_03_clear_allowed_spaces_blocks_all_and_cancels_pending_tasks(self) -> None:
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        st_p, rel_p = self.bge_model.add_gate("星海观测台")
        st_l, rel_l = self.bge_model.add_gate("极光实验室")

        txt_p = "我们决定把星海观测台配置写入个人空间。"
        txt_l = "我们决定把极光实验室配置写入实验空间。"
        res_p = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_p", "user", txt_p, defer_enrichment=True)
        res_l = self.svc.ingest_turn_event("c1", "claude_code", "s2", "lab2", "t_l", "user", txt_l, defer_enrichment=True)
        mid_p, msg_p = res_p["memory_created"], res_p["message_id"]
        mid_l, msg_l = res_l["memory_created"], res_l["message_id"]
        self.assertTrue(mid_p and mid_l and st_p.wait(3.0))

        # Also create a pending extraction_task in personal to ensure clearing cancels active tasks too
        pend_msg, created, _ = self.db.insert_message_idempotent(
            "c1", "claude_code", "s1", "personal", "t_pending", "user",
            "我们决定保留一条待抽取消息验证清空撤权。",
            task_spec={"extract_required": True, "payload": {}},
        )
        self.assertTrue(created and pend_msg is not None)
        self.assertEqual(self.db.get_extraction_task(pend_msg["message_id"])["status"], "pending")

        before_p = self._snapshot_memory(mid_p)
        before_l = self._snapshot_memory(mid_l)

        # Clear allowed_spaces completely -> []
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=[])
        self.assertEqual(self.db.get_extraction_task(pend_msg["message_id"])["status"], "cancelled")

        # Regrant personal BEFORE releasing old jobs -> old personal & lab2 jobs MUST still fail!
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
        rel_p.set()
        self._wait_completed(2)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            t_p = self.db.get_enrichment_task(mid_p)
            t_l = self.db.get_enrichment_task(mid_l)
            if t_p and t_l and t_p["status"] == "cancelled" and t_l["status"] == "cancelled":
                break
            time.sleep(0.01)
        self.assertEqual(self.db.get_enrichment_task(mid_p)["status"], "cancelled")
        self.assertEqual(self.db.get_enrichment_task(mid_l)["status"], "cancelled")
        self.assertFalse(st_l.is_set(), "revoked queued task mid_l must not enter model execution")
        rel_l.set()

        self._assert_not_enriched(mid_p, before_p, msg_p, txt_p)
        self._assert_not_enriched(mid_l, before_l, msg_l, txt_l)

        # New task after regrant MUST succeed
        st_new, rel_new = self.bge_model.add_gate("北极星引擎")
        txt_new = "我们决定在恢复授权后启动北极星引擎重构计划。"
        res_new = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_new", "user", txt_new, defer_enrichment=True)
        mid_new, msg_new = res_new["memory_created"], res_new["message_id"]
        self.assertTrue(mid_new and st_new.wait(3.0))
        rel_new.set()
        self._wait_completed(3)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            t_new = self.db.get_enrichment_task(mid_new)
            if t_new and t_new["status"] == "completed":
                break
            time.sleep(0.01)
        self.assertEqual(self.db.get_enrichment_task(mid_new)["status"], "completed")
        self.assertFalse(st_l.is_set(), "revoked queued task mid_l must remain unexecuted")
        self._assert_enriched(mid_new, "北极星引擎", msg_new, txt_new)

    def test_04_revoke_then_regrant_blocks_old_and_allows_new_task(self) -> None:
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        st_old, rel_old = self.bge_model.add_gate("星海观测台")
        txt_old = "我们决定第一版先把星海观测台接入异步补全链路。"
        res_old = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t1", "user", txt_old, defer_enrichment=True)
        mid_old, msg_old = res_old["memory_created"], res_old["message_id"]
        self.assertTrue(mid_old and st_old.wait(3.0))
        before_old = self._snapshot_memory(mid_old)

        # Revoke personal then immediately regrant personal
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["lab2"])
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])

        # Enqueue new task after regrant while old task is still held at barrier
        st_new, rel_new = self.bge_model.add_gate("北极星引擎")
        txt_new = "我们决定在重新授权后把北极星引擎作为新的检索核心。"
        res_new = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t2", "user", txt_new, defer_enrichment=True)
        mid_new, msg_new = res_new["memory_created"], res_new["message_id"]
        self.assertTrue(mid_new)

        rel_old.set()
        self.assertTrue(st_new.wait(3.0))
        rel_new.set()
        self._wait_completed(2)

        self._assert_not_enriched(mid_old, before_old, msg_old, txt_old)
        self._assert_enriched(mid_new, "北极星引擎", msg_new, txt_new)

    def test_05_other_connection_unaffected_on_same_space(self) -> None:
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        self.db.upsert_connection("c2", "gemini_cli", "C2", allowed_spaces=["personal"])

        st1, rel1 = self.bge_model.add_gate("星海观测台")
        st2, rel2 = self.bge_model.add_gate("苍穹镜像站")
        txt1 = "我们决定让连接一在星海观测台记录任务。"
        txt2 = "我们决定让连接二在苍穹镜像站保持独立同步。"
        r1 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t1", "user", txt1, defer_enrichment=True)
        r2 = self.svc.ingest_turn_event("c2", "gemini_cli", "s2", "personal", "t2", "user", txt2, defer_enrichment=True)
        mid1, msg1 = r1["memory_created"], r1["message_id"]
        mid2, msg2 = r2["memory_created"], r2["message_id"]
        self.assertTrue(mid1 and mid2 and st1.wait(3.0))
        before1 = self._snapshot_memory(mid1)

        # Revoke personal on c1 (and also test clearing / pausing c1) — c2 must remain unaffected
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["lab2"])
        self.db.set_connection_status("c1", "paused")
        rel1.set()
        self.assertTrue(st2.wait(3.0))
        rel2.set()
        self._wait_completed(2)

        self._assert_not_enriched(mid1, before1, msg1, txt1)
        self._assert_enriched(mid2, "苍穹镜像站", msg2, txt2)

    def test_06_pause_disconnect_unauth_and_global_pause_even_after_resume(self) -> None:
        # 6a: connection pause -> resume invalidates old task, allows new task
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])
        st1, rel1 = self.bge_model.add_gate("星海观测台")
        txt1 = "我们决定测试连接暂停并恢复时星海观测台的旧任务拦截。"
        r1 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t1", "user", txt1, defer_enrichment=True)
        mid1, msg1 = r1["memory_created"], r1["message_id"]
        self.assertTrue(mid1 and st1.wait(3.0))
        before1 = self._snapshot_memory(mid1)

        self.db.set_connection_status("c1", "paused")
        # Direct call without scope_epochs MUST still see live paused connection status
        self.assertFalse(self.db.enrich_memory_async_safe(
            memory_id=mid1,
            space_id="personal",
            connection_id="c1",
            session_id="s1",
            role="user",
            expected_quote=txt1,
            expected_permission_epoch=self.db.get_permission_epoch(),
            vector=[0.1] * 64,
            vector_model="dryrun_mock_bge",
        ))
        self.db.set_connection_status("c1", "connected", authorized=True)
        rel1.set()
        self._wait_completed(1)
        self._assert_not_enriched(mid1, before1, msg1, txt1)

        # 6b: global pause -> resume invalidates old task, allows new task
        st2, rel2 = self.bge_model.add_gate("极光实验室")
        txt2 = "我们决定测试全局暂停并恢复时极光实验室的旧任务拦截。"
        r2 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t2", "user", txt2, defer_enrichment=True)
        mid2, msg2 = r2["memory_created"], r2["message_id"]
        self.assertTrue(mid2 and st2.wait(3.0))
        before2 = self._snapshot_memory(mid2)

        self.db.set_pause("manual")
        self.db.set_pause("off")
        rel2.set()
        self._wait_completed(2)
        self._assert_not_enriched(mid2, before2, msg2, txt2)

        # 6c: new task after resume succeeds
        st3, rel3 = self.bge_model.add_gate("北极星引擎")
        txt3 = "我们决定在恢复正常状态后启动北极星引擎测试。"
        r3 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t3", "user", txt3, defer_enrichment=True)
        mid3, msg3 = r3["memory_created"], r3["message_id"]
        self.assertTrue(mid3 and st3.wait(3.0))
        rel3.set()
        self._wait_completed(3)
        self._assert_enriched(mid3, "北极星引擎", msg3, txt3)

    def test_07_role_permissions_save_user_and_save_assistant(self) -> None:
        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": True, "auto_extract": True},
        )
        # 7a: Disabling save_assistant must NOT block an in-flight user task
        st_u1, rel_u1 = self.bge_model.add_gate("极光实验室")
        txt_u1 = "我们决定把用户侧默认方案定为极光实验室。"
        r_u1 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_u1", "user", txt_u1, defer_enrichment=True)
        mid_u1, msg_u1 = r_u1["memory_created"], r_u1["message_id"]
        self.assertTrue(mid_u1 and st_u1.wait(3.0))

        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": False, "auto_extract": True},
        )
        rel_u1.set()
        self._wait_completed(1)
        self._assert_enriched(mid_u1, "极光实验室", msg_u1, txt_u1)

        # 7b: Disabling save_user (and even re-enabling it) MUST block old user task, allow new user task
        st_u2, rel_u2 = self.bge_model.add_gate("星海观测台")
        txt_u2 = "我们决定把星海观测台设为受角色权限保护的条目。"
        r_u2 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_u2", "user", txt_u2, defer_enrichment=True)
        mid_u2, msg_u2 = r_u2["memory_created"], r_u2["message_id"]
        self.assertTrue(mid_u2 and st_u2.wait(3.0))
        before_u2 = self._snapshot_memory(mid_u2)

        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": False, "save_assistant": True, "auto_extract": True},
        )
        # Attempt role spoofing via direct enrich call claiming role="assistant" while save_assistant=True
        spoof_ok = self.db.enrich_memory_async_safe(
            memory_id=mid_u2,
            space_id="personal",
            connection_id="c1",
            session_id="s1",
            role="assistant",
            expected_quote=txt_u2,
            expected_permission_epoch=self.db.get_permission_epoch(),
            vector=[0.1] * 64,
            vector_model="dryrun_mock_bge",
        )
        self.assertFalse(spoof_ok)

        # Re-enable save_user before releasing old worker job -> old job MUST still be blocked!
        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": True, "auto_extract": True},
        )
        rel_u2.set()
        self._wait_completed(2)
        self._assert_not_enriched(mid_u2, before_u2, msg_u2, txt_u2)

        # 7c: Direct assistant enrichment blocked when save_assistant=False (and after re-enabling with captured epochs)
        asst_mem = self.db.create_memory(
            space_id="personal",
            kind="fact",
            modality="actual",
            summary="助手记录：系统默认端口为 8999。",
            verbatim_quote="助手记录：系统默认端口为 8999。",
            source_agent="claude_code",
            speaker="assistant",
            session_id="s1",
            curation_status="pending_semantic",
        )
        se_before = self.db._get_scope_epochs_locked("personal", "s1", "c1", "assistant")
        pe_before = self.db.get_permission_epoch()
        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": False, "auto_extract": True},
        )
        self.assertFalse(self.db.enrich_memory_async_safe(
            memory_id=asst_mem["memory_id"],
            space_id="personal",
            connection_id="c1",
            session_id="s1",
            role="assistant",
            expected_quote=asst_mem["verbatim_quote"],
            expected_permission_epoch=pe_before,
            expected_scope_epochs=se_before,
            vector=[0.2] * 64,
            vector_model="dryrun_mock_bge",
        ))
        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": True, "auto_extract": True},
        )
        self.assertFalse(self.db.enrich_memory_async_safe(
            memory_id=asst_mem["memory_id"],
            space_id="personal",
            connection_id="c1",
            session_id="s1",
            role="assistant",
            expected_quote=asst_mem["verbatim_quote"],
            expected_permission_epoch=pe_before,
            expected_scope_epochs=se_before,
            vector=[0.2] * 64,
            vector_model="dryrun_mock_bge",
        ))
        self.assertFalse(self.db.get_memory(asst_mem["memory_id"])["has_vector"])

    def test_08_disable_auto_extract_and_reenable(self) -> None:
        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": True, "auto_extract": True},
        )
        self.db.upsert_connection(
            "c2", "gemini_cli", "C2",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": True, "auto_extract": True},
        )
        st1, rel1 = self.bge_model.add_gate("星海观测台")
        st2, rel2 = self.bge_model.add_gate("苍穹镜像站")
        txt1 = "我们决定在星海观测台测试关闭自动抽取权限。"
        txt2 = "我们决定在苍穹镜像站验证其他连接不受自动抽取影响。"
        r1 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t1", "user", txt1, defer_enrichment=True)
        r2 = self.svc.ingest_turn_event("c2", "gemini_cli", "s2", "personal", "t2", "user", txt2, defer_enrichment=True)
        mid1, msg1 = r1["memory_created"], r1["message_id"]
        mid2, msg2 = r2["memory_created"], r2["message_id"]
        self.assertTrue(mid1 and mid2 and st1.wait(3.0))
        before1 = self._snapshot_memory(mid1)

        # Disable auto_extract on c1
        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": True, "auto_extract": False},
        )
        # Direct call without scope_epochs MUST still reject when live auto_extract=False
        self.assertFalse(self.db.enrich_memory_async_safe(
            memory_id=mid1,
            space_id="personal",
            connection_id="c1",
            session_id="s1",
            role="user",
            expected_quote=txt1,
            expected_permission_epoch=self.db.get_permission_epoch(),
            vector=[0.1] * 64,
            vector_model="dryrun_mock_bge",
        ))
        # Explicit MCP save on c1 must still work while auto_extract=False
        mcp_res = self.svc.ingest_turn_event(
            "c1", "claude_code", "mcp_c1_personal", "personal", "t_mcp", "user",
            "我们决定即使关闭自动抽取，显式保存仍可入库。",
            source_channel="mcp",
            keywords=["显式保存"],
        )
        self.assertTrue(mcp_res["accepted"] and mcp_res["memory_created"])

        # Re-enable auto_extract before releasing old c1 hook job -> old c1 job MUST still be blocked!
        self.db.upsert_connection(
            "c1", "claude_code", "C1",
            allowed_spaces=["personal"],
            perms={"save_user": True, "save_assistant": True, "auto_extract": True},
        )
        rel1.set()
        self.assertTrue(st2.wait(3.0))
        rel2.set()
        self._wait_completed(2)

        self._assert_not_enriched(mid1, before1, msg1, txt1)
        self._assert_enriched(mid2, "苍穹镜像站", msg2, txt2)

        # New c1 hook job after re-enabling auto_extract MUST succeed
        st3, rel3 = self.bge_model.add_gate("北极星引擎")
        txt3 = "我们决定在重新开启自动抽取后启用北极星引擎。"
        r3 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t3", "user", txt3, defer_enrichment=True)
        mid3, msg3 = r3["memory_created"], r3["message_id"]
        self.assertTrue(mid3 and st3.wait(3.0))
        rel3.set()
        self._wait_completed(3)
        self._assert_enriched(mid3, "北极星引擎", msg3, txt3)

    def test_09_target_space_mismatch_and_task_identity_and_exclusions(self) -> None:
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        self.db.upsert_connection("c2", "gemini_cli", "C2", allowed_spaces=["personal", "lab2"])
        st1, rel1 = self.bge_model.add_gate("星海观测台")
        txt1 = "我们决定把星海观测台部署在个人空间。"
        r1 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t1", "user", txt1, defer_enrichment=True)
        mid1, msg1 = r1["memory_created"], r1["message_id"]
        self.assertTrue(mid1 and st1.wait(3.0))
        before1 = self._snapshot_memory(mid1)
        pe = self.db.get_permission_epoch()

        # 9a: Target space mismatch while BOTH spaces are authorized -> MUST reject!
        self.assertFalse(self.db.enrich_memory_async_safe(
            memory_id=mid1,
            space_id="lab2",
            connection_id="c1",
            session_id="s1",
            role="user",
            expected_quote=txt1,
            expected_permission_epoch=pe,
            keywords=["越权标签"],
            entities=["越权实体"],
            curation_status="local_auto",
            vector=[0.3] * 64,
            vector_model="dryrun_mock_bge",
        ))

        # 9b: Revoke personal, keep lab2, attempt enrichment claiming space_id="lab2" -> MUST reject!
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["lab2"])
        self.assertFalse(self.db.enrich_memory_async_safe(
            memory_id=mid1,
            space_id="lab2",
            connection_id="c1",
            session_id="s1",
            role="user",
            expected_quote=txt1,
            expected_permission_epoch=pe,
            expected_scope_epochs=self.db._get_scope_epochs_locked("lab2", "s1", "c1", "user"),
            keywords=["绕过撤权标签"],
            entities=["绕过撤权实体"],
            curation_status="local_auto",
            vector=[0.3] * 64,
            vector_model="dryrun_mock_bge",
        ))

        # 9c: Cross-connection identity spoofing (c2 is authorized on personal, but mid1 belongs to c1) -> MUST reject!
        self.assertFalse(self.db.enrich_memory_async_safe(
            memory_id=mid1,
            space_id="personal",
            connection_id="c2",
            session_id="s1",
            role="user",
            expected_quote=txt1,
            expected_permission_epoch=pe,
            expected_scope_epochs=self.db._get_scope_epochs_locked("personal", "s1", "c2", "user"),
            vector=[0.3] * 64,
            vector_model="dryrun_mock_bge",
        ))

        # 9d: Wrong session_id -> MUST reject!
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        self.assertFalse(self.db.enrich_memory_async_safe(
            memory_id=mid1,
            space_id="personal",
            connection_id="c1",
            session_id="s_wrong",
            role="user",
            expected_quote=txt1,
            expected_permission_epoch=pe,
            vector=[0.3] * 64,
            vector_model="dryrun_mock_bge",
        ))

        # Release original worker job (already invalidated by personal revoke above)
        rel1.set()
        self._wait_completed(1)
        self._assert_not_enriched(mid1, before1, msg1, txt1)

        # 9e: Space excluded & un-excluded -> old task rejected
        st2, rel2 = self.bge_model.add_gate("极光实验室")
        txt2 = "我们决定在极光实验室测试排除空间。"
        r2 = self.svc.ingest_turn_event("c1", "claude_code", "s_ex_sp", "lab2", "t_sp", "user", txt2, defer_enrichment=True)
        mid2, msg2 = r2["memory_created"], r2["message_id"]
        self.assertTrue(mid2 and st2.wait(3.0))
        before2 = self._snapshot_memory(mid2)
        self.db.set_space_excluded("lab2", True)
        self.db.set_space_excluded("lab2", False)
        rel2.set()
        self._wait_completed(2)
        self._assert_not_enriched(mid2, before2, msg2, txt2)

        # 9f: Session excluded & un-excluded -> old task rejected
        st3, rel3 = self.bge_model.add_gate("北极星引擎")
        txt3 = "我们决定在北极星引擎测试排除会话。"
        r3 = self.svc.ingest_turn_event("c1", "claude_code", "s_ex_sess", "lab2", "t_sess", "user", txt3, defer_enrichment=True)
        mid3, msg3 = r3["memory_created"], r3["message_id"]
        self.assertTrue(mid3 and st3.wait(3.0))
        before3 = self._snapshot_memory(mid3)
        ex_res = self.db.set_session_excluded("s_ex_sess", True, space_id="lab2", connection_id="c1")
        self.assertTrue(ex_res.get("ok"), ex_res)
        self.db.set_session_excluded("s_ex_sess", False, space_id="lab2", connection_id="c1")
        rel3.set()
        self._wait_completed(3)
        self._assert_not_enriched(mid3, before3, msg3, txt3)

    def test_10_delete_revise_and_user_confirmed_preservation(self) -> None:
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal"])

        # 10a: delete_memory(memory_and_source) during inference -> no resurrection, raw message cleared
        st1, rel1 = self.bge_model.add_gate("星海观测台")
        txt1 = "我们决定把星海观测台设为待删除样本一。"
        r1 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_del1", "user", txt1, defer_enrichment=True)
        mid1, msg1 = r1["memory_created"], r1["message_id"]
        self.assertTrue(mid1 and st1.wait(3.0))
        self.db.delete_memory(mid1, mode="memory_and_source")
        rel1.set()
        self._wait_completed(1)
        self.assertIsNone(self.db.get_memory(mid1))
        raw_m1 = self.db.conn.execute("SELECT status, vector_json, deleted_at FROM memories WHERE memory_id = ?", (mid1,)).fetchone()
        self.assertEqual(raw_m1["status"], "deleted")
        self.assertIsNone(raw_m1["vector_json"])
        self.assertIsNotNone(raw_m1["deleted_at"])
        msg1_row = self._get_message_row(msg1)
        self.assertIsNotNone(msg1_row["deleted_at"])
        self.assertEqual(msg1_row["tombstoned_no_regen"], 1)

        # 10b: delete_memory(memory_only) during inference -> no resurrection, raw message tombstoned
        st2, rel2 = self.bge_model.add_gate("极光实验室")
        txt2 = "我们决定把极光实验室设为仅删记忆样本二。"
        r2 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_del2", "user", txt2, defer_enrichment=True)
        mid2, msg2 = r2["memory_created"], r2["message_id"]
        self.assertTrue(mid2 and st2.wait(3.0))
        self.db.delete_memory(mid2, mode="memory_only")
        rel2.set()
        self._wait_completed(2)
        self.assertIsNone(self.db.get_memory(mid2))
        msg2_row = self._get_message_row(msg2)
        self.assertEqual(msg2_row["tombstoned_no_regen"], 1)
        self.assertEqual(msg2_row["text"], txt2)

        # 10c: revise_memory during inference -> old superseded memory NOT enriched, new revision untouched
        st3, rel3 = self.bge_model.add_gate("北极星引擎")
        txt3 = "我们决定先把北极星引擎端口定为 3000。"
        r3 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_rev", "user", txt3, defer_enrichment=True)
        mid3, msg3 = r3["memory_created"], r3["message_id"]
        self.assertTrue(mid3 and st3.wait(3.0))
        before3 = self._snapshot_memory(mid3)
        rev = self.db.revise_memory(mid3, "我们决定改为把北极星引擎端口定为 8999。", "我们决定改为把北极星引擎端口定为 8999。")
        self.assertIsNotNone(rev)
        rel3.set()
        self._wait_completed(3)

        old_after = self.db.get_memory(mid3, include_vectors=True)
        self.assertEqual(old_after["status"], "superseded")
        self.assertFalse(old_after["has_vector"])
        self.assertEqual(old_after["keywords"], before3["keywords"])
        self.assertEqual(old_after["entities"], before3["entities"])
        self.assertEqual(old_after["curation_status"], before3["curation_status"])
        rev_after = self.db.get_memory(rev["memory_id"], include_vectors=True)
        self.assertEqual(rev_after["curation_status"], "user_confirmed")
        self.assertFalse(rev_after["has_vector"])
        self.assertEqual(self._get_message_row(msg3)["text"], txt3)

        # 10d: user_confirmed upgrade during inference -> vector attached, confirmed tags/entities/status preserved
        st4, rel4 = self.bge_model.add_gate("苍穹镜像站")
        txt4 = "我们决定把苍穹镜像站标记为用户确认条目。"
        r4 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_uc", "user", txt4, defer_enrichment=True)
        mid4, msg4 = r4["memory_created"], r4["message_id"]
        self.assertTrue(mid4 and st4.wait(3.0))
        self.db.update_memory_metadata(
            mid4,
            keywords=["人工确认标签"],
            entities=["人工确认实体"],
            curation_status="user_confirmed",
        )
        rel4.set()
        self._wait_completed(4)
        after4 = self._snapshot_memory(mid4)
        self.assertTrue(after4["has_vector"])
        self.assertEqual(after4["vector_len"], 64)
        self.assertEqual(after4["keywords"], ["人工确认标签"])
        self.assertEqual(after4["entities"], ["人工确认实体"])
        self.assertEqual(after4["curation_status"], "user_confirmed")
        self.assertEqual(self._get_message_row(msg4)["text"], txt4)

        # 10e: in-place summary edit during inference -> stale vector rejected
        st5, rel5 = self.bge_model.add_gate("星海观测台")
        txt5 = "我们决定在星海观测台测试摘要改写拦截。"
        r5 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_sum", "user", txt5, defer_enrichment=True)
        mid5, msg5 = r5["memory_created"], r5["message_id"]
        self.assertTrue(mid5 and st5.wait(3.0))
        self.db.update_memory_metadata(mid5, summary="人工改写后的全新摘要内容")
        before5 = self._snapshot_memory(mid5)
        rel5.set()
        self._wait_completed(5)
        self._assert_not_enriched(mid5, before5, msg5, txt5)

    def test_11_dual_sqlite_connection_revoke_and_regrant(self) -> None:
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        db2 = DesktopDB(self.db_path)
        try:
            st1, rel1 = self.bge_model.add_gate("星海观测台")
            txt1 = "我们决定在星海观测台测试双连接撤权后再授予。"
            r1 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_dual1", "user", txt1, defer_enrichment=True)
            mid1, msg1 = r1["memory_created"], r1["message_id"]
            self.assertTrue(mid1 and st1.wait(3.0))
            before1 = self._snapshot_memory(mid1)

            db2.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["lab2"])
            db2.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
            rel1.set()
            self._wait_completed(1)
            self._assert_not_enriched(mid1, before1, msg1, txt1)
        finally:
            db2.close()

    def test_12_dual_connection_wal_uncommitted_revoke_race(self) -> None:
        """True WAL check-vs-write race with uncommitted BEGIN IMMEDIATE writer on db2.

        Without BEGIN IMMEDIATE in enrich_memory_async_safe, db1 reads stale pre-commit snapshot
        while db2 holds the write lock, passes checks, waits on UPDATE, and commits stale vector
        AFTER db2 commits revocation. With BEGIN IMMEDIATE, db1 blocks BEFORE reading, then sees
        db2's committed revocation and aborts.
        """
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        db2 = DesktopDB(self.db_path)
        try:
            st2, rel2 = self.bge_model.add_gate("极光实验室")
            txt2 = "我们决定在极光实验室测试双连接事务原子性竞态。"
            r2 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_dual2", "user", txt2, defer_enrichment=True)
            mid2, msg2 = r2["memory_created"], r2["message_id"]
            self.assertTrue(mid2 and st2.wait(3.0))
            before2 = self._snapshot_memory(mid2)

            entered_enrich = threading.Event()
            orig_enrich = self.db.enrich_memory_async_safe

            def _wrapped_enrich(*args: Any, **kwargs: Any) -> bool:
                entered_enrich.set()
                return orig_enrich(*args, **kwargs)

            self.db.enrich_memory_async_safe = _wrapped_enrich  # type: ignore[method-assign]
            try:
                db2.conn.execute("BEGIN IMMEDIATE")
                db2.conn.execute(
                    "UPDATE connections SET allowed_spaces_json = ? WHERE connection_id = ?",
                    ('["lab2"]', "c1"),
                )
                db2._bump_scope_epoch_locked("conn_space:c1:personal")

                rel2.set()
                self.assertTrue(entered_enrich.wait(3.0))
                time.sleep(0.15)
                db2.conn.commit()
                self._wait_completed(1)
            finally:
                self.db.enrich_memory_async_safe = orig_enrich  # type: ignore[method-assign]
                if db2.conn.in_transaction:
                    db2.conn.rollback()

            self._assert_not_enriched(mid2, before2, msg2, txt2)
        finally:
            db2.close()

    def test_13_dual_connection_trace_toctou_serialization(self) -> None:
        """Reverse interleaving via SQLite trace callback:
        While db1 is right after reading `memories` inside enrich_memory_async_safe,
        db2 tries upsert_connection concurrently. Without BEGIN IMMEDIATE, db2 commits
        right between db1's check and write -> stale write. With BEGIN IMMEDIATE, db2
        must wait for db1's transaction to finish (no mid-check revocation).
        """
        self.db.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["personal", "lab2"])
        db2 = DesktopDB(self.db_path)
        try:
            st3, rel3 = self.bge_model.add_gate("北极星引擎")
            txt3 = "我们决定在北极星引擎测试双连接反向写锁串行化。"
            r3 = self.svc.ingest_turn_event("c1", "claude_code", "s1", "personal", "t_dual3", "user", txt3, defer_enrichment=True)
            mid3, msg3 = r3["memory_created"], r3["message_id"]
            self.assertTrue(mid3 and st3.wait(3.0))

            hit_mem_select = threading.Event()
            db2_finished = threading.Event()
            db2_committed_mid_check = threading.Event()
            timestamps: Dict[str, float] = {}
            db2_err: List[BaseException] = []

            def _db2_revoker() -> None:
                try:
                    db2.upsert_connection("c1", "claude_code", "C1", allowed_spaces=["lab2"])
                    timestamps["db2_done"] = time.monotonic()
                    db2_finished.set()
                except BaseException as exc:
                    db2_err.append(exc)

            revoker_thread = threading.Thread(target=_db2_revoker, daemon=True)

            def _trace(sql: str) -> None:
                if (
                    not hit_mem_select.is_set()
                    and "FROM memories WHERE memory_id =" in sql
                    and "verbatim_quote" in sql
                ):
                    hit_mem_select.set()
                    revoker_thread.start()
                    if db2_finished.wait(0.25):
                        db2_committed_mid_check.set()
                elif sql.strip().upper() == "COMMIT" and hit_mem_select.is_set() and "db1_commit" not in timestamps:
                    timestamps["db1_commit"] = time.monotonic()

            self.db.conn.set_trace_callback(_trace)
            try:
                rel3.set()
                self._wait_completed(1)
                self.assertTrue(hit_mem_select.is_set())
                revoker_thread.join(timeout=5.0)
                self.assertFalse(revoker_thread.is_alive())
            finally:
                self.db.conn.set_trace_callback(None)

            self.assertEqual(db2_err, [], f"db2 revoker raised unexpected error: {db2_err}")
            state3 = self._snapshot_memory(mid3)
            self.assertFalse(
                db2_committed_mid_check.is_set() and state3["has_vector"],
                "TOCTOU race: db2 committed revocation between db1's check and db1's UPDATE, yet db1 still wrote vector!",
            )
            self.assertFalse(db2_committed_mid_check.is_set(), "db2 must block on db1's BEGIN IMMEDIATE write lock")
            self.assertIn("db1_commit", timestamps)
            self.assertIn("db2_done", timestamps)
            self.assertGreaterEqual(timestamps["db2_done"], timestamps["db1_commit"])
            self.assertTrue(state3["has_vector"])
            self.assertEqual(db2.get_connection("c1")["allowed_spaces"], ["lab2"])
        finally:
            db2.close()


if __name__ == "__main__":
    unittest.main()
